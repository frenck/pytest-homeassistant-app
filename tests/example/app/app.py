"""An app that does what the tests of the plugin need."""

from __future__ import annotations

import asyncio
import html
import json
import os
import signal
import ssl
import sys
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, UnixConnector, WSMsgType, hdrs, web

OPTIONS = json.loads(Path("/data/options.json").read_text(encoding="utf-8"))
PAGE = """<!doctype html>
<title>Example</title>
<link rel="stylesheet" href="files/style.css">
<h1>{greeting} from {path}/</h1>
<p id="answer">Nothing yet</p>
<script src="files/script.js"></script>
"""
FILES = {
    "background.svg": ("image/svg+xml", "<svg xmlns='http://www.w3.org/2000/svg'/>"),
    "script.js": (
        "text/javascript",
        """
        const socket = new WebSocket(new URL("echo", location.href), ["echo"]);
        socket.onopen = () => socket.send("Hello");
        socket.onmessage = (message) => {
            document.getElementById("answer").textContent = message.data;
        };
        """,
    ),
    "style.css": ("text/css", "body { background: url('background.svg'); }"),
}

# Who can use the port for Ingress: Home Assistant, and our own health check
TRUSTED = ("127.0.0.1", "172.30.32.2")
# These are for Home Assistant to refuse, and not for us
MAX_SIZE = 64 * 1024**2

SICK = Path("/data/sick")
STARTS = Path("/data/starts")


async def call_supervisor(
    method: str, path: str, **arguments: Any
) -> tuple[int, dict[str, Any]]:
    """Ask the Supervisor something."""
    headers = {"X-Supervisor-Token": os.environ["SUPERVISOR_TOKEN"]}
    headers |= arguments.pop("headers", {})
    async with (
        ClientSession() as session,
        session.request(
            method, f"http://supervisor{path}", headers=headers, **arguments
        ) as response,
    ):
        body = await response.text()
        return response.status, json.loads(body) if body.startswith("{") else {}


async def handle_home(request: web.Request) -> web.Response:
    """Show the greeting, and where the app thinks it is."""
    if SICK.exists():
        return web.Response(status=500)
    path = html.escape(request.headers.get("X-Forwarded-Prefix", ""))
    return web.Response(
        text=PAGE.format(greeting=OPTIONS["greeting"], path=path),
        content_type="text/html",
    )


async def handle_file(request: web.Request) -> web.Response:
    """Return a file of the page."""
    content_type, text = FILES[request.match_info["name"]]
    return web.Response(text=text, content_type=content_type)


async def handle_headers(request: web.Request) -> web.Response:
    """Show the headers of the request."""
    return web.json_response(dict(request.headers))


async def handle_echo(request: web.Request) -> web.StreamResponse:
    """Send everything back, over a WebSocket or not."""
    if request.headers.get(hdrs.UPGRADE, "").lower() != "websocket":
        return web.Response(body=await request.read())
    client = web.WebSocketResponse(protocols=["echo"], max_msg_size=MAX_SIZE)
    await client.prepare(request)
    async for message in client:
        if message.type is WSMsgType.TEXT:
            await client.send_str(message.data)
        elif message.type is WSMsgType.BINARY:
            await client.send_bytes(message.data)
    return client


async def handle_request(request: web.Request) -> web.Response:
    """Tell what arrives here, in an answer that has the same header twice."""
    if "empty" in request.query:
        return web.Response(status=204)
    size = 0
    async for data in request.content.iter_any():
        size += len(data)
    response = web.json_response({"path": request.raw_path, "size": size})
    response.headers.add("X-Twice", "one")
    response.headers.add("X-Twice", "two")
    return response


async def handle_events(request: web.Request) -> web.StreamResponse:
    """Send an event right away, and another one much later."""
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    await response.write(b"data: first\n\n")
    await asyncio.sleep(20)
    await response.write(b"data: second\n\n")
    return response


async def handle_socket(request: web.Request) -> web.Response:
    """Show the status that the Supervisor gives on its socket, without a token."""
    async with (
        ClientSession(connector=UnixConnector(os.environ["SUPERVISOR_SOCKET"])) as one,
        one.get(f"http://localhost/{request.match_info['path']}") as response,
    ):
        return web.json_response(response.status)


async def handle_supervisor(request: web.Request) -> web.Response:
    """Show an answer of the Supervisor, the way it is."""
    token = os.environ["SUPERVISOR_TOKEN"]
    async with (
        ClientSession(headers={hdrs.AUTHORIZATION: f"Bearer {token}"}) as session,
        session.request(
            request.method,
            f"http://supervisor/{request.match_info['path']}",
            data=await request.read(),
        ) as response,
    ):
        body = await response.read()
        content_type = response.content_type
        return web.Response(
            body=body, content_type=content_type, status=response.status
        )


async def handle_websocket_api(_request: web.Request) -> web.Response:
    """Ask Home Assistant for its states, with the WebSocket API."""
    async with (
        ClientSession() as session,
        session.ws_connect("http://supervisor/core/websocket") as websocket,
    ):
        await websocket.receive_json()
        login = {"type": "auth", "access_token": os.environ["SUPERVISOR_TOKEN"]}
        await websocket.send_json(login)
        answers = [await websocket.receive_json()]
        if answers[0]["type"] == "auth_ok":
            for number, kind in enumerate(("ping", "get_states", "nonsense"), 1):
                await websocket.send_json({"id": number, "type": kind})
                answers.append(await websocket.receive_json())
        return web.json_response(answers)


@web.middleware
async def check_address(request: web.Request, handler: Any) -> web.StreamResponse:
    """Only let in Home Assistant, as that has checked the login."""
    if request.remote not in TRUSTED:
        return web.Response(status=403)
    return await handler(request)


@web.middleware
async def check_login(request: web.Request, handler: Any) -> web.StreamResponse:
    """Only let in users of Home Assistant."""
    login = request.headers.get(hdrs.AUTHORIZATION)
    if login:
        status, _ = await call_supervisor(
            "GET", "/auth", headers={hdrs.AUTHORIZATION: login}
        )
        if status == web.HTTPOk.status_code:
            return await handler(request)
    return web.Response(status=401, headers={hdrs.WWW_AUTHENTICATE: "Basic"})


async def handle_wyoming(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Tell Home Assistant we can turn speech into text, which we can't."""
    about = {
        "attribution": {"name": "Nobody", "url": "https://example.com"},
        "description": "Not real",
        "installed": True,
        "name": "example",
        "version": "1.0.0",
    }
    program = {**about, "models": [{**about, "languages": ["en"]}]}
    while line := await reader.readline():
        if json.loads(line)["type"] == "describe":
            info = {"type": "info", "data": {"asr": [program]}}
            writer.write(json.dumps(info).encode() + b"\n")
            await writer.drain()
    writer.close()


async def serve(
    port: int, *middlewares: Any, certificate: ssl.SSLContext | None = None
) -> None:
    """Run a web server."""
    app = web.Application(middlewares=middlewares, client_max_size=MAX_SIZE)
    app.add_routes(
        [
            web.get("/", handle_home),
            web.route("*", "/echo", handle_echo),
            web.get("/events", handle_events),
            web.get("/files/{name}", handle_file),
            web.get("/headers", handle_headers),
            web.route("*", "/request{path:.*}", handle_request),
            web.get("/socket/{path:.*}", handle_socket),
            web.route("*", "/supervisor/{path:.*}", handle_supervisor),
            web.get("/websocket_api", handle_websocket_api),
        ]
    )
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, port=port, ssl_context=certificate).start()


async def migrate_options(info: dict[str, Any]) -> None:
    """Rename an option, that had another name in older versions."""
    options = info["options"]
    if "welcome" in options:
        print("Migrating the options")
        OPTIONS["greeting"] = options.pop("welcome")
        if "greeting" not in options:
            # This is that older version
            return
        options["greeting"] = OPTIONS["greeting"]
        await call_supervisor("POST", "/addons/self/options", json={"options": options})


def listen() -> None:
    """Show what is sent to the standard input."""
    asyncio.get_running_loop().add_reader(
        sys.stdin, lambda: print(f"Heard {sys.stdin.readline().strip()}")
    )


async def main() -> None:
    """Run the app."""
    starts = int(STARTS.read_text(encoding="utf-8")) + 1 if STARTS.exists() else 1
    STARTS.write_text(str(starts), encoding="utf-8")
    print(f"Start number {starts}")
    if OPTIONS["crash"]:
        print("Something is wrong")
        sys.exit(3)

    _, answer = await call_supervisor("GET", "/addons/self/info")
    info = answer["data"]
    await migrate_options(info)

    certificate = None
    if OPTIONS["ssl"]:
        certificate = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        certificate.load_cert_chain("/ssl/fullchain.pem", "/ssl/privkey.pem")
    # On the network of the host, the user chooses the ports
    ports = info["network"] if info["host_network"] else {"80/tcp": 80, "81/tcp": 81}
    if ports["80/tcp"]:
        await serve(ports["80/tcp"], check_login, certificate=certificate)
    if ports["81/tcp"]:
        await serve(ports["81/tcp"])
    await serve(8099, check_address)
    await asyncio.start_server(handle_wyoming, port=10300)

    if OPTIONS["discovery"]:
        config = {"uri": f"tcp://{os.environ['HOSTNAME']}:10300"}
        message = {"service": "wyoming", "config": config}
        await call_supervisor("POST", "/discovery", json=message)

    if info["startup"] == "once":
        print("Done")
        return

    if info["stdin"]:
        listen()
    print("Ready")
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    print("Goodbye")


if __name__ == "__main__":
    asyncio.run(main())
