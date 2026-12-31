"""Tests for the states and actions of the simulated Home Assistant."""

from __future__ import annotations

from typing import Any

import pytest

from pytest_homeassistant_app.simulated.core import (
    AnswerError,
    Core,
    MissingError,
    NoAnswerError,
    ResponseError,
)

LIGHT = "light.kitchen_lights"
STATE = "/states/sensor.one"


@pytest.fixture
def core() -> Core:
    """Provide a Home Assistant that is just set up."""
    return Core()


@pytest.fixture
def demo(core: Core) -> Core:
    """Provide a Home Assistant with the demo in it."""
    core.add_demo()
    return core


async def test_has_states(core: Core) -> None:
    """A state can be set, changed and removed with the REST API."""
    with pytest.raises(MissingError, match="Entity not found"):
        await core.answer_request("GET", STATE, {}, None)
    data = {"state": "on", "attributes": {"brightness": 1}}
    new = await core.answer_request("POST", STATE, {}, data)
    assert (new.status, new.location) == (201, "/api/states/sensor.one")
    found = await core.answer_request("GET", STATE.upper().lower(), {}, None)
    assert found.data == new.data
    everything = await core.answer_request("GET", "/states", {}, None)
    assert new.data in everything.data

    changed = await core.answer_request("POST", STATE, {}, {"state": "on"})
    assert changed.status == 200
    # It replaces everything, so the attributes are gone
    assert changed.data["attributes"] == {}
    assert changed.data["last_changed"] == new.data["last_changed"]
    await core.answer_request("DELETE", STATE, {}, None)
    with pytest.raises(MissingError):
        await core.answer_request("DELETE", STATE, {}, None)


@pytest.mark.parametrize(
    ("entity_id", "data", "message"),
    [
        ("sensor.one", [], "should be a JSON object"),
        ("sensor.one", {}, "No state specified"),
        ("sensor", {"state": "1"}, "Invalid entity ID"),
        ("sensor.one", {"state": "x" * 256}, "Invalid state"),
    ],
)
async def test_refuses_a_state(
    core: Core, entity_id: str, data: Any, message: str
) -> None:
    """Home Assistant tells what is wrong with it."""
    with pytest.raises(AnswerError, match=message):
        await core.answer_request("POST", f"/states/{entity_id}", {}, data)


@pytest.mark.parametrize(
    ("entity_id", "before", "action", "data", "after"),
    [
        (LIGHT, "off", "light.turn_on", {}, "on"),
        (LIGHT, "on", "light.turn_off", {}, "off"),
        (LIGHT, "on", "homeassistant.toggle", {}, "off"),
        (LIGHT, "off", "light.toggle", {}, "on"),
        (LIGHT, "on", "light.turn_on", {}, "on"),
        ("number.volume", "1", "number.set_value", {"value": 2}, "2.0"),
        ("select.speed", "a", "select.select_option", {"option": "b"}, "b"),
        ("date.date", "2020-01-01", "date.set_value", {"date": "2026-01-01"}, None),
    ],
)
async def test_performs_actions(
    demo: Core,
    entity_id: str,
    before: str,
    action: str,
    data: dict[str, Any],
    after: str | None,
) -> None:
    """The actions that are the same everywhere change the state."""
    after = after or data["date"]
    await demo.set_state(entity_id, before, {"a": 1})
    data = {"entity_id": [entity_id, "light.gone"], **data}
    path = f"/services/{action.replace('.', '/')}"
    changed = await demo.answer_request("POST", path, {}, data)
    assert demo.states[entity_id]["state"] == after
    assert demo.states[entity_id]["attributes"] == {"a": 1}
    assert len(changed.data) == (before != after)


async def test_finds_what_an_action_is_for(demo: Core) -> None:
    """That can be a device or an area as well, or everything there is."""
    entity = next(
        entity
        for entity in demo.registries["entity"]
        if entity["entity_id"] == LIGHT and entity["device_id"]
    )
    (device,) = (
        device
        for device in demo.registries["device"]
        if device["id"] == entity["device_id"]
    )
    for target in (
        {"device_id": entity["device_id"]},
        {"area_id": [entity["area_id"] or device["area_id"]]},
        {"entity_id": "all"},
    ):
        await demo.set_state(LIGHT, "off", {})
        await demo.perform_action("light", "turn_on", target)
        assert demo.states[LIGHT]["state"] == "on", target


async def test_only_changes_real_entities(demo: Core) -> None:
    """A state that someone made has no integration behind it to do something."""
    await demo.set_state("light.made_up", "off", {})
    await demo.perform_action("light", "turn_on", {"entity_id": "light.made_up"})
    assert demo.states["light.made_up"]["state"] == "off"


async def test_leaves_other_entities_alone(demo: Core) -> None:
    """An action of an entity that isn't a switch does nothing here."""
    lock = next(name for name in demo.states if name.startswith("lock."))
    before = demo.states[lock]
    await demo.perform_action("lock", "lock", {"entity_id": lock})
    assert demo.states[lock] == before


@pytest.mark.parametrize(
    ("action", "data", "wants_response", "error"),
    [
        ("light/gone", {}, False, AnswerError),
        ("gone/turn_on", {}, False, AnswerError),
        ("light/turn_on", {}, False, AnswerError),
        ("number/set_value", {"entity_id": "number.volume"}, False, AnswerError),
        ("light/turn_on", {"entity_id": LIGHT}, True, ResponseError),
        ("weather/get_forecasts", {"entity_id": "all"}, False, ResponseError),
        ("weather/get_forecasts", {"entity_id": "all"}, True, NoAnswerError),
    ],
)
async def test_refuses_actions(
    demo: Core,
    action: str,
    data: dict[str, Any],
    error: type[Exception],
    *,
    wants_response: bool,
) -> None:
    """An action has to be there, and get what it needs."""
    query = {"return_response": ""} if wants_response else {}
    with pytest.raises(error):
        await demo.answer_request("POST", f"/services/{action}", query, data)


async def test_has_actions_of_integrations(core: Core) -> None:
    """These are only there as long as the integration is."""
    action = ("demo", "randomize_device_tracker_data", {})
    with pytest.raises(MissingError, match="not found"):
        await core.perform_action(*action)
    core.add_demo()
    assert await core.perform_action(*action) == []


async def test_fires_events(core: Core) -> None:
    """An event has data, or nothing at all."""
    heard: list[dict[str, Any]] = []

    async def listen(event: dict[str, Any]) -> None:
        heard.append(event)

    core.listeners.append(listen)
    await core.answer_request("POST", "/events/mine", {}, {"a": 1})
    await core.answer_request("POST", "/events/mine", {}, None)
    with pytest.raises(AnswerError, match="JSON object"):
        await core.answer_request("POST", "/events/mine", {}, [1])
    assert [event["data"] for event in heard] == [{"a": 1}, {}]


@pytest.mark.parametrize(
    "path",
    ["/", "/components", "/config", "/core/state", "/events", "/services", "/states"],
)
async def test_tells_about_itself(core: Core, path: str) -> None:
    """All of these work in a Home Assistant that is just set up."""
    assert (await core.answer_request("GET", path, {}, None)).data


async def test_does_not_know_everything(core: Core) -> None:
    """Something else can be right, so this is not an error of the app."""
    with pytest.raises(NoAnswerError):
        await core.answer_request("GET", "/calendars", {}, None)
    with pytest.raises(NoAnswerError):
        await core.answer_command({"type": "history/stream"})


async def test_has_the_demo(core: Core) -> None:
    """What was recorded has entities with devices, areas and an integration."""
    assert not await core.answer_command(
        {"type": "config_entries/get", "domain": "demo"}
    )
    core.add_demo()
    entries = await core.answer_command(
        {"type": "config_entries/get", "domain": "demo"}
    )
    assert [entry["title"] for entry in entries] == ["Demo"]
    assert len(core.states) > 100
    entities = await core.answer_command({"type": "config/entity_registry/list"})
    devices = await core.answer_command({"type": "config/device_registry/list"})
    known = {device["id"] for device in devices}
    assert {entity["device_id"] for entity in entities} - known <= {None}
    services = (await core.answer_request("GET", "/services", {}, None)).data
    assert "light" in {service["domain"] for service in services}

    core.clear()
    assert LIGHT not in core.states
