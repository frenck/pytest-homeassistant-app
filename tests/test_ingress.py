"""Tests for Ingress of the simulated Supervisor."""

from __future__ import annotations

import asyncio
import gzip
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict

from pytest_homeassistant_app import Client
from pytest_homeassistant_app.simulated import ingress as ingress_module
from pytest_homeassistant_app.simulated.state import OWNER_SESSION

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from builders import Server

ENTRY = "/api/hassio_ingress/token"
LOGGED_IN = {"Cookie": f"ingress_session={OWNER_SESSION}"}

# For something in parts, so that the one who sends it knows when to send the rest
ARRIVED: web.AppKey[asyncio.Event] = web.AppKey("arrived", asyncio.Event)


async def echo(request: web.Request) -> web.StreamResponse:
    """Tell what arrived."""
    answer = {
        "path": request.raw_path,
        "headers": dict(request.headers),
        "twice": request.headers.getall("X-Twice", []),
        "body": await request.text(),
    }
    return web.json_response(answer, status=418, headers={"X-App": "example"})


async def talk(request: web.Request) -> web.StreamResponse:
    """Send back what a WebSocket gets."""
    websocket = web.WebSocketResponse(protocols=["two"], max_msg_size=0)
    await websocket.prepare(request)
    async for message in websocket:
        if message.data == "stop":
            break
        if message.data == "ping":
            await websocket.ping(b"From the app")
            continue
        if message.type is aiohttp.WSMsgType.TEXT:
            await websocket.send_str(message.data)
        else:
            await websocket.send_bytes(message.data)
    return websocket


async def give_cookies(_: web.Request) -> web.StreamResponse:
    """Send the same header twice."""
    response = web.Response(text="Cookies")
    response.headers.add("Set-Cookie", "one=1")
    response.headers.add("Set-Cookie", "two=2")
    return response


async def stream(request: web.Request) -> web.StreamResponse:
    """Send something, and the rest once that has arrived."""
    response = web.StreamResponse()
    await response.prepare(request)
    await response.write(b"first")
    if "broken" in request.query:
        assert request.transport
        request.transport.abort()
        return response
    async with asyncio.timeout(5):
        await request.app[ARRIVED].wait()
    await response.write(b"second")
    return response


async def take(request: web.Request) -> web.StreamResponse:
    """Take something in parts, and tell when the first one is there."""
    first = await request.content.readany()
    request.app[ARRIVED].set()
    return web.json_response([first.decode(), (await request.content.read()).decode()])


async def give(request: web.Request) -> web.StreamResponse:
    """Send an amount of one letter, as a kind."""
    return web.Response(
        body=b"a" * int(request.query["size"]),
        content_type=request.query["kind"],
    )


async def give_nothing(_: web.Request) -> web.StreamResponse:
    """Send an answer without anything in it."""
    return web.Response(status=204)


async def give_kind(_: web.Request) -> web.StreamResponse:
    """Only tell what kind of answer it would be."""
    return web.Response(content_type="a/b")


@pytest.fixture
def arrived() -> asyncio.Event:
    """Provide what tells that one side has the first part."""
    return asyncio.Event()


@pytest_asyncio.fixture
async def ingress(server: Server, arrived: asyncio.Event) -> AsyncIterator[Client]:
    """Provide an app behind Ingress."""
    app = web.Application(client_max_size=0)
    app[ARRIVED] = arrived
    app.add_routes(
        [
            web.get("/websocket", talk),
            web.get("/cookies", give_cookies),
            web.get("/stream", stream),
            web.post("/take", take),
            web.get("/give", give),
            web.get("/empty", give_nothing),
            web.head("/head", give_kind),
            web.route("*", "/{path:.*}", echo),
        ]
    )
    async with TestServer(app) as backend:
        await server.control(
            app={
                "ingress_token": "token",
                "ingress_port": backend.port,
                "ip_address": "127.0.0.1",
            }
        )
        yield Client(f"{server.front.url}{ENTRY}", headers=LOGGED_IN)


async def test_passes_everything_on(ingress: Client) -> None:
    """The path, headers and body arrive like Home Assistant sends them."""
    headers = {"X-Forwarded-For": "1.2.3.4", "X-Remote-User-Name": "fake"}
    response = await ingress.post("/a%20b?c=d", data="Hello", headers=headers)
    assert response.status == 418
    assert response.headers["X-App"] == "example"
    answer = response.json()
    assert answer["path"] == "/a%20b?c=d"
    assert answer["body"] == "Hello"
    headers = answer["headers"]
    # Home Assistant adds who asked, and the Supervisor adds Home Assistant
    assert headers["X-Forwarded-For"] == "1.2.3.4, 127.0.0.1, 127.0.32.1"
    assert headers["X-Forwarded-Prefix"] == ENTRY
    assert headers["X-Ingress-Path"] == ENTRY
    assert headers["X-Hass-Source"] == "core.ingress"
    assert headers["X-Remote-User-Name"] == "me"


async def test_decodes_the_path(ingress: Client) -> None:
    """The Supervisor does not write it again like it was, which surprises apps."""
    for asked, received in (("/a%2Fb%2520c", "/a/b%20c"), ("/a%252Fb", "/a%2Fb")):
        response = await ingress.get(asked)
        assert response.json()["path"] == received


async def test_needs_a_session(ingress: Client, server: Server) -> None:
    """Only a user that is logged in can use this."""
    stranger = Client(ingress.url)
    assert (await stranger.get("/")).status == 401
    response = await server.front.get("/api/hassio_ingress/other/", headers=LOGGED_IN)
    assert response.status == 503


@pytest.mark.parametrize(("panel_admin", "status"), [(True, 403), (False, 418)])
async def test_can_be_for_admins(
    ingress: Client, server: Server, status: int, *, panel_admin: bool
) -> None:
    """Other users only get in if the app wants that."""
    await server.change_app(panel_admin=panel_admin)
    user = {"id": "1", "name": "Kid", "username": "kid", "groups": ["system-users"]}
    await server.control(sessions={"kid": user})
    response = await ingress.get("/", headers={"Cookie": "ingress_session=kid"})
    assert response.status == status
    if status == 418:
        assert response.json()["headers"]["X-Remote-User-Display-Name"] == "Kid"


async def test_stays_inside(server: Server) -> None:
    """A path can't go to something else of the Supervisor."""
    session = aiohttp.ClientSession()
    async with session:
        url = aiohttp.client.URL(
            f"{server.front.url}{ENTRY}/%2e%2e/%2e%2e/info", encoded=True
        )
        async with session.get(url) as response:
            assert response.status in (400, 401)


@pytest.mark.parametrize(
    ("method", "streams", "status"),
    [("PUT", True, 413), ("POST", False, 413), ("POST", True, 418)],
)
async def test_limits_uploads(
    ingress: Client, server: Server, method: str, status: int, *, streams: bool
) -> None:
    """Only an app with `ingress_stream` gets a file that is large."""
    await server.change_app(ingress_stream=streams)
    size = 16 * 1024**2 + 1
    response = await ingress.request(method, "/", data=b"a" * size)
    assert response.status == status


async def test_keeps_headers_with_the_same_name(ingress: Client) -> None:
    """An app can set more than one cookie."""
    response = await ingress.get("/cookies")
    assert response.headers.getall("Set-Cookie") == ["one=1", "two=2"]


async def test_passes_headers_with_the_same_name_on(ingress: Client) -> None:
    """The browser can send one twice as well."""
    headers = CIMultiDict([("X-Twice", "one"), ("X-Twice", "two"), *LOGGED_IN.items()])
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"{ingress.url}/", headers=headers) as response,
    ):
        assert (await response.json())["twice"] == ["one", "two"]


async def test_has_empty_answers(ingress: Client) -> None:
    """There is no kind for nothing, unless the app says so."""
    response = await ingress.get("/empty")
    assert response.status == 204
    assert "Content-Type" not in response.headers
    response = await ingress.request("HEAD", "/head")
    assert response.headers["Content-Type"] == "a/b"


@pytest.mark.parametrize(
    ("kind", "size", "compressed"),
    [
        ("text/css", 1000, True),
        ("text/css", 100, False),
        ("application/json", 1000, True),
        ("application/zip", 1000, False),
        ("image/svg+xml", 1000, True),
        ("image/png", 1000, False),
        ("video/mp4", 1000, False),
        ("text/event-stream", 1000, False),
        ("text/css", ingress_module.MAX_COMPLETE_SIZE + 1, True),
        ("image/png", ingress_module.MAX_COMPLETE_SIZE + 1, False),
    ],
)
async def test_compresses_answers(
    ingress: Client, kind: str, size: int, *, compressed: bool
) -> None:
    """Home Assistant does that for the browser."""
    path = f"/give?size={size}&kind={kind.replace('+', '%2B')}"
    async with (
        aiohttp.ClientSession(auto_decompress=False) as session,
        session.get(
            f"{ingress.url}{path}", headers={**LOGGED_IN, "Accept-Encoding": "gzip"}
        ) as response,
    ):
        assert ("Content-Encoding" in response.headers) == compressed
        body = await response.read()
    assert (gzip.decompress(body) if compressed else body) == b"a" * size


@pytest.mark.parametrize(("more", "buffering"), [(-1, None), (0, "no"), (1, "no")])
async def test_streams_what_is_large(
    ingress: Client, more: int, buffering: str | None
) -> None:
    """The Supervisor tells others not to wait for the end of it then."""
    size = ingress_module.MAX_COMPLETE_SIZE + more
    response = await ingress.get(f"/give?size={size}&kind=image/png")
    assert len(response.body) == size
    assert response.headers.get("X-Accel-Buffering") == buffering


async def test_passes_uploads_on(
    ingress: Client, server: Server, arrived: asyncio.Event
) -> None:
    """An app with `ingress_stream` gets the start before the rest is sent."""
    await server.change_app(ingress_stream=True)

    async def send() -> AsyncIterator[bytes]:
        yield b"first"
        async with asyncio.timeout(4):
            await arrived.wait()
        yield b"second"

    response = await ingress.post("/take", data=send())
    assert response.json() == ["first", "second"]


async def test_passes_streams_on(ingress: Client, arrived: asyncio.Event) -> None:
    """What the app sends arrives right away, also if there is more to come."""
    async with ingress.stream("GET", "/stream") as response:
        async with asyncio.timeout(4):
            assert await response.content.readany() == b"first"
        arrived.set()
        assert await response.content.read() == b"second"


async def test_ends_with_the_app(ingress: Client) -> None:
    """The browser has a part already, so there can't be another answer."""
    async with ingress.stream("GET", "/stream?broken") as response:
        assert response.status == 200
        assert await response.content.read() in (b"first", b"")


async def test_connects_websockets(ingress: Client) -> None:
    """Messages go both ways, with the protocol the app chose."""
    async with ingress.websocket("/websocket?a=b", protocols=["two"]) as client:
        assert client.protocol == "two"
        await client.send_str("Hello")
        assert await client.receive_str(timeout=5) == "Hello"
        await client.send_bytes(b"Hello")
        assert await client.receive_bytes(timeout=5) == b"Hello"
        await client.send_str("stop")
        assert (await client.receive(timeout=5)).type is aiohttp.WSMsgType.CLOSE


async def test_passes_pings_on(ingress: Client) -> None:
    """It's the other side that answers these, and nobody in between."""
    async with ingress.websocket("/websocket", autoping=False) as client:
        await client.ping(b"Hello")
        answer = await client.receive(timeout=5)
        assert (answer.type, answer.data) == (aiohttp.WSMsgType.PONG, b"Hello")
        await client.send_str("ping")
        answer = await client.receive(timeout=5)
        assert (answer.type, answer.data) == (aiohttp.WSMsgType.PING, b"From the app")


async def test_accepts_large_messages(ingress: Client) -> None:
    """These can be up to 16 MB."""
    text = "a" * (5 * 1024**2)
    async with ingress.websocket("/websocket", max_msg_size=0) as client:
        await client.send_str(text)
        assert await client.receive_str(timeout=10) == text


async def test_closes_for_messages_that_are_too_large(
    ingress: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection ends, as the real one can't take these either."""
    monkeypatch.setattr(ingress_module, "MAX_MESSAGE_SIZE", 1000)
    async with ingress.websocket("/websocket") as client:
        await client.send_str("a" * 2000)
        message = await client.receive(timeout=5)
        assert message.type is aiohttp.WSMsgType.CLOSE


async def test_closes_a_websocket_that_is_refused(ingress: Client) -> None:
    """It's accepted before anyone asks the app, so that is all that it can do."""
    async with ingress.websocket("/no-websocket") as client:
        message = await client.receive(timeout=5)
        assert message.type is aiohttp.WSMsgType.CLOSE


async def test_survives_a_client_that_is_gone() -> None:
    """There is nobody left to tell that it did not work."""

    class Source:
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._read()

        async def _read(self) -> AsyncIterator[Any]:
            yield aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "Hello", None)

    class Gone:
        async def send_str(self, _: str) -> None:
            raise ConnectionResetError

        send_bytes = ping = pong = send_str

    await ingress_module._forward(Source(), Gone())


async def test_reports_an_app_that_is_gone(ingress: Client, server: Server) -> None:
    """An app that doesn't answer is a bad gateway."""
    await server.change_app(ingress_port=1)
    response = await ingress.get("/")
    assert response.status == 502
    assert response.text == "502: Bad Gateway"
