"""Tests for checking everything that a page needs."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer

from pytest_homeassistant_app import Client, check_page

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

FILES = {
    "/": ("text/html", "<title>Home</title><img src=logo.png>"),
    "/locked/": ("text/html", "<script src='script.js'></script>"),
    "/locked/script.js": ("text/javascript", ""),
    "/logo.png": ("image/png", ""),
    "/more.css": ("text/css", ".unused { background: url( 'gone.png' ) }"),
    "/script.js": ("text/javascript", ""),
    "/style.css": ("text/css", '@import "more.css"; @import url(more.css) print;'),
    "/broken.css": ("text/css", "@import url('gone.css');"),
    "/sub/": ("text/html", "<base href='../'><script src='script.js'></script>"),
    # Something that a single page application has for everything
    "/fallback.js": ("text/html", "<title>Home</title>"),
}


@pytest_asyncio.fixture
async def client() -> AsyncIterator[Client]:
    """Provide an app that has its pages below a path, like with Ingress."""

    async def handle(request: web.Request) -> web.Response:
        path = f"/{request.match_info['path']}"
        if path == "/page":
            text = request.query["html"]
            return web.Response(text=text, content_type="text/html")
        if path == "/disconnect.js":
            assert request.transport
            request.transport.close()
        if path == "/member/":
            response = web.Response(
                text="<script src='member.js'></script>", content_type="text/html"
            )
            response.set_cookie("member", "yes")
            return response
        if path == "/member/member.js" and "member" in request.cookies:
            return web.Response(content_type="text/javascript")
        if path == "/private/":
            if request.cookies.get("user") != "me":
                raise web.HTTPForbidden
            return web.Response(text="Private", content_type="text/html")
        login = request.headers.get("Authorization")
        if path.startswith("/locked") and login != encode_basic_auth("me", "secret"):
            raise web.HTTPUnauthorized
        if path == "/leave":
            raise web.HTTPFound("/login")
        if path == "/camera":
            stream = web.StreamResponse(headers={"Content-Type": "image/jpeg"})
            await stream.prepare(request)
            await asyncio.sleep(1)
            return stream
        if path not in FILES:
            raise web.HTTPNotFound
        content_type, text = FILES[path]
        return web.Response(text=text, content_type=content_type)

    async def handle_others(_: web.Request) -> web.Response:
        return web.Response(text="Log in", content_type="text/html")

    app = web.Application()
    app.router.add_get("/login", handle_others)
    app.router.add_get("/ingress/token/{path:.*}", handle)
    async with TestServer(app) as server:
        yield Client(str(server.make_url("/ingress/token")), is_ingress=True)


@pytest.mark.parametrize("path", ["/", "/sub/"])
async def test_accepts_a_page(client: Client, path: str) -> None:
    """Addresses are relative to the page, unless it tells to use another one."""
    assert (await check_page(client, path)).ok


@pytest.mark.parametrize(
    "html",
    [
        "<link rel='stylesheet' href='style.css'><link rel='icon'>",
        "<script src='script.js?v=1'></script><script>inline()</script>",
        "<script src='https://example.com/other.js'></script>",
        "<img src='data:image/png;base64,AAAA'>",
        "<a href='/elsewhere'>This is not loaded</a><link rel='next' href='gone'>",
    ],
)
async def test_accepts_what_can_be_loaded(client: Client, html: str) -> None:
    """Files of the app have to be there, and those of others are ignored."""
    await check_page(client, f"/page?html={html}")


@pytest.mark.parametrize(
    ("html", "problem"),
    [
        ("<script src='gone.js'></script>", "gone.js gave 404"),
        ("<script src='/script.js'></script>", "script.js is not a part of the app"),
        ("<script src='fallback.js'></script>", "fallback.js is a page, not a file"),
        ("<script src='disconnect.js'></script>", "disconnect.js does not load"),
        ("<link rel='preload stylesheet' href='broken.css'>", "gone.css gave 404"),
        ("<img src='leave'>", "leave goes to .*/login, which is not a part of the app"),
        ("<base href='/'><img src='logo.png'>", "logo.png is not a part of the app"),
    ],
)
async def test_tells_what_does_not_load(
    client: Client, html: str, problem: str
) -> None:
    """These are the mistakes that break an app with Ingress."""
    with pytest.raises(pytest.fail.Exception, match=problem):
        await check_page(client, f"/page?html={html}")


async def test_accepts_all_of_a_port(client: Client) -> None:
    """Without Ingress, the web interface can use everything of the app."""
    port = Client(f"{client.url}/sub")
    html = "<script src='/ingress/token/script.js'></script>"
    await check_page(port, f"/../page?html={html}")


async def test_needs_a_page(client: Client) -> None:
    """The page itself has to open too."""
    with pytest.raises(pytest.fail.Exception, match="gone gave 404"):
        await check_page(client, "/gone")


async def test_needs_a_page_of_the_app(client: Client) -> None:
    """A redirect that loses the path of Ingress gives a page of Home Assistant."""
    with pytest.raises(pytest.fail.Exception, match="/login, which is not a part"):
        await check_page(client, "/leave")


async def test_stays_logged_in(client: Client) -> None:
    """A visitor that the app knows is still that visitor."""
    visitor = client.new_session({"user": "me"})
    assert (await check_page(visitor, "/private/")).text == "Private"


async def test_keeps_the_cookies_of_a_page(client: Client) -> None:
    """The files of a page can need what it has put in a cookie."""
    await check_page(client, "/member/")


async def test_does_not_wait_for_a_camera(client: Client) -> None:
    """A video that never ends is fine, as long as it starts."""
    start = time.monotonic()
    await check_page(client, "/page?html=<img src='camera'>")
    assert time.monotonic() - start < 0.9


async def test_opens_the_first_page(client: Client) -> None:
    """Without a path, it's the page that users get."""
    client.start = "/sub/"
    assert (await check_page(client)).url.endswith("/sub/")


async def test_logs_in_for_the_page_and_its_files(client: Client) -> None:
    """A page behind a login can miss something as well."""
    await check_page(client, "/locked/", auth=("me", "secret"))
    with pytest.raises(pytest.fail.Exception, match="gave 401"):
        await check_page(client, "/locked/")
