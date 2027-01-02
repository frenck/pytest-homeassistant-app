"""Tests for what an app does when something is wrong with it."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import aiodocker
import aiohttp
import pytest
import trustme

from builders import make_app, make_config, make_response
from pytest_homeassistant_app import Response
from pytest_homeassistant_app import app as app_module
from pytest_homeassistant_app.app import AppControl
from pytest_homeassistant_app.readiness import (
    KEEP_RUNNING_SECONDS,
    SETTLE_SECONDS,
    SETTLE_SECONDS_IF_NOTHING_WORKS,
)
from pytest_homeassistant_app.supervisor import AppSetup

if TYPE_CHECKING:
    from pathlib import Path

HEALTH_CHECK = {"Healthcheck": {"Test": ["CMD", "check"]}}


def test_tells_there_is_no_ingress() -> None:
    """Using Ingress without having it is a mistake."""
    with pytest.raises(pytest.fail.Exception, match="does not have Ingress"):
        _ = make_app().ingress


def test_skips_if_ingress_is_not_possible() -> None:
    """Not being able to test Ingress is not a problem of the app."""
    with pytest.raises(pytest.skip.Exception, match="Use --supervisor"):
        _ = make_app(ingress=True).ingress


@pytest.mark.parametrize(
    ("ports", "message"),
    [({}, "none"), ({"80/tcp": 8080, "53/udp": 53}, "80/tcp, 53/udp")],
)
def test_tells_which_ports_there_are(ports: dict[str, int], message: str) -> None:
    """A port that is not published can't be used."""
    with pytest.raises(pytest.fail.Exception, match=f"443/tcp.*{message}"):
        make_app(ports=ports).port(443)


@pytest.mark.parametrize(("ssl", "scheme"), [(True, "https"), (False, "http")])
def test_uses_ssl_if_asked(tmp_path: Path, *, ssl: bool, scheme: str) -> None:
    """A test can know better than the options of the app."""
    app = make_app(ports={"443/tcp": 8443})
    app._certificate = tmp_path / "ca.pem"
    trustme.CA().cert_pem.write_to_path(app._certificate)
    assert app.port(443, ssl=ssl).url == f"{scheme}://localhost:8443"


@pytest.mark.parametrize(
    ("webui", "options", "url"),
    [
        ("http://[HOST]:[PORT:80]", {}, "http://localhost:8080"),
        ("https://[HOST]:[PORT:80]/", {}, "https://localhost:8080"),
        ("[PROTO:tls]://[HOST]:[PORT:80]", {"tls": True}, "https://localhost:8080"),
        ("[PROTO:tls]://[HOST]:[PORT:80]", {"tls": False}, "http://localhost:8080"),
    ],
)
def test_finds_the_web_interface(
    tmp_path: Path, webui: str, options: dict[str, Any], url: str
) -> None:
    """The link of the app is used, and that can depend on an option."""
    app = make_app(ports={"80/tcp": 8080}, webui=webui)
    app._certificate = tmp_path / "ca.pem"
    trustme.CA().cert_pem.write_to_path(app._certificate)
    app.options.update(options)
    assert app.webui.url == url


@pytest.mark.parametrize("page", ["/", "/web/", "/index.html", "/?lang=en", "/#/a"])
def test_starts_at_the_page_of_the_link(page: str) -> None:
    """That can be a file or something with a question, so there is no slash added."""
    app = make_app(ports={"80/tcp": 8080}, webui=f"http://[HOST]:[PORT:80]{page}")
    assert (app.webui.url, app.webui.start) == ("http://localhost:8080", page)


def test_needs_the_complete_name_of_the_port() -> None:
    """The Supervisor only finds `80/tcp` for the button to open the app."""
    app = make_app(ports={"80/tcp": 8080}, webui="http://[HOST]:[PORT:80]/")
    app.config.data["ports"] = {"80": 8080}
    assert app.port(80).url == "http://localhost:8080"
    with pytest.raises(pytest.fail.Exception, match="port is called `80/tcp`"):
        _ = app.webui


def test_needs_a_web_interface() -> None:
    """Not every app has one."""
    with pytest.raises(pytest.fail.Exception, match="web interface of its own"):
        _ = make_app().webui


def test_has_addresses() -> None:
    """A port can be used by something else than HTTP."""
    app = make_app(ports={"53/udp": 5353})
    assert app.address("53/udp") == ("localhost", 5353)


@pytest.mark.parametrize("action", ["restart", "update", "restore_backup"])
async def test_continues_with_another_container(action: str) -> None:
    """The app can get another container, and other ports and options."""
    app = make_app(logs="Started")
    container = AsyncMock()
    getattr(app.control, action).return_value = container
    app.control.find_ports.return_value = {"80/tcp": 1}
    app.control.find_ingress.return_value = None
    app.control.read_options.return_value = {"ssl": True}
    app.wait_until_ready = AsyncMock()
    await getattr(app, action)()
    assert app._container is container
    assert app._ports == {"80/tcp": 1}
    # The app can have changed these, or a test
    assert app.options == {"ssl": True}
    assert app.earlier_logs == ["Started"]
    app.wait_until_ready.assert_awaited_once()


async def test_finds_ingress_after_an_update() -> None:
    """A new version can have Ingress, while the older one did not."""
    app = make_app()
    app.wait_until_ready = AsyncMock()
    app.control.setup = Mock(config=make_config(ingress=True))
    await app.update()
    assert app.ingress is app.control.find_ingress.return_value


async def test_fails_if_a_command_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The output of the command is shown."""
    run = AsyncMock(return_value=(2, "No such file"))
    monkeypatch.setattr(app_module, "run_command", run)
    with pytest.raises(pytest.fail.Exception, match="ls /nope gave 2:\nNo such file"):
        await make_app().run("ls", "/nope")


async def test_waits_for_the_log() -> None:
    """The log is checked until it has the text often enough."""
    app = make_app()
    app._container.log.side_effect = [["Again"], ["Again", "Again"]]
    await app.wait_for_log("Again", times=2)


async def test_does_not_wait_for_the_log_of_an_app_that_stopped() -> None:
    """There won't be anything new in the log."""
    app = make_app(states=[{"Running": False, "ExitCode": 7}], logs="Goodbye")
    with pytest.raises(pytest.fail.Exception, match="stopped with exit code 7"):
        await app.wait_for_log("Hello")


async def test_does_not_wait_until_an_app_that_stopped_is_ready() -> None:
    """It won't be."""
    app = make_app(states=[{"Running": False, "ExitCode": 7}])
    with pytest.raises(pytest.fail.Exception, match="stopped with exit code 7"):
        await app.wait_until_ready()


async def test_needs_to_keep_running() -> None:
    """Without anything to ask, an app is ready if it runs for a while."""
    app = make_app()
    (problem,) = await app._find_problems()
    assert problem.settles_after == KEEP_RUNNING_SECONDS


async def test_waits_until_it_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The health check decides, and Docker doesn't have to know that yet."""
    outcomes = [
        aiodocker.DockerError(409, "Not running yet"),
        (1, "No database"),
        (0, ""),
    ]
    run = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(app_module, "run_command", run)
    app = make_app(
        states=[{"Health": {"Status": "starting"}}], container_config=HEALTH_CHECK
    )
    await app.wait_until_ready()
    assert run.await_count == 3


async def test_believes_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """An app that is healthy is not asked again."""
    monkeypatch.setattr(app_module, "run_command", run := AsyncMock())
    app = make_app(
        states=[{"Health": {"Status": "healthy"}}], container_config=HEALTH_CHECK
    )
    await app.wait_until_ready()
    run.assert_not_awaited()


async def test_tells_why_it_is_not_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the health check said is in the message."""
    monkeypatch.setattr(
        app_module, "run_command", AsyncMock(return_value=(1, "No database\n"))
    )
    app = make_app(
        states=[{"Health": {"Status": "unhealthy"}}], container_config=HEALTH_CHECK
    )
    message = "Its health check says: No database\nThe app did not get ready within"
    with pytest.raises(pytest.fail.Exception, match=message):
        await app.wait_until_ready(timeout=0.3)


async def test_does_not_wait_for_a_health_check_that_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It gets the time that Docker gives it."""

    async def hang(*_: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(app_module, "run_command", hang)
    check = {"Healthcheck": {"Test": ["CMD", "check"], "Timeout": 10_000_000}}
    app = make_app(states=[{"Health": {"Status": "starting"}}], container_config=check)
    (problem,) = await app._find_problems()
    assert problem.text == "Its health check says: nothing within 0.01 seconds"
    assert not await app.run_health_check()


@pytest.mark.parametrize(
    ("test", "shell", "command"),
    [
        (["CMD-SHELL", "curl x | y"], None, ["/bin/sh", "-c", "curl x | y"]),
        (["CMD-SHELL", "curl x | y"], ["bash", "-ec"], ["bash", "-ec", "curl x | y"]),
        (["CMD", "check", "me"], ["bash", "-ec"], ["check", "me"]),
    ],
)
async def test_runs_the_health_check(
    monkeypatch: pytest.MonkeyPatch,
    test: list[str],
    shell: list[str] | None,
    command: list[str],
) -> None:
    """The health check runs like Docker does it."""
    run = AsyncMock(side_effect=[(0, ""), (1, "")])
    monkeypatch.setattr(app_module, "run_command", run)
    app = make_app()
    app._container.show.side_effect = None
    app._container.show.return_value = {
        "Config": {"Healthcheck": {"Test": test}, "Shell": shell}
    }
    assert await app.run_health_check()
    assert not await app.run_health_check()
    run.assert_awaited_with(app._container, command)


@pytest.mark.parametrize("config", [{}, {"Healthcheck": {"Test": ["NONE"]}}])
async def test_needs_a_health_check(config: dict[str, Any]) -> None:
    """An app without a health check has no health."""
    app = make_app()
    app._container.show.side_effect = None
    app._container.show.return_value = {"Config": config, "State": {}}
    assert await app.health() is None
    with pytest.raises(pytest.fail.Exception, match="not have a health check"):
        await app.run_health_check()
    with pytest.raises(pytest.fail.Exception, match="not have a health check"):
        await app.wait_for_health("healthy")


@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (200, None),
        (404, None),
        (502, r"Port 80/tcp gives 502\n"),
        (aiohttp.ServerDisconnectedError(), None),
        (aiohttp.InvalidURL("http://"), None),
        (TimeoutError(), None),
    ],
)
async def test_waits_for_ports(
    monkeypatch: pytest.MonkeyPatch, result: Any, problem: str | None
) -> None:
    """Any program will do, unless it's a web server with nothing behind it."""
    if isinstance(result, int):
        result = make_response(result)
    client = AsyncMock()
    client.get.side_effect = [result]
    monkeypatch.setattr(
        app_module,
        "find_listening_ports",
        AsyncMock(return_value={80: True, 81: False}),
    )
    app = make_app(ports={"80/tcp": 1, "53/udp": 2})
    app.control.find_port_inside = Mock(return_value=80)
    app.port = Mock(return_value=client)
    if problem is None:
        await app.wait_until_ready()
    else:
        with pytest.raises(pytest.fail.Exception, match=problem):
            await app.wait_until_ready(timeout=0)


@pytest.mark.parametrize(
    ("port", "problem"),
    [
        (80, None),
        (81, "listens on port 80/tcp, but only for itself"),
        (82, "does not listen on port 80/tcp"),
    ],
)
async def test_tells_which_ports_are_not_used(
    monkeypatch: pytest.MonkeyPatch, port: int, problem: str | None
) -> None:
    """That can be how the app is, so after a while it's ready anyway."""
    listening = AsyncMock(return_value={80: True, 81: False})
    monkeypatch.setattr(app_module, "find_listening_ports", listening)
    app = make_app(ports={"80/tcp": 1, "53/udp": 2})
    app.control.find_port_inside = Mock(return_value=port)
    app.port = Mock(return_value=AsyncMock())
    if problem is None:
        assert await app.find_unused_ports() == {}
        return
    assert problem in (await app.find_unused_ports())["80/tcp"]
    with pytest.raises(pytest.fail.Exception, match=problem):
        await app.wait_until_ready(timeout=0)
    monkeypatch.setattr(app_module, "SETTLE_SECONDS_IF_NOTHING_WORKS", 0)
    monkeypatch.setattr(app_module, "SETTLE_SECONDS", 0)
    await app.wait_until_ready()


@pytest.mark.parametrize(("host_network", "port"), [(False, 80), (True, 8080)])
def test_knows_the_port_inside(*, host_network: bool, port: int) -> None:
    """The user can only choose what an app listens on with the host network."""

    class Control(AppControl):
        pass

    Control.__abstractmethods__ = frozenset()
    config = make_config(host_network=host_network, ports={"80/tcp": 8080})
    control = Control(AppSetup(config=config, image=""))  # type: ignore[abstract]
    assert control.find_port_inside("80/tcp") == port


@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (200, None),
        (404, r"Ingress does not work: http://app/ gave 404: No database\n"),
        (503, r"Ingress does not work: http://app/ gave 503: No database\n"),
        (500, r"gave 500: No database\n.*, as it keeps giving the same error"),
        (TimeoutError(), r"Ingress does not answer: TimeoutError\n"),
        (aiohttp.ServerDisconnectedError(), "ServerDisconnectedError"),
    ],
)
async def test_waits_for_ingress(result: Any, problem: str | None) -> None:
    """Ingress always is a web server, so it has to give a real answer."""
    if isinstance(result, int):
        result = make_response(result, b"No database")
    app = make_app(ingress=True)
    app._ingress = AsyncMock(start="/ui")
    app._ingress.get.side_effect = lambda _path, **_: (
        result if isinstance(result, Response) else _raise(result)
    )
    if problem is None:
        await app.wait_until_ready()
        app._ingress.get.assert_awaited_once_with("/ui", timeout=30)
    else:
        with pytest.raises(pytest.fail.Exception, match=problem):
            await app.wait_until_ready(timeout=0)


@pytest.mark.parametrize(
    ("unused", "seconds"),
    [
        (["80/tcp"], [SETTLE_SECONDS]),
        (["80/tcp", "81/tcp"], [SETTLE_SECONDS_IF_NOTHING_WORKS] * 2),
    ],
)
async def test_waits_longer_if_nothing_works(
    unused: list[str], seconds: list[int]
) -> None:
    """An app that does nothing yet is probably still starting."""
    app = make_app(ports={"80/tcp": 1, "81/tcp": 2})
    app.port = Mock(return_value=AsyncMock())
    app.find_unused_ports = AsyncMock(return_value=dict.fromkeys(unused, "Closed"))
    problems = await app._find_problems()
    assert [problem.settles_after for problem in problems] == seconds


@pytest.mark.parametrize(
    ("status", "seconds"), [(404, SETTLE_SECONDS_IF_NOTHING_WORKS), (500, math.inf)]
)
async def test_accepts_that_there_is_no_page(status: int, seconds: float) -> None:
    """An app that keeps saying that there is no page is ready, but not if it's broken."""
    app = make_app()
    app._ingress = AsyncMock()
    app._ingress.get.return_value = make_response(status, b"Nothing here")
    (problem,) = await app._find_problems()
    assert problem.settles_after == seconds


async def test_reads_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file that is not text has to be read as bytes, to not damage it."""
    run = AsyncMock(return_value=(0, "é".encode()))
    monkeypatch.setattr(app_module, "run_command_raw", run)
    app = make_app()
    assert await app.read_file("/data/text") == "é"
    run.return_value = (0, b"SQLite\xff")
    assert await app.read_bytes("/data/database") == b"SQLite\xff"
    with pytest.raises(pytest.fail.Exception, match=r"use read_bytes\(\) for that"):
        await app.read_file("/data/database")
    run.return_value = (1, b"cat: No such file")
    with pytest.raises(pytest.fail.Exception, match="read /data/gone: cat: No such"):
        await app.read_bytes("/data/gone")


async def test_helps_an_app_that_does_not_start() -> None:
    """Many apps need something from the user first."""
    app = make_app(states=[{"Running": False, "ExitCode": 1}])
    with pytest.raises(pytest.fail.Exception, match="`app_defaults` fixture"):
        await app.wait_until_ready()


async def test_notices_an_app_that_crashes_on_a_request() -> None:
    """It can answer, and be gone right after that."""
    states = [{}, {}, {"Running": False, "ExitCode": 139}]
    app = make_app(states=states, ingress=True)
    app._ingress = AsyncMock()
    app._ingress.get.return_value = make_response()
    with pytest.raises(pytest.fail.Exception, match="stopped with exit code 139"):
        await app.wait_until_ready()


async def test_notices_that_it_became_unhealthy() -> None:
    """The first request can be what breaks it."""
    healthy = {"Health": {"Status": "healthy"}}
    states = [healthy, healthy, {"Health": {"Status": "unhealthy"}}]
    app = make_app(states=states, ingress=True)
    app._ingress = AsyncMock(start="/")
    app._ingress.get.return_value = make_response(200, b"Hello")
    (problem,) = await app._find_problems()
    assert problem.text == "Its health check is not happy anymore"


@pytest.mark.parametrize(("code", "is_ready"), [(0, True), (1, False)])
async def test_can_be_done(code: int, *, is_ready: bool) -> None:
    """An app with `startup: once` is ready when it ends, if that went well."""
    app = make_app(startup="once")
    (problem,) = await app._find_problems()
    assert problem.settles_after == math.inf
    # Something that works already doesn't mean that it is done
    app = make_app(states=[{"Health": {"Status": "healthy"}}], startup="once")
    assert await app._find_problems() == [problem]

    stopped = {"Running": False, "ExitCode": code}
    app = make_app(states=[stopped], startup="once")
    if is_ready:
        await app.wait_until_ready()
    else:
        with pytest.raises(pytest.fail.Exception, match="exit code 1"):
            await app.wait_until_ready()


async def test_changes_options() -> None:
    """Only what the test mentions is different, also inside a group."""
    app = make_app()
    app.control.read_options.return_value = {"a": 1, "group": {"b": 2, "c": 3}}
    await app.set_options({"group": {"b": 4}})
    app.control.change_options.assert_awaited_once_with(
        {"a": 1, "group": {"b": 4, "c": 3}}
    )


async def test_sends_input() -> None:
    """The Supervisor only does that for an app that asks for it."""
    with pytest.raises(pytest.fail.Exception, match="does not have `stdin`"):
        await make_app().write_stdin("Hello")
    app = make_app(stdin=True)
    await app.write_stdin("Hello")
    app.control.write_stdin.assert_awaited_once_with('"Hello"')
    await app.write_stdin({"command": "stop"})
    app.control.write_stdin.assert_awaited_with('{"command": "stop"}')


async def test_has_other_users() -> None:
    """The errors they get are in the report as well."""
    app = make_app(ingress=True)
    client = await app.ingress_as("kid")
    app.control.find_ingress_as.assert_awaited_once_with("kid", admin=False)
    assert client.errors is app.errors
    app.control.find_ingress_as.return_value = None
    with pytest.raises(pytest.skip.Exception, match="Use --supervisor"):
        await app.ingress_as("kid")


def _raise(error: BaseException) -> None:
    """Raise something, where only an expression fits."""
    raise error


async def test_tells_which_ports_have_no_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the network of the host, Docker takes care of that."""
    numbers = {"80/tcp": 8080, "81/tcp": 8181, "53/udp": 8080}
    monkeypatch.setattr(
        app_module, "find_ipv4_only_ports", AsyncMock(return_value={8080})
    )
    app = make_app(ports=numbers)
    assert await app.find_ports_without_ipv6() == {}
    app = make_app(ports=numbers, host_network=True)
    app.control.find_port_inside = Mock(side_effect=numbers.get)
    found = await app.find_ports_without_ipv6()
    assert found == {"80/tcp": "The app listens on port 80/tcp, but not for IPv6"}
