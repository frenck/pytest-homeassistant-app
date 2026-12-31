"""The part of the real Supervisor that runs in pytest."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import secrets
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiodocker
import pytest
import yaml
from aiohasupervisor import (
    SupervisorClient,
    SupervisorError,
    SupervisorNotFoundError,
    SupervisorTimeoutError,
)
from aiohasupervisor.models import (
    AddonBoot,
    AddonsOptions,
    AddonsSecurityOptions,
    AddonState,
    AddonsUninstall,
    CreateSessionOptions,
    PartialBackupOptions,
    PartialRestoreOptions,
    SupervisorState,
)

from pytest_homeassistant_app.app import App, AppControl
from pytest_homeassistant_app.building import replace_base
from pytest_homeassistant_app.config import complete_ports
from pytest_homeassistant_app.docker import (
    build_image,
    copy_files,
    delete_container,
    read_folder,
    run_command,
    split_image,
)
from pytest_homeassistant_app.helpers import poll, run_all, wait_until
from pytest_homeassistant_app.homeassistant import HomeAssistant
from pytest_homeassistant_app.http import Client
from pytest_homeassistant_app.options import make_schema
from pytest_homeassistant_app.supervisor import AppSetup, Service, Supervisor

from .registry import Registry
from .versions import Versions, choose_versions

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from aiodocker.containers import DockerContainer
    from aiohasupervisor.models import InstalledAddonComplete

    from pytest_homeassistant_app.config import AppConfig

IMAGE = "pytest-homeassistant-app-real"
# Where the Supervisor keeps everything, in its container. See `run.sh`.
SHARE = "/mnt/supervisor"
# Where `run.sh` makes the API of the Supervisor available for the tests
API_PORT = 2376
# For how many seconds the Supervisor can be busy after Home Assistant has started
SUPERVISOR_TIMEOUT = 300
# For how many seconds the container of an app can stay away, after it was started
CONTAINER_TIMEOUT = 30
# For how many seconds the Supervisor can be busy with an app. It waits two minutes for one
# to start, and an app can ask for five minutes to stop.
JOB_TIMEOUT = 360

# For how many seconds the Supervisor can use the secrets that it has read before. It's a
# minute, and a bit more to be sure.
SECRETS_TIMEOUT = 62
SECRETS = f"{SHARE}/homeassistant/secrets.yaml"

# Where the Supervisor has what an app can have mapped, except for its own folders. The
# others have the same name.
SHARED_FOLDERS = {
    "addons": "apps/local",
    "all_addon_configs": "app_configs",
    "all_app_configs": "app_configs",
    "config": "homeassistant",
    "homeassistant_config": "homeassistant",
    "local_apps": "apps/local",
}
OWN_FOLDERS = {
    "addon_config": "app_configs",
    "app_config": "app_configs",
    "data": "apps/data",
}

# Save what is in folders, and put that back. Home Assistant is using its own files there,
# like its database, so these have to stay as they are.
SAVE_FOLDERS = """
    cd "$1" && shift && mkdir -p "$@" && tar -cf /tmp/folders.tar \\
        --exclude 'homeassistant/home-assistant.log*' \\
        --exclude 'homeassistant/home-assistant_v2.db*' \\
        --exclude 'homeassistant/.storage' \\
        --exclude 'homeassistant/.cloud' \\
        --exclude 'homeassistant/.ha_run.lock' \\
        "$@"
"""
RESTORE_FOLDERS = """
    cd "$1" && shift && find "$@" -mindepth 1 -maxdepth 1 \\
        ! -path 'homeassistant/home-assistant.log*' \\
        ! -path 'homeassistant/home-assistant_v2.db*' \\
        ! -path 'homeassistant/.storage' \\
        ! -path 'homeassistant/.cloud' \\
        ! -path 'homeassistant/.ha_run.lock' \\
        -exec rm -rf {} + && tar -xf /tmp/folders.tar
"""

# Integrations that can only be added with the configuration of Home Assistant
DEMO = ("demo", "kitchen_sink")

# The official apps that provide a service, with their port and options for a login
SERVICES: dict[str, tuple[str, int, Callable[[str, str], dict[str, Any]]]] = {
    "mqtt": ("core_mosquitto", 1883, lambda _username, _password: {}),
    "mysql": (
        "core_mariadb",
        3306,
        lambda username, password: {
            "logins": [{"username": username, "password": password}],
            "rights": [{"username": username, "database": "homeassistant"}],
        },
    ),
}


def hash_files(files: dict[str, bytes]) -> str:
    """Return what tells if files are different from others."""
    digest = hashlib.sha256()
    for name, content in files.items():
        digest.update(f"{name}:{len(content)}:".encode() + content)
    return digest.hexdigest()


class RealSupervisor(Supervisor):
    """The official Supervisor, with a real Home Assistant.

    It runs in a container with its own Docker, so it doesn't get in the way of
    anything else, not even another Home Assistant. There are two Dockers because of
    that: `self.docker` is that of this machine, and `self._inside` the other one.

    Installing an app takes a while. So an app stays installed after a test, and is
    only replaced if another test needs something else.
    """

    def __init__(
        self, version: str, homeassistant: str | None, base: str | None = None
    ) -> None:
        """Choose the versions, which can be channels as well.

        The base is what to build the app with, instead of what it has itself.
        """
        super().__init__()
        self._base = base
        self._registry: Registry | None = None
        self._version = version
        self._homeassistant_version = homeassistant
        self._container: DockerContainer | None = None
        self._inside: aiodocker.Docker | None = None
        # The app that is installed: its slug, and a hash of what it was installed from
        self._installed: tuple[str, str] | None = None
        # The folders that the app shares with others, which are saved to put back later
        self._saved_folders: list[str] = []
        # What was in the secrets of Home Assistant, before the test added to that
        self._old_secrets: str | None = None
        self._has_secrets_at = 0.0
        self._api: SupervisorClient | None = None
        # When the test started, as it only needs the logs from then on
        self._since = 0.0
        self._service_slugs: list[str] = []

    async def start(self) -> None:
        """Start it, which takes a few minutes the first time."""
        files = await asyncio.to_thread(read_folder, Path(__file__).parent)
        await build_image(self.docker, files, IMAGE)
        architecture = (await self.docker.system.info())["Architecture"]
        versions = await choose_versions(
            self._version, self._homeassistant_version, architecture
        )
        self._container = await self.docker.containers.create(
            {
                "Image": IMAGE,
                "Env": [
                    f"SUPERVISOR_IMAGE={versions.supervisor_image}",
                    f"SUPERVISOR_MACHINE={versions.machine}",
                ],
                "HostConfig": {"Privileged": True},
            }
        )
        await self._write_settings(versions)
        await self._container.start()
        network = (await self._container.show())["NetworkSettings"]
        self.host = next(iter(network["Networks"].values()))["IPAddress"]

        self.homeassistant = self._home = HomeAssistant(self.host, self._add_demo)
        await self._wait_for_homeassistant()
        self._inside = aiodocker.Docker(url=f"tcp://{self.host}:2375")
        self._registry = Registry(self.docker, self._inside)
        await self._connect_to_api(self._inside)

    async def _write_settings(self, versions: Versions) -> None:
        """Write what the Supervisor normally saves itself, before it starts."""
        settings = {
            # Otherwise it's the one of where this machine is. It ignores "UTC" itself.
            "config.json": {"timezone": "Etc/UTC"},
            # It can't protect the network without systemd, and does not install
            # apps because of that. Nobody else is on this network, though.
            "jobs.json": {"ignore_conditions": ["healthy"]},
            "homeassistant.json": {
                "image": versions.homeassistant_image,
                "version": versions.homeassistant,
            },
            "updater.json": {"auto_update": False, "channel": versions.channel},
        }
        await copy_files(
            self.container,
            {
                f"{SHARE}/{name}": json.dumps(data).encode()
                for name, data in settings.items()
            },
        )

    async def _connect_to_api(self, inside: aiodocker.Docker) -> None:
        """Connect to the API of the Supervisor, and wait until that is ready."""
        # Only versions that don't have a socket for this need the token
        homeassistant = await inside.containers.get("homeassistant")
        env = (await homeassistant.show())["Config"]["Env"]
        token = dict(line.split("=", 1) for line in env)["SUPERVISOR_TOKEN"]
        self._api = SupervisorClient(f"http://{self.host}:{API_PORT}", token)
        if not await poll(self._is_running, timeout=SUPERVISOR_TIMEOUT):
            msg = "The Supervisor did not finish starting"
            raise RuntimeError(msg)

    async def _is_running(self) -> bool:
        """Tell if the Supervisor has started, which can be later than Home Assistant."""
        try:
            return (await self.api.info()).state == SupervisorState.RUNNING
        except SupervisorError:
            return False

    async def _wait_for_homeassistant(self, timeout: float = 900) -> None:
        """Wait until Home Assistant works, and set it up."""

        async def find_outcome() -> str | None:
            """Return how it ended, or nothing as long as it's still starting."""
            state = (await self.container.show())["State"]
            if not state["Running"]:
                return "stopped"
            return "set up" if await self._home.connect() else None

        if await poll(find_outcome, timeout=timeout, interval=1) != "set up":
            logs = "".join(await self.container.log(stdout=True, stderr=True, tail=50))
            msg = f"Home Assistant did not start:\n{logs}"
            raise RuntimeError(msg)

    async def close(self) -> None:
        """Stop it, and clean up everything."""
        clients = (self._api, self.homeassistant, self._inside)
        await run_all(
            *(client.close for client in clients if client),
            *([partial(delete_container, self._container)] if self._container else []),
            self.docker.close,
        )

    async def reset(self) -> None:
        """Forget everything of the previous test."""
        self._since = time.time()
        self._is_admin.clear()
        if not self.shared:
            self._services.clear()
            while self._service_slugs:
                # Only forget it if that works, so the next reset tries it again
                await self.api.addons.uninstall_addon(
                    self._service_slugs[-1], AddonsUninstall(remove_config=True)
                )
                self._service_slugs.pop()
            if self._old_secrets is not None:
                # The Supervisor ignores an empty file, and would keep what it has
                has_any = yaml.safe_load(self._old_secrets)
                await self._write_secrets(self._old_secrets if has_any else "{}\n")
                self._old_secrets = None
        await self._home.reset()

    async def _add_demo(self) -> None:
        """Add the demo to the configuration of Home Assistant, and restart that."""
        path = f"{SHARE}/homeassistant/configuration.yaml"
        _, before = await run_command(self.container, ["cat", path])
        demo = "".join(f"\n{domain}:\n" for domain in DEMO)
        await copy_files(self.container, {path: f"{before}{demo}".encode()})
        try:
            await self.api.homeassistant.restart()
            await self._home.wait_until_running()
        finally:
            # The next test starts without it, as that removes its entries
            await copy_files(self.container, {path: before.encode()})
        for domain in DEMO:
            await self._home.wait_for_entry(domain)

    async def add_user(self, username: str, password: str) -> None:
        """Add a user, who can log in to Home Assistant and its apps."""
        self.check_user(username, admin=False)
        await self._home.add_user(username, password)

    async def add_secret(self, name: str, value: Any) -> None:
        """Add something to the `secrets.yaml` of Home Assistant."""
        exit_code, before = await run_command(self.container, ["cat", SECRETS])
        before = "" if exit_code else before
        known = yaml.safe_load(before) or {}
        if name in known and known[name] == value:
            # Tests that share an app all add it
            return
        if self._old_secrets is None:
            self._old_secrets = before
        await self._write_secrets(yaml.safe_dump(known | {name: value}))

    async def _write_secrets(self, content: str) -> None:
        """Change the secrets, which the Supervisor doesn't see right away."""
        await copy_files(self.container, {SECRETS: content.encode()})
        self._has_secrets_at = time.monotonic() + SECRETS_TIMEOUT

    async def wait_for_secrets(self, options: dict[str, Any]) -> None:
        """Wait until the Supervisor has seen the secrets, if these options need one."""
        if "!secret" in str(options):
            await asyncio.sleep(max(0, self._has_secrets_at - time.monotonic()))

    async def add_service(self, name: str, **data: Any) -> None:  # noqa: ARG002
        """Add a service, which only an app can do here."""
        pytest.skip("Use start_service for a service in a real Supervisor")

    async def _start_service(self, name: str) -> Service:
        """Install the official app that has this service."""
        slug, port, make_options = SERVICES[name]
        addons = self.api.addons
        await self.api.store.install_addon(slug)
        self._service_slugs.append(slug)
        options = (await addons.addon_info(slug)).options
        options |= make_options("tests", secrets.token_urlsafe())
        network: dict[str, int | None] = {f"{port}/tcp": port}
        await addons.set_addon_options(
            slug, AddonsOptions(config=options, network=network)
        )
        with contextlib.suppress(SupervisorTimeoutError):
            await addons.start_addon(slug)

        async def available() -> dict[str, Any]:
            # Only apps can ask for this, so look where the Supervisor has it
            path = f"{SHARE}/services.json"
            exit_code, output = await run_command(self.container, ["cat", path])
            return {} if exit_code else json.loads(output).get(name) or {}

        data = await wait_until(available, f"{slug} did not start", timeout=300)
        return Service(
            host=data["host"],
            port=data["port"],
            username=data["username"],
            password=data["password"],
            address=(self.host, port),
        )

    async def logs(self) -> dict[str, str]:
        """Return the logs of Home Assistant and the Supervisor."""
        containers = {
            "Log of Home Assistant": "homeassistant",
            "Log of the Supervisor": "hassio_supervisor",
        }
        logs = {}
        for title, name in containers.items():
            container = await self.find_other_container(name)
            lines = await container.log(stdout=True, stderr=True, since=self._since)
            if lines:
                logs[title] = re.sub(r"\x1b\[[0-9;]*m", "", "".join(lines))
        return logs

    @property
    def container(self) -> DockerContainer:
        """The container it runs in, which is the host for the apps."""
        assert self._container  # noqa: S101
        return self._container

    @property
    def api(self) -> SupervisorClient:
        """The API of the Supervisor, used as Home Assistant."""
        assert self._api  # noqa: S101
        return self._api

    async def start_app(self, setup: AppSetup) -> App:
        """Install and start an app."""
        if setup.env:
            pytest.skip("The environment can't be changed with a real Supervisor")
        await self._install(setup)
        try:
            return await self._start_installed(setup)
        except BaseException:
            # The test never gets to know this app, so it can't remove it
            with contextlib.suppress(SupervisorError):
                await run_all(
                    self._uninstall, partial(self._clean_folders, setup.config.slug)
                )
            raise

    async def _start_installed(self, setup: AppSetup) -> App:
        """Start the app that was just installed, with what the test asks for."""
        config = setup.config
        slug = config.slug
        try:
            await self.api.addons.set_addon_security(
                slug, AddonsSecurityOptions(protected=config.is_protected)
            )
            await self._reset_settings(setup)
            await self.wait_for_secrets(setup.all_options)
            if not setup.old_options:
                # Without any, it goes back to the default ones
                options = setup.all_options if setup.saved_options else None
                await self.api.addons.set_addon_options(
                    slug, AddonsOptions(config=options)
                )
            await self._save_folders(setup)
            await self._copy_files(setup, set(setup.config.folders))
            # It waits until the app is healthy, but how long is up to the test
            with contextlib.suppress(SupervisorTimeoutError):
                await self.api.addons.start_addon(slug)
        except SupervisorError as err:
            pytest.fail(f"The Supervisor does not start the app: {err}", pytrace=False)

        app = App(
            container=await self.find_container(config.slug),
            config=config,
            host=self.host,
            control=RealControl(self, setup),
            certificate=self.certificate,
            ready_timeout=setup.ready_timeout,
        )
        await app.refresh()
        return app

    async def _reset_settings(self, setup: AppSetup) -> None:
        """Undo what the previous test, or the app itself, has changed for the app."""
        config = setup.config
        boot = config.cleaned.get("boot", "auto")
        await self.api.addons.set_addon_options(
            config.slug,
            AddonsOptions(
                audio_input=None,
                audio_output=None,
                auto_update=False,
                # This one can't be changed if it's always `manual_only`
                boot=AddonBoot(boot) if boot in ("auto", "manual") else None,
                ingress_panel=False if config.ingress else None,
                network=config.shorten_ports(setup.network) if setup.ports else None,
                watchdog=False,
            ),
        )

    async def find_ingress_as(
        self, config: AppConfig, username: str, *, admin: bool
    ) -> Client | None:
        """Return a client for an app in Home Assistant, for a user of the test."""
        self.check_user(username, admin=admin)
        user_id = self._home.find_user(username) or await self._home.add_user(
            username, secrets.token_urlsafe(), admin=admin
        )
        return await self.find_ingress(config, user_id)

    async def find_ingress(
        self, config: AppConfig, user_id: str | None = None
    ) -> Client | None:
        """Return a client for an app in Home Assistant, for the owner or another user."""
        if not config.ingress:
            return None
        info = await self.api.addons.addon_info(config.slug)
        if not user_id:
            user_id = (await self._home.call("auth/current_user"))["id"]
        session = await self.api.ingress.create_session(
            CreateSessionOptions(user_id=user_id)
        )
        return Client(
            f"{self._home.url}{info.ingress_entry}",
            headers={"Cookie": f"ingress_session={session}"},
            is_ingress=True,
            start=config.ingress_entry,
        )

    async def _install(self, setup: AppSetup) -> None:
        """Install the app, from its folder or as an image, if it isn't already."""
        slug = setup.config.slug
        files = await self._make_files(setup)
        wanted = (slug, hash_files(files))
        if self._installed == wanted and not setup.old_options:
            return
        await self._uninstall()
        self.tell(f"Installing {setup.config.data['slug']}")

        try:
            if setup.old_options:
                await self._install_old(setup)
                await self._add_to_store(slug, files)
                await self.api.store.update_addon(slug)
            else:
                await self._add_to_store(slug, files)
                await self.api.store.install_addon(slug)
        except SupervisorNotFoundError:
            pytest.fail(
                "The Supervisor does not accept the config.yaml of the app. Its log"
                " below says what is wrong with it.",
                pytrace=False,
            )
        except SupervisorError as err:
            pytest.fail(
                f"The Supervisor does not install the app: {err}", pytrace=False
            )
        self._installed = wanted

    async def _publish(self, image: str, tag: str | None = None) -> str:
        """Return the name that the Supervisor can download an image by."""
        assert self._registry  # noqa: S101
        return await self._registry.publish(image, tag)

    async def _make_files(
        self, setup: AppSetup, version: str | None = None
    ) -> dict[str, bytes]:
        """Return the files of the app, which it can be installed from.

        Without an image, the Supervisor builds the app. It can get another version than
        it has.
        """
        config = setup.config
        data = {name: value for name, value in config.data.items() if name != "image"}
        if version:
            data["version"] = version
        files = await asyncio.to_thread(read_folder, config.folder)
        if setup.image:
            name, tag = split_image(await self._publish(setup.image, version))
            data |= {"image": name, "version": tag}
        elif self._base:
            base = await self._publish(self._base)
            for name in files:
                if name.startswith("Dockerfile"):
                    files[name] = replace_base(files[name], base)
        for name in ("config.json", "config.yml"):
            files.pop(name, None)
        return files | {"config.yaml": yaml.safe_dump(data).encode()}

    async def _install_old(self, setup: AppSetup) -> None:
        """Install an older version of the app, with what the user saved in there.

        It has those options, and is empty as it won't be started.
        """
        slug = setup.config.slug
        data = setup.config.data
        config = {name: value for name, value in data.items() if name != "image"}
        config |= {
            "options": {},
            "schema": make_schema(setup.saved_options),
            "version": "0",
        }
        files = {
            "Dockerfile": b"FROM scratch\nCOPY Dockerfile /\n",
            "config.yaml": yaml.safe_dump(config).encode(),
        }
        await self._add_to_store(slug, files)
        await self.api.store.install_addon(slug)
        self._installed = (slug, "")
        await self.api.addons.set_addon_options(
            slug, AddonsOptions(config=setup.saved_options)
        )

    async def update_app(self, setup: AppSetup, new_folders: set[str]) -> None:
        """Update the app that runs to another version."""
        slug = setup.config.slug
        info = await self.api.addons.addon_info(slug)
        files = await self._make_files(setup)
        # A version like `1.0` is a number in YAML
        if str(yaml.safe_load(files["config.yaml"])["version"]) == str(info.version):
            # Without a release in between, it's the same. But that is not an update.
            files = await self._make_files(setup, f"{info.version}-tested")
        await self._add_to_store(slug, files)
        # It starts right away, so the files for folders that it didn't have come first
        await self._copy_files(setup, new_folders)
        await self.wait_for_secrets(info.options)
        try:
            await self.api.store.update_addon(slug)
        except SupervisorError as err:
            pytest.fail(f"The Supervisor does not update the app: {err}", pytrace=False)
        self._installed = (slug, hash_files(files))

    async def _add_to_store(self, slug: str, files: dict[str, bytes]) -> None:
        """Put the app where the Supervisor finds it, instead of what was there."""
        folder = f"{SHARE}/apps/local/{slug.removeprefix('local_')}"
        await run_command(self.container, ["rm", "-rf", folder])
        await copy_files(
            self.container, {f"{folder}/{name}": file for name, file in files.items()}
        )
        await self.api.store.reload()

    async def _save_folders(self, setup: AppSetup) -> None:
        """Save the folders that the app shares with others, to put them back later."""
        kinds = {
            kind
            for config in (setup.config, setup.new_config)
            if config
            for kind, _ in config.folders.values()
        }
        folders = {
            SHARED_FOLDERS.get(kind, kind) for kind in kinds if kind not in OWN_FOLDERS
        }
        if folders:
            await self._run_script(SAVE_FOLDERS, SHARE, *sorted(folders))
            self._saved_folders = sorted(folders)

    async def _run_script(self, script: str, *arguments: str) -> None:
        """Run a script on what is the host for the apps."""
        command = ["sh", "-c", script, "sh", *arguments]
        exit_code, output = await run_command(self.container, command)
        if exit_code:
            msg = f"The folders of the app can't be changed: {output}"
            raise RuntimeError(msg)

    async def _copy_files(self, setup: AppSetup, folders: set[str]) -> None:
        """Put files where they end up in these folders of the app."""
        slug = setup.config.slug
        files = {}
        for path, content in setup.read_files().items():
            for inside in folders:
                if path.startswith(f"{inside}/"):
                    kind, _ = setup.config.folders[inside]
                    outside = (
                        f"{OWN_FOLDERS[kind]}/{slug}"
                        if kind in OWN_FOLDERS
                        else SHARED_FOLDERS.get(kind, kind)
                    )
                    files[path.replace(inside, f"{SHARE}/{outside}", 1)] = content
        await copy_files(self.container, files)

    async def find_other_container(self, name: str) -> DockerContainer:
        """Return a container that is not of an app."""
        assert self._inside  # noqa: S101
        return await self._inside.containers.get(name)

    async def find_container(self, slug: str) -> DockerContainer:
        """Find the container of an app."""
        inside = self._inside
        assert inside  # noqa: S101

        async def find() -> DockerContainer | None:
            for name in (f"app_{slug}", f"addon_{slug}"):
                try:
                    return await inside.containers.get(name)
                except aiodocker.DockerError:
                    continue
            return None

        what = "The Supervisor did not start a container for the app"
        container = await wait_until(find, what, timeout=CONTAINER_TIMEOUT)
        assert container  # noqa: S101
        return container

    async def remove_app(self, app: App) -> None:
        """Remove an app, together with its data.

        It stays installed for the next test, as installing takes a while.
        """
        await run_all(
            partial(self._stop, app.config),
            partial(self._clean_folders, app.config.slug),
        )

    async def _stop(self, config: AppConfig) -> None:
        """Stop an app, or uninstall it if that is needed."""
        if not await self._must_uninstall(config):
            with contextlib.suppress(SupervisorError):
                await self._finish(config.slug, self.api.addons.stop_addon)
                return
            # It could still write to its folders, so it has to go
        await self._uninstall()

    async def _clean_folders(self, slug: str) -> None:
        """Remove the data of an app, and undo what it did in the folders of others."""
        folders = [f"{SHARE}/{folder}/{slug}" for folder in {*OWN_FOLDERS.values()}]
        script = """
            for folder in "$@"; do
                if [ -d "$folder" ]; then find "$folder" -mindepth 1 -delete; fi
            done
        """
        await self._run_script(script, *folders)
        if self._saved_folders:
            await self._run_script(RESTORE_FOLDERS, SHARE, *self._saved_folders)
            self._saved_folders = []

    async def _must_uninstall(self, config: AppConfig) -> bool:
        """Tell if the app has to be uninstalled after a test, which is slower.

        That's when it has told the Supervisor about a service or integration that it
        has. The Supervisor only forgets that when the app is uninstalled.
        """
        services = config.data.get("services") or []
        if any(service.endswith(":provide") for service in services):
            return True
        if not config.data.get("discovery"):
            return False
        # Without the app running, the Supervisor does not list what it sent
        info = await self.api.addons.addon_info(config.slug)
        return info.state != AddonState.STARTED or any(
            message.addon == config.slug for message in await self.api.discovery.list()
        )

    async def _uninstall(self) -> None:
        """Uninstall the app that is there, if any."""
        if self._installed:
            slug, _ = self._installed
            # If this fails, no other test can use it
            self._installed = (slug, "")
            options = AddonsUninstall(remove_config=True)
            await self._finish(
                slug, partial(self.api.addons.uninstall_addon, options=options)
            )
            self._installed = None

    async def _finish(
        self, slug: str, action: Callable[[str], Awaitable[None]]
    ) -> None:
        """Do something with an app, and wait until that is done.

        The Supervisor refuses it while it's still doing something else with the app, like
        starting it. And the client only waits a minute for an answer.
        """
        what = f"The Supervisor stays busy with {slug}"
        is_free = partial(self._is_free, slug)
        await wait_until(is_free, what, timeout=JOB_TIMEOUT)
        try:
            await action(slug)
        except SupervisorTimeoutError:
            await wait_until(is_free, what, timeout=JOB_TIMEOUT)

    async def _is_free(self, slug: str) -> bool:
        """Tell if the Supervisor is not doing anything with an app."""
        jobs = [*(await self.api.jobs.info()).jobs]
        for job in jobs:
            if job.reference == slug and not job.done:
                return False
            jobs += job.child_jobs
        return True


class RealControl(AppControl):
    """An app of the official Supervisor."""

    def __init__(self, supervisor: RealSupervisor, setup: AppSetup) -> None:
        """Remember which app it is."""
        super().__init__(setup)
        self.host_container = supervisor.container
        self._supervisor = supervisor
        self._slug = setup.config.slug

    async def find_ingress(self) -> Client | None:
        """Return a client for the app in Home Assistant."""
        return await self._supervisor.find_ingress(self.setup.config)

    async def find_ingress_as(self, username: str, *, admin: bool) -> Client | None:
        """Return a client for Ingress that is logged in as another user."""
        return await self._supervisor.find_ingress_as(
            self.setup.config, username, admin=admin
        )

    async def find_ports(self) -> dict[str, int]:
        """Return the ports, which are published as they were asked for."""
        self.network = complete_ports((await self._read_info()).network or {})
        return {name: port for name, port in self.network.items() if port}

    async def _read_info(self) -> InstalledAddonComplete:
        """Return what the Supervisor knows about the app."""
        return await self._supervisor.api.addons.addon_info(self._slug)

    async def find_ingress_port(self) -> int | None:
        """Return the port for Ingress, which the Supervisor can have chosen."""
        return (await self._read_info()).ingress_port

    async def read_options(self) -> dict[str, Any]:
        """Return the options that the Supervisor has now."""
        return (await self._read_info()).options

    async def change_options(self, options: dict[str, Any]) -> None:
        """Save options like a user does, which are checked right away."""
        await self._supervisor.wait_for_secrets(options)
        try:
            await self._supervisor.api.addons.set_addon_options(
                self._slug, AddonsOptions(config=options)
            )
        except SupervisorError as err:
            pytest.fail(f"The Supervisor refuses these options: {err}", pytrace=False)

    async def write_stdin(self, text: str) -> None:
        """Send something to the standard input of the app."""
        addons = self._supervisor.api.addons
        await addons.write_addon_stdin(self._slug, text.encode())

    async def find_address(self) -> str:
        """Return the address on the network of the Supervisor."""
        return str((await self._read_info()).ip_address)

    @asynccontextmanager
    async def act_as_supervisor(self) -> AsyncGenerator[DockerContainer]:
        """Provide the container of the Supervisor itself."""
        yield await self._supervisor.find_other_container("hassio_supervisor")

    @asynccontextmanager
    async def act_as_other(self) -> AsyncGenerator[DockerContainer]:
        """Provide the container of Home Assistant, which apps see as the host."""
        yield await self._supervisor.find_other_container("homeassistant")

    async def restart(self) -> DockerContainer:
        """Restart the app, which gives it another container."""
        await self._supervisor.api.addons.restart_addon(self._slug)
        return await self._supervisor.find_container(self._slug)

    async def update(self) -> DockerContainer:
        """Update the app, which gives it another container."""
        # By where they are, as a folder can have an older name
        outside = SHARED_FOLDERS | OWN_FOLDERS
        kinds = {
            outside.get(kind, kind) for kind, _ in self.setup.config.folders.values()
        }
        self.setup = self.setup.after_update()
        new = {
            path
            for path, (kind, _) in self.setup.config.folders.items()
            if outside.get(kind, kind) not in kinds
        }
        await self._supervisor.update_app(self.setup, new)
        return await self._supervisor.find_container(self._slug)

    async def restore_backup(self) -> DockerContainer:
        """Back up the app, and restore that."""
        backups = self._supervisor.api.backups
        addons = {self._slug}
        backup = await backups.partial_backup(PartialBackupOptions(addons=addons))
        assert backup.slug  # noqa: S101
        try:
            await backups.partial_restore(
                backup.slug, PartialRestoreOptions(addons=addons)
            )
        finally:
            await backups.remove_backup(backup.slug)
        return await self._supervisor.find_container(self._slug)
