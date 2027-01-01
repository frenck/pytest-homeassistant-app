"""Pass requests on to the app with Ingress, in the same two steps as the real one.

Home Assistant gets a request of the browser, and passes it on to the Supervisor. That
checks who it is, and passes it on to the app. Each step changes something: what is in
the headers, how the path is written, and if the answer is compressed.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from aiohttp import ClientError, WSMsgType, hdrs, web
from aiohttp.helpers import must_be_empty_body
from multidict import CIMultiDict
from yarl import URL

from pytest_homeassistant_app.simulated.state import SESSION, STATE, unauthorized

if TYPE_CHECKING:
    from aiohttp import ClientSession

# Where the Supervisor is for Home Assistant, which is the same container here
SUPERVISOR_URL = web.AppKey("supervisor_url", URL)
# How the Supervisor sees Home Assistant, in the network of the app
HOMEASSISTANT = "32.1"
COOKIE = "ingress_session"

MAX_MESSAGE_SIZE = 16 * 1024**2
# Answers that are larger, or don't tell their size, are passed on in parts
MAX_COMPLETE_SIZE = 4_194_000
MIN_COMPRESSED_SIZE = 128

# These are about a connection, and each step has its own
CONNECTION_HEADERS = {
    "content-encoding",
    "content-length",
    "sec-websocket-extensions",
    "sec-websocket-key",
    "sec-websocket-protocol",
    "sec-websocket-version",
    "transfer-encoding",
}
ANSWER_HEADERS = {
    "content-encoding",
    "content-length",
    "content-type",
    "transfer-encoding",
}


async def handle_homeassistant(request: web.Request) -> web.StreamResponse:
    """Do what Home Assistant does: tell where Ingress is, and ask the Supervisor."""
    token = request.match_info["token"]
    base = f"/ingress/{token}/"
    path = quote(request.match_info["path"])
    url = request.app[SUPERVISOR_URL].join(URL(f"{base}{path}"))
    if not url.path.startswith(base):
        return web.Response(status=400, text="400: Bad Request")

    entry = f"/api/hassio_ingress/{token}"
    headers = _copy_headers(request, {"accept-encoding"})
    headers["X-Hass-Source"] = "core.ingress"
    headers["X-Ingress-Path"] = entry
    headers["X-Forwarded-Prefix"] = entry
    headers[hdrs.X_FORWARDED_FOR] = _add_address(request, request.remote or "")
    headers.setdefault(hdrs.X_FORWARDED_HOST, request.host)
    headers.setdefault(hdrs.X_FORWARDED_PROTO, request.scheme)

    body = None if request.method == hdrs.METH_GET else request.content
    return await _pass_on(request, url, headers, body, is_last=True)


async def handle_supervisor(request: web.Request) -> web.StreamResponse:
    """Do what the Supervisor does: check the session, and ask the app."""
    state = request.app[STATE]
    user = state.sessions.get(request.cookies.get(COOKIE, ""))
    if user is None:
        return unauthorized()
    app = state.app
    if request.match_info["token"] != app.get("ingress_token"):
        return web.Response(status=503, text="503: Service Unavailable")
    if app.get("panel_admin", True) and "system-admin" not in user["groups"]:
        return web.Response(status=403, text="403: Forbidden")

    headers = _copy_headers(
        request,
        {
            "x-hassio-key",
            "x-remote-user-display-name",
            "x-remote-user-groups",
            "x-remote-user-id",
            "x-remote-user-name",
            "x-supervisor-token",
        },
    )
    headers["X-Remote-User-Id"] = user["id"]
    headers["X-Remote-User-Name"] = user["username"]
    headers["X-Remote-User-Display-Name"] = user["name"]
    headers["X-Remote-User-Groups"] = ",".join(user["groups"])
    prefix = ".".join(app["ip_address"].split(".")[:2])
    address = f"{prefix}.{HOMEASSISTANT}"
    headers[hdrs.X_FORWARDED_FOR] = _add_address(request, address)

    # The path is decoded here, and not encoded again
    path = request.match_info["path"]
    url = URL(f"http://{app['ip_address']}:{app['ingress_port']}/{path}")
    body: Any = request.content
    if request.method != hdrs.METH_POST or not app.get("ingress_stream"):
        # This refuses a body that is too large with a 413
        body = await request.read()
    return await _pass_on(request, url, headers, body, is_last=False)


def _copy_headers(request: web.Request, without: set[str]) -> CIMultiDict[str]:
    """Return the headers for the next step, which can have the same name twice."""
    return CIMultiDict(
        (name, value)
        for name, value in request.headers.items()
        if name.lower() not in CONNECTION_HEADERS | without
    )


def _add_address(request: web.Request, address: str) -> str:
    """Return all addresses that a request came from, with the last one added."""
    before = request.headers.get(hdrs.X_FORWARDED_FOR)
    return f"{before}, {address}" if before else address


async def _pass_on(
    request: web.Request,
    url: URL,
    headers: CIMultiDict[str],
    body: Any,
    *,
    is_last: bool,
) -> web.StreamResponse:
    """Ask the next step, and pass its answer back."""
    session = request.app[SESSION]
    try:
        if (
            "upgrade" in request.headers.get(hdrs.CONNECTION, "").lower()
            and request.headers.get(hdrs.UPGRADE, "").lower() == "websocket"
        ):
            return await _connect(request, session, url, headers)
        return await _request(request, session, url, headers, body, is_last=is_last)
    except ClientError:
        # The real ones don't tell what is wrong either
        return web.Response(status=502, text="502: Bad Gateway")


async def _request(  # noqa: PLR0913
    request: web.Request,
    session: ClientSession,
    url: URL,
    headers: CIMultiDict[str],
    body: Any,
    *,
    is_last: bool,
) -> web.StreamResponse:
    """Send a request to the next step, and pass its answer back."""
    async with session.request(
        request.method,
        url,
        headers=headers,
        params=request.query,
        data=body,
        allow_redirects=False,
        skip_auto_headers={hdrs.CONTENT_TYPE},
    ) as result:
        given = result.headers.get(hdrs.CONTENT_TYPE)
        content_type = (given or "application/octet-stream").partition(";")[0].strip()
        answer = CIMultiDict(
            (name, value)
            for name, value in result.headers.items()
            if name.lower() not in ANSWER_HEADERS
        )
        if must_be_empty_body(request.method, result.status):
            if given:
                answer[hdrs.CONTENT_TYPE] = content_type
            return web.Response(status=result.status, headers=answer)

        compress = is_last and _can_be_compressed(content_type)
        size = result.headers.get(hdrs.CONTENT_LENGTH)
        if size is not None and int(size) < (MAX_COMPLETE_SIZE + is_last):
            complete = web.Response(
                status=result.status,
                headers=answer,
                content_type=content_type,
                body=await result.read(),
            )
            if compress and int(size) > MIN_COMPRESSED_SIZE:
                complete.enable_compression()
            return complete

        response = web.StreamResponse(status=result.status, headers=answer)
        response.content_type = content_type
        if compress:
            response.enable_compression()
        else:
            response.headers["X-Accel-Buffering"] = "no"
        await response.prepare(request)
        try:
            async for data, _ in result.content.iter_chunks():
                await response.write(data)
        except (ClientError, ConnectionError):
            # One of both sides is gone, and the answer has started already
            pass
        return response


def _can_be_compressed(content_type: str) -> bool:
    """Tell if Home Assistant compresses this for the browser."""
    if content_type.startswith("text/event-stream"):
        return False
    if content_type.startswith("image/"):
        return "svg" in content_type
    if content_type.startswith("application/"):
        return any(kind in content_type for kind in ("json", "xml", "javascript"))
    return not content_type.startswith(("audio/", "video/", "font/"))


async def _connect(
    request: web.Request, session: ClientSession, url: URL, headers: CIMultiDict[str]
) -> web.StreamResponse:
    """Connect a WebSocket to the next step.

    This accepts the browser first. So if the app refuses, its connection is closed.
    """
    asked = request.headers.get(hdrs.SEC_WEBSOCKET_PROTOCOL, "")
    protocols = [name.strip() for name in asked.split(",") if name.strip()]
    client = web.WebSocketResponse(
        protocols=protocols,
        autoclose=False,
        autoping=False,
        max_msg_size=MAX_MESSAGE_SIZE,
    )
    await client.prepare(request)
    try:
        async with session.ws_connect(
            url.with_query(request.query_string) if request.query_string else url,
            headers=headers,
            protocols=protocols,
            autoclose=False,
            autoping=False,
            max_msg_size=MAX_MESSAGE_SIZE,
        ) as server:
            tasks = [
                asyncio.ensure_future(_forward(client, server)),
                asyncio.ensure_future(_forward(server, client)),
            ]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except ClientError:
        # It's too late for an answer that tells this, so only the connection closes
        pass
    return client


async def _forward(source: Any, target: Any) -> None:
    """Pass messages on in one direction, until one side is closed."""
    send = {
        WSMsgType.TEXT: target.send_str,
        WSMsgType.BINARY: target.send_bytes,
        WSMsgType.PING: target.ping,
        WSMsgType.PONG: target.pong,
    }
    # The other side can be gone by now, which ends it as well
    with contextlib.suppress(ConnectionError, RuntimeError):
        async for message in source:
            if message.type in send:
                await send[message.type](message.data)
