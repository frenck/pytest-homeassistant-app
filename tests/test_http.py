"""Tests for sending requests to an app."""

from __future__ import annotations

import asyncio
import ssl
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
import trustme
from aiohttp import web
from aiohttp.test_utils import TestServer

from builders import make_response
from pytest_homeassistant_app import Client
from pytest_homeassistant_app.http import MAX_ERRORS, leave_out_default_port

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def handle_request(request: web.Request) -> web.Response:
    """Tell what the request was."""
    return web.json_response(
        {
            "method": request.method,
            "body": await request.text(),
            "login": request.headers.get("Authorization"),
            "source": request.headers.get("X-Source"),
        },
        status=int(request.query.get("status", "200")),
    )


async def handle_login(request: web.Request) -> web.Response:
    """Let someone in who has the cookie, which a login form gives."""
    if request.method == "POST":
        response = web.Response(text="Welcome")
        response.set_cookie("session", (await request.post())["name"])
        return response
    return web.Response(text=request.cookies.get("session", "Who are you?"))


async def handle_events(request: web.Request) -> web.StreamResponse:
    """Send something, and never finish."""
    response = web.StreamResponse()
    await response.prepare(request)
    await response.write(b"first\n")
    await asyncio.sleep(1)
    return response


async def handle_websocket(request: web.Request) -> web.WebSocketResponse:
    """Tell who connected."""
    websocket = web.WebSocketResponse()
    await websocket.prepare(request)
    await websocket.send_str(request.headers["Authorization"])
    return websocket


@pytest_asyncio.fixture
async def client() -> AsyncIterator[Client]:
    """Provide a client for a small web server."""
    app = web.Application()
    app.add_routes(
        [
            web.get("/events", handle_events),
            web.get("/websocket", handle_websocket),
            web.route("*", "/", handle_request),
            web.route("*", "/login", handle_login),
        ]
    )
    async with TestServer(app) as server:
        url = str(server.make_url("")).rstrip("/")
        yield Client(url, headers={"X-Source": "tests"})


async def test_gets_something(client: Client) -> None:
    """The response has everything a test needs."""
    response = await client.get("/")
    assert response.ok
    assert response.status == 200
    assert response.url == f"{client.url}/"
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.json()["method"] == "GET"
    assert response.json()["source"] == "tests"
    assert '"GET"' in response.text


async def test_sends_something(client: Client) -> None:
    """Arguments of aiohttp are passed on."""
    response = await client.post("/", data="Hello", params={"status": "500"})
    assert not response.ok
    assert response.json()["body"] == "Hello"


@pytest.mark.parametrize("method", ["get", "post", "put", "patch", "delete"])
async def test_has_methods(client: Client, method: str) -> None:
    """The common methods have a name."""
    response = await getattr(client, method)("/")
    assert response.json()["method"] == method.upper()


async def test_logs_in(client: Client) -> None:
    """A login is sent the way browsers do."""
    response = await client.get("/", auth=("me", "secret"))
    assert response.json()["login"] == "Basic bWU6c2VjcmV0"


async def test_opens_a_websocket(client: Client) -> None:
    """A WebSocket can have a login as well."""
    async with client.websocket("/websocket", auth=("me", "secret")) as websocket:
        assert await websocket.receive_str(timeout=5) == "Basic bWU6c2VjcmV0"


async def test_fails_without_an_app() -> None:
    """The errors of aiohttp are not hidden."""
    with pytest.raises(OSError, match="Cannot connect"):
        await Client("http://127.0.0.1:1").get("/")


@pytest.mark.parametrize("verify", [True, False])
async def test_can_accept_any_certificate(*, verify: bool) -> None:
    """An app can have a certificate that nobody trusts."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    trustme.CA().issue_cert("localhost").configure_cert(context)
    server = TestServer(web.Application(), scheme="https")
    await server.start_server(ssl=context)
    try:
        client = Client(f"https://localhost:{server.port}", verify=verify)
        if verify:
            with pytest.raises(OSError, match="certificate verify failed"):
                await client.get("/")
        else:
            assert (await client.get("/")).status == 404
    finally:
        await server.close()


async def test_keeps_cookies_in_a_session(client: Client) -> None:
    """Each request is that of someone else, unless the test asks for a session."""
    await client.post("/login", data={"name": "me"})
    assert (await client.get("/login")).text == "Who are you?"

    visitor = client.new_session()
    assert (await visitor.get("/login")).text == "Who are you?"
    await visitor.post("/login", data={"name": "me"})
    assert (await visitor.get("/login")).text == "me"
    assert (await visitor.get("/")).json()["source"] == "tests"
    assert (await client.get("/login")).text == "Who are you?"


async def test_starts_a_session_with_cookies(client: Client) -> None:
    """These can be from a browser that is logged in."""
    visitor = client.new_session({"session": "someone"})
    assert (await visitor.get("/login")).text == "someone"


async def test_reads_a_stream(client: Client) -> None:
    """A response that never ends can still be read by the test."""
    async with client.stream("GET", "/events") as response:
        assert await response.content.readline() == b"first\n"


async def test_remembers_server_errors(client: Client) -> None:
    """The report of a failed test has the last one of each address."""
    for status in (404, 500, 502):
        await client.get(f"/?status={status}")
    await client.get("/?status=500", headers={"X-Source": "last"})
    assert [error.status for error in client.errors.values()] == [502, 500]
    assert client.errors[f"{client.url}/?status=500"].json()["source"] == "last"


async def test_keeps_the_last_server_errors(client: Client) -> None:
    """One that comes back is a new one, and very old ones are not of interest."""
    for number in (*range(MAX_ERRORS), 0, "new"):
        await client.get(f"/?status=500&number={number}")
    found = [url.rpartition("=")[2] for url in client.errors]
    assert found == ["2", "3", "4", "0", "new"]


PAGE = b"""
<html><head><title>Oops</title><style>p {color: red}</style></head>
<body><script>let a = "<p>";</script><p>It  is\n<b>broken</b></p></body></html>
"""


@pytest.mark.parametrize(
    ("kind", "body", "text"),
    [
        ("text/html", PAGE, "It is broken"),
        ("text/html", b"<script>start()</script>", "<script>start()</script>"),
        ("application/json", b'{"a": "<p>"}\n', '{"a": "<p>"}'),
    ],
)
def test_finds_what_people_see(kind: str, body: bytes, text: str) -> None:
    """The HTML around an error is not what someone wants to read."""
    assert make_response(500, body, kind).visible_text == text


def test_describes_a_response() -> None:
    """It's short, and tells if there is more."""
    assert make_response(404).describe() == "http://app/ gave 404: nothing"
    long = make_response(500, b"x" * 600)
    assert long.describe() == (
        f"http://app/ gave 500: {'x' * 500}... (600 bytes in total)"
    )
    assert repr(long) == "<Response 500 of http://app/, 600 bytes>"


@pytest.mark.parametrize(
    ("url", "root", "start"),
    [
        ("http://app:80/admin", "http://app", "/"),
        ("http://app/admin", "http://app", "/"),
        ("http://app:81/admin?x=1", "http://app:81", "/admin?x=1"),
        ("https://app:80/", "https://app:80", "/"),
        ("https://app:443/", "https://app", "/"),
    ],
)
def test_follows_the_app_to_another_port(url: str, root: str, start: str) -> None:
    """Its other ports are a part of the app as well."""
    client = Client("http://app:80").follow(url)
    assert client
    assert (client.root, client.url, client.start) == (root, root, start)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://app:80/x?y=:80", "http://app/x?y=:80"),
        ("https://app:443", "https://app"),
        ("http://app:8080/", "http://app:8080/"),
        ("http://app:443/", "http://app:443/"),
        ("http://[::1]:80/", "http://[::1]/"),
        ("http://[fe80::80]/", "http://[fe80::80]/"),
        ("data:image/png;base64,AAAA", "data:image/png;base64,AAAA"),
    ],
)
def test_leaves_out_the_default_port(url: str, expected: str) -> None:
    """The address of a response doesn't have it, and it's the same place."""
    assert leave_out_default_port(url) == expected


def test_finds_complete_addresses() -> None:
    """A page can have these, with the port or without it."""
    client = Client("http://app:80")
    for path in ("/x", "http://app/x", "http://app:80/x"):
        assert client._find_url(path) == "http://app/x"
    assert (
        client._find_url("/go?to=http://app:80/") == "http://app/go?to=http://app:80/"
    )


def test_keeps_its_headers_to_itself() -> None:
    """They can have a login, and a browser doesn't send that to another port either."""
    client = Client("http://app:80", headers={"authorization": "Bearer secret"})
    same, other = client.follow("http://app:80/x"), client.follow("http://app:81/x")
    assert same
    assert other
    assert same.headers
    assert not other.headers
    assert client.headers


def test_does_not_follow_to_another_host() -> None:
    """That is not the app anymore."""
    assert Client("http://app").follow("http://example.com/") is None
