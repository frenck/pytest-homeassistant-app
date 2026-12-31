"""The WebSocket API of the simulated Home Assistant, and its stream with events."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from aiohttp import WSMsgType, web

from .answers import VERSION
from .core import AnswerError, Core, MissingError, NoAnswerError, check_command

if TYPE_CHECKING:
    from collections.abc import Callable

# After this many seconds without an event, the stream has a ping
PING_INTERVAL = 50
LOGIN_TIMEOUT = 10


class Connection:
    """A client of the WebSocket API, with what it wants to know."""

    def __init__(self, core: Core, websocket: web.WebSocketResponse) -> None:
        """Start listening to everything."""
        self._core = core
        self._websocket = websocket
        # The events or entities by the number of the command, None for all of them
        self._events: dict[int, str | None] = {}
        self._entities: dict[int, list[str] | None] = {}
        self._last_number = 0
        core.listeners.append(self._pass_on)

    def close(self) -> None:
        """Stop listening."""
        self._core.listeners.remove(self._pass_on)

    async def send(self, message: dict[str, Any]) -> None:
        """Send something to the client."""
        await self._websocket.send_json(message)

    async def send_error(self, number: Any, code: str, message: str) -> None:
        """Tell the client that a command did not work."""
        error = {"code": code, "message": message}
        await self.send(
            {"id": number, "type": "result", "success": False, "error": error}
        )

    async def _send_event(self, number: int, event: dict[str, Any]) -> None:
        """Send an event for something that was subscribed to."""
        await self.send({"id": number, "type": "event", "event": event})

    async def _pass_on(self, event: dict[str, Any]) -> None:
        """Tell the client about something, if it wants to know."""
        for number, wanted in list(self._events.items()):
            if wanted in (None, event["event_type"]):
                await self._send_event(number, event)
        if event["event_type"] != "state_changed":
            return
        entity_id = event["data"]["entity_id"]
        for number, entities in list(self._entities.items()):
            if entities is None or entity_id in entities:
                await self._send_event(number, _describe_change(event["data"]))

    async def receive(self, message: Any) -> None:
        """Handle a message of the client, which can have multiple commands."""
        for command in message if isinstance(message, list) else [message]:
            await self._handle(command)

    async def _handle(self, command: Any) -> None:
        """Answer a command, if that is what it is."""
        number = command.get("id") if isinstance(command, dict) else 0
        if (
            not isinstance(command, dict)
            or type(number) is not int
            or number < 1
            or not isinstance(command.get("type"), str)
        ):
            await self.send_error(
                number, "invalid_format", "Message incorrectly formatted."
            )
            return
        if number <= self._last_number:
            await self.send_error(
                number, "id_reuse", "Identifier values have to increase."
            )
            return
        self._last_number = number
        if command["type"] == "ping":
            await self.send({"id": number, "type": "pong"})
            return

        first = None
        try:
            result = await self.answer(command)
            if command["type"] == "subscribe_entities":
                first = self._describe_entities(self._entities.get(number))
        except AnswerError as err:
            await self.send_error(number, err.code, str(err))
        except NoAnswerError:
            await self.send_error(number, "unknown_command", "Unknown command.")
        else:
            await self.send(
                {"id": number, "type": "result", "success": True, "result": result}
            )
        if first:
            await self._send_event(number, first)

    async def answer(self, command: dict[str, Any]) -> Any:
        """Return the result of a command, or raise why there is none."""
        if command["type"] == "subscribe_entities" and (
            command.keys() & {"include", "exclude"}
        ):
            # The real one has these, so it's not the app that is wrong
            raise NoAnswerError
        check_command(command)
        number, kind = command["id"], command["type"]
        if kind == "subscribe_events":
            wanted = command.get("event_type")
            self._events[number] = None if wanted == "*" else wanted
        elif kind == "subscribe_entities":
            ids = command.get("entity_ids")
            # Without any in the list, it's the same as without a list
            self._entities[number] = ([ids] if isinstance(ids, str) else ids) or None
        elif kind == "unsubscribe_events":
            found = [
                subscriptions.pop(command["subscription"])
                for subscriptions in (self._events, self._entities)
                if command["subscription"] in subscriptions
            ]
            if not found:
                msg = "Subscription not found."
                raise MissingError(msg)
        else:
            return await self._core.answer_command(command)
        return None

    def _describe_entities(self, wanted: list[str] | None) -> dict[str, Any]:
        """Return the state of all entities that a client wants to know."""
        return {
            "a": {
                entity_id: _compress(state)
                for entity_id, state in self._core.states.items()
                if wanted is None or entity_id in wanted
            }
        }


def _describe_change(data: dict[str, Any]) -> dict[str, Any]:
    """Return what is different about an entity, in a short form."""
    entity_id, old, new = data["entity_id"], data["old_state"], data["new_state"]
    if not new:
        return {"r": [entity_id]}
    if not old:
        return {"a": {entity_id: _compress(new)}}
    # Only what is new or has another value, and the names of attributes that are gone
    before, after = _compress(old), _compress(new)
    if after["lc"] != before["lc"]:
        # The moment it was updated is the same one
        before.pop("lu", None)
    added = {
        name: value
        for name, value in after.items()
        if name != "a" and before.get(name) != value
    }
    if attributes := {
        name: value
        for name, value in after["a"].items()
        if name not in before["a"] or before["a"][name] != value
    }:
        added["a"] = attributes
    change: dict[str, Any] = {"+": added}
    if gone := [name for name in before["a"] if name not in after["a"]]:
        change["-"] = {"a": gone}
    return {"c": {entity_id: change}}


def _compress(state: dict[str, Any]) -> dict[str, Any]:
    """Return a state in the short form that is used for many entities at once."""
    changed, updated = (
        datetime.fromisoformat(state[name]).timestamp()
        for name in ("last_changed", "last_updated")
    )
    context = state["context"]
    is_simple = context["parent_id"] is None and context["user_id"] is None
    return {
        "a": state["attributes"],
        "c": context["id"] if is_simple else context,
        "lc": changed,
        "s": state["state"],
        **({"lu": updated} if updated != changed else {}),
    }


async def handle_websocket(
    request: web.Request,
    connect: Callable[[web.WebSocketResponse], Connection],
    is_allowed: Callable[[str], bool],
) -> web.WebSocketResponse:
    """Answer commands of the WebSocket API, once the client has logged in."""
    websocket = web.WebSocketResponse(heartbeat=30)
    await websocket.prepare(request)
    await websocket.send_json({"type": "auth_required", "ha_version": VERSION})
    try:
        login = await websocket.receive_json(timeout=LOGIN_TIMEOUT)
    except (TimeoutError, TypeError, ValueError):
        return websocket
    token = ""
    if isinstance(login, dict):
        token = login.get("api_password") or login.get("access_token") or ""
    if not is_allowed(token):
        await websocket.send_json({"type": "auth_invalid", "message": "Invalid access"})
        return websocket
    await websocket.send_json({"type": "auth_ok", "ha_version": VERSION})

    connection = connect(websocket)
    try:
        async for message in websocket:
            if message.type is not WSMsgType.TEXT:
                continue
            try:
                content = message.json()
            except ValueError:
                # Home Assistant does not tell what is wrong, but closes the connection
                break
            await connection.receive(content)
    finally:
        connection.close()
    return websocket


async def stream_events(
    request: web.Request, core: Core, content_type: str
) -> web.StreamResponse:
    """Tell a client about all events, for as long as it listens."""
    wanted = [name for name in request.query.get("restrict", "").split(",") if name]
    waiting: asyncio.Queue[str] = asyncio.Queue()

    async def add(event: dict[str, Any]) -> None:
        """Remember an event, until the client gets it."""
        if not wanted or event["event_type"] in wanted:
            await waiting.put(json.dumps(event))

    response = web.StreamResponse()
    response.content_type = content_type
    await response.prepare(request)
    core.listeners.append(add)
    try:
        # So a client knows right away that it works
        text = "ping"
        while True:
            await response.write(f"data: {text}\n\n".encode())
            try:
                async with asyncio.timeout(PING_INTERVAL):
                    text = await waiting.get()
            except TimeoutError:
                text = "ping"
    except ConnectionError:
        # The client is gone
        return response
    finally:
        core.listeners.remove(add)
