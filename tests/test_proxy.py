"""Tests for how apps and tests use the simulated Home Assistant."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import WSMsgType

from builders import TOKEN, Server
from pytest_homeassistant_app import Client, HomeAssistant
from pytest_homeassistant_app.simulated import websocket
from pytest_homeassistant_app.simulated.proxy import OWNER_TOKEN

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class TestHomeAssistant:
    """Tests for the API of Home Assistant, which apps use through the Supervisor."""

    @pytest.fixture
    def core(self, server: Server) -> Client:
        """Provide a client that logs in like apps do."""
        return server.core

    async def test_is_just_set_up(self, core: Client) -> None:
        """It has what a new Home Assistant has."""
        assert (await core.get("/api/config")).json()["state"] == "RUNNING"
        states = (await core.get("/api/states")).json()
        assert "sun.sun" in {state["entity_id"] for state in states}
        target = {"entity_id": "all"}
        response = await core.post("/api/services/light/turn_on", json=target)
        assert response.json() == []
        assert (await core.post("/api/events/mine")).ok

    async def test_sets_a_state(self, core: Client) -> None:
        """A new one is created, without the address that the Supervisor leaves out."""
        new = await core.post("/api/states/light.one", json={"state": "on"})
        assert new.status == 201
        assert "Location" not in new.headers
        response = await core.post("/api/states/light.one", json={})
        assert response.status == 400
        assert response.json()["message"] == "No state specified."
        assert (await core.get("/api/states/light.two")).status == 404

    async def test_refuses_what_it_can_not_read(self, core: Client) -> None:
        """Home Assistant doesn't always tell what is wrong."""
        response = await core.post("/api/states/light.one", data="{")
        assert response.json() == {"message": "Invalid JSON specified."}
        response = await core.post("/api/services/light/gone", json={})
        assert (response.status, response.text) == (400, "400: Bad Request")

    async def test_has_a_stream_of_events(self, core: Client, server: Server) -> None:
        """An app gets what it asks for, and a ping to know that it works."""
        async with core.stream("GET", "/api/stream?restrict=mine") as response:
            assert response.status == 200
            assert await response.content.readuntil(b"\n\n") == b"data: ping\n\n"
            await core.post("/api/events/other")
            await core.post("/api/events/mine", json={"a": 1})
            line = await response.content.readuntil(b"\n\n")
            assert json.loads(line.removeprefix(b"data: "))["data"] == {"a": 1}
        # The next event finds out that nobody listens anymore
        await core.post("/api/events/mine")
        assert server

    async def test_pings_without_events(
        self, core: Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """So the app can find out that the connection is lost."""
        monkeypatch.setattr(websocket, "PING_INTERVAL", 0)
        async with core.stream("GET", "/api/stream?restrict=mine") as response:
            for _ in range(2):
                assert await response.content.readuntil(b"\n\n") == b"data: ping\n\n"

    async def test_gives_the_answer_of_a_test(
        self, core: Client, server: Server
    ) -> None:
        """A test can decide what is in there, for both APIs."""
        states = [{"entity_id": "light.one", "state": "on"}]
        await server.control(
            responses={
                "/core/api/states": states,
                "GET /core/api/other": 1,
                "get_states": states,
            }
        )
        assert (await core.get("/api/states")).json() == states
        assert (await core.get("/api/other")).json() == 1
        async with core.websocket("/websocket") as client:
            await client.receive_json()
            await client.send_json({"type": "auth", "access_token": TOKEN})
            assert (await client.receive_json())["type"] == "auth_ok"
            await client.send_bytes(b"ignored")
            await client.send_json([{"id": 1, "type": "get_states"}])
            assert (await client.receive_json())["result"] == states
            await client.send_json({"id": 2, "type": "ping"})
            assert await client.receive_json() == {"id": 2, "type": "pong"}
            await client.send_json({"id": 3, "type": "nonsense"})
            answer = await client.receive_json()
            assert answer["error"]["code"] == "unknown_command"

    async def test_refuses_a_wrong_login(self, core: Client) -> None:
        """The WebSocket API tells that after connecting."""
        for login in ({"type": "auth", "access_token": "wrong"}, []):
            async with core.websocket("/websocket") as client:
                await client.receive_json()
                await client.send_json(login)
                assert (await client.receive_json())["type"] == "auth_invalid"
        async with core.websocket("/websocket") as client:
            await client.receive_json()
            await client.send_str("{")
            assert (await client.receive()).type is WSMsgType.CLOSE

    async def test_refuses_commands(self, core: Client, server: Server) -> None:
        """The Supervisor does not pass everything on, and can't read everything."""
        async with core.websocket("/websocket") as client:
            await client.receive_json()
            await client.send_json({"type": "auth", "access_token": TOKEN})
            await client.receive_json()
            await client.send_json({"id": 1, "type": "supervisor/api"})
            answer = await client.receive_json()
            assert (answer["id"], answer["error"]["code"]) == (1, "unauthorized")
            # One that isn't allowed is enough to refuse all of them
            await client.send_json(
                [{"id": 2, "type": "ping"}, {"id": 3, "type": "hassio/info"}]
            )
            answer = await client.receive_json()
            assert (answer["id"], answer["error"]["code"]) == (None, "unauthorized")
            await client.send_json(["text"])
            assert (await client.receive_json())["error"]["code"] == "unauthorized"
            await client.send_json({"id": 4, "type": "history/stream"})
            await client.receive_json()
            await client.send_str("{")
            assert (await client.receive()).type is WSMsgType.CLOSE
        assert (await server.control())["unanswered"] == ["WEBSOCKET history/stream"]

    async def test_remembers_what_is_asked(self, core: Client, server: Server) -> None:
        """What has no answer is something that a test may need to give."""
        assert (await core.get("/api/other")).status == 404
        state = await server.control()
        assert state["requests"][-1]["path"] == "/core/api/other"
        assert state["unanswered"] == ["GET /core/api/other"]

    async def test_needs_a_login(self, server: Server) -> None:
        """Only an app that asks for it can use this."""
        response = await server.stranger.get("/core/api/")
        assert response.status == 401
        headers = {"X-Ha-Access": TOKEN}
        assert (await server.stranger.get("/core/api/", headers=headers)).ok
        await server.change_app(homeassistant_api=False)
        response = await server.stranger.get("/core/api/", headers=headers)
        assert response.status == 401

    @pytest.mark.parametrize("allowed", [True, False])
    async def test_knows_the_socket(self, server: Server, *, allowed: bool) -> None:
        """There is no login needed, and it also would not help."""
        await server.change_app(homeassistant_api=allowed)
        connector = aiohttp.UnixConnector(str(server.socket))
        status = 200 if allowed else 403
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get("http://supervisor/core/api/") as response:
                assert response.status == status
            try:
                async with session.ws_connect(
                    "http://supervisor/core/websocket"
                ) as client:
                    await client.receive_json()
                    await client.send_json({"type": "auth"})
                    assert (await client.receive_json())["type"] == "auth_ok"
                    assert allowed
            except aiohttp.WSServerHandshakeError as err:
                assert err.status == status  # noqa: PT017


class TestOwner:
    """Tests for the Home Assistant that the test itself can use."""

    @pytest_asyncio.fixture
    async def homeassistant(self, server: Server) -> AsyncIterator[HomeAssistant]:
        """Provide what the `homeassistant` fixture has with the simulated Supervisor."""

        async def add_demo() -> None:
            await server.front.post("/control/demo")

        instance = HomeAssistant("127.0.0.1", add_demo, real=False)
        instance.attach(server.front.url, OWNER_TOKEN)
        yield instance
        await instance.close()

    async def test_is_what_the_app_sees(
        self, homeassistant: HomeAssistant, server: Server
    ) -> None:
        """The test changes something, and the app notices that."""
        app = server.core
        async with app.websocket("/websocket") as client:
            await client.receive_json()
            await client.send_json({"type": "auth", "access_token": TOKEN})
            await client.receive_json()
            await client.send_json({"id": 1, "type": "subscribe_events"})
            await client.receive_json()
            await homeassistant.set_state("sensor.one", "1", unit="W")
            event = (await client.receive_json())["event"]
            assert event["data"]["new_state"]["attributes"] == {"unit": "W"}

        await app.post("/api/states/sensor.one", json={"state": "2"})
        await homeassistant.wait_for_state("sensor.one", "2")
        requests = (await server.control())["requests"]
        assert [request["path"] for request in requests] == [
            "subscribe_events",
            "/core/api/states/sensor.one",
        ]

    async def test_can_have_the_demo(
        self, homeassistant: HomeAssistant, server: Server
    ) -> None:
        """Everything in there can be used, until the next test."""
        await homeassistant.add_demo()
        light = "light.kitchen_lights"
        await homeassistant.perform_action("light.turn_off", entity_id=light)
        assert (await homeassistant.state(light)).state == "off"
        demo, *_ = await homeassistant.entries("demo")
        assert light in {
            entity.entity_id for entity in await homeassistant.entities(demo)
        }
        await server.front.delete("/control")
        assert light not in {state.entity_id for state in await homeassistant.states()}

    async def test_is_not_for_others(self, server: Server) -> None:
        """The app has to use the Supervisor."""
        assert (await server.front.get("/api/states")).status == 401


async def test_forgets_it_for_open_connections(server: Server) -> None:
    """The tests keep one connection, that has to see the same as all new requests."""
    homeassistant = HomeAssistant("127.0.0.1", AsyncMock(), real=False)
    homeassistant.attach(server.front.url, OWNER_TOKEN)

    async def find_names() -> set[str]:
        states = await homeassistant.call("get_states")
        return {state["entity_id"] for state in states}

    before = await find_names()
    await homeassistant.set_state("light.old", "on")
    assert await find_names() == before | {"light.old"}
    await server.front.delete("/control")
    assert await find_names() == before
    await homeassistant.close()


async def test_changes_answers_for_open_connections(server: Server) -> None:
    """An app that is connected notices another answer, and that it's gone again."""
    async with server.api.websocket("/core/websocket") as client:
        await client.receive_json()
        await client.send_json({"type": "auth", "access_token": TOKEN})
        await client.receive_json()

        async def ask(number: int) -> Any:
            await client.send_json({"id": number, "type": "get_states"})
            return (await client.receive_json())["result"]

        before = await ask(1)
        await server.control(responses={"get_states": ["mine"]})
        assert await ask(2) == ["mine"]
        await server.front.delete("/control/test")
        assert await ask(3) == before


async def test_keeps_an_app_out_of_the_supervisor(server: Server) -> None:
    """Home Assistant has an API for the Supervisor, that is not for apps."""
    for path in ("/api/hassio/info", "/api/hassio_auth", "/api/%2568assio/info"):
        assert (await server.core.get(path)).status == 403


async def test_knows_old_names(server: Server) -> None:
    """Home Assistant itself was called like that before."""
    login = {"Authorization": f"Bearer {TOKEN}"}
    states = await server.api.get("/homeassistant/api/states", headers=login)
    assert states.json()
    async with server.api.websocket("/homeassistant/websocket") as client:
        assert (await client.receive_json())["type"] == "auth_required"
