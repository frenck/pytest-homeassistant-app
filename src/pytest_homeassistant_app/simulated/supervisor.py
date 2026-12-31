"""The part of the simulated Supervisor that runs in pytest."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_DNS, uuid4, uuid5

import aiodocker
import aiohttp
import pytest
import yaml

from pytest_homeassistant_app.app import App, AppControl
from pytest_homeassistant_app.config import ARCHITECTURE, complete_ports
from pytest_homeassistant_app.docker import (
    InnerDocker,
    build_image,
    copy_files,
    delete_container,
    delete_volume,
    find_host,
    pull_image,
    start_inner_docker,
)
from pytest_homeassistant_app.helpers import poll, run_all
from pytest_homeassistant_app.homeassistant import HomeAssistant
from pytest_homeassistant_app.http import Client
from pytest_homeassistant_app.options import (
    InvalidOptionsError,
    System,
    clean_options,
    find_paths,
    find_used_devices,
    merge_options,
)
from pytest_homeassistant_app.simulated.answers import TIMEZONE
from pytest_homeassistant_app.supervisor import (
    AppSetup,
    Request,
    Service,
    Supervisor,
)
from pytest_homeassistant_app.validation import InvalidConfigError, clean_config

from .proxy import OWNER_TOKEN
from .state import OWNER, OWNER_SESSION

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aiodocker.containers import DockerContainer
    from aiodocker.networks import DockerNetwork

    from pytest_homeassistant_app.config import AppConfig


IMAGE = "pytest-homeassistant-app-simulated"
SOCKET_FOLDER = "/run/supervisor/api"
INGRESS_TOKEN = "ingress-token"  # noqa: S105

# Where apps and the browser find Home Assistant
FRONT = "http://homeassistant:8123"

# What the Supervisor does not install, as the name of a socket can't be longer
MAX_SLUG_LENGTH = 60
# The machines that an app can be for. Without any of these, it's for all of them.
MACHINES = {
    "aarch64": (
        "generic-aarch64",
        "green",
        "khadas-vim3",
        "odroid-c2",
        "odroid-c4",
        "odroid-m1",
        "odroid-n2",
        "qemuarm-64",
        "raspberrypi3-64",
        "raspberrypi4-64",
        "raspberrypi5-64",
        "yellow",
    ),
    "amd64": ("generic-x86-64", "intel-nuc", "qemux86-64"),
}

# Folders that are the same one, by an older name
SAME_FOLDER = {
    "addon_config": "app_config",
    "addons": "local_apps",
    "all_addon_configs": "all_app_configs",
    "config": "homeassistant_config",
}

# The network Home Assistant uses, in which the Supervisor always has the same
# address. Many apps only accept Ingress from there.
REAL_PREFIX = "172.30"
OTHER_PREFIXES = ("10.213", "10.214", "192.168")

# What Docker says if another network has these addresses, or only a part of them
NETWORK_IS_TAKEN = ("already in use", "overlaps")

# What the Supervisor takes away from an app, unless it asks for it. That is for new
# installations of Home Assistant, those of before 2026 still have them.
DROPPED_CAPABILITIES = {"AUDIT_WRITE", "MKNOD", "NET_RAW", "SETFCAP"}


# What an app with `realtime` can use
REALTIME_LIMITS: dict[str, Any] = {
    "memlock": 128 * 1024**2,
    "rtprio": {"soft": 90, "hard": 99},
}

# This gives an interface a name, since Docker 28
INTERFACE_NAME = "com.docker.network.endpoint.ifname"

# For how many seconds the server and services can be starting
START_TIMEOUT = 30
SERVICE_TIMEOUT = 60

# The part of this package that is copied to the container that `server.py` runs in. Only
# these files are there, so they can't import anything else of it.
SERVER_FILES = (
    "options.py",
    "simulated/answers.py",
    "simulated/api.py",
    "simulated/core.py",
    "simulated/devices.py",
    "simulated/homeassistant.json",
    "simulated/ingress.py",
    "simulated/proxy.py",
    "simulated/server.py",
    "simulated/state.py",
    "simulated/websocket.py",
)

# The image and port of services, and how to start them with a login
SERVICES = {
    "mqtt": (
        "eclipse-mosquitto:2",
        1883,
        """
        cd /tmp
        mosquitto_passwd -b -c passwords "$USERNAME" "$PASSWORD" 2> /dev/null
        chown mosquitto passwords
        printf 'listener 1883\\npassword_file /tmp/passwords\\n' > config
        (
            until mosquitto_pub -u "$USERNAME" -P "$PASSWORD" -t ready -m yes; do
                sleep 0.1
            done 2> /dev/null
            echo "ready for connections"
        ) &
        exec mosquitto -c config
        """,
    ),
    "mysql": (
        "mariadb:lts",
        3306,
        """
        export MARIADB_RANDOM_ROOT_PASSWORD=1
        echo "CREATE USER '$USERNAME'@'%' IDENTIFIED BY '$PASSWORD';
            GRANT ALL ON *.* TO '$USERNAME'@'%' WITH GRANT OPTION;" \\
            > /docker-entrypoint-initdb.d/user.sql
        (
            until mariadb -h "$(hostname -i)" -u "$USERNAME" -p"$PASSWORD" -e ""; do
                sleep 0.2
            done 2> /dev/null
            echo "ready for connections of apps"
        ) &
        exec docker-entrypoint.sh mariadbd > /dev/null 2>&1
        """,
    ),
}


class SimulatedSupervisor(Supervisor):
    """A Supervisor that is simulated by `server.py`, together with Home Assistant.

    The server runs in a container, at the address that the real Supervisor has for apps.
    This class starts that, and does with Docker what a real Supervisor does with it.

    The state of the server has the names of `ServerState`. `_control()` reads and
    changes that.
    """

    def __init__(self) -> None:
        """Prepare it, without starting anything yet."""
        super().__init__()
        self._container: DockerContainer | None = None
        self._network: DockerNetwork | None = None
        self.network_name = f"pytest-homeassistant-app-{uuid4().hex[:8]}"
        self._names_interfaces = False
        self._next_address = 0
        self._prefix = REAL_PREFIX
        self._url = ""
        # The volume with the socket of the API
        self._volume = f"{self.network_name}-socket"
        self._inner: InnerDocker | None = None
        self._service_containers: list[DockerContainer] = []
        # All apps that have to be removed, also if the test never got to know it
        self._controls: list[SimulatedControl] = []

    async def start(self) -> None:
        """Start it."""
        package = Path(__file__).parents[1]
        files = {
            f"{package.name}/{name}": (package / name).read_bytes()
            for name in SERVER_FILES
        }
        files["Dockerfile"] = (package / "simulated/Dockerfile").read_bytes()
        await build_image(self.docker, files, IMAGE)
        self.host = find_host(self.docker)
        await self._create_network()
        await self.get_image(IMAGE)
        version = (await self.docker.version())["Version"]
        self._names_interfaces = int(version.partition(".")[0]) >= 28
        await self.create_volume(self._volume)
        self._container = await self.docker.containers.create(
            {
                "Image": IMAGE,
                "ExposedPorts": {"8123/tcp": {}},
                "HostConfig": {
                    # To find out which devices there are
                    "Binds": ["/dev:/host/dev:ro"],
                    "Mounts": [self.mount(SOCKET_FOLDER, self._volume)],
                    "PortBindings": {"8123/tcp": [{"HostPort": ""}]},
                },
                "NetworkingConfig": self.connect(
                    "32.2", ["homeassistant", "supervisor", "hassio"]
                ),
            }
        )
        await self._container.start()
        self._url = f"http://{self.host}:{await self._published(self._container, 8123)}"
        await self._wait_until_ready()
        self.homeassistant = HomeAssistant(self.host, self._add_demo, real=False)
        self.homeassistant.attach(self._url, OWNER_TOKEN)

    async def create_volume(self, name: str) -> None:
        """Create a volume with a name.

        The names that Docker gives are for volumes that nobody wants to keep, and
        some apps refuse to use those.
        """
        await self.docker.volumes.create({"Name": name, "Labels": {}})

    async def _add_demo(self) -> None:
        """Fill Home Assistant with what was recorded from the real demo."""
        await Client(self._url).post("/control/demo")

    async def close(self) -> None:
        """Stop it, and clean up everything."""
        containers = [*self._service_containers, self._container]
        await run_all(
            *([self.homeassistant.close] if self.homeassistant else []),
            # There are no apps left, unless something went wrong with removing them
            *(control.remove for control in self._controls),
            *(partial(delete_container, one) for one in containers if one),
            *([self._network.delete] if self._network else []),
            partial(delete_volume, self.docker, self._volume),
            *([self._inner.close] if self._inner else []),
            self.docker.close,
        )

    async def _create_network(self) -> None:
        """Create the network, with the real addresses.

        These are taken if this machine has a Home Assistant, or if other tests are
        running. A Docker of its own always has them, but not every machine can do that.
        """
        if await self._try_network(REAL_PREFIX):
            return
        self._inner = await start_inner_docker(self.docker)
        if self._inner:
            self.docker, self.host = self._inner.docker, self._inner.host
            if await self._try_network(REAL_PREFIX):
                return
        for prefix in OTHER_PREFIXES:
            if await self._try_network(prefix):
                return
        msg = "None of the networks for the app is free"
        raise RuntimeError(msg)

    async def _try_network(self, prefix: str) -> bool:
        """Create the network with these addresses, if they are free."""
        pool = {
            "Subnet": f"{prefix}.32.0/23",
            "Gateway": f"{prefix}.32.1",
            # For services and the browser. Apps are in the other half, see `start_app`.
            "IPRange": f"{prefix}.32.128/25",
        }
        try:
            self._network = await self.docker.networks.create(
                {"Name": self.network_name, "IPAM": {"Config": [pool]}}
            )
        except aiodocker.DockerError as err:
            if not any(reason in str(err) for reason in NETWORK_IS_TAKEN):
                raise
            return False
        self._prefix = prefix
        return True

    async def get_image(self, image: str) -> None:
        """Make sure that there is an image, which can be in the other Docker."""
        if self._inner and await self._inner.copy_image(image):
            return
        await pull_image(self.docker, image)

    def find_address(self, address: str) -> str:
        """Return a complete address on the network of the apps."""
        return f"{self._prefix}.{address}"

    @property
    def container(self) -> DockerContainer:
        """The container that the server runs in."""
        assert self._container  # noqa: S101
        return self._container

    def connect(
        self, address: str, names: list[str], *, host: bool = False
    ) -> dict[str, Any]:
        """Return what puts a container on the network, with names for others.

        An app that uses the network of the host also gets the interfaces that it would
        find there: that of the machine, and `hassio` for the network of all apps.
        """
        endpoint: dict[str, Any] = {
            "Aliases": [*names, *(f"{name}.local.hass.io" for name in names)],
            "IPAMConfig": {"IPv4Address": self.find_address(address)},
        }
        endpoints = {self.network_name: endpoint}
        if host and self._names_interfaces:
            endpoint |= {"DriverOpts": {INTERFACE_NAME: "hassio"}, "GwPriority": 1}
            endpoints["bridge"] = {"DriverOpts": {INTERFACE_NAME: "eth0"}}
        return {"EndpointsConfig": endpoints}

    @staticmethod
    def mount(target: str, volume: str, *, writable: bool = True) -> dict[str, Any]:
        """Return what mounts a volume, without what the image has in that place."""
        return {
            "Target": target,
            "Source": volume,
            "Type": "volume",
            "ReadOnly": not writable,
            "VolumeOptions": {"NoCopy": True},
        }

    def mount_socket(self) -> dict[str, Any]:
        """Return what mounts the socket that the app can use the API with."""
        return self.mount(SOCKET_FOLDER, self._volume, writable=False)

    @staticmethod
    async def _published(container: DockerContainer, port: int) -> int:
        """Return where a port of a container is published."""
        network = (await container.show())["NetworkSettings"]
        return int(network["Ports"][f"{port}/tcp"][0]["HostPort"])

    async def _wait_until_ready(self) -> None:
        """Wait until the server answers."""

        async def answers() -> bool:
            try:
                await self._control()
            except aiohttp.ClientError:
                return False
            return True

        if not await poll(answers, timeout=START_TIMEOUT):
            msg = "The simulated Supervisor did not start"
            raise RuntimeError(msg)

    async def _control(self, **changes: Any) -> dict[str, Any]:
        """Change the state of the server if asked, and return it."""
        response = await Client(self._url).patch("/control", json=changes)
        if not response.ok:
            msg = f"The simulated Supervisor refused a change: {response.text}"
            raise RuntimeError(msg)
        state: dict[str, Any] = response.json()
        return state

    async def reset(self) -> None:
        """Forget everything of the previous test."""
        self._is_admin.clear()
        if not self.shared:
            for control in list(self._controls):
                await self._remove(control)
            self._services.clear()
            while self._service_containers:
                # Only forget it if that works, so the next reset tries it again
                await delete_container(self._service_containers[-1])
                self._service_containers.pop()
        path = "/control/test" if self.shared else "/control"
        await Client(self._url).delete(path)

    async def add_user(self, username: str, password: str) -> None:
        """Add a user, who can log in to Home Assistant and its apps."""
        self.check_user(username, admin=False)
        users = (await self._control())["users"]
        await self._control(users=users | {username: password})

    async def add_service(self, name: str, **data: Any) -> None:
        """Add a service that apps can use, like `mqtt` or `mysql`."""
        services = (await self._control())["services"]
        await self._control(services=services | {name: data})

    async def add_secret(self, name: str, value: Any) -> None:
        """Add something to the `secrets.yaml` of Home Assistant."""
        secrets = (await self._control())["secrets"]
        await self._control(secrets=secrets | {name: value})

    async def read_state(self) -> dict[str, Any]:
        """Return what the server knows about the app, which it can have changed."""
        return await self._control()

    async def save_options(self, options: dict[str, Any]) -> None:
        """Save options without checking them, like an older version of the app did."""
        await self._control(saved_options=options)

    async def respond(self, path: str, data: Any) -> None:
        """Give another answer to a request of the app."""
        responses = (await self._control())["responses"]
        await self._control(responses=responses | {path: data})

    async def requests(self) -> list[Request]:
        """Return everything the app asked."""
        return [Request(**request) for request in (await self._control())["requests"]]

    async def logs(self) -> dict[str, str]:
        """Return what the app asked in vain, which can be why a test failed."""
        unanswered = (await self._control())["unanswered"]
        if not unanswered:
            return {}
        hint = "Use supervisor.respond() to give the app an answer to these."
        return {"No answer of the Supervisor": "\n".join([*unanswered, hint])}

    async def _start_service(self, name: str) -> Service:
        """Start a real MQTT broker or MariaDB database for apps."""
        image, port, script = SERVICES[name]
        host, username, password = f"core-{name}", "service", uuid4().hex
        await self.get_image(image)
        exposed = f"{port}/tcp"
        container = await self.docker.containers.create(
            {
                "Image": image,
                "Entrypoint": ["sh", "-c", script],
                "Env": [f"USERNAME={username}", f"PASSWORD={password}"],
                "ExposedPorts": {exposed: {}},
                "HostConfig": {"PortBindings": {exposed: [{"HostPort": ""}]}},
                "NetworkingConfig": {
                    "EndpointsConfig": {
                        self.network_name: {"Aliases": [host, f"{host}.local.hass.io"]}
                    }
                },
            }
        )
        self._service_containers.append(container)
        await container.start()

        async def is_ready() -> bool:
            return "ready for connections" in "".join(
                await container.log(stdout=True, stderr=True)
            )

        if not await poll(is_ready, timeout=SERVICE_TIMEOUT):
            msg = f"The {name} service did not start"
            raise RuntimeError(msg)
        login = {"username": username, "password": password}
        await self.add_service(name, host=host, port=port, **login)
        address = (self.host, await self._published(container, port))
        return Service(host=host, port=port, address=address, **login)

    async def register(self, setup: AppSetup, address: str, token: str) -> None:
        """Tell the server which app it has to answer, and what that is allowed to."""
        config = setup.config
        check_config(config)
        app = {
            **config.cleaned,
            **await asyncio.to_thread(_read_texts, config),
            "board": find_machine(config),
            "hostname": config.hostname,
            "ingress_port": config.ingress_port,
            "ingress_token": INGRESS_TOKEN,
            "ip_address": self.find_address(address),
            "network": config.cleaned.get("ports") or None,
            "protected": config.is_protected,
            "slug": config.slug,
        }
        await self._control(app=app, default_options=config.options, token=token)

    async def start_app(self, setup: AppSetup) -> App:
        """Start an app, the way the Supervisor does."""
        self._next_address = self._next_address % 250 + 1
        control = SimulatedControl(self, setup, f"33.{self._next_address}")
        self._controls.append(control)
        # It's another app, so it starts without what the one before it has changed
        state = await self._control()
        # One without an app is of the test
        gone = {setup.config.slug, state["app"].get("slug", setup.config.slug)}
        await self._control(
            discovery=[],
            saved_options={},
            services={
                name: service
                for name, service in state["services"].items()
                if service.get("addon") not in gone
            },
            settings={"network": setup.config.shorten_ports(setup.network)}
            if setup.ports
            else {},
        )
        try:
            app = App(
                container=await control.install(),
                config=setup.config,
                host=self.host,
                control=control,
                certificate=self.certificate,
                ready_timeout=setup.ready_timeout,
            )
            await app.refresh()
        except BaseException:
            # The test never gets to know this app, so it can't remove it
            await self._remove(control)
            raise
        return app

    async def find_ingress(
        self, config: AppConfig, user: dict[str, Any] = OWNER
    ) -> Client | None:
        """Return a client for an app in Home Assistant, which is logged in.

        Apps only accept this from the address that the real Supervisor has. So without
        that address, it's not possible.
        """
        if not config.ingress or self._prefix != REAL_PREFIX:
            return None
        session = OWNER_SESSION
        if user is not OWNER:
            session = token_hex(16)
            sessions = (await self._control())["sessions"]
            await self._control(sessions=sessions | {session: user})
        entry = f"/api/hassio_ingress/{INGRESS_TOKEN}"
        return Client(
            f"{self._url}{entry}",
            browser_url=f"{FRONT}{entry}",
            headers={"Cookie": f"ingress_session={session}"},
            is_ingress=True,
            start=config.ingress_entry,
        )

    async def remove_app(self, app: App) -> None:
        """Remove an app."""
        for control in list(self._controls):
            if control.runs(app):
                await self._remove(control)

    async def _remove(self, control: SimulatedControl) -> None:
        """Remove an app. It's only forgotten if that works, to try it again later."""
        await control.remove()
        self._controls.remove(control)

    async def find_devices(self, paths: list[str]) -> dict[str, str]:
        """Return the devices that the machine has, with what kind each of them is."""
        if not paths:
            return {}
        response = await Client(self._url).post("/control/devices", json=paths)
        found: dict[str, str] = response.json()
        return found


def check_config(config: AppConfig) -> None:
    """Fail the test if the Supervisor does not accept the configuration of an app."""
    try:
        clean_config(config.data)
    except InvalidConfigError as err:
        pytest.fail(
            f"The Supervisor does not accept the config.yaml of the app: {err}",
            pytrace=False,
        )


def find_machine(config: AppConfig) -> str | None:
    """Return the kind of machine to run an app on, or fail if it doesn't run here.

    A real one would be the same for all apps. But a simulation can be any machine, as long
    as the processor is the same.
    """
    if len(config.slug) > MAX_SLUG_LENGTH:
        pytest.fail(
            f"The Supervisor does not accept {config.slug}, as it's too long",
            pytrace=False,
        )
    if ARCHITECTURE not in config.cleaned["arch"]:
        pytest.fail(
            f"This app is not for {ARCHITECTURE}, the processor of this machine. It's"
            f" for: {', '.join(config.cleaned['arch'])}",
            pytrace=False,
        )
    wanted = config.cleaned.get("machine")
    if not wanted:
        return None
    for name in MACHINES.get(ARCHITECTURE, ()):
        # Only saying which it's not for, like `!yellow`, means that it's for none
        if name in wanted and f"!{name}" not in wanted:
            return name
    pytest.fail(
        f"This app is not for a machine with {ARCHITECTURE}, see `machine` in its"
        " config.yaml",
        pytrace=False,
    )


def _read_texts(config: AppConfig) -> dict[str, Any]:
    """Return what is in the files around an app, which the API tells about."""
    folder = config.folder
    texts: dict[str, Any] = {
        name: path.read_text(encoding="utf-8") if path.is_file() else None
        for name, path in (
            ("changelog", folder / "CHANGELOG.md"),
            ("documentation", folder / "DOCS.md"),
            ("long_description", folder / "README.md"),
        )
    }
    return texts | {
        "has_profile": (folder / "apparmor.txt").is_file(),
        "icon": (folder / "icon.png").is_file(),
        "logo": (folder / "logo.png").is_file(),
        "translations": {
            path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("translations/*"))
            if path.suffix in (".json", ".yaml", ".yml")
        },
    }


class SimulatedControl(AppControl):
    """An app of the simulated Supervisor, with the folders that it has."""

    def __init__(
        self, supervisor: SimulatedSupervisor, setup: AppSetup, address: str
    ) -> None:
        """Prepare an app, without starting anything yet."""
        super().__init__(setup)
        self._supervisor = supervisor
        self._address = address
        self._container: DockerContainer | None = None
        # By the kind of folder, as another version of the app can have it elsewhere
        self._volumes: dict[str, str] = {}
        # The app gets another one each time it starts
        self._token = ""

    def runs(self, app: App) -> bool:
        """Tell if this is the one of an app."""
        return app.control is self

    @property
    def _ports(self) -> dict[str, int]:
        """The ports that are published, and what they are inside the app."""
        return {
            name: self.find_port_inside(name)
            for name, port in self.network.items()
            if port
        }

    def _find_mounts(self) -> dict[str, tuple[str, bool]]:
        """Return the volume for each folder in the app, and if it can write to it."""
        return {
            path: (self._volumes[SAME_FOLDER.get(kind, kind)], writable)
            for path, (kind, writable) in self.setup.config.folders.items()
        }

    async def _create_folders(self) -> None:
        """Create the folders that the app doesn't have yet, with the files of the test.

        Another container does that, as Docker can't put files in folders that the
        app may not write to.
        """
        new = set()
        for name_of_kind, _ in self.setup.config.folders.values():
            kind = SAME_FOLDER.get(name_of_kind, name_of_kind)
            if kind not in self._volumes:
                name = f"{self._supervisor.network_name}-{uuid4().hex[:8]}"
                # Before creating it, as that can be interrupted
                self._volumes[kind] = name
                new.add(name)
                await self._supervisor.create_volume(name)
        mounts = {
            path: volume
            for path, (volume, _) in self._find_mounts().items()
            if volume in new
        }
        folders = tuple(f"{path}/" for path in mounts)
        files = {
            path: content
            for path, content in self.setup.read_files().items()
            if path.startswith(folders)
        }
        if not files:
            return
        filler = await self._supervisor.docker.containers.create(
            {
                "Image": IMAGE,
                "HostConfig": {
                    "Mounts": [
                        self._supervisor.mount(path, volume)
                        for path, volume in mounts.items()
                    ]
                },
            }
        )
        try:
            await copy_files(filler, files)
        finally:
            await filler.delete(force=True)

    async def install(self) -> DockerContainer:
        """Start the app for the first time, with the options that the user has saved."""
        await self._register()
        setup = self.setup
        if setup.old_options:
            # These are of an older version, so they don't have to be valid
            await self._supervisor.save_options(setup.saved_options)
        elif setup.saved_options:
            await self.change_options(setup.all_options)
        return await self._create()

    async def _register(self) -> None:
        """Tell the server about the app, and the token that it will use."""
        self._token = token_hex(32)
        await self._supervisor.register(self.setup, self._address, self._token)

    async def _create(self) -> DockerContainer:
        """Start a container for the app."""
        state = await self._supervisor.read_state()
        network = complete_ports(state["settings"].get("network") or {})
        self.network = {
            name: network.get(name, port)
            for name, port in self.setup.config.ports.items()
        }
        options = merge_options(state["default_options"], state["saved_options"])
        paths = find_paths([options, state["secrets"]])
        system = System(
            devices=await self._supervisor.find_devices(paths),
            secrets=state["secrets"],
        )
        content = self._make_options(options, system)
        await self._create_folders()
        await self._supervisor.get_image(self.setup.image)
        self._container = await self._supervisor.docker.containers.create(
            await self._describe(options, system)
        )
        files = {"/run/cid": self._container.id.encode()}
        # A test can have its own, to see what an app does with that
        path = f"{self.setup.config.data_folder}/options.json"
        if path not in self.setup.files:
            files[path] = content
        await copy_files(self._container, files)
        await self._container.start()
        return self._container

    def _make_options(self, options: dict[str, Any], system: System) -> bytes:
        """Return the content of the file with the options of the app."""
        schema = self.setup.config.cleaned.get("schema")
        try:
            cleaned = clean_options(schema, options, system)
        except InvalidOptionsError as err:
            pytest.fail(f"The Supervisor does not start the app: {err}", pytrace=False)
        return json.dumps(cleaned, indent=2).encode()

    async def remove(self) -> None:
        """Remove the app, together with its data."""
        docker = self._supervisor.docker
        await run_all(
            self._remove_container,
            *(partial(delete_volume, docker, name) for name in self._volumes.values()),
        )

    async def _remove_container(self) -> None:
        """Remove the container of the app, if it has one."""
        if self._container:
            await delete_container(self._container)
            self._container = None

    async def find_ingress(self) -> Client | None:
        """Return a client for the address that the server has for Ingress."""
        return await self._supervisor.find_ingress(self.setup.config)

    async def find_ingress_as(self, username: str, *, admin: bool) -> Client | None:
        """Return a client for Ingress that is logged in as another user."""
        self._supervisor.check_user(username, admin=admin)
        user = {
            "groups": ["system-admin" if admin else "system-users"],
            # The same user has the same one each time
            "id": uuid5(NAMESPACE_DNS, username).hex,
            "name": username,
            "username": username,
        }
        return await self._supervisor.find_ingress(self.setup.config, user)

    async def find_address(self) -> str:
        """Return the address on the network of the apps."""
        return self._supervisor.find_address(self._address)

    @asynccontextmanager
    async def act_as_supervisor(self) -> AsyncGenerator[DockerContainer]:
        """Provide the container of the simulated Supervisor."""
        yield self._supervisor.container

    @asynccontextmanager
    async def act_as_other(self) -> AsyncGenerator[DockerContainer]:
        """Provide a container like that of another app."""
        container = await self._supervisor.docker.containers.create(
            {
                "Image": IMAGE,
                "Entrypoint": ["sleep", "60"],
                "HostConfig": {
                    "Init": True,
                    "NetworkMode": self._supervisor.network_name,
                },
            }
        )
        try:
            await container.start()
            yield container
        finally:
            await delete_container(container)

    def find_browser_address(self, name: str) -> str | None:
        """Return where the app is on its own network, which the browser is on as well."""
        return f"{self.setup.config.hostname}:{self.find_port_inside(name)}"

    async def find_ports(self) -> dict[str, int]:
        """Return where Docker published the ports."""
        assert self._container  # noqa: S101
        published = (await self._container.show())["NetworkSettings"]["Ports"]
        # An app that stopped right away has none
        return {
            name: int(found[0]["HostPort"])
            for name, port in self._ports.items()
            if (found := published.get(f"{port}/{name.partition('/')[2]}"))
        }

    async def read_options(self) -> dict[str, Any]:
        """Return the options that the simulated Supervisor has now."""
        state = await self._supervisor.read_state()
        return merge_options(state["default_options"], state["saved_options"])

    async def change_options(self, options: dict[str, Any]) -> None:
        """Save options like a user does, which are checked right away."""
        state = await self._supervisor.read_state()
        paths = find_paths([options, state["secrets"]])
        system = System(
            devices=await self._supervisor.find_devices(paths),
            secrets=state["secrets"],
        )
        schema = self.setup.config.cleaned.get("schema")
        try:
            cleaned = clean_options(schema, options, system, resolve_secrets=False)
        except InvalidOptionsError as err:
            pytest.fail(f"The Supervisor refuses these options: {err}", pytrace=False)
        await self._supervisor.save_options(cleaned)

    async def write_stdin(self, text: str) -> None:
        """Send something to the standard input of the app."""
        assert self._container  # noqa: S101
        stream = self._container.attach(stdin=True, stdout=False, stderr=False)
        try:
            await stream.write_in(f"{text}\n".encode())
        finally:
            await stream.close()

    async def restart(self) -> DockerContainer:
        """Restart the app. Like the real one, that gives it a new container."""
        await self._stop()
        await self._register()
        return await self._create()

    async def update(self) -> DockerContainer:
        """Continue with the app that is tested, with the folders it has already."""
        await self._stop()
        self.setup = self.setup.after_update()
        await self._register()
        return await self._create()

    async def _stop(self) -> None:
        """Stop the app like the Supervisor does, and remove its container."""
        assert self._container  # noqa: S101
        await self._container.stop(t=self.setup.config.stop_timeout)
        await self._remove_container()

    async def _find_devices(self, options: dict[str, Any], system: System) -> list[str]:
        """Return the devices for the app: those it always gets, and from its options."""
        data = self.setup.config.cleaned
        chosen = find_used_devices(data.get("schema"), options, system)
        always = await self._supervisor.find_devices(data.get("devices", []))
        return list(dict.fromkeys([*always, *chosen]))

    def _make_environment(self, options: dict[str, Any]) -> dict[str, Any]:
        """Return the environment of the app."""
        data = self.setup.config.cleaned
        env = {**data.get("environment", {})}
        if data.get("legacy"):
            # Lists and groups don't fit in there
            env |= {k: v for k, v in options.items() if isinstance(v, int | str)}
        env |= {
            "TZ": TIMEZONE,
            "SUPERVISOR_SOCKET": f"{SOCKET_FOLDER}/supervisor.sock",
        }
        if data.get("homeassistant_api"):
            # There is nothing at this place yet, also not in a real one
            env["HOMEASSISTANT_API_SOCKET"] = "/run/supervisor/core/core.sock"
        if data.get("supervisor_api_tcp", True):
            env |= {"SUPERVISOR_TOKEN": self._token, "HASSIO_TOKEN": self._token}
        return env | self.setup.env

    async def _describe(
        self, options: dict[str, Any], system: System
    ) -> dict[str, Any]:
        """Describe the container of the app to Docker."""
        config = self.setup.config
        data = config.cleaned
        privileged = set(data.get("privileged", []))
        if data.get("kernel_modules"):
            privileged.add("SYS_MODULE")
        if data.get("realtime"):
            privileged.add("SYS_NICE")
        exposed = [
            f"{port}/{name.partition('/')[2]}" for name, port in self._ports.items()
        ]
        tmpfs = {"/dev/shm": ""}  # noqa: S108
        if data.get("tmpfs"):
            tmpfs["/tmp"] = ""  # noqa: S108
        # A profile of its own can't be loaded from here
        profile = (config.folder / "apparmor.txt").is_file()
        confined = data.get("apparmor", True) is True and not profile
        limits = {
            **(REALTIME_LIMITS if data.get("realtime") else {}),
            **data.get("ulimits", {}),
        }
        devices = await self._find_devices(options, system)
        env = self._make_environment(options)
        return {
            "Image": self.setup.image,
            "Domainname": "local.hass.io",
            "Env": [f"{name}={value}" for name, value in env.items()],
            "ExposedPorts": {port: {} for port in exposed},
            "Hostname": config.hostname,
            "Labels": {"supervisor_managed": ""},
            "OpenStdin": bool(data.get("stdin")),
            "HostConfig": {
                "CapAdd": sorted(privileged),
                "CapDrop": sorted(DROPPED_CAPABILITIES - privileged),
                "Devices": [
                    {
                        "PathOnHost": path,
                        "PathInContainer": path,
                        "CgroupPermissions": "rwm",
                    }
                    for path in devices
                ],
                "Init": data.get("init", True),
                "Mounts": [
                    self._supervisor.mount_socket(),
                    *(
                        self._supervisor.mount(path, volume, writable=writable)
                        for path, (volume, writable) in self._find_mounts().items()
                    ),
                ],
                # If there is not enough memory, apps have to go first
                "OomScoreAdj": 200,
                "PortBindings": {port: [{"HostPort": ""}] for port in exposed},
                "SecurityOpt": [
                    "seccomp=unconfined",
                    *([] if confined else ["apparmor=unconfined"]),
                ],
                "Tmpfs": tmpfs,
                "Ulimits": [
                    {"Name": name, "Soft": limit["soft"], "Hard": limit["hard"]}
                    if isinstance(limit, dict)
                    else {"Name": name, "Soft": limit, "Hard": limit}
                    for name, limit in limits.items()
                ],
            },
            "NetworkingConfig": self._supervisor.connect(
                self._address, [config.hostname], host=config.host_network
            ),
        }
