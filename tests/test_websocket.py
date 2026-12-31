"""Tests for the WebSocket API of the simulated Home Assistant."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from pytest_homeassistant_app.simulated.core import Core
from pytest_homeassistant_app.simulated.websocket import Connection

LIGHT = "light.kitchen_lights"


class Listener:
    """A client of the WebSocket API, that remembers what it gets."""

    def __init__(self, core: Core) -> None:
        """Connect."""
        self.websocket = AsyncMock()
        self.connection = Connection(core, self.websocket)
        self._number = 0

    async def send(self, kind: str, **data: Any) -> dict[str, Any]:
        """Send a command, and return the answer."""
        self._number += 1
        self.websocket.send_json.reset_mock()
        await self.connection.receive({"id": self._number, "type": kind, **data})
        answer = next(
            call.args[0]
            for call in self.websocket.send_json.await_args_list
            if call.args[0]["type"] != "event"
        )
        assert answer["id"] == self._number
        return answer

    def events(self) -> list[dict[str, Any]]:
        """Return the events since the last command."""
        return [
            call.args[0]["event"]
            for call in self.websocket.send_json.await_args_list
            if call.args[0]["type"] == "event"
        ]


@pytest.fixture
def core() -> Core:
    """Provide a Home Assistant that is just set up, without anything in it."""
    instance = Core()
    instance.states.clear()
    return instance


async def test_tells_what_happens(core: Core) -> None:
    """Clients get the events that they asked for."""
    one, everything = Listener(core), Listener(core)
    await one.send("subscribe_events", event_type="mine")
    await everything.send("subscribe_events", event_type="*")

    await core.fire("mine", {"a": 1})
    await core.set_state("light.one", "on", {})
    assert [event["event_type"] for event in one.events()] == ["mine"]
    assert one.events()[0]["data"] == {"a": 1}
    _, changed = everything.events()
    assert changed["event_type"] == "state_changed"
    assert changed["data"]["old_state"] is None
    assert changed["data"]["new_state"]["state"] == "on"

    # There is nothing to tell if it stays the same
    await core.set_state("light.one", "on", {})
    assert len(everything.events()) == 2
    await core.remove_state("light.one")
    assert everything.events()[-1]["data"]["new_state"] is None

    await everything.send("unsubscribe_events", subscription=1)
    await core.fire("mine", {})
    assert everything.events() == []
    gone = await everything.send("unsubscribe_events", subscription=1)
    assert gone["error"]["code"] == "not_found"
    one.connection.close()
    assert len(core.listeners) == 1


async def test_continues_without_clients_that_are_gone(core: Core) -> None:
    """One lost connection is not a problem for the others."""
    gone, other = Listener(core), Listener(core)
    await gone.send("subscribe_events")
    await other.send("subscribe_events")
    gone.websocket.send_json.side_effect = ConnectionResetError
    await core.fire("mine", {})
    assert len(other.events()) == 1


async def test_tells_about_entities(core: Core) -> None:
    """Frontends use this to keep up with many entities at once."""
    await core.set_state("light.one", "on", {"brightness": 1, "color": 2})
    everything, some = Listener(core), Listener(core)
    await everything.send("subscribe_entities")
    (first,) = everything.events()
    assert first["a"]["light.one"]["s"] == "on"
    assert first["a"]["light.one"]["a"] == {"brightness": 1, "color": 2}
    await some.send("subscribe_entities", entity_ids="light.two")
    assert some.events() == [{"a": {}}]

    await core.set_state("light.one", "off", {"brightness": 2})
    await core.set_state("light.one", "off", {"brightness": 3})
    await core.set_state("light.one", "on", {"brightness": 3})
    await core.set_state("light.two", "on", {})
    await core.remove_state("light.one")
    changed, updated, only_state, added, removed = everything.events()[1:]
    change = changed["c"]["light.one"]
    # Only what is different
    assert change["+"]["s"] == "off"
    assert change["+"]["a"] == {"brightness": 2}
    assert change["-"] == {"a": ["color"]}
    assert set(updated["c"]["light.one"]["+"]) == {"a", "lu"}
    assert "a" not in only_state["c"]["light.one"]["+"]
    assert added["a"]["light.two"]["s"] == "on"
    assert removed == {"r": ["light.one"]}
    assert len(some.events()) == 2


async def test_does_not_know_all_filters(core: Core) -> None:
    """The real one has these, so an app that uses them is not wrong."""
    answer = await Listener(core).send("subscribe_entities", include={})
    assert answer["error"]["code"] == "unknown_command"


async def test_answers_commands() -> None:
    """Commands do the same as requests."""
    core = Core()
    core.add_demo()
    client = Listener(core)
    await core.set_state(LIGHT, "off", {})
    target = {"entity_id": LIGHT}
    await client.send("call_service", domain="light", service="turn_on", target=target)
    states = (await client.send("get_states"))["result"]
    (state,) = (state for state in states if state["entity_id"] == LIGHT)
    assert state["state"] == "on"

    await client.send("subscribe_events", event_type="mine")
    await client.send("fire_event", event_type="mine")
    assert len(client.events()) == 1
    assert (await client.send("nonsense"))["error"]["code"] == "unknown_command"
    gone = await client.send("call_service", domain="light", service="gone")
    assert gone["error"]["code"] == "not_found"
    wrong = await client.send("call_service", domain="light")
    assert wrong["error"]["code"] == "invalid_format"


@pytest.mark.parametrize(
    "message",
    ["text", {"type": "ping"}, {"id": "1", "type": "ping"}, {"id": 0, "type": "ping"}],
)
async def test_needs_a_number_and_type(core: Core, message: Any) -> None:
    """Something else is not a command."""
    client = Listener(core)
    await client.connection.receive(message)
    answer = client.websocket.send_json.await_args.args[0]
    assert answer["error"]["code"] == "invalid_format"


async def test_needs_a_new_number(core: Core) -> None:
    """Otherwise nobody knows what an answer is for."""
    client = Listener(core)
    ping = {"id": 5, "type": "ping"}
    await client.connection.receive([ping, ping])
    pong, refused = (
        call.args[0] for call in client.websocket.send_json.await_args_list
    )
    assert pong == {"id": 5, "type": "pong"}
    assert refused["error"]["code"] == "id_reuse"
