"""Run the simulated Supervisor, and Home Assistant.

This runs in a container, and there are two servers:

- The API, which the app uses with a socket or at `http://supervisor`: `api.py` for the
  Supervisor itself, and `proxy.py` for Home Assistant.
- The front, which the tests use. It has Ingress, the API of Home Assistant, and
  `/control`: that is how `supervisor.py` reads and changes the `ServerState`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import ClientSession, ClientTimeout, web
from yarl import URL

from pytest_homeassistant_app.simulated import ingress, proxy
from pytest_homeassistant_app.simulated.api import error, handle_api
from pytest_homeassistant_app.simulated.devices import find_devices
from pytest_homeassistant_app.simulated.state import SESSION, STATE, ServerState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

SOCKET = Path("/run/supervisor/api/supervisor.sock")
# What the Supervisor accepts at once
MAX_BODY_SIZE = 16 * 1024**2


async def handle_control(request: web.Request) -> web.Response:
    """Let the tests change the state, and return it."""
    state = request.app[STATE]
    known = {name: value for name, value in vars(state).items() if name != "core"}
    changes = await request.json()
    if unknown := changes.keys() - known.keys():
        return error(f"The state has no {', '.join(sorted(unknown))}")
    for name, value in changes.items():
        setattr(state, name, value)
    return web.json_response(known | changes)


async def handle_reset(request: web.Request) -> web.Response:
    """Forget everything, for a test with another app."""
    request.app[STATE].reset()
    return web.Response()


async def handle_reset_test(request: web.Request) -> web.Response:
    """Forget what the previous test did, for a test that shares its app."""
    request.app[STATE].reset_test()
    return web.Response()


async def handle_demo(request: web.Request) -> web.Response:
    """Fill Home Assistant with the demo."""
    request.app[STATE].core.add_demo()
    return web.Response()


async def handle_devices(request: web.Request) -> web.Response:
    """Tell which of these devices the machine has, and their kind."""
    return web.json_response(find_devices(await request.json()))


async def open_session(app: web.Application) -> AsyncIterator[None]:
    """Keep a session to talk to the app with."""
    async with ClientSession(timeout=ClientTimeout(total=None)) as session:
        app[SESSION] = session
        yield


def make_app(state: ServerState, routes: list[Any]) -> web.Application:
    """Prepare a server."""
    app = web.Application(client_max_size=MAX_BODY_SIZE)
    app[STATE] = state
    app.cleanup_ctx.append(open_session)
    app.add_routes(routes)
    return app


def find_port(runner: web.AppRunner) -> int:
    """Return the port of a server, which can be another one for IPv6."""
    return next(
        address[1]
        for address in runner.addresses
        if isinstance(address, tuple) and len(address) == 2
    )


async def start(socket: Path, api_port: int, front_port: int) -> list[web.AppRunner]:
    """Start both servers: the API on a socket and a port, and the front."""
    state = ServerState()
    api = web.AppRunner(
        make_app(
            state,
            [
                web.route("*", "/ingress/{token}/{path:.*}", ingress.handle_supervisor),
                # The second of these is the old name, which still works
                *(
                    route
                    for name in ("core", "homeassistant")
                    for route in (
                        web.get(f"/{name}/websocket", proxy.handle_app_websocket),
                        web.get(f"/{name}/api/websocket", proxy.handle_app_websocket),
                        web.route("*", f"/{name}/api/{{path:.*}}", proxy.handle_app),
                    )
                ),
                web.route("*", "/{path:.*}", handle_api),
            ],
        )
    )
    await api.setup()
    socket.unlink(missing_ok=True)
    await web.UnixSite(api, str(socket)).start()
    socket.chmod(0o600)
    site = web.TCPSite(api, port=api_port)
    await site.start()
    app = make_app(
        state,
        [
            web.route(
                "*",
                "/api/hassio_ingress/{token}/{path:.*}",
                ingress.handle_homeassistant,
            ),
            web.patch("/control", handle_control),
            web.delete("/control", handle_reset),
            web.delete("/control/test", handle_reset_test),
            web.post("/control/demo", handle_demo),
            web.post("/control/devices", handle_devices),
            web.route("*", "/api/{path:.*}", proxy.handle_test),
        ],
    )
    app[ingress.SUPERVISOR_URL] = URL(f"http://127.0.0.1:{find_port(api)}")
    front = web.AppRunner(app)
    await front.setup()
    await web.TCPSite(front, port=front_port).start()
    return [api, front]


async def main() -> None:  # pragma: no cover
    """Run the Supervisor."""
    await start(SOCKET, 80, 8123)
    print("Ready")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
