"""Tests for talking to Home Assistant, with something that only acts like it."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from pytest_homeassistant_app import (
    ConfigEntry,
    Flow,
    HomeAssistant,
    HomeAssistantError,
    State,
)
from pytest_homeassistant_app import homeassistant as module

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

FLOW = "/api/config/config_entries/flow"


class FakeHomeAssistant:
    """The answers to commands and requests, and which of those there were."""

    def __init__(self) -> None:
        """Start with what is needed to connect."""
        self.asked: list[Any] = []
        self.bodies: dict[str, Any] = {}
        # Whether logging in takes forever
        self.is_slow = False
        # What a request gets if there is no answer for it
        self.status = 404
        self.auth = "auth_ok"
        self.commands: dict[str, Any] = {
            "auth/long_lived_access_token": "token",
            "config_entries/get": [],
        }
        self.requests: dict[str, Any] = {
            "GET /api/onboarding": [],
            "POST /api/onboarding/users": {"auth_code": "code"},
            "POST /api/onboarding/core_config": {},
            "POST /api/onboarding/analytics": {},
            "POST /api/onboarding/integration": {},
            "POST /auth/token": {"access_token": "first"},
        }

    async def handle_request(self, request: web.Request) -> web.Response:
        """Answer a request."""
        call = f"{request.method} {request.path}"
        self.asked.append(call)
        if request.content_type == "application/json" and request.can_read_body:
            self.bodies[request.path] = await request.json()
        answer = self.requests.get(call)
        if isinstance(answer, str):
            return web.Response(text=answer)
        return web.json_response(answer, status=self.status if answer is None else 200)

    async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        """Answer commands."""
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        await websocket.send_json({"type": "auth_required"})
        await websocket.receive_json()
        if self.is_slow:
            # The other side closes the connection when it has waited enough
            await websocket.receive()
            return websocket
        await websocket.send_json({"type": self.auth})
        async for message in websocket:
            command = message.json()
            self.asked.append(command)
            answer = self.commands.get(command["type"])
            # Events can come in between
            await websocket.send_json({"id": command["id"], "type": "event"})
            await websocket.send_json(
                {
                    "id": command["id"],
                    "type": "result",
                    "success": answer is not None,
                    "result": answer,
                    "error": {"message": f"No {command['type']}"},
                }
            )
        return websocket


@pytest.fixture
def fake() -> FakeHomeAssistant:
    """Provide the answers."""
    return FakeHomeAssistant()


@pytest_asyncio.fixture
async def unconnected(
    fake: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Provide a client that did not connect yet."""
    app = web.Application()
    app.router.add_get("/api/websocket", fake.handle_websocket)
    app.router.add_route("*", "/{path:.*}", fake.handle_request)
    async with TestServer(app) as server:
        monkeypatch.setattr(module, "WORKING_PORTS", (1, server.port))
        instance = HomeAssistant("127.0.0.1", AsyncMock())
        yield instance
        await instance.close()


@pytest_asyncio.fixture
async def homeassistant(unconnected: HomeAssistant) -> HomeAssistant:
    """Provide a client that is connected."""
    assert await unconnected.connect()
    return unconnected


async def test_waits_for_home_assistant(
    unconnected: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """The page that is shown while it's being installed is not enough."""
    fake.requests["GET /api/onboarding"] = "Preparing Home Assistant"
    assert not await unconnected.connect()
    fake.requests["GET /api/onboarding"] = []
    assert await unconnected.connect()


async def test_closes_without_connecting() -> None:
    """There is nothing to close if it never started."""
    await HomeAssistant("127.0.0.1", AsyncMock()).close()


async def test_needs_to_be_let_in(
    unconnected: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """A login that doesn't work is reported."""
    fake.auth = "auth_invalid"
    with pytest.raises(HomeAssistantError, match="does not let us in"):
        await unconnected.connect()


async def test_connects_again(homeassistant: HomeAssistant) -> None:
    """A connection that was lost, like by a restart, is opened again."""
    assert homeassistant._websocket
    await homeassistant._websocket.close()
    assert await homeassistant.entries() == []


async def test_reports_what_does_not_work(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """The error of Home Assistant is passed on."""
    with pytest.raises(HomeAssistantError, match="No something"):
        await homeassistant.call("something")
    with pytest.raises(HomeAssistantError, match="GET /api/nope gave 404"):
        await homeassistant.get("/api/nope")
    fake.status = 500
    with pytest.raises(HomeAssistantError, match="GET /api/nope gave 500"):
        await homeassistant.get("/api/nope")


async def test_gets_text(homeassistant: HomeAssistant, fake: FakeHomeAssistant) -> None:
    """Not everything is JSON."""
    fake.requests["GET /api/error_log"] = "All is well"
    assert await homeassistant.get("/api/error_log") == "All is well"


async def test_performs_an_action(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """An action has data, and can give a response."""
    fake.commands["call_service"] = {"context": {}, "response": {"one": 1}}
    response = await homeassistant.perform_action(
        "example.count", return_response=True, entity_id="sensor.one"
    )
    assert response == {"one": 1}
    asked = fake.asked[-1]
    assert (asked["domain"], asked["service"]) == ("example", "count")
    assert asked["service_data"] == {"entity_id": "sensor.one"}


async def test_finds_what_an_integration_added(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """Only the devices and entities of that integration are returned."""
    fake.commands["config/device_registry/list"] = [
        {"id": "1", "config_entries": ["one", "two"], "name": "Mine"},
        {"id": "2", "config_entries": ["two"], "name": "Other"},
        {"id": "3", "config_entry_id": "one", "name": "Part of mine"},
    ]
    fake.commands["config/entity_registry/list"] = [
        {"entity_id": "sensor.one", "config_entry_id": "one", "device_id": "1"},
        {"entity_id": "sensor.two", "config_entry_id": None, "device_id": None},
    ]
    entry = ConfigEntry("one", "example", "Example", "loaded", None)
    device, part = await homeassistant.devices(entry)
    assert part.name == "Part of mine"
    (entity,) = await homeassistant.entities(entry)
    assert device.name == "Mine"
    assert entity.device_id == device.id


async def test_filters_states(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """The states are those of everything, or of one domain."""
    fake.requests["GET /api/states"] = [
        {"entity_id": "light.one", "state": "on", "attributes": {}},
        {"entity_id": "sensor.one", "state": "1", "attributes": {}},
    ]
    assert len(await homeassistant.states()) == 2
    assert await homeassistant.states("light") == [State("light.one", "on", {})]


async def test_waits_for_a_state(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """The entity has to be there, and have the right state."""
    with pytest.raises(pytest.fail.Exception, match=r"light\.one did not become on"):
        await homeassistant.wait_for_state("light.one", "on", timeout=0.1)
    fake.requests["GET /api/states/light.one"] = {
        "entity_id": "light.one",
        "state": "on",
        "attributes": {"brightness": 1},
    }
    with pytest.raises(pytest.fail.Exception, match=r"light\.one did not become off"):
        await homeassistant.wait_for_state("light.one", "off", timeout=0.1)
    state = await homeassistant.wait_for_state("light.one", "on")
    assert state == State("light.one", "on", {"brightness": 1})


async def test_waits_for_an_entry(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """An integration has to work, and otherwise it's told why it doesn't."""
    with pytest.raises(pytest.fail.Exception, match=r"did not load.*not set up"):
        await homeassistant.wait_for_entry("example", timeout=0.1)
    entry = {"entry_id": "one", "state": "setup_retry", "reason": "Offline"}
    fake.commands["config_entries/get"] = [entry]
    with pytest.raises(pytest.fail.Exception, match="setup_retry, Offline"):
        await homeassistant.wait_for_entry("example", timeout=0.1)
    entry["state"] = "loaded"
    assert (await homeassistant.wait_for_entry("example")).entry_id == "one"


async def test_waits_for_discovery(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """Only a discovery by the Supervisor counts."""
    fake.commands["config_entries/flow/progress"] = flows = [
        {"handler": "other", "context": {"source": "hassio"}, "flow_id": "1"},
        {"handler": "example", "context": {"source": "zeroconf"}, "flow_id": "2"},
    ]
    with pytest.raises(pytest.fail.Exception, match="did not discover example"):
        await homeassistant.wait_for_discovery("example", timeout=0.1)
    flows.append(
        {"handler": "example", "context": {"source": "hassio"}, "flow_id": "3"}
    )
    fake.requests[f"GET {FLOW}/3"] = {"type": "form", "step_id": "confirm"}
    flow = await homeassistant.wait_for_discovery("example")
    assert (flow.type, flow.step, flow.errors) == ("form", "confirm", {})


async def test_sets_up_an_integration(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """A flow goes from step to step, until there is an entry."""
    fake.requests[f"POST {FLOW}"] = {"type": "form", "flow_id": "1"}
    fake.requests[f"POST {FLOW}/1"] = {
        "type": "create_entry",
        "result": {"entry_id": "one"},
    }
    flow = await homeassistant.start_flow("example")
    with pytest.raises(pytest.fail.Exception, match="not set up"):
        _ = flow.entry
    assert isinstance(await flow.submit(host="example"), Flow)
    assert flow.entry.entry_id == "one"


async def test_removes_what_a_test_added(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """Integrations and users are gone after a test, except those of before."""
    homeassistant._entries = {"old"}
    fake.commands["config_entries/get"] = [{"entry_id": "old"}, {"entry_id": "new"}]
    fake.commands["config/auth/create"] = {"user": {"id": "someone"}}
    fake.commands["config/auth_provider/homeassistant/create"] = {}
    fake.commands["config/auth/delete"] = {}
    fake.requests["DELETE /api/config/config_entries/entry/new"] = {}
    await homeassistant.add_user("me", "secret")
    fake.asked.clear()
    await homeassistant.reset()
    assert fake.asked[1] == "DELETE /api/config/config_entries/entry/new"
    assert fake.asked[2]["user_id"] == "someone"
    assert len(fake.asked) == 3


async def test_knows_its_users(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """A user of the test can open the app, and is gone after it."""
    assert homeassistant.find_user("me") is None
    fake.commands["config/auth/create"] = {"user": {"id": "one"}}
    fake.commands["config/auth_provider/homeassistant/create"] = {}
    fake.commands["config/auth/delete"] = {}
    assert await homeassistant.add_user("me", "secret") == "one"
    assert homeassistant.find_user("me") == "one"
    await homeassistant.reset()
    assert homeassistant.find_user("me") is None


async def test_restores_states(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """A state that a test made is gone after it, and others are like they were."""
    before = {"entity_id": "sun.sun", "state": "up", "attributes": {"a": 1}}
    fake.requests["GET /api/states/sun.sun"] = before
    fake.requests["POST /api/states/sun.sun"] = before
    fake.requests["POST /api/states/light.new"] = before
    for _ in range(2):
        await homeassistant.set_state("sun.sun", "down")
        await homeassistant.set_state("light.new", "on")
    assert fake.asked.count("GET /api/states/sun.sun") == 1

    # It's only forgotten if removing it works
    fake.status = 500
    with pytest.raises(HomeAssistantError, match=r"DELETE .* gave 500"):
        await homeassistant.reset()
    fake.status = 404
    for expected in (
        ["DELETE /api/states/light.new"],
        [],
    ):
        fake.asked.clear()
        await homeassistant.reset()
        assert [call for call in fake.asked if "states" in call] == expected
    assert fake.bodies["/api/states/sun.sun"] == {"state": "up", "attributes": {"a": 1}}


async def test_opens_a_new_connection_after_an_interruption(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """A wait can end in the middle of logging in."""
    await homeassistant._websocket.close()
    fake.is_slow = True
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await homeassistant.entries()
    fake.is_slow = False
    assert await homeassistant.entries() == []


async def test_adds_the_demo() -> None:
    """How that works is up to the Supervisor."""
    add_demo = AsyncMock()
    await HomeAssistant("127.0.0.1", add_demo).add_demo()
    add_demo.assert_awaited_once()


async def test_waits_for_a_restart(
    homeassistant: HomeAssistant, fake: FakeHomeAssistant
) -> None:
    """The connection for commands is opened again after that."""
    with pytest.raises(pytest.fail.Exception, match="did not start"):
        await homeassistant.wait_until_running(timeout=0.1)
    fake.requests["GET /api/config"] = {"state": "RUNNING"}
    await homeassistant.wait_until_running()
    assert await homeassistant.entries() == []


async def test_needs_a_real_one_for_integrations() -> None:
    """A simulation can't set up anything, so these tests are skipped."""
    simulation = HomeAssistant("127.0.0.1", AsyncMock(), real=False)
    entry = ConfigEntry("one", "example", "Example", "loaded", None)
    for needs_real in (
        simulation.start_flow("example"),
        simulation.wait_for_discovery("example"),
        simulation.wait_for_entry("example"),
        simulation.reload_entry(entry),
        simulation.remove_entry(entry),
    ):
        with pytest.raises(pytest.skip.Exception, match="use --supervisor"):
            await needs_real
