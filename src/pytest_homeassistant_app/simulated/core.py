"""A simulation of Home Assistant, for apps that use its APIs.

What is in there was recorded from a real one, see `tests/example/record.py`.
"""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import probatio as pb
from probatio.humanize import humanize_error

from .answers import VERSION

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

USER = {
    "id": "0123456789abcdef0123456789abcdef",
    "is_admin": True,
    "is_owner": False,
    "name": "Supervisor",
}
CONTEXT = {"id": "01JGZ0000000000000000000AA", "parent_id": None, "user_id": USER["id"]}
REGISTRIES = ("area", "device", "entity", "floor", "label")

# What a state can be, and how the identifier of an entity looks
MAX_STATE_LENGTH = 255
ENTITY_ID = re.compile(r"(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)")

# What actions do with the state of an entity. Others work, but don't change a state.
SWITCHES = {
    "automation",
    "fan",
    "humidifier",
    "input_boolean",
    "light",
    "remote",
    "siren",
    "switch",
}
SWITCHED = {"turn_on": "on", "turn_off": "off"}
NUMBERS = {"input_number", "number"}
MOMENTS = {"date", "datetime", "time"}
# How an action tells what it is for
TARGETS = ("entity_id", "device_id", "area_id", "floor_id", "label_id")

# The commands of the WebSocket API that have more than a type
COMMANDS: dict[str, dict[Any, Any]] = {
    "call_service": {
        pb.Required("domain"): str,
        pb.Required("service"): str,
        pb.Optional("target"): dict,
        pb.Optional("service_data"): dict,
        pb.Optional("return_response"): bool,
    },
    "config_entries/get": {
        pb.Optional("domain"): str,
        pb.Optional("type_filter"): pb.Any(str, [str]),
    },
    "fire_event": {
        pb.Required("event_type"): str,
        pb.Optional("event_data"): dict,
    },
    "subscribe_entities": {pb.Optional("entity_ids"): pb.Any(str, [str])},
    "subscribe_events": {pb.Optional("event_type"): str},
    "supported_features": {pb.Required("features"): {str: int}},
    "unsubscribe_events": {pb.Required("subscription"): pb.All(int, pb.Range(min=0))},
}


class NoAnswerError(Exception):
    """The simulation has no answer, while a real Home Assistant can have one."""


class AnswerError(Exception):
    """Home Assistant refuses a request or command, as something is wrong with it."""

    code = "invalid_format"
    status = 400


class MissingError(AnswerError):
    """Home Assistant doesn't have what a request or command is about."""

    code = "not_found"
    status = 404


class ResponseError(AnswerError):
    """An action has no response while that was asked, or the other way around."""

    code = "service_validation_error"


@dataclass(frozen=True)
class Answer:
    """An answer of the REST API."""

    data: Any
    status: int = 200
    location: str | None = None


@cache
def _read_recorded() -> dict[str, dict[str, Any]]:
    """Return what a real Home Assistant has: a fresh one, and what the demo adds."""
    path = Path(__file__).parent / "homeassistant.json"
    recorded: dict[str, dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    return recorded


class Core:
    """The states and everything else that a Home Assistant has."""

    def __init__(self) -> None:
        """Start without anyone who listens."""
        self.listeners: list[Callable[[dict[str, Any]], Awaitable[None]]] = []
        self.clear()

    def clear(self) -> None:
        """Go back to a fresh Home Assistant, but keep the connections."""
        fresh = _read_recorded()["fresh"]
        self.config = {**fresh["config"], "version": VERSION}
        self.panels = fresh["panels"]
        self.states: dict[str, dict[str, Any]] = {}
        self.registries: dict[str, list[Any]] = {name: [] for name in REGISTRIES}
        self.entries: list[dict[str, Any]] = []
        self.services: dict[str, Any] = {}
        # Those of an integration. Any other is only a state, which actions don't change.
        self.entities: set[str] = set()
        self._add(fresh)

    def add_demo(self) -> None:
        """Add what the demo and kitchen sink integrations have."""
        self._add(_read_recorded()["demo"])

    def _add(self, recorded: dict[str, Any]) -> None:
        """Add something that was recorded."""
        for state in recorded["states"]:
            self.states[state["entity_id"]] = state
            self.entities.add(state["entity_id"])
        for name in REGISTRIES:
            self.registries[name] += recorded["registries"][name]
        self.entries += recorded["entries"]
        self.services |= recorded["services"]

    async def fire(
        self, event: str, data: dict[str, Any], *, origin: str = "LOCAL"
    ) -> None:
        """Tell everyone who listens that something happened."""
        message = {
            "context": CONTEXT,
            "data": data,
            "event_type": event,
            "origin": origin,
            "time_fired": datetime.now(UTC).isoformat(),
        }
        for listener in list(self.listeners):
            # One that is gone will be removed by its connection
            with contextlib.suppress(ConnectionError):
                await listener(message)

    async def set_state(
        self, entity_id: str, state: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Change the state of an entity, or add it."""
        now = datetime.now(UTC).isoformat()
        new = {
            "attributes": attributes,
            "context": CONTEXT,
            "entity_id": entity_id,
            "last_changed": now,
            "last_reported": now,
            "last_updated": now,
            "state": state,
        }
        old = self.states.get(entity_id)
        if old and old["state"] == state:
            new["last_changed"] = old["last_changed"]
            if old["attributes"] == attributes:
                # Nothing is different, so nobody has to know
                self.states[entity_id] = {**old, "last_reported": now}
                return self.states[entity_id]
        self.states[entity_id] = new
        data = {"entity_id": entity_id, "new_state": new, "old_state": old}
        await self.fire("state_changed", data)
        return new

    async def remove_state(self, entity_id: str) -> None:
        """Remove the state of an entity."""
        old = self.states.pop(entity_id)
        data = {"entity_id": entity_id, "new_state": None, "old_state": old}
        await self.fire("state_changed", data)

    async def perform_action(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        *,
        wants_response: bool = False,
    ) -> list[dict[str, Any]]:
        """Perform an action, and return the states that this changed."""
        action = self.services.get(domain, {}).get(service)
        name = f"{domain}.{service}"
        if action is None:
            msg = f"Service {name} not found."
            raise MissingError(msg)
        if action.get("target") and not any(target in data for target in TARGETS):
            names = ", ".join(TARGETS)
            msg = f"must contain at least one of {names}."
            raise AnswerError(msg)
        key = domain if domain in MOMENTS else "value"
        key = {"select_option": "option", "set_value": key}.get(service, "")
        if key and key not in data:
            msg = f"required key not provided @ data['{key}']"
            raise AnswerError(msg)
        response = action.get("response")
        if wants_response and response is None:
            msg = f"Validation error: Action {name} does not return responses"
            raise ResponseError(msg)
        if response == {"optional": False} and not wants_response:
            msg = f"Validation error: Action {name} requires responses"
            raise ResponseError(msg)

        event = {"domain": domain, "service": service, "service_data": data}
        await self.fire("call_service", event)
        if wants_response:
            # There is nothing behind it that can make one
            raise NoAnswerError
        changed = []
        for entity_id in self._find_targets(domain, data):
            old = self.states[entity_id]
            new = _find_new_state(old["state"], entity_id, service, data.get(key))
            if new != old["state"]:
                changed.append(await self.set_state(entity_id, new, old["attributes"]))
        return changed

    def _find_targets(self, domain: str, data: dict[str, Any]) -> list[str]:
        """Return the entities that an action is for."""
        wanted = {name: _make_list(data.get(name)) for name in TARGETS}
        areas = {
            device["id"]: device.get("area_id") for device in self.registries["device"]
        }
        found = set(wanted["entity_id"])
        for entity in self.registries["entity"]:
            device = entity["device_id"]
            area = entity["area_id"] or areas.get(device)
            if device in wanted["device_id"] or area in wanted["area_id"]:
                found.add(entity["entity_id"])
        return [
            entity_id
            for entity_id in self.states
            if entity_id in self.entities
            and ("all" in found or entity_id in found)
            # These pass it on to the domain of each entity
            and domain in ("homeassistant", entity_id.partition(".")[0])
        ]

    async def answer_request(
        self, method: str, path: str, query: Mapping[str, str], data: Any
    ) -> Answer:
        """Answer a request to the REST API, or raise if there is no answer."""
        kind, _, name = path.strip("/").partition("/")
        call = f"{method} {kind}"
        if call == "GET states" and name:
            return Answer(self._find_state(name))
        if call == "POST states" and name:
            return await self._answer_state(name, data)
        if call == "DELETE states" and name:
            await self.remove_state(self._find_state(name)["entity_id"])
            return Answer({"message": "Entity removed."})
        if call == "POST events" and name:
            if data is not None and not isinstance(data, dict):
                msg = "Event data should be a JSON object"
                raise AnswerError(msg)
            await self.fire(name, data or {}, origin="REMOTE")
            return Answer({"message": f"Event {name} fired."})
        if call == "POST services" and name.count("/") == 1:
            return await self._answer_action(name, query, data or {})
        answers: dict[str, Any] = {
            "GET /": {"message": "API running."},
            "GET /components": self.config["components"],
            "GET /config": self.config,
            "GET /core/state": {
                "recorder_state": {
                    "migration_in_progress": False,
                    "migration_is_live": False,
                },
                "state": self.config["state"],
            },
            "GET /events": _read_recorded()["fresh"]["events"],
            "GET /services": [
                {"domain": domain, "services": services}
                for domain, services in self.services.items()
            ],
            "GET /states": list(self.states.values()),
        }
        if (call := f"{method} {path}") not in answers:
            raise NoAnswerError
        return Answer(answers[call])

    async def _answer_action(
        self, name: str, query: Mapping[str, str], data: dict[str, Any]
    ) -> Answer:
        """Perform an action, and return the states that this changed."""
        domain, _, service = name.partition("/")
        wants_response = "return_response" in query
        try:
            changed = await self.perform_action(
                domain, service, data, wants_response=wants_response
            )
        except ResponseError:
            raise
        except AnswerError as err:
            # This API doesn't tell what is wrong
            raise AnswerError from err
        return Answer(changed)

    def _find_state(self, entity_id: str) -> dict[str, Any]:
        """Return the state of an entity."""
        if not (state := self.states.get(entity_id.lower())):
            msg = "Entity not found."
            raise MissingError(msg)
        return state

    async def _answer_state(self, entity_id: str, data: Any) -> Answer:
        """Set the state of an entity, if it can have that."""
        message = None
        if not isinstance(data, dict):
            message = "State data should be a JSON object."
        elif data.get("state") is None:
            message = "No state specified."
        elif not ENTITY_ID.fullmatch(entity_id.lower()):
            message = "Invalid entity ID specified."
        elif len(str(data["state"])) > MAX_STATE_LENGTH:
            message = "Invalid state specified."
        if message:
            raise AnswerError(message)
        entity_id = entity_id.lower()
        is_new = entity_id not in self.states
        state = await self.set_state(
            entity_id, str(data["state"]), data.get("attributes") or {}
        )
        return Answer(
            state,
            status=201 if is_new else 200,
            location=f"/api/states/{entity_id}",
        )

    async def answer_command(self, command: dict[str, Any]) -> Any:
        """Answer a command of the WebSocket API, or raise if there is no answer."""
        kind = command["type"]
        types = _make_list(command.get("type_filter"))
        answers = {
            "auth/current_user": USER,
            "config_entries/get": [
                entry
                for entry in self.entries
                if command.get("domain") in (None, entry["domain"])
                and (not types or entry.get("integration_type") in types)
            ],
            "get_config": self.config,
            "get_panels": self.panels,
            "get_services": self.services,
            "get_states": list(self.states.values()),
            "supported_features": None,
            **{
                f"config/{name}_registry/list": self.registries[name]
                for name in REGISTRIES
            },
        }
        if kind in answers:
            return answers[kind]
        if kind == "call_service":
            data = {**command.get("service_data", {}), **command.get("target", {})}
            wants_response = command.get("return_response", False)
            await self.perform_action(
                command["domain"],
                command["service"],
                data,
                wants_response=wants_response,
            )
            return {"context": CONTEXT}
        if kind == "fire_event":
            await self.fire(command["event_type"], command.get("event_data") or {})
            return {"context": CONTEXT}
        raise NoAnswerError


def check_command(command: dict[str, Any]) -> None:
    """Raise if a command misses something, or has something that it can't have."""
    if (fields := COMMANDS.get(command["type"])) is None:
        return
    schema = pb.Schema({pb.Required("id"): int, pb.Required("type"): str, **fields})
    try:
        schema(command)
    except pb.Invalid as err:
        raise AnswerError(humanize_error(command, err)) from err


def _make_list(value: Any) -> list[Any]:
    """Return a list for something that can be one value as well."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _find_new_state(old: str, entity_id: str, service: str, value: Any) -> str:
    """Return the state that an entity has after an action."""
    domain = entity_id.partition(".")[0]
    if value is not None:
        return str(float(value)) if domain in NUMBERS else str(value)
    if domain not in SWITCHES:
        return old
    if service == "toggle":
        return "off" if old == "on" else "on"
    return SWITCHED.get(service, old)
