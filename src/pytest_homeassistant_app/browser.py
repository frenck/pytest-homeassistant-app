"""Open an app in a real browser, which runs in a container."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import pytest

from .docker import delete_container, find_host, pull_image
from .helpers import poll, run_all

if TYPE_CHECKING:
    from pathlib import Path

    from aiodocker.containers import DockerContainer
    from playwright.async_api import Browser as PlaywrightBrowser
    from playwright.async_api import (
        BrowserContext,
        Error,
        Page,
        Playwright,
        Request,
        Response,
    )

    from .http import Client
    from .supervisor import Supervisor

# Chromium without a screen, which is a lot smaller than a complete browser
IMAGE = "chromedp/headless-shell:160.0.8195.45"
PORT = 9222
# What a web server answers as long as the rest of the app isn't there yet
STARTING = ("gave 502", "gave 503", "gave 504")
# For how many seconds the browser and an app can be starting
PATIENCE = 60
# For how many seconds the browser, or a part of the app, can be starting, and how long to
# wait between looking at that
START_TIMEOUT = 60
START_INTERVAL = 0.5


@dataclass(frozen=True)
class PageProblem:
    """Something on a page that doesn't work."""

    text: str
    # The web server is there, but what is behind it isn't, so it may still be starting
    is_starting: bool = False


class OpenPage(Protocol):
    """Open a page in a browser."""

    async def __call__(
        self,
        client: Client,
        path: str | None = None,
        *,
        auth: tuple[str, str] | None = None,
        check: bool = True,
    ) -> Page:
        """Open a page of the app, and wait until it's loaded.

        Without a path, that is the page that users get first.

        The test fails if something on the page doesn't work: a script with an error, or
        something that can't be loaded. Turn that off if this is how it should be.
        """


class Browser:
    """A browser, that all tests share."""

    def __init__(self, supervisor: Supervisor) -> None:
        """Remember which network the apps are on."""
        self._supervisor = supervisor
        self._browser: PlaywrightBrowser | None = None
        self._container: DockerContainer | None = None
        self._playwright: Playwright | None = None

    async def start(self) -> None:
        """Start the browser, and connect to it."""
        try:
            # It's big, so only those who want this have to install it
            from playwright.async_api import async_playwright  # noqa: PLC0415
        except ImportError:
            pytest.skip("A browser needs pytest-homeassistant-app[browser]")

        docker = self._supervisor.docker
        await pull_image(docker, IMAGE)
        exposed = f"{PORT}/tcp"
        network = self._supervisor.network_name
        self._container = await docker.containers.create(
            {
                "Image": IMAGE,
                "ExposedPorts": {exposed: {}},
                "HostConfig": {
                    "NetworkMode": network,
                    "PortBindings": {exposed: [{"HostPort": ""}]},
                    "ShmSize": 512 * 1024**2,
                },
            }
        )
        await self._container.start()
        ports = (await self._container.show())["NetworkSettings"]["Ports"]
        url = f"http://{find_host(docker)}:{ports[exposed][0]['HostPort']}"
        self._playwright = await async_playwright().start()
        chromium = self._playwright.chromium

        async def connect() -> PlaywrightBrowser | None:
            with contextlib.suppress(Exception):
                return await chromium.connect_over_cdp(url)
            return None

        self._browser = await poll(
            connect, timeout=START_TIMEOUT, interval=START_INTERVAL
        )
        if not self._browser:
            msg = "The browser did not start"
            raise RuntimeError(msg)

    async def close(self) -> None:
        """Stop the browser."""
        await run_all(
            *([self._browser.close] if self._browser else []),
            *([self._playwright.stop] if self._playwright else []),
            *([partial(delete_container, self._container)] if self._container else []),
        )

    async def new_page(self, client: Client, auth: tuple[str, str] | None) -> Page:
        """Return an empty page for a new visitor, who has the login of a client."""
        assert self._browser  # noqa: S101
        headers = dict(client.headers)
        cookies = headers.pop("Cookie", "")
        options: dict[str, Any] = {"extra_http_headers": headers}
        if auth:
            options["http_credentials"] = {"username": auth[0], "password": auth[1]}
        context: BrowserContext = await self._browser.new_context(
            ignore_https_errors=True, **options
        )
        for cookie in filter(None, cookies.split("; ")):
            name, _, value = cookie.partition("=")
            await context.add_cookies(
                [{"name": name, "value": value, "url": _find_address(client)}]
            )
        return await context.new_page()

    async def open(
        self, page: Page, client: Client, path: str | None, *, check: bool
    ) -> None:
        """Open the app in a page, and fail the test if something in there is broken."""
        address = _find_address(client)
        path = client.start if path is None else path
        problems: list[PageProblem] = []
        page.on("pageerror", lambda error: problems.append(_describe_error(error)))
        page.on(
            "requestfailed", lambda request: _check_request(request, address, problems)
        )
        page.on(
            "response", lambda response: _check_response(response, address, problems)
        )

        async def load() -> bool:
            """Load the page, and tell if that was not too early."""
            problems.clear()
            await page.goto(f"{address}{path}", wait_until="load")
            # Something that never stops loading, like a stream, is fine
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("networkidle", timeout=10_000)
            return not (check and any(problem.is_starting for problem in problems))

        loaded = await poll(load, timeout=START_TIMEOUT, interval=START_INTERVAL)
        if not loaded and not problems:
            problems.append(PageProblem("It did not finish loading"))
        if check and problems:
            pytest.fail(
                f"Not everything on {page.url} works:\n"
                + "\n".join(problem.text for problem in problems),
                pytrace=False,
            )


def _find_address(client: Client) -> str:
    """Return the address of an app for the browser, which can be on another network."""
    return client.browser_url or client.url


def _is_for_app(url: str, address: str) -> bool:
    """Tell if a request goes to the app. It's not responsible for other sites."""
    return urlsplit(url)[:2] == urlsplit(address)[:2]


def _describe_error(error: Error) -> PageProblem:
    """Return what went wrong in a script, and the first places that it came from."""
    lines = (error.stack or error.message).splitlines()[:4]
    text = "\n".join(
        ["An error in a script:", *(f"  {line.strip()}" for line in lines)]
    )
    return PageProblem(text)


def _check_request(request: Request, address: str, problems: list[PageProblem]) -> None:
    """Remember a request without an answer, unless the page itself canceled it."""
    if _is_for_app(request.url, address) and request.failure != "net::ERR_ABORTED":
        problems.append(PageProblem(f"{request.url} failed: {request.failure}"))


def _check_response(
    response: Response, address: str, problems: list[PageProblem]
) -> None:
    """Remember an answer of the app that is an error.

    Scripts use 401 to find out that nobody is logged in, and 501 that something is not
    supported. So these are fine if a script asked for it.
    """
    status = response.status
    by_script = response.request.resource_type in ("fetch", "xhr")
    if (
        _is_for_app(response.url, address)
        and status >= 400
        and not (by_script and status in (401, 501))
    ):
        problems.append(
            PageProblem(
                f"{response.url} gave {status}", is_starting=status in (502, 503, 504)
            )
        )


async def take_screenshots(pages: list[Page], folder: Path) -> list[tuple[str, str]]:
    """Save what pages look like, and return where that is."""
    found = []
    for number, page in enumerate(pages, 1):
        path = folder / f"page-{number}.png"
        with contextlib.suppress(Exception):
            await page.screenshot(path=path, full_page=True)
            found.append((f"Screenshot of {page.url}", str(path)))
    return found
