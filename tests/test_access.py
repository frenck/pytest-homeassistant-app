"""Tests for finding out what an app really has access to."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from builders import make_config
from pytest_homeassistant_app import (
    Access,
    AppConfig,
    check_access,
    check_ingress_port,
    check_watchdog,
)
from pytest_homeassistant_app import access as module

OUTPUT = """ipc:[1]
net:[2]
pid:[3]
uts:[4]
0000000000001001
1 0 0:1 / / rw,relatime - overlay overlay rw
2 1 0:2 /data /data rw,relatime shared:1 - ext4 /dev/sda1 rw,discard
3 1 0:2 /ssl /ssl ro,relatime - ext4 /dev/sda1 rw,discard
4 1 0:3 / /frozen rw - iso9660 /dev/sr0 ro
5 1 0:4 / /tmp rw,nosuid - tmpfs tmpfs rw
"""


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide what the command inside the app gives."""
    instance = AsyncMock(return_value=(0, OUTPUT))
    monkeypatch.setattr(module, "run_command", instance)
    return instance


async def test_reads_what_the_kernel_tells(run: AsyncMock) -> None:
    """The bits, mounts and namespaces are something that tests can use."""
    run.side_effect = [(0, OUTPUT), (0, OUTPUT.replace("net:[2]", "net:[9]"))]
    access = await module.read_access(Mock(), Mock())
    assert access.capabilities == {"CHOWN", "NET_ADMIN"}
    assert access.mounts == {
        "/": True,
        "/data": True,
        "/ssl": False,
        "/frozen": False,
        "/tmp": True,  # noqa: S108
    }
    assert access.file_systems["/data"] == "ext4"
    assert not access.host_network
    assert access.host_pid
    assert access.host_ipc
    assert access.host_uts


@pytest.mark.usefixtures("run")
async def test_needs_a_host_to_compare() -> None:
    """The simulated Supervisor doesn't share anything, so that can't be tested."""
    access = await module.read_access(Mock())
    with pytest.raises(pytest.skip.Exception, match="real Supervisor"):
        _ = access.host_network


@pytest.mark.parametrize("result", [(127, "sh: not found"), (0, "")])
async def test_needs_a_shell(run: AsyncMock, result: tuple[int, str]) -> None:
    """An app without a shell is told apart from one without access."""
    run.return_value = result
    with pytest.raises(pytest.fail.Exception, match="needs a shell"):
        await module.read_access(Mock())


def make_app(*, host_network: bool | None = None, **config: Any) -> Mock:
    """Return an app that has access to a few things."""
    own = {"ipc": "1", "net": "2", "pid": "3", "uts": "4"}
    host = None
    if host_network is not None:
        host = {"ipc": "5", "net": "2" if host_network else "6", "pid": "7", "uts": "8"}
    access = Access(
        capabilities=frozenset({"NET_ADMIN"}),
        mounts={"/data": True, "/share": True, "/ssl": False},
        file_systems={},
        namespaces=own,
        host_namespaces=host,
    )
    data = {"slug": "example", **config}
    return Mock(
        access=AsyncMock(return_value=access),
        config=AppConfig(folder=Path(), data=data),
    )


@pytest.mark.parametrize(
    ("app", "problem"),
    [
        (make_app(), None),
        (make_app(map=["ssl", "share:rw"], privileged=["NET_ADMIN"]), None),
        (make_app(privileged=["NET_ADMIN", "SYS_TIME"]), "not allowed to SYS_TIME"),
        (make_app(map=["media"]), "/media is not there"),
        (make_app(map=["ssl:rw"]), "can't write to /ssl"),
        (make_app(map=["share"]), "can write to /share"),
        (make_app(tmpfs=True), "temporary folder is not in memory"),
        # Without a host there is nothing to compare
        (make_app(host_pid=True), None),
        (make_app(host_network=True), "has host_network without asking"),
        (make_app(host_network=False, host_ipc=True), "does not have host_ipc"),
    ],
)
async def test_checks_what_an_app_asks_for(app: Mock, problem: str | None) -> None:
    """All that is different from the configuration is a problem."""
    if problem is None:
        await check_access(app)
        return
    with pytest.raises(pytest.fail.Exception, match=problem):
        await check_access(app)


async def test_finds_ports_that_are_listened_on(run: AsyncMock) -> None:
    """Connections are ignored, and what only the app itself can reach is told."""
    run.return_value = (
        1,
        """  sl  local_address rem_address   st tx_queue
   0: 00000000:0050 00000000:0000 0A 00000000:00000000
   1: 0100007F:1F90 00000000:0000 0A 00000000:00000000
   2: 0A00000A:01BB 0B00000A:C000 01 00000000:00000000
   3: 00000000000000000000000000000000:075B 00000000:0000 0A 0
   4: 0200007F:0051 00000000:0000 0A 00000000:00000000
   5: 00000000000000000000000001000000:0052 00000000:0000 0A 0
   6: 0000000000000000FFFF00000100007F:0053 00000000:0000 0A 0
cat: can't open '/proc/net/tcp6': No such file or directory
""",
    )
    assert await module.find_listening_ports(Mock()) == {
        80: True,
        # The loopback network is more than 127.0.0.1, and there is one for IPv6
        81: False,
        82: False,
        83: False,
        1883: True,
        8080: False,
    }


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide what another container gets as an answer, which is a status."""
    instance = AsyncMock(return_value=(0, "200\n"))
    monkeypatch.setattr(module, "run_command", instance)
    return instance


def make_control(ingress_port: int = 8099, **config: Any) -> Mock:
    """Return an app that others can send requests to."""
    return Mock(
        config=make_config(**config),
        control=MagicMock(
            find_address=AsyncMock(return_value="172.30.33.1"),
            find_ingress_port=AsyncMock(return_value=ingress_port),
            find_port_inside=lambda name: int(name.partition("/")[0]),
        ),
        options={"tls": True},
    )


@pytest.mark.parametrize(
    ("watchdog", "url"),
    [
        ("http://[HOST]:[PORT:80]/ping", "http://172.30.33.1:80/ping"),
        ("tcp://[HOST]:[PORT:53]", "tcp://172.30.33.1:53"),
        ("[PROTO:tls]://[HOST]:[PORT:80]/", "https://172.30.33.1:80/"),
        ("[PROTO:other]://[HOST]:[PORT:80]/", "http://172.30.33.1:80/"),
    ],
)
async def test_asks_what_the_supervisor_asks(
    asked: AsyncMock, watchdog: str, url: str
) -> None:
    """That is inside the network, so with the port that the app uses there."""
    await check_watchdog(make_control(watchdog=watchdog))
    assert asked.await_args.args[1][-1] == url


@pytest.mark.parametrize(
    ("status", "message"), [("404", "gives 404"), ("0", "does not answer")]
)
async def test_tells_what_the_watchdog_gets(
    asked: AsyncMock, status: str, message: str
) -> None:
    """The Supervisor would restart the app for this, over and over again."""
    asked.return_value = (0, status)
    with pytest.raises(pytest.fail.Exception, match=message):
        await check_watchdog(make_control(watchdog="http://[HOST]:[PORT:80]/"))
    asked.return_value = (1, "No python3")
    with pytest.raises(pytest.fail.Exception, match="No python3"):
        await check_watchdog(make_control(watchdog="http://[HOST]:[PORT:80]/"))


async def test_needs_a_watchdog() -> None:
    """A test that asks for it expects one."""
    with pytest.raises(pytest.fail.Exception, match="does not have a `watchdog`"):
        await check_watchdog(make_control())


@pytest.mark.parametrize(
    ("status", "accepted"),
    [("0", True), ("401", True), ("403", True), ("200", False), ("302", False)],
)
async def test_checks_who_else_can_use_ingress(
    asked: AsyncMock, status: str, *, accepted: bool
) -> None:
    """Anyone who gets a page there, gets it without a login."""
    asked.return_value = (0, status)
    app = make_control(ingress=True, ingress_entry="start")
    if accepted:
        await check_ingress_port(app)
    else:
        with pytest.raises(pytest.fail.Exception, match="answers others"):
            await check_ingress_port(app)
    assert asked.await_args.args[1][-1] == "http://172.30.33.1:8099/start"


async def test_asks_the_port_that_was_chosen(asked: AsyncMock) -> None:
    """Without one in the configuration, each app gets another port for Ingress."""
    asked.return_value = (0, "200")
    with pytest.raises(pytest.fail.Exception, match=r":63123/ gives 200"):
        await check_ingress_port(make_control(63123, ingress=True))


async def test_needs_ingress_to_check_it() -> None:
    """A test that asks for it expects Ingress."""
    with pytest.raises(pytest.fail.Exception, match="does not have Ingress"):
        await check_ingress_port(make_control())


async def test_finds_folders_with_a_space(run: AsyncMock) -> None:
    """The kernel writes a space in another way, as that separates the columns."""
    run.return_value = (0, OUTPUT.replace("/frozen", "/my\\040files"))
    access = await module.read_access(Mock())
    assert "/my files" in access.mounts


@pytest.mark.parametrize(
    ("interfaces", "expected"),
    [
        ("00000000000000000000000000000001 01 80 10 80       lo\n", {80}),
        ("", set()),
        ("cat: can't open '/proc/net/if_inet6': No such file or directory", set()),
    ],
)
async def test_finds_ports_without_ipv6(
    run: AsyncMock, interfaces: str, expected: set[int]
) -> None:
    """A machine can have no IPv6 at all, and then there is nothing to miss."""
    connections = [
        # Only for IPv4, and for both
        "0: 00000000:0050 00000000:0000 0A",
        "0: 00000000000000000000000000000000:0051 00000000:0000 0A",
        # For both as well, with one for each
        "0: 00000000:0052 00000000:0000 0A",
        "0: 00000000000000000000000000000000:0052 00000000:0000 0A",
        # On one network, and a connection that is open
        "0: 0100007F:0053 00000000:0000 0A",
        "0: 00000000:0054 00000000:0000 01",
    ]
    run.side_effect = [(0, interfaces), (0, "\n".join(connections))]
    assert await module.find_ipv4_only_ports(Mock()) == expected
