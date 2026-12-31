"""A client for Home Assistant, for the real one as well as the simulated one."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from .helpers import run_all, wait_until

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

OWNER = ("owner", "owner-password")
WORKING_PORTS = (80, 8123)


class HomeAssistantError(Exception):
    """Home Assistant could not do something."""


class NotFoundError(HomeAssistantError):
    """Home Assistant does not have what was asked for."""


@dataclass(frozen=True)
class State:
    """The state of an entity."""

    entity_id: str
    state: str
    attributes: dict[str, Any]


@dataclass(frozen=True)
class ConfigEntry:
    """An integration that is set up."""

    entry_id: str
    domain: str
    title: str
    # Like `loaded`, or `setup_retry` if it can't connect
    state: str
    reason: str | None


@dataclass(frozen=True)
class Entity:
    """An entity that an integration has added."""

    entity_id: str
    unique_id: str
    platform: str
    device_id: str | None
    disabled_by: str | None


@dataclass(frozen=True)
class Device:
    """A device that an integration has added."""

    id: str
    name: str | None
    manufacturer: str | None
    model: str | None
    sw_version: str | None


def pick[ModelT](model: type[ModelT], data: dict[str, Any]) -> ModelT:
    """Return the part of an answer that a model has."""
    return model(**{name: data.get(name) for name in inspect.get_annotations(model)})


class Flow:
    """The setup of an integration, that is in progress."""

    data: dict[str, Any]

    def __init__(self, homeassistant: HomeAssistant, data: dict[str, Any]) -> None:
        """Use a flow that was started."""
        self._homeassistant = homeassistant
        self.data = data

    @property
    def type(self) -> str:
        """What it wants, like a `form`, or that it's done, like `create_entry`."""
        return self.data["type"]

    @property
    def step(self) -> str | None:
        """The step it's in."""
        return self.data.get("step_id")

    @property
    def errors(self) -> dict[str, str]:
        """What is wrong with what was entered."""
        return self.data.get("errors") or {}

    @property
    def entry(self) -> ConfigEntry:
        """The integration that was set up."""
        if self.type != "create_entry":
            pytest.fail(f"The integration is not set up: {self.data}")
        return pick(ConfigEntry, self.data["result"])

    async def submit(self, **data: Any) -> Flow:
        """Enter something, and go to the next step."""
        path = f"/api/config/config_entries/flow/{self.data['flow_id']}"
        self.data = await self._homeassistant.post(path, data)
        return self


class HomeAssistant:
    """A Home Assistant, and what to do with it in tests."""

    def __init__(
        self, host: str, add_demo: Callable[[], Awaitable[None]], *, real: bool = True
    ) -> None:
        """Remember where it is, and what its Supervisor can do with it."""
        self._add_demo = add_demo
        self._host = host
        self._real = real
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None
        self._token = ""
        self._websocket: aiohttp.ClientWebSocketResponse | None = None
        self._entries: set[str] = set()
        self._users: dict[str, str] = {}
        # What the entities were that a test has set the state of, if they were there
        self._states: dict[str, dict[str, Any] | None] = {}
        self.url = ""

    async def connect(self) -> bool:
        """Set up Home Assistant as a new user would, if it's ready for that."""
        if not self._session:
            self._session = aiohttp.ClientSession()
        for port in WORKING_PORTS:
            url = f"http://{self._host}" + ("" if port == 80 else f":{port}")
            try:
                async with self._session.get(
                    f"{url}/api/onboarding",
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as response:
                    # The page that is there while it's being installed has none
                    if response.status != 200 or "json" not in response.content_type:
                        continue
            except (aiohttp.ClientError, TimeoutError):
                continue
            self.url = url
            await self._onboard()
            return True
        return False

    async def _onboard(self) -> None:
        """Create the owner, and log in."""
        client_id = f"{self.url}/"
        username, password = OWNER
        user = await self.post(
            "/api/onboarding/users",
            {
                "client_id": client_id,
                "language": "en",
                "name": "Owner",
                "password": password,
                "username": username,
            },
        )
        assert self._session  # noqa: S101
        async with self._session.post(
            f"{self.url}/auth/token",
            data={
                "client_id": client_id,
                "code": user["auth_code"],
                "grant_type": "authorization_code",
            },
        ) as response:
            tokens = await response.json()
        self._token = tokens["access_token"]
        await self._open_websocket()

        await self.post("/api/onboarding/core_config", {})
        await self.post("/api/onboarding/analytics", {})
        await self.post(
            "/api/onboarding/integration",
            {"client_id": client_id, "redirect_uri": client_id},
        )

        # The token above is only valid for a while
        self._token = await self.call(
            "auth/long_lived_access_token", client_name="Tests", lifespan=1
        )
        self._entries = {entry.entry_id for entry in await self.entries()}

    async def _open_websocket(self) -> None:
        """Open the connection for commands."""
        assert self._session  # noqa: S101
        websocket = await self._session.ws_connect(
            f"{self.url}/api/websocket", heartbeat=30, max_msg_size=0
        )
        try:
            await websocket.receive_json()
            await websocket.send_json({"type": "auth", "access_token": self._token})
            if (answer := await websocket.receive_json())["type"] != "auth_ok":
                msg = f"Home Assistant does not let us in: {answer}"
                raise HomeAssistantError(msg)
        except BaseException:
            await websocket.close()
            raise
        # Not before this, as a wait that ends can interrupt it at any moment
        self._websocket = websocket

    def attach(self, url: str, token: str) -> None:
        """Use a Home Assistant that is set up already."""
        self._session = aiohttp.ClientSession()
        self._token = token
        self.url = url

    def _needs_real(self) -> None:
        """Skip the test if this is only a simulation."""
        if not self._real:
            pytest.skip("Integrations need a real Home Assistant, use --supervisor")

    async def add_demo(self) -> None:
        """Fill Home Assistant with the demo and kitchen sink integrations.

        These have entities of all kinds, with devices, areas and services.
        """
        await self._add_demo()

    async def close(self) -> None:
        """Close all connections."""
        await run_all(
            *([self._websocket.close] if self._websocket else []),
            *([self._session.close] if self._session else []),
        )

    async def call(self, command: str, **data: Any) -> Any:
        """Call a command of the WebSocket API, and return its result."""
        async with self._lock:
            if not self._websocket or self._websocket.closed:
                await self._open_websocket()
            assert self._websocket  # noqa: S101
            number = next(self._ids)
            await self._websocket.send_json({"id": number, "type": command, **data})
            while True:
                answer = await self._websocket.receive_json()
                if answer.get("id") == number and answer["type"] == "result":
                    break
        if not answer["success"]:
            raise HomeAssistantError(answer["error"]["message"])
        return answer["result"]

    async def _request(
        self,
        method: str,
        path: str,
        data: Any = None,
    ) -> Any:
        """Send a request to the REST API, and return the answer."""
        assert self._session  # noqa: S101
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        async with self._session.request(
            method, f"{self.url}{path}", json=data, headers=headers
        ) as response:
            if response.status >= 400:
                msg = f"{method} {path} gave {response.status}: {await response.text()}"
                if response.status == HTTPStatus.NOT_FOUND:
                    raise NotFoundError(msg)
                raise HomeAssistantError(msg)
            if response.content_type == "application/json":
                return await response.json()
            return await response.text()

    async def get(self, path: str) -> Any:
        """Get something from the REST API."""
        return await self._request("GET", path)

    async def post(self, path: str, data: Any = None) -> Any:
        """Send something to the REST API."""
        return await self._request("POST", path, data)

    async def version(self) -> str:
        """Return the version of Home Assistant."""
        return (await self.get("/api/config"))["version"]

    async def state(self, entity_id: str) -> State:
        """Return the state of an entity."""
        return pick(State, await self.get(f"/api/states/{entity_id}"))

    async def states(self, domain: str | None = None) -> list[State]:
        """Return the states of all entities, or those of one domain."""
        return [
            pick(State, state)
            for state in await self.get("/api/states")
            if domain in (None, state["entity_id"].partition(".")[0])
        ]

    async def set_state(self, entity_id: str, state: str, **attributes: Any) -> State:
        """Set the state of an entity, which doesn't have to exist.

        Use this for apps that do something with entities.
        """
        if entity_id not in self._states:
            self._states[entity_id] = await self._find_state(entity_id)
        data = {"state": state, "attributes": attributes}
        return pick(State, await self.post(f"/api/states/{entity_id}", data))

    async def _find_state(self, entity_id: str) -> dict[str, Any] | None:
        """Return what has to be set to get the state that an entity has now."""
        try:
            state = await self.get(f"/api/states/{entity_id}")
        except NotFoundError:
            return None
        return {"state": state["state"], "attributes": state["attributes"]}

    async def wait_until_running(self, timeout: float = 300) -> None:
        """Wait until Home Assistant has started, for after a restart."""
        # The connection for commands does not survive that
        if self._websocket:
            await self._websocket.close()
            self._websocket = None

        async def running() -> bool:
            try:
                return (await self.get("/api/config"))["state"] == "RUNNING"
            except (aiohttp.ClientError, HomeAssistantError, TimeoutError):
                return False

        await wait_until(running, "Home Assistant did not start", timeout=timeout)

    async def wait_for_state(
        self, entity_id: str, state: str, timeout: float = 60
    ) -> State:
        """Wait until an entity has a state, and return it with its attributes."""

        async def has_state() -> State | None:
            try:
                found = await self.state(entity_id)
            except HomeAssistantError:
                return None
            return found if found.state == state else None

        what = f"{entity_id} did not become {state}"
        found = await wait_until(has_state, what, timeout=timeout)
        assert found  # noqa: S101
        return found

    async def perform_action(
        self, action: str, *, return_response: bool = False, **data: Any
    ) -> Any:
        """Perform an action, like `light.turn_on`, and return its response if asked."""
        domain, _, service = action.partition(".")
        result = await self.call(
            "call_service",
            domain=domain,
            return_response=return_response,
            service=service,
            service_data=data,
        )
        return result.get("response")

    async def entries(self, domain: str | None = None) -> list[ConfigEntry]:
        """Return the integrations that are set up."""
        extra = {"domain": domain} if domain else {}
        entries = await self.call("config_entries/get", **extra)
        return [pick(ConfigEntry, entry) for entry in entries]

    async def reload_entry(self, entry: ConfigEntry) -> None:
        """Set up an integration again, like after the app has changed."""
        self._needs_real()
        path = f"/api/config/config_entries/entry/{entry.entry_id}/reload"
        await self.post(path)

    async def remove_entry(self, entry: ConfigEntry) -> None:
        """Remove an integration."""
        self._needs_real()
        path = f"/api/config/config_entries/entry/{entry.entry_id}"
        await self._request("DELETE", path)

    async def entities(self, entry: ConfigEntry) -> list[Entity]:
        """Return the entities that an integration has added."""
        return [
            pick(Entity, entity)
            for entity in await self.call("config/entity_registry/list")
            if entity["config_entry_id"] == entry.entry_id
        ]

    async def devices(self, entry: ConfigEntry) -> list[Device]:
        """Return the devices that an integration has added."""
        return [
            pick(Device, device)
            for device in await self.call("config/device_registry/list")
            # Not all kinds of devices have both
            if entry.entry_id
            in (device.get("config_entry_id"), *device.get("config_entries", ()))
        ]

    async def start_flow(self, domain: str) -> Flow:
        """Start setting up an integration, as if a user adds it."""
        self._needs_real()
        data = {"handler": domain, "show_advanced_options": False}
        return Flow(self, await self.post("/api/config/config_entries/flow", data))

    async def wait_for_discovery(
        self,
        domain: str,
        timeout: float = 60,
    ) -> Flow:
        """Wait until the app is discovered, and return the setup of its integration."""
        self._needs_real()

        async def discovered() -> Flow | None:
            for flow in await self.call("config_entries/flow/progress"):
                if flow["handler"] == domain and flow["context"]["source"] == "hassio":
                    path = f"/api/config/config_entries/flow/{flow['flow_id']}"
                    return Flow(self, await self.get(path))
            return None

        what = f"Home Assistant did not discover {domain}"
        flow = await wait_until(discovered, what, timeout=timeout)
        assert flow  # noqa: S101
        return flow

    async def wait_for_entry(
        self,
        domain: str,
        timeout: float = 60,
    ) -> ConfigEntry:
        """Wait until an integration is set up and works, and return its entry."""
        self._needs_real()
        entries: list[ConfigEntry] = []

        async def loaded() -> ConfigEntry | None:
            entries[:] = await self.entries(domain)
            return next((entry for entry in entries if entry.state == "loaded"), None)

        def describe() -> str:
            states = [f"{entry.state}, {entry.reason}" for entry in entries]
            return f"{domain} did not load ({'; '.join(states) or 'not set up'})"

        entry = await wait_until(loaded, describe, timeout=timeout)
        assert entry  # noqa: S101
        return entry

    async def add_user(
        self, username: str, password: str, *, admin: bool = False
    ) -> str:
        """Add a user who can log in, and return the ID that they get."""
        answer = await self.call(
            "config/auth/create",
            name=username,
            group_ids=["system-admin" if admin else "system-users"],
            local_only=False,
        )
        user_id: str = answer["user"]["id"]
        self._users[username] = user_id
        await self.call(
            "config/auth_provider/homeassistant/create",
            user_id=user_id,
            username=username,
            password=password,
        )
        return user_id

    def find_user(self, username: str) -> str | None:
        """Return the ID of a user that the test has added, if there is one."""
        return self._users.get(username)

    async def reset(self) -> None:
        """Remove the integrations, users and states that a test has added."""
        for entry in await self.entries():
            if entry.entry_id not in self._entries:
                await self.remove_entry(entry)
        # Only forget these if it works, so the next reset tries it again
        while self._users:
            username, user_id = next(iter(self._users.items()))
            await self.call("config/auth/delete", user_id=user_id)
            del self._users[username]
        while self._states:
            entity_id, before = next(iter(self._states.items()))
            if before:
                await self._request("POST", f"/api/states/{entity_id}", before)
            else:
                with contextlib.suppress(NotFoundError):
                    # The app can have removed it already
                    await self._request("DELETE", f"/api/states/{entity_id}")
            del self._states[entity_id]
