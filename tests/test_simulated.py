"""Tests for the simulated Supervisor, when Docker gets in the way.

What it does when all goes well is tested with the example app.
"""

from __future__ import annotations

import asyncio
import copy
import io
import tarfile
from ipaddress import ip_address, ip_network
from typing import Any
from unittest.mock import AsyncMock, Mock

import aiodocker
import aiohttp
import pytest

from builders import make_config, make_setup
from pytest_homeassistant_app import Client, Response
from pytest_homeassistant_app.simulated import SimulatedSupervisor
from pytest_homeassistant_app.simulated import supervisor as simulated
from pytest_homeassistant_app.simulated.state import ServerState

OVERLAP = aiodocker.DockerError(403, "Pool overlaps with other one on this address")
IN_USE = aiodocker.DockerError(
    500, "failed to allocate gateway: Address already in use"
)


@pytest.fixture(autouse=True)
def docker(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide a Docker that does nothing, on a machine without devices."""
    instance = AsyncMock()
    instance.containers.create.return_value.id = "id"
    monkeypatch.setattr(aiodocker, "Docker", Mock(return_value=instance))
    return instance


@pytest.fixture(autouse=True)
def delete_volume(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide what deletes volumes, without doing that."""
    instance = AsyncMock()
    monkeypatch.setattr(simulated, "delete_volume", instance)
    return instance


@pytest.fixture
def supervisor(docker: AsyncMock) -> SimulatedSupervisor:
    """Provide one that acts like it was started, with what its server knows."""
    instance = SimulatedSupervisor()
    instance.host = "localhost"
    instance._container = docker.server
    state = vars(ServerState())
    del state["core"]

    async def control(**changes: Any) -> dict[str, Any]:
        assert changes.keys() <= state.keys()
        state.update(changes)
        return copy.deepcopy(state)

    instance._control = control
    return instance


async def test_closes_without_starting(docker: AsyncMock) -> None:
    """There is nothing to clean up if it never started."""
    await SimulatedSupervisor().close()
    docker.close.assert_awaited_once()


async def test_tells_what_had_no_answer(supervisor: SimulatedSupervisor) -> None:
    """An app can fail because the simulated Supervisor doesn't know something."""
    assert await supervisor.logs() == {}
    await supervisor._control(unanswered=["GET /mounts"])
    (log,) = (await supervisor.logs()).values()
    assert log.startswith("GET /mounts\nUse supervisor.respond()")


@pytest.mark.parametrize("error", [IN_USE, OVERLAP])
async def test_uses_a_docker_of_its_own(
    docker: AsyncMock, monkeypatch: pytest.MonkeyPatch, error: aiodocker.DockerError
) -> None:
    """A Home Assistant on the same machine has the network that apps need."""
    inner = AsyncMock(host="172.17.0.9")
    monkeypatch.setattr(simulated, "start_inner_docker", AsyncMock(return_value=inner))
    docker.networks.create.side_effect = error
    supervisor = SimulatedSupervisor()
    await supervisor._create_network()
    assert supervisor.docker is inner.docker
    assert supervisor.host == "172.17.0.9"
    assert supervisor._prefix == simulated.REAL_PREFIX

    await supervisor.get_image("example")
    inner.copy_image.assert_awaited_once_with("example")
    await supervisor.close()
    inner.close.assert_awaited_once()


async def test_uses_the_real_network(docker: AsyncMock) -> None:
    """Apps have the same addresses as in Home Assistant, if these are free."""
    supervisor = SimulatedSupervisor()
    await supervisor._create_network()
    assert supervisor._prefix == simulated.REAL_PREFIX
    docker.networks.create.assert_awaited_once()
    # Docker chooses the addresses of services, which have to be others than those of apps
    (pool,) = docker.networks.create.await_args.args[0]["IPAM"]["Config"]
    chosen_by_docker = ip_network(pool["IPRange"])
    assert chosen_by_docker.subnet_of(ip_network(pool["Subnet"]))
    for address in ("32.2", "33.1", "33.250"):
        assert ip_address(supervisor.find_address(address)) not in chosen_by_docker


@pytest.mark.parametrize("has_inner", [True, False])
async def test_uses_another_network(
    docker: AsyncMock, monkeypatch: pytest.MonkeyPatch, *, has_inner: bool
) -> None:
    """Without the real one, most tests can still be done."""
    inner = AsyncMock(docker=docker) if has_inner else None
    monkeypatch.setattr(simulated, "start_inner_docker", AsyncMock(return_value=inner))
    taken = [OVERLAP] * (1 + has_inner)
    docker.networks.create.side_effect = [*taken, AsyncMock()]
    supervisor = SimulatedSupervisor()
    await supervisor._create_network()
    assert supervisor._prefix == simulated.OTHER_PREFIXES[0]


async def test_needs_a_network(
    docker: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It gives up if nothing is free."""
    monkeypatch.setattr(simulated, "start_inner_docker", AsyncMock(return_value=None))
    docker.networks.create.side_effect = OVERLAP
    with pytest.raises(RuntimeError, match="None of the networks"):
        await SimulatedSupervisor()._create_network()


async def test_reports_other_problems_with_the_network(docker: AsyncMock) -> None:
    """Another network doesn't help if something else is wrong."""
    docker.networks.create.side_effect = aiodocker.DockerError(500, "Broken")
    with pytest.raises(aiodocker.DockerError, match="Broken"):
        await SimulatedSupervisor()._create_network()


async def test_uses_the_options_of_the_test(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """A test can give the app a file that the Supervisor would never make."""
    setup = make_setup(image="image", files={"/data/options.json": "broken"})
    app = await supervisor.start_app(setup)
    # The first fills the folders, and the other is for what the Supervisor adds
    container = docker.containers.create.return_value
    _, archive = container.put_archive.await_args_list
    with tarfile.open(fileobj=io.BytesIO(archive.args[1])) as files:
        assert files.getnames() == ["run/cid"]
    host = docker.containers.create.await_args.args[0]["HostConfig"]
    assert host["OomScoreAdj"] == 200
    await supervisor.remove_app(app)


@pytest.mark.parametrize("tcp", [True, False])
async def test_gives_a_token(
    docker: AsyncMock, supervisor: SimulatedSupervisor, *, tcp: bool
) -> None:
    """An app that only uses the socket does not get a token."""
    setup = make_setup(data={"supervisor_api_tcp": tcp}, image="image")
    await supervisor.start_app(setup)
    env = docker.containers.create.await_args.args[0]["Env"]
    assert any("SUPERVISOR_TOKEN" in line for line in env) == tcp


async def test_does_not_wait_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    """It's reported if it doesn't start."""
    supervisor = SimulatedSupervisor()
    supervisor._control = AsyncMock(side_effect=aiohttp.ClientError("Refused"))
    monkeypatch.setattr(simulated, "START_TIMEOUT", 0)
    with pytest.raises(RuntimeError, match="simulated Supervisor did not start"):
        await supervisor._wait_until_ready()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"ports": {"80/http": 80}}, r"not accept the config\.yaml"),
        ({"slug": "a" * 55}, "too long"),
        ({"arch": ["i386"]}, "not for .*, the processor of this machine.* i386"),
        ({"machine": ["tinker"]}, "not for a machine with"),
        ({"machine": ["!tinker"]}, "not for a machine with"),
    ],
)
async def test_needs_an_app_for_this_machine(
    supervisor: SimulatedSupervisor, data: dict[str, Any], message: str
) -> None:
    """The Supervisor would not show the app in the store, or not install it."""
    with pytest.raises(pytest.fail.Exception, match=message):
        await supervisor.start_app(make_setup(data=data, image="image"))


async def test_needs_all_options(supervisor: SimulatedSupervisor) -> None:
    """The Supervisor doesn't start an app without what it needs."""
    setup = make_setup(data={"schema": {"password": "password"}}, image="image")
    with pytest.raises(pytest.fail.Exception, match=r"required.*'password'"):
        await supervisor.start_app(setup)


async def test_removes_an_app_that_does_not_start(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """Nothing is left behind if Docker refuses to start the app."""
    container = docker.containers.create.return_value
    container.start.side_effect = aiodocker.DockerError(500, "Port in use")
    with pytest.raises(aiodocker.DockerError, match="Port in use"):
        await supervisor.start_app(make_setup(image="image"))
    container.delete.assert_awaited_with(force=True, v=True)


@pytest.mark.parametrize("fails", ["create", "archive", "app"])
async def test_removes_the_folders_of_an_app_that_does_not_start(
    docker: AsyncMock,
    supervisor: SimulatedSupervisor,
    delete_volume: AsyncMock,
    fails: str,
) -> None:
    """Folders don't go away by themselves, so that is up to us."""
    broken = aiodocker.DockerError(500, "No space")
    filler = AsyncMock()
    results: list[Any] = [filler, broken]
    if fails == "create":
        results = [broken]
    elif fails == "archive":
        filler.put_archive.side_effect = broken
    docker.containers.create.side_effect = results
    setup = make_setup(
        data={"map": ["ssl"]}, image="image", files={"/ssl/ca.pem": "Hello"}
    )
    with pytest.raises(aiodocker.DockerError, match="No space"):
        await supervisor.start_app(setup)
    # One for its data, and one for the certificates
    assert delete_volume.await_count == 2
    assert filler.delete.await_count == (fails != "create")


async def test_removes_a_folder_that_was_not_finished(
    docker: AsyncMock, supervisor: SimulatedSupervisor, delete_volume: AsyncMock
) -> None:
    """A timeout can come while Docker makes one."""
    docker.volumes.create.side_effect = [None, asyncio.CancelledError]
    with pytest.raises(asyncio.CancelledError):
        await supervisor.start_app(make_setup(data={"map": ["ssl"]}, image="image"))
    assert delete_volume.await_count == 2


async def test_tries_again_to_remove_an_app_that_did_not_start(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """Both can go wrong, like if Docker is too busy."""
    supervisor._container = None
    container = docker.containers.create.return_value
    container.start.side_effect = aiodocker.DockerError(500, "No space")
    container.delete.side_effect = [aiodocker.DockerError(500, "Busy"), None]
    with pytest.raises(aiodocker.DockerError):
        await supervisor.start_app(make_setup(image="image"))
    assert len(supervisor._controls) == 1
    await supervisor.close()
    assert container.delete.await_count == 2


async def test_tells_if_the_server_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The names in the state have to be the same on both sides."""
    refusal = Response(status=400, url="", headers=Mock(), body=b"The state has no x")
    monkeypatch.setattr(Client, "patch", AsyncMock(return_value=refusal))
    with pytest.raises(RuntimeError, match="refused a change: The state has no x"):
        await SimulatedSupervisor()._control(x=1)


async def test_tells_if_a_service_does_not_start(
    docker: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That's not something that the app can help."""
    docker.containers.create.return_value.log.return_value = ["No memory"]
    monkeypatch.setattr(simulated, "SERVICE_TIMEOUT", 0)
    with pytest.raises(RuntimeError, match="mqtt service did not start"):
        await SimulatedSupervisor().start_service("mqtt")


async def test_removes_apps_that_are_left(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """An app that could not be removed gets another chance."""
    supervisor._container = None
    app = await supervisor.start_app(make_setup(image="image"))
    container = docker.containers.create.return_value
    container.delete.side_effect = aiodocker.DockerError(500, "Busy")
    with pytest.raises(aiodocker.DockerError, match="Busy"):
        await supervisor.remove_app(app)
    container.delete.reset_mock(side_effect=True)
    await supervisor.close()
    container.delete.assert_awaited_once()


async def test_removes_what_a_test_left(
    supervisor: SimulatedSupervisor,
    delete_volume: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each app is only removed once, and the next test starts without any."""
    monkeypatch.setattr(Client, "delete", AsyncMock())
    first = await supervisor.start_app(make_setup(image="image"))
    second = await supervisor.start_app(make_setup(image="image"))
    await supervisor.remove_app(second)
    assert [control.runs(first) for control in supervisor._controls] == [True]
    await supervisor.reset()
    assert supervisor._controls == []
    assert delete_volume.await_count == 2


async def test_starts_a_service_once(
    supervisor: SimulatedSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixture and a test can both ask for it."""
    start, tell = AsyncMock(), Mock()
    monkeypatch.setattr(supervisor, "_start_service", start)
    monkeypatch.setattr(supervisor, "tell", tell)
    first = await supervisor.start_service("mqtt")
    assert await supervisor.start_service("mqtt") is first
    start.assert_awaited_once_with("mqtt")
    tell.assert_called_once_with("Starting the mqtt service")


async def test_cleans_up_after_an_update_that_fails(
    docker: AsyncMock, supervisor: SimulatedSupervisor, delete_volume: AsyncMock
) -> None:
    """The container is gone by then, but the folders of the app are not."""
    new = make_config(ports={"80/http": 80})
    app = await supervisor.start_app(make_setup(image="image", new_config=new))
    with pytest.raises(pytest.fail.Exception, match=r"not accept the config\.yaml"):
        await app.update()
    await supervisor.remove_app(app)
    docker.containers.create.return_value.delete.assert_awaited_once()
    delete_volume.assert_awaited_once()


async def test_removes_an_app_that_can_not_be_inspected(
    docker: AsyncMock, supervisor: SimulatedSupervisor, delete_volume: AsyncMock
) -> None:
    """The test never gets this app, so nobody else can remove it."""
    container = docker.containers.create.return_value
    container.show.side_effect = aiodocker.DockerError(500, "Busy")
    with pytest.raises(aiodocker.DockerError, match="Busy"):
        await supervisor.start_app(make_setup(image="image"))
    container.delete.assert_awaited_once()
    delete_volume.assert_awaited_once()


async def test_tries_again_to_remove_a_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """A service that could not be removed is not forgotten."""
    monkeypatch.setattr(Client, "delete", AsyncMock())
    supervisor = SimulatedSupervisor()
    service = AsyncMock()
    service.delete.side_effect = [aiodocker.DockerError(500, "Busy"), None]
    supervisor._service_containers.append(service)
    with pytest.raises(aiodocker.DockerError, match="Busy"):
        await supervisor.reset()
    await supervisor.reset()
    await supervisor.reset()
    assert service.delete.await_count == 2


async def test_gives_an_app_what_it_needs(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """That is more than what is in its configuration with the same name."""

    async def find_devices(paths: list[str]) -> dict[str, str]:
        return dict.fromkeys(paths, "tty")

    supervisor.find_devices = find_devices
    setup = make_setup(
        data={
            "devices": ["/dev/always"],
            "kernel_modules": True,
            "map": [{"type": "data", "path": "/mine"}],
            "options": {"port": "/dev/one", "name": "/dev/two"},
            "realtime": True,
            "schema": {"port": "device", "name": "str"},
            "ulimits": {"nofile": 4096},
        },
        image="image",
    )
    await supervisor.start_app(setup)
    config = docker.containers.create.await_args.args[0]["HostConfig"]
    assert config["CapAdd"] == ["SYS_MODULE", "SYS_NICE"]
    assert [device["PathInContainer"] for device in config["Devices"]] == [
        "/dev/always",
        "/dev/one",
    ]
    assert {limit["Name"]: limit["Hard"] for limit in config["Ulimits"]} == {
        "memlock": 128 * 1024**2,
        "nofile": 4096,
        "rtprio": 99,
    }
    assert "/mine" in {mount["Target"] for mount in config["Mounts"]}
    archive = docker.containers.create.return_value.put_archive.await_args.args[1]
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        assert files.getnames() == ["run/cid", "mine/options.json"]


async def test_finds_no_devices_without_asking(supervisor: SimulatedSupervisor) -> None:
    """Most apps have no options with a path, so that should not take any time."""
    # There is no server here that could answer this
    assert await supervisor.find_devices([]) == {}


async def test_refuses_options_like_a_user_saves_them(
    supervisor: SimulatedSupervisor,
) -> None:
    """The page with the options shows right away what is wrong with these."""
    setup = make_setup(
        data={"options": {"one": 1}, "schema": {"one": "int(1,5)"}}, image="image"
    )
    app = await supervisor.start_app(setup)
    await app.control.change_options({"one": 2})
    assert await app.control.read_options() == {"one": 2}
    with pytest.raises(pytest.fail.Exception, match="refuses these options"):
        await app.control.change_options({"one": 9})


async def test_forgets_services_of_the_app_before(
    supervisor: SimulatedSupervisor,
) -> None:
    """A service of another app stays, as the test can have added that."""
    await supervisor.add_service("mysql")
    for slug in ("example", "renamed"):
        await supervisor.add_service("mqtt", addon="local_example")
        await supervisor.start_app(make_setup(data={"slug": slug}, image="image"))
        state = await supervisor._control()
        assert list(state["services"]) == ["mysql"]
        assert (state["discovery"], state["saved_options"]) == ([], {})
        assert state["settings"] == {}
        # What this app does is not for the next one
        await supervisor._control(
            discovery=["one"], saved_options={"one": 1}, settings={"watchdog": True}
        )


async def test_keeps_all_options_once_one_has_changed(
    supervisor: SimulatedSupervisor,
) -> None:
    """The Supervisor saves all of them then, so a new default is not for this user."""
    schema = {"one": "int", "two": "int"}
    new = make_config(options={"one": 1, "two": 3}, schema=schema)
    setup = make_setup(
        data={"options": {"one": 1, "two": 2}, "schema": schema},
        image="image",
        options={"one": "42"},
        new_config=new,
        new_image="image",
    )
    app = await supervisor.start_app(setup)
    # Text that is a number is saved as one
    assert app.options == {"one": 42, "two": 2}
    app.wait_until_ready = AsyncMock()
    await app.update()
    assert app.options == {"one": 42, "two": 2}


async def test_publishes_ports_by_their_own_name(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """The app sees `80` if that is in its configuration, but it's `80/tcp` for us."""
    container = docker.containers.create.return_value
    container.show.return_value = {
        "NetworkSettings": {"Ports": {"80/tcp": [{"HostPort": "1234"}]}}
    }
    setup = make_setup(data={"ports": {"80": None}}, image="image", ports={"80": 8080})
    app = await supervisor.start_app(setup)
    state = await supervisor._control()
    assert state["app"]["network"] == {"80": None}
    assert state["settings"] == {"network": {"80": 8080}}
    assert app.address(80) == ("localhost", 1234)


@pytest.mark.parametrize(("is_host", "port"), [(True, 8080), (False, 80)])
async def test_knows_where_an_app_listens(
    supervisor: SimulatedSupervisor, *, is_host: bool, port: int
) -> None:
    """On the network of the host, the app has to use what the user chose."""
    data = {"host_network": is_host, "ports": {"80/tcp": 80}}
    setup = make_setup(data=data, image="image", ports={"80/tcp": 8080})
    app = await supervisor.start_app(setup)
    assert app.control.find_port_inside("80/tcp") == port


async def test_has_one_kind_of_rights_for_a_user(
    supervisor: SimulatedSupervisor,
) -> None:
    """A real Supervisor does not notice that a user became an admin."""
    app = await supervisor.start_app(make_setup(image="image"))
    await supervisor.add_user("me", "secret")
    await app.control.find_ingress_as("me", admin=False)
    with pytest.raises(pytest.fail.Exception, match="a user me already, who is not an"):
        await app.control.find_ingress_as("me", admin=True)
    await app.control.find_ingress_as("boss", admin=True)
    with pytest.raises(pytest.fail.Exception, match="user boss already, who is an adm"):
        await app.control.find_ingress_as("boss", admin=False)


async def test_publishes_what_the_app_has_changed(
    docker: AsyncMock, supervisor: SimulatedSupervisor
) -> None:
    """An app can choose another port for itself, which it gets when it restarts."""
    container = docker.containers.create.return_value
    container.show.return_value = {"NetworkSettings": {"Ports": {}}}
    setup = make_setup(data={"ports": {"80/tcp": None}}, image="image")
    app = await supervisor.start_app(setup)
    create = docker.containers.create
    assert create.await_args.args[0]["HostConfig"]["PortBindings"] == {}
    await supervisor._control(settings={"network": {"80/tcp": 8080}})
    await app.control.restart()
    assert list(create.await_args.args[0]["HostConfig"]["PortBindings"]) == ["80/tcp"]
