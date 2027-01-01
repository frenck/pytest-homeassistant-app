"""Tests for the real Supervisor, when Docker or Home Assistant gets in the way.

What it does when all goes well is tested with the example app.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import aiodocker
import meteorjson
import pytest
import yaml
from aiohasupervisor import (
    SupervisorError,
    SupervisorNotFoundError,
    SupervisorTimeoutError,
)
from aiohasupervisor.models import AddonBoot, AddonState, SupervisorState
from aiohasupervisor.models.base import DataClassORJSONMixin

from builders import make_config, make_setup
from pytest_homeassistant_app.real import supervisor as real
from pytest_homeassistant_app.real.supervisor import RealSupervisor
from pytest_homeassistant_app.real.versions import Versions

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def docker(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide a Docker that does nothing."""
    instance = AsyncMock()
    monkeypatch.setattr(aiodocker, "Docker", Mock(return_value=instance))
    return instance


@pytest.fixture
def supervisor(monkeypatch: pytest.MonkeyPatch) -> RealSupervisor:
    """Provide one that acts like it was started."""
    monkeypatch.setattr(real, "run_command", AsyncMock(return_value=(0, "")))
    instance = RealSupervisor("stable", None)
    instance.host = "localhost"
    instance._container = AsyncMock()
    instance._inside = AsyncMock()
    # There are no images on this machine
    instance._registry = AsyncMock()
    instance._registry.publish.side_effect = lambda image, tag: (
        image + (f":{tag}" if tag else "")
    )
    instance._api = AsyncMock()
    info = Mock(version="1.0.0", options={}, network=None, ingress_entry="/entry")
    instance._api.addons.addon_info.return_value = info
    instance.homeassistant = instance._home = AsyncMock()
    return instance


async def test_closes_without_starting(docker: AsyncMock) -> None:
    """There is nothing to clean up if it never started."""
    await RealSupervisor("stable", None).close()
    docker.close.assert_awaited_once()


async def test_starts(docker: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Supervisor gets the versions, and then we get a client for its API."""
    versions = Versions(
        channel="beta",
        machine="qemux86-64",
        supervisor_image="supervisor:1.2.3",
        homeassistant_image="core",
        homeassistant="4.5.6",
    )
    copy = AsyncMock()
    monkeypatch.setattr(real, "build_image", AsyncMock())
    monkeypatch.setattr(real, "copy_files", copy)
    monkeypatch.setattr(real, "choose_versions", AsyncMock(return_value=versions))
    container = docker.containers.create.return_value
    docker.containers.get.return_value = container
    container.show.return_value = {
        "Config": {"Env": ["TZ=Etc/UTC", "SUPERVISOR_TOKEN=a=b"]},
        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.9"}}},
    }
    supervisor = RealSupervisor("beta", None)
    supervisor._wait_for_homeassistant = AsyncMock()
    supervisor._is_running = AsyncMock(return_value=True)
    await supervisor.start()
    await supervisor.api.close()

    assert supervisor.host == "172.17.0.9"
    env = docker.containers.create.await_args.args[0]["Env"]
    assert "SUPERVISOR_IMAGE=supervisor:1.2.3" in env
    settings = copy.await_args.args[1]
    assert json.loads(settings["/mnt/supervisor/homeassistant.json"]) == {
        "image": "core",
        "version": "4.5.6",
    }

    monkeypatch.setattr(real, "SUPERVISOR_TIMEOUT", 0)
    supervisor._is_running.return_value = False
    with pytest.raises(RuntimeError, match="Supervisor did not finish starting"):
        await supervisor.start()
    await supervisor.api.close()


async def test_does_not_wait_if_it_stopped(supervisor: RealSupervisor) -> None:
    """Home Assistant won't come if the Supervisor is gone, so show why."""
    supervisor._home = AsyncMock(url="")
    supervisor._home.connect.return_value = False
    supervisor._container.show.return_value = {"State": {"Running": False}}
    supervisor._container.log.return_value = ["It broke"]
    with pytest.raises(RuntimeError, match="did not start:\nIt broke"):
        await supervisor._wait_for_homeassistant()


async def test_waits_for_homeassistant(supervisor: RealSupervisor) -> None:
    """It's ready once it can be set up."""
    supervisor._home = AsyncMock(url="http://localhost")
    supervisor._container.show.return_value = {"State": {"Running": True}}
    await supervisor._wait_for_homeassistant()
    supervisor._home.connect.assert_awaited_once()


async def test_knows_if_it_is_running(supervisor: RealSupervisor) -> None:
    """The API can be there before the Supervisor is done with starting."""
    api = supervisor._api
    api.info.side_effect = [
        SupervisorError("System is not ready"),
        Mock(state=SupervisorState.SETUP),
        Mock(state=SupervisorState.RUNNING),
    ]
    states = [await supervisor._is_running() for _ in range(3)]
    assert states == [False, False, True]


async def test_adds_the_demo(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The configuration of Home Assistant is only different during the restart."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    monkeypatch.setattr(real, "run_command", AsyncMock(return_value=(0, "one:\n")))
    await supervisor._add_demo()
    supervisor._api.homeassistant.restart.assert_awaited_once()
    path = "/mnt/supervisor/homeassistant/configuration.yaml"
    during, after = (call.args[1][path] for call in copy.await_args_list)
    assert b"demo:" in during
    assert b"kitchen_sink:" in during
    assert after == b"one:\n"


async def test_can_not_change_the_environment(supervisor: RealSupervisor) -> None:
    """The Supervisor has no way to do that."""
    with pytest.raises(pytest.skip.Exception, match="environment"):
        await supervisor.start_app(make_setup(env={"DEBUG": "1"}))


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (SupervisorError("No space"), "not install the app: No space"),
        (SupervisorNotFoundError("No app"), "not accept the config.yaml"),
    ],
)
async def test_tells_why_an_app_does_not_install(
    supervisor: RealSupervisor,
    tmp_path: Path,
    error: SupervisorError,
    message: str,
) -> None:
    """The reason of the Supervisor is shown, or where to find it."""
    supervisor._api.store.install_addon.side_effect = error
    with pytest.raises(pytest.fail.Exception, match=message):
        await supervisor.start_app(make_setup(tmp_path))


async def test_tells_why_an_app_does_not_start(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """The reason of the Supervisor is shown."""
    supervisor._api.addons.start_addon.side_effect = SupervisorError("No port")
    with pytest.raises(pytest.fail.Exception, match="not start the app: No port"):
        await supervisor.start_app(make_setup(tmp_path))


@pytest.mark.parametrize(
    ("image", "name", "version"),
    [
        ("ghcr.io/example/app:1.2.3", "ghcr.io/example/app", "1.2.3"),
        ("example", "example", "latest"),
        ("localhost:5000/example", "localhost:5000/example", "latest"),
    ],
)
async def test_installs_an_image(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    image: str,
    name: str,
    version: str,
) -> None:
    """The Supervisor gets the image from the configuration of the app."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    (tmp_path / "config.json").touch()
    await supervisor._install(make_setup(tmp_path, image=image))
    files = copy.await_args.args[1]
    assert list(files) == ["/mnt/supervisor/apps/local/example/config.yaml"]
    content = files["/mnt/supervisor/apps/local/example/config.yaml"].decode()
    assert f"image: {name}\n" in content
    assert f"version: {version}\n" in content


async def test_builds_with_another_base(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The Supervisor has no option for that, so the Dockerfile is changed."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    (tmp_path / "Dockerfile").write_text(
        "# Example\nARG BUILD_FROM=alpine:3.23\nFROM ${BUILD_FROM}\n",
        encoding="utf-8",
    )
    (tmp_path / "run.sh").write_text("ARG BUILD_FROM=none\n", encoding="utf-8")
    supervisor._base = "test-base"
    await supervisor._install(make_setup(tmp_path))
    files = {
        path.rpartition("/")[2]: content.decode()
        for path, content in copy.await_args.args[1].items()
    }
    assert files["Dockerfile"] == (
        "# Example\nARG BUILD_FROM=alpine:3.23\nFROM test-base\n"
    )
    assert files["run.sh"] == "ARG BUILD_FROM=none\n"
    assert "image" not in files["config.yaml"]


async def test_replaces_an_app_that_changed(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """An app is only installed again if there is something new."""
    await supervisor._install(make_setup(tmp_path))
    supervisor._api.reset_mock()
    await supervisor._install(make_setup(tmp_path))
    assert supervisor._api.mock_calls == []
    (tmp_path / "Dockerfile").touch()
    await supervisor._install(make_setup(tmp_path))
    supervisor._api.addons.uninstall_addon.assert_awaited_once()
    supervisor._api.store.install_addon.assert_awaited_once_with("local_example")


@pytest.mark.parametrize(
    ("maps", "folder"),
    [
        (["config"], "homeassistant"),
        ([{"type": "app_config"}], "app_configs/local_example"),
    ],
)
async def test_knows_what_the_config_folder_is(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    maps: list[Any],
    folder: str,
) -> None:
    """It was that of Home Assistant, but now it's that of the app."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    setup = make_setup(data={"map": maps}, files={"/config/file": "Hello"})
    await supervisor._copy_files(setup, set(setup.config.folders))
    assert list(copy.await_args.args[1]) == [f"/mnt/supervisor/{folder}/file"]


async def test_needs_a_container(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container has one of two names, or it isn't there."""
    monkeypatch.setattr(real, "CONTAINER_TIMEOUT", 0)
    missing = aiodocker.DockerError(404, "No such container")
    supervisor._inside.containers.get.side_effect = [missing, "container"]
    assert await supervisor.find_container("local_example") == "container"
    supervisor._inside.containers.get.side_effect = missing
    with pytest.raises(pytest.fail.Exception, match="did not start a container"):
        await supervisor.find_container("local_example")


async def test_updates_from_an_older_version(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The older version accepts the options that the app doesn't have anymore."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    setup = make_setup(tmp_path, old_options={"old": 1}, options={"new": 2})
    setup.config.data["schema"] = {"new": "int"}
    await supervisor._install(setup)
    store = supervisor._api.store
    store.install_addon.assert_awaited_once_with("local_example")
    store.update_addon.assert_awaited_once_with("local_example")
    slug, options = supervisor._api.addons.set_addon_options.await_args.args
    assert (slug, options.config) == ("local_example", {"old": 1, "new": 2})
    old, new = (
        call.args[1]["/mnt/supervisor/apps/local/example/config.yaml"].decode()
        for call in copy.await_args_list
    )
    assert "schema:\n  new: int\n  old: int\n" in old
    assert "schema:\n  new: int\n" in new


async def test_updates_an_app(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The app gets the version that is being tested."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    setup = make_setup(tmp_path, image="example/app:1", new_image="example/app:2")
    app = await supervisor.start_app(setup)
    app.wait_until_ready = AsyncMock()
    await app.update()
    supervisor._api.store.update_addon.assert_awaited_once_with("local_example")
    path = "/mnt/supervisor/apps/local/example/config.yaml"
    configs = [call.args[1].get(path, b"") for call in copy.await_args_list]
    assert any(b"version: '2'" in config for config in configs)

    supervisor._api.store.update_addon.side_effect = SupervisorError("No space")
    with pytest.raises(pytest.fail.Exception, match="not update the app: No sp"):
        await app.update()


async def test_starts_an_app_without_extras(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """An app without Ingress and discovery needs less, and stays installed."""
    addons = supervisor._api.addons
    # That it takes long to get healthy is up to the test
    addons.start_addon.side_effect = SupervisorTimeoutError
    app = await supervisor.start_app(make_setup(tmp_path))
    supervisor._api.ingress.create_session.assert_not_awaited()
    await supervisor.remove_app(app)
    addons.stop_addon.assert_awaited_once_with("local_example")
    addons.uninstall_addon.assert_not_awaited()


async def test_shows_other_logs(supervisor: RealSupervisor) -> None:
    """Only what was logged during the test is shown, without colors."""
    await supervisor.reset()
    container = supervisor._inside.containers.get.return_value
    container.log.side_effect = [["\x1b[32mHello\n", "Bye\x1b[0m\n"], []]
    assert await supervisor.logs() == {"Log of Home Assistant": "Hello\nBye\n"}
    assert container.log.await_args.kwargs["since"] > 0


@pytest.mark.parametrize(
    ("state", "addons", "config", "uninstalls"),
    [
        (AddonState.STOPPED, [], {}, False),
        (AddonState.STARTED, [], {"discovery": ["one"]}, False),
        (AddonState.STOPPED, [], {"discovery": ["one"]}, True),
        (AddonState.STARTED, ["other"], {"discovery": ["one"]}, False),
        (AddonState.STARTED, ["local_example"], {"discovery": ["one"]}, True),
        (AddonState.STARTED, [], {"services": ["mqtt:want"]}, False),
        (AddonState.STARTED, [], {"services": ["mqtt:provide"]}, True),
    ],
)
async def test_forgets_what_an_app_told(
    supervisor: RealSupervisor,
    state: AddonState,
    addons: list[str],
    config: dict[str, Any],
    *,
    uninstalls: bool,
) -> None:
    """An app is uninstalled if something could remember it."""
    api = supervisor._api
    api.addons.addon_info.return_value.state = state
    api.discovery.list.return_value = [Mock(addon=addon) for addon in addons]
    supervisor._installed = ("local_example", "")
    app = Mock(config=make_setup().config)
    app.config.data.update(config)
    await supervisor.remove_app(app)
    assert api.addons.uninstall_addon.await_count == uninstalls
    assert api.addons.stop_addon.await_count == (not uninstalls)


async def test_uninstalls_an_app_that_fails_to_start(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """The test never gets this app, so nobody else can remove it."""
    supervisor._api.addons.addon_info.side_effect = SupervisorError("Busy")
    with pytest.raises(SupervisorError, match="Busy"):
        await supervisor.start_app(make_setup(tmp_path))
    supervisor._api.addons.uninstall_addon.assert_awaited_once()
    assert supervisor._installed is None


async def test_does_not_mix_versions(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The files of the previous version are removed before those of the next one."""
    steps = Mock()
    monkeypatch.setattr(real, "run_command", AsyncMock(side_effect=steps.run))
    monkeypatch.setattr(real, "copy_files", AsyncMock(side_effect=steps.copy))
    await supervisor._install(make_setup(tmp_path))
    remove, copy = steps.mock_calls
    assert remove.args[1] == ["rm", "-rf", "/mnt/supervisor/apps/local/example"]
    assert list(copy.args[1]) == ["/mnt/supervisor/apps/local/example/config.yaml"]


async def test_needs_homeassistant_to_be_set_up(
    supervisor: RealSupervisor,
) -> None:
    """That it answers is not enough, as it can get stuck after that."""
    supervisor._home = AsyncMock(url="http://localhost")
    supervisor._home.connect = lambda: asyncio.Event().wait()
    supervisor._container.show.return_value = {"State": {"Running": True}}
    supervisor._container.log.return_value = ["Busy"]
    with pytest.raises(RuntimeError, match="did not start:\nBusy"):
        await supervisor._wait_for_homeassistant(timeout=0.01)


async def test_tries_again_to_remove_a_service(supervisor: RealSupervisor) -> None:
    """A service that could not be removed is not forgotten."""
    uninstall = supervisor._api.addons.uninstall_addon
    uninstall.side_effect = [SupervisorError("Busy"), None]
    supervisor._service_slugs.append("core_mosquitto")
    with pytest.raises(SupervisorError, match="Busy"):
        await supervisor.reset()
    await supervisor.reset()
    await supervisor.reset()
    assert uninstall.await_count == 2


async def test_updates_to_the_same_version(
    supervisor: RealSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Before a release, the version is often that of what users have."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    app = await supervisor.start_app(make_setup(tmp_path, image="example/app:1.0.0"))
    await app.control.update()
    path = "/mnt/supervisor/apps/local/example/config.yaml"
    configs = [call.args[1].get(path, b"") for call in copy.await_args_list]
    assert any(b"version: 1.0.0-tested\n" in config for config in configs)


async def test_updates_to_the_same_number(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without quotes, a version can be a number in `config.yaml`."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    supervisor._api.addons.addon_info.return_value.version = "1"
    app = await supervisor.start_app(make_setup(tmp_path, {"version": 1}))
    await app.control.update()
    path = "/mnt/supervisor/apps/local/example/config.yaml"
    configs = [call.args[1].get(path, b"") for call in copy.await_args_list]
    assert any(b"version: 1-tested\n" in config for config in configs)


async def test_waits_for_secrets(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Supervisor does not see these right away, and the next test has none."""
    copy, sleep = AsyncMock(), AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    monkeypatch.setattr(real, "run_command", AsyncMock(return_value=(0, "old: 1")))
    await supervisor.add_secret("one", "!two: 2")
    await supervisor.add_secret("three", 3)
    added = copy.await_args_list[0].args[1][real.SECRETS].decode()
    assert yaml.safe_load(added) == {"old": 1, "one": "!two: 2"}

    copy.reset_mock()
    await supervisor.add_secret("old", 1)
    copy.assert_not_awaited()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await supervisor.wait_for_secrets({"one": "text"})
    sleep.assert_not_awaited()
    await supervisor.wait_for_secrets({"one": ["!secret one"]})
    assert 60 < sleep.await_args.args[0] <= real.SECRETS_TIMEOUT

    # An app that is shared still needs them
    supervisor.shared = Mock()
    await supervisor.reset()
    copy.assert_not_awaited()
    supervisor.shared = None
    await supervisor.reset()
    assert copy.await_args.args[1] == {real.SECRETS: b"old: 1"}
    copy.reset_mock()
    await supervisor.reset()
    copy.assert_not_awaited()


@pytest.mark.parametrize("output", [(0, "# None yet\n"), (1, "No such file")])
async def test_forgets_all_secrets(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, output: tuple[int, str]
) -> None:
    """The Supervisor keeps what it has if the file is empty, so it can't be that."""
    copy = AsyncMock()
    monkeypatch.setattr(real, "copy_files", copy)
    monkeypatch.setattr(real, "run_command", AsyncMock(return_value=output))
    await supervisor.add_secret("one", 1)
    assert copy.await_args.args[1] == {real.SECRETS: b"one: 1\n"}
    await supervisor.reset()
    assert yaml.safe_load(copy.await_args.args[1][real.SECRETS]) == {}


async def test_knows_which_port_ingress_has(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """The Supervisor can choose it."""
    supervisor._api.addons.addon_info.return_value.ingress_port = 63123
    app = await supervisor.start_app(make_setup(tmp_path, {"ingress_port": 0}))
    assert await app.control.find_ingress_port() == 63123


@pytest.mark.parametrize(
    ("data", "boot", "panel"),
    [
        ({}, AddonBoot.AUTO, None),
        ({"boot": "manual", "ingress": True}, AddonBoot.MANUAL, False),
        ({"boot": "manual_only"}, None, None),
    ],
)
async def test_undoes_what_was_changed(
    supervisor: RealSupervisor,
    tmp_path: Path,
    data: dict[str, Any],
    boot: AddonBoot | None,
    *,
    panel: bool | None,
) -> None:
    """An app stays installed, but the next test should not find what changed in it."""
    await supervisor.start_app(make_setup(tmp_path, data))
    options = supervisor._api.addons.set_addon_options.await_args_list[0].args[1]
    assert (options.boot, options.ingress_panel) == (boot, panel)
    assert not options.auto_update
    assert not options.watchdog
    assert options.network is None


async def test_cleans_folders_of_an_app_that_does_not_stop(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It can still write there, so it has to be uninstalled first."""
    run = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(real, "run_command", run)
    app = await supervisor.start_app(make_setup(tmp_path, {"map": ["share:rw"]}))
    assert real.SAVE_FOLDERS in run.await_args_list[-1].args[1]
    addons = supervisor._api.addons
    addons.stop_addon.side_effect = SupervisorError("Busy")
    addons.uninstall_addon.side_effect = SupervisorError("Busy")
    with pytest.raises(SupervisorError, match="Busy"):
        await supervisor.remove_app(app)
    # Even if that fails, no other test uses it
    assert supervisor._installed == ("local_example", "")
    assert run.await_args.args[1][2:] == [
        real.RESTORE_FOLDERS,
        "sh",
        "/mnt/supervisor",
        "share",
    ]


async def test_waits_for_an_app_that_stops_slowly(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client gives up after a minute, while an app can ask for five."""
    monkeypatch.setattr(supervisor, "tell", tell := Mock())
    app = await supervisor.start_app(make_setup(tmp_path))
    tell.assert_called_once_with("Installing example")
    api, done = supervisor._api, []
    busy = Mock(reference="local_example", done=False, child_jobs=[])
    others = [
        Mock(reference="local_example", done=True, child_jobs=[]),
        Mock(reference="local_other", done=False, child_jobs=[]),
    ]
    parent = Mock(reference=None, done=False, child_jobs=[busy])
    # It's still starting at first, and then it's still stopping
    found = iter(
        [[*others, busy], others, [*others, parent], [*others, parent], others]
    )

    async def info() -> Mock:
        jobs = next(found)
        done.append(len(jobs))
        return Mock(jobs=jobs)

    async def stop(slug: str) -> None:
        done.append(slug)
        raise SupervisorTimeoutError

    api.jobs.info = info
    api.addons.stop_addon = stop
    await supervisor.remove_app(app)
    assert done == [3, 2, "local_example", 3, 3, 2]
    api.addons.uninstall_addon.assert_not_awaited()


async def test_knows_folders_with_an_older_name(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only a folder that is really new after an update gets the files of the test."""
    monkeypatch.setattr(supervisor, "update_app", update := AsyncMock())
    setup = make_setup(tmp_path, {"map": ["config"]}, image="example/app:1")
    new = make_config(map=["homeassistant_config", "share"])
    control = real.RealControl(supervisor, replace(setup, new_config=new))
    await control.update()
    assert update.await_args.args[1] == {"/share"}


async def test_tells_if_folders_can_not_be_saved(
    supervisor: RealSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files of a test that are left behind would be hard to find later."""
    monkeypatch.setattr(real, "run_command", AsyncMock(return_value=(1, "No space")))
    with pytest.raises(RuntimeError, match="can't be changed: No space"):
        await supervisor._save_folders(make_setup(data={"map": ["share"]}))


async def test_opens_ingress_as_someone_else(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """A user is only added if the test didn't do that already."""
    home = supervisor._home
    home.url = "http://localhost"
    home.call.return_value = {"id": "owner"}
    home.find_user = Mock(side_effect=[None, "one"])
    home.add_user.return_value = "one"
    app = await supervisor.start_app(make_setup(tmp_path, {"ingress": True}))
    for _ in range(2):
        assert (await app.ingress_as("someone")).url == "http://localhost/entry"
    with pytest.raises(pytest.fail.Exception, match="Use another name"):
        await app.ingress_as("someone", admin=True)
    home.add_user.assert_awaited_once()
    create = supervisor._api.ingress.create_session
    users = [call.args[0].user_id for call in create.await_args_list]
    assert users == ["owner", "one", "one"]


async def test_tells_why_options_are_refused(
    supervisor: RealSupervisor, tmp_path: Path
) -> None:
    """The reason of the Supervisor is shown."""
    app = await supervisor.start_app(make_setup(tmp_path))
    error = SupervisorError("expected int")
    supervisor._api.addons.set_addon_options.side_effect = error
    with pytest.raises(pytest.fail.Exception, match="options: expected int"):
        await app.control.change_options({"one": "two"})


def test_does_not_use_orjson() -> None:
    """It has vulnerabilities, and the client of the Supervisor reads answers with it."""
    builder = DataClassORJSONMixin._DataClassORJSONMixin__mashumaro_builder_params
    assert builder["unpacker"]["decoder"] is meteorjson.loads
