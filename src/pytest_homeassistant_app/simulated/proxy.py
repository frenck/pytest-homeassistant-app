"""Let the app and the tests use the API of the simulated Home Assistant.

Apps do that through the Supervisor, which checks if they may.
"""

from __future__ import annotations

import json
import re
from functools import partial
from typing import Any
from urllib.parse import unquote

from aiohttp import hdrs, web

from .core import AnswerError, NoAnswerError
from .state import STATE, ServerState, by_socket, forbidden, unauthorized
from .websocket import Connection, handle_websocket, stream_events

# Only the tests have this one
OWNER_TOKEN = "owner-token"  # noqa: S105

# With these, an app could do everything that the Supervisor can
DENIED_PATHS = re.compile(r"/hassio[/_]")
DENIED_COMMANDS = ("hassio/", "supervisor/")


async def handle_app(request: web.Request) -> web.StreamResponse:
    """Pass a request of the app on to Home Assistant."""
    state = request.app[STATE]
    path = f"/{request.match_info['path']}"
    body = await request.text()
    state.requests.append(
        {"method": request.method, "path": f"/core/api{path}", "body": body}
    )
    if refusal := _refuse(request, state):
        return refusal
    if _is_denied(path):
        return forbidden()
    if path == "/stream" and request.method == hdrs.METH_GET:
        # The Supervisor answers with the type of the request, and not that of the stream
        content_type = request.headers.get(hdrs.CONTENT_TYPE, "")
        return await stream_events(request, state.core, content_type)

    for key in (f"{request.method} /core/api{path}", f"/core/api{path}"):
        if key in state.responses:
            return web.json_response(state.responses[key])
    response = await _answer(request, state, path, body)
    # The Supervisor does not pass this on
    response.headers.popall(hdrs.LOCATION, None)
    return response


def _is_denied(path: str) -> bool:
    """Tell if this is not for apps, also if it's encoded to hide that."""
    while (decoded := unquote(path)) != path:
        path = decoded
    return bool(DENIED_PATHS.match(path))


def _refuse(request: web.Request, state: ServerState) -> web.Response | None:
    """Return the answer for an app that may not use Home Assistant."""
    is_allowed = bool(state.app.get("homeassistant_api"))
    if by_socket(request):
        # Another login would not help, as the socket tells already who it is
        return None if is_allowed else forbidden()
    login = request.headers.get(hdrs.AUTHORIZATION, request.headers.get("X-Ha-Access"))
    token = (login or "").rpartition(" ")[2]
    return None if is_allowed and token and token == state.token else unauthorized()


async def _answer(
    request: web.Request, state: ServerState, path: str, body: str
) -> web.Response:
    """Answer a request to the REST API of Home Assistant."""
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return web.json_response({"message": "Invalid JSON specified."}, status=400)
    try:
        answer = await state.core.answer_request(
            request.method, path, request.query, data
        )
    except AnswerError as err:
        if not str(err):
            return web.Response(status=err.status, text="400: Bad Request")
        return web.json_response({"message": str(err)}, status=err.status)
    except NoAnswerError:
        state.remember_unanswered(f"{request.method} /core/api{path}")
        return web.Response(status=404, text="404: Not Found")
    headers = {hdrs.LOCATION: answer.location} if answer.location else None
    return web.json_response(answer.data, status=answer.status, headers=headers)


class AppConnection(Connection):
    """The connection of an app, which the Supervisor passes on."""

    def __init__(self, state: ServerState, websocket: web.WebSocketResponse) -> None:
        """Start with what the test has changed."""
        super().__init__(state.core, websocket)
        self._state = state

    async def receive(self, message: Any) -> None:
        """Handle a message of the app, unless the Supervisor doesn't allow it."""
        commands = message if isinstance(message, list) else [message]
        kinds = [
            command.get("type") if isinstance(command, dict) else None
            for command in commands
        ]
        for kind, command in zip(kinds, commands, strict=True):
            body = json.dumps(command)
            self._state.requests.append(
                {"method": "WEBSOCKET", "path": str(kind), "body": body}
            )
        if any(
            not isinstance(kind, str) or kind.startswith(DENIED_COMMANDS)
            for kind in kinds
        ):
            # Also if only one of them isn't allowed, and then it has no number
            number = message.get("id") if isinstance(message, dict) else None
            await self.send_error(number, "unauthorized", "Unauthorized")
            return
        await super().receive(message)

    async def answer(self, command: dict[str, Any]) -> Any:
        """Return the answer of the test for a type of command, or the normal one."""
        kind = command["type"]
        if kind in self._state.responses:
            return self._state.responses[kind]
        try:
            return await super().answer(command)
        except NoAnswerError:
            self._state.remember_unanswered(f"WEBSOCKET {kind}")
            raise


async def handle_app_websocket(request: web.Request) -> web.StreamResponse:
    """Connect the app to the WebSocket API of Home Assistant."""
    state = request.app[STATE]
    is_app = bool(state.app.get("homeassistant_api"))
    has_socket = by_socket(request)
    if has_socket and not is_app:
        return forbidden()
    return await handle_websocket(
        request,
        partial(AppConnection, state),
        lambda token: is_app and (has_socket or token == state.token),
    )


async def handle_test(request: web.Request) -> web.StreamResponse:
    """Let the test use Home Assistant, without that being something of the app."""
    state = request.app[STATE]
    path = f"/{request.match_info['path']}"
    if path == "/websocket":
        return await handle_websocket(
            request,
            partial(Connection, state.core),
            lambda token: token == OWNER_TOKEN,
        )
    if request.headers.get(hdrs.AUTHORIZATION) != f"Bearer {OWNER_TOKEN}":
        return unauthorized()
    return await _answer(request, state, path, await request.text())
