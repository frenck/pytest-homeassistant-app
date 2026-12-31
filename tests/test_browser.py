"""Tests for a browser that has problems. The example app has those where it works."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from playwright import async_api

from pytest_homeassistant_app import Client, browser
from pytest_homeassistant_app.browser import (
    Browser,
    take_screenshots,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def supervisor() -> Mock:
    """Provide a Docker that can start a container."""
    docker = AsyncMock(docker_host=None)
    container = docker.containers.create.return_value
    ports = {"9222/tcp": [{"HostPort": "1234"}]}
    container.show.return_value = {"NetworkSettings": {"Ports": ports}}
    return Mock(docker=docker, network_name="example")


@pytest.fixture
def playwright(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide a Playwright that doesn't do anything."""
    instance = AsyncMock()
    start = AsyncMock(return_value=instance)
    monkeypatch.setattr(async_api, "async_playwright", lambda: Mock(start=start))
    monkeypatch.setattr(browser, "START_INTERVAL", 0.01)
    return instance


async def test_needs_playwright(
    supervisor: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It's optional, and closing works without having started anything."""
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    instance = Browser(supervisor)
    with pytest.raises(pytest.skip.Exception, match=r"app\[browser\]"):
        await instance.start()
    await instance.close()


async def test_waits_for_the_browser(supervisor: Mock, playwright: AsyncMock) -> None:
    """It takes a moment before it can be used."""
    connect = playwright.chromium.connect_over_cdp
    connect.side_effect = [async_api.Error("Refused"), AsyncMock()]
    instance = Browser(supervisor)
    await instance.start()
    connect.assert_awaited_with("http://localhost:1234")
    await instance.close()
    container = supervisor.docker.containers.create.return_value
    container.delete.assert_awaited_once_with(force=True, v=True)


async def test_removes_a_browser_that_does_not_close(
    supervisor: Mock, playwright: AsyncMock
) -> None:
    """Its container does not stay behind."""
    connected = playwright.chromium.connect_over_cdp.return_value
    connected.close.side_effect = async_api.Error("Crashed")
    instance = Browser(supervisor)
    await instance.start()
    with pytest.raises(async_api.Error, match="Crashed"):
        await instance.close()
    playwright.stop.assert_awaited_once_with()
    container = supervisor.docker.containers.create.return_value
    container.delete.assert_awaited_once_with(force=True, v=True)


async def test_does_not_wait_forever(
    supervisor: Mock, playwright: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It's reported if it doesn't start."""
    monkeypatch.setattr(browser, "START_TIMEOUT", 0)
    playwright.chromium.connect_over_cdp.side_effect = async_api.Error("Refused")
    with pytest.raises(RuntimeError, match="browser did not start"):
        await Browser(supervisor).start()


class FakePage:
    """A page on which things happen while it loads, a bit different each time."""

    url = "http://localhost/"

    def __init__(self, *loads: list[tuple[str, Any]]) -> None:
        """Remember the events, for each time that it's loaded."""
        self._loads = iter(loads)
        self._handlers: dict[str, Any] = {}
        self.on = self._handlers.__setitem__
        self.wait_for_load_state = AsyncMock()

    async def goto(self, _url: str, **_: Any) -> None:
        """Let the next events happen."""
        for name, event in next(self._loads):
            self._handlers[name](event)


def respond(
    status: int, kind: str = "document", url: str = "http://localhost/api"
) -> tuple[str, Any]:
    """Return the event for an answer to something that a page asked for."""
    request = Mock(resource_type=kind)
    return "response", Mock(url=url, status=status, request=request)


def fail_request(failure: str, url: str = "http://localhost/api") -> tuple[str, Any]:
    """Return the event for something that a page got no answer to."""
    return "requestfailed", Mock(url=url, failure=failure)


async def open_page(supervisor: Mock, page: Any, *, check: bool = True) -> None:
    """Open a page of an app that has a path of its own, like with Ingress."""
    client = Client("http://localhost/app")
    await Browser(supervisor).open(page, client, "/", check=check)


@pytest.mark.parametrize(
    "event",
    [
        respond(200, "fetch"),
        # A script finds out that nobody is logged in, or that something isn't supported
        respond(401, "xhr"),
        respond(501, "fetch"),
        # The page itself did that, like when it closes a stream
        fail_request("net::ERR_ABORTED"),
        # Other sites are not up to the app, and not everyone has internet
        respond(500, "image", "https://example.com/"),
        fail_request("net::ERR_FAILED", "https://example.com/"),
    ],
)
async def test_accepts_what_is_normal(supervisor: Mock, event: Any) -> None:
    """None of these are something that a user would notice."""
    await open_page(supervisor, FakePage([event]))


@pytest.mark.parametrize(
    ("event", "message"),
    [
        (respond(404, "xhr"), "/api gave 404"),
        (respond(500, "fetch"), "/api gave 500"),
        (respond(401, "script"), "/api gave 401"),
        (fail_request("net::ERR_FAILED"), "/api failed: net::ERR_FAILED"),
        (
            ("pageerror", Mock(stack="K: Oops\n    at a.js:1")),
            "error in a script:\n  K: Oops\n  at a.js:1",
        ),
        (("pageerror", Mock(stack="", message="Oops")), "error in a script:\n  Oops"),
    ],
)
async def test_tells_what_is_broken(supervisor: Mock, event: Any, message: str) -> None:
    """The app has to answer everything that its pages ask for."""
    with pytest.raises(pytest.fail.Exception, match=message):
        await open_page(supervisor, FakePage([event]))
    await open_page(supervisor, FakePage([event]), check=False)


@pytest.mark.usefixtures("playwright")
async def test_waits_for_the_rest_of_an_app(
    supervisor: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its web server can be there earlier, but not for long."""
    await open_page(supervisor, FakePage([respond(502)], [respond(200)]))
    monkeypatch.setattr(browser, "START_TIMEOUT", 0)
    with pytest.raises(pytest.fail.Exception, match="/api gave 502"):
        await open_page(supervisor, FakePage([respond(502)]))


async def test_tells_if_a_page_does_not_finish(
    supervisor: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that never loads is not a page that works."""
    monkeypatch.setattr(browser, "START_TIMEOUT", 0.01)
    page = FakePage()
    page.goto = lambda *_, **__: asyncio.Event().wait()
    with pytest.raises(pytest.fail.Exception, match="did not finish loading"):
        await open_page(supervisor, page)


async def test_takes_screenshots(tmp_path: Path) -> None:
    """Every page that is still there can be seen after a failure."""
    page: Any = AsyncMock(url="http://localhost/")
    gone: Any = AsyncMock(url="http://localhost/")
    gone.screenshot.side_effect = async_api.Error("Closed")
    found = await take_screenshots([gone, page], tmp_path)
    title = "Screenshot of http://localhost/"
    assert found == [(title, str(tmp_path / "page-2.png"))]
