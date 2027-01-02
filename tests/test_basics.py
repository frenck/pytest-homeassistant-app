"""Tests for the basics, with an app that is not like the example app."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from builders import make_config, make_response
from pytest_homeassistant_app import AppDefaults, Client, Response, basics

CONFIG = {"ports": {"80/tcp": 8080}, "webui": "http://[HOST]:[PORT:80]"}


@pytest.fixture
def app() -> Mock:
    """Provide an app that has a web interface, and no Ingress."""
    return Mock(config=make_config(**CONFIG), webui=AsyncMock())


async def test_checks_the_web_interface(
    app: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a login, everything that the page links to has to be there."""
    check = AsyncMock()
    monkeypatch.setattr(basics, "check_page", check)
    await basics.test_webui(app)
    check.assert_awaited_once_with(app.webui)


async def test_opens_exactly_the_page_of_the_link(
    app: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That can be a file, which a slash or another page would hide."""
    app.webui = Client("http://app", start="/index.html?x=1")
    asked = []

    async def request(_client: Client, _method: str, path: str, **_: Any) -> Response:
        asked.append(path)
        return make_response(200, b"Hello")

    monkeypatch.setattr(Client, "request", request)
    await basics.test_webui(app)
    assert asked == ["/index.html?x=1"] * 2


@pytest.mark.parametrize("name", basics.__all__)
def test_runs_in_any_mode(name: str) -> None:
    """A project can have to mark its async tests, so these have that already."""
    marks = getattr(basics, name).pytestmark
    assert "asyncio" in [mark.name for mark in marks]


async def test_opens_the_web_interface_in_a_browser(app: Mock) -> None:
    """An app without Ingress can still have a page."""
    open_page = AsyncMock()
    await basics.test_works_in_a_browser(app, open_page)
    open_page.assert_awaited_once_with(app.webui)


async def test_does_not_log_in(app: Mock) -> None:
    """There is nothing to see without a login, so asking for that is enough."""
    app.webui.get.return_value.status = 401
    await basics.test_webui(app)
    app.webui.get.assert_awaited_once_with(app.webui.start)
    with pytest.raises(pytest.skip.Exception, match="needs a login"):
        await basics.test_works_in_a_browser(app, AsyncMock())


async def test_needs_ports(app: Mock) -> None:
    """An app that only has Ingress has no ports to check."""
    app.config = make_config(ports={"80/tcp": None})
    with pytest.raises(pytest.skip.Exception, match="does not publish any ports"):
        await basics.test_uses_its_ports(app)


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("http://localhost/api/ingress/token/start", True),
        ("http://localhost/auth/login?next=/api/ingress/token/", False),
        ("http://localhost/api/ingress/token2/", False),
    ],
)
async def test_stays_in_ingress(
    app: Mock, monkeypatch: pytest.MonkeyPatch, url: str, *, accepted: bool
) -> None:
    """A redirect can end at a page of Home Assistant, which works fine as well."""
    app.config = make_config(ingress=True)
    app.ingress.root = "http://localhost/api/ingress/token"
    monkeypatch.setattr(basics, "check_page", AsyncMock(return_value=Mock(url=url)))
    if accepted:
        await basics.test_ingress(app)
    else:
        with pytest.raises(AssertionError):
            await basics.test_ingress(app)


async def test_checks_who_can_use_ingress(
    app: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port that the app publishes for everyone needs its own login anyway."""
    check = AsyncMock()
    monkeypatch.setattr(basics, "check_ingress_port", check)
    with pytest.raises(pytest.skip.Exception, match="does not have Ingress"):
        await basics.test_ingress_port_is_private(app)
    app.config = make_config(**CONFIG, ingress=True, ingress_port=80)
    with pytest.raises(pytest.skip.Exception, match="same port for everyone"):
        await basics.test_ingress_port_is_private(app)
    app.config = make_config(**CONFIG, ingress=True)
    await basics.test_ingress_port_is_private(app)
    check.assert_awaited_once_with(app)


async def test_checks_the_watchdog(app: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Most apps don't have one."""
    check = AsyncMock()
    monkeypatch.setattr(basics, "check_watchdog", check)
    with pytest.raises(pytest.skip.Exception, match="does not have a `watchdog`"):
        await basics.test_watchdog(app)
    app.config = make_config(watchdog="tcp://[HOST]:[PORT:80]")
    await basics.test_watchdog(app)
    check.assert_awaited_once_with(app)


async def test_does_not_look_inside_an_app_that_stops(app: Mock) -> None:
    """An app that only runs once is gone by then."""
    app.config = make_config(startup="once")
    with pytest.raises(pytest.skip.Exception, match="stops by itself"):
        await basics.test_has_what_it_asks_for(app)


@pytest.mark.parametrize(
    ("data", "ssl", "reason"),
    [
        ({"ports": {"80/tcp": None}, "startup": "once"}, False, "stops by itself"),
        ({"ports": {"53/udp": None}}, False, "has no ports for this"),
        ({"ports": {"80/tcp": None}}, True, "does not have an option called `ssl`"),
        ({"ports": {"80/tcp": 80}}, False, "all of its ports on by default"),
    ],
)
async def test_has_nothing_to_turn_on(
    data: dict[str, Any], reason: str, *, ssl: bool
) -> None:
    """Starting the app again takes time, so there has to be a reason."""
    start_app = AsyncMock()
    with pytest.raises(pytest.skip.Exception, match=reason):
        await basics.test_direct_access(
            make_config(**data), {}, start_app, Mock(), ssl=ssl
        )
    start_app.assert_not_awaited()


async def test_leaves_ports_off_that_are_off_for_a_reason() -> None:
    """They can need more than a number, which the developer of the app knows."""
    start_app = AsyncMock()
    data: dict[str, Any] = {"ports": {"80/tcp": None, "81/tcp": 81}}
    defaults: AppDefaults = {"ports": {"80": None}}
    with pytest.raises(pytest.skip.Exception, match="all of its ports on by default"):
        await basics.test_direct_access(
            make_config(**data), defaults, start_app, Mock(), ssl=False
        )
    defaults = {"ports": {"80": None, "81/tcp": None}}
    with pytest.raises(pytest.skip.Exception, match="turns all of these ports off"):
        await basics.test_direct_access(
            make_config(**data), defaults, start_app, Mock(), ssl=False
        )
    start_app.assert_not_awaited()


@pytest.mark.parametrize(
    ("data", "ssl", "arguments"),
    [
        (
            {"ports": {"80/tcp": None, "81/tcp": 18000, "18001/tcp": None}},
            False,
            {"ports": {"80/tcp": 18003, "18001/tcp": 18004}, "options": {}},
        ),
        (
            {"ports": {"80/tcp": 80}, "options": {"ssl": False}},
            True,
            {"ports": {}, "options": {"ssl": True}},
        ),
        (
            {"ports": {"80/tcp": 80}, "host_network": True},
            False,
            {"ports": {}, "options": {}},
        ),
    ],
)
async def test_turns_ports_and_ssl_on(
    monkeypatch: pytest.MonkeyPatch,
    data: dict[str, Any],
    arguments: dict[str, Any],
    *,
    ssl: bool,
) -> None:
    """What is off by default is easy to miss when it breaks."""
    check = AsyncMock()
    monkeypatch.setattr(basics, "check_direct_access", check)
    if "options" in data:
        data = {**data, "schema": {"ssl": "bool"}}
    start_app, supervisor = AsyncMock(), Mock()
    defaults: AppDefaults = {"ports": {"80/tcp": 18002}}
    await basics.test_direct_access(
        make_config(**data), defaults, start_app, supervisor, ssl=ssl
    )
    start_app.assert_awaited_once_with(**arguments)
    app = start_app.return_value
    app.wait_until_ready.assert_awaited_once_with()
    check.assert_awaited_once_with(supervisor, app)
