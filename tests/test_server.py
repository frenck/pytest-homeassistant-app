"""Tests for what the tests can change in the simulated Supervisor."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

from pytest_homeassistant_app.simulated import devices
from pytest_homeassistant_app.simulated.server import find_port
from pytest_homeassistant_app.simulated.state import OWNER_SESSION

if TYPE_CHECKING:
    import pytest

    from builders import Server


async def test_refuses_what_it_does_not_know(server: Server) -> None:
    """A mistake in a name is an error, instead of something that does nothing."""
    before = await server.control()
    response = await server.front.patch("/control", json={"unknown": {}, "users": {}})
    assert response.status == 400
    assert response.json()["message"] == "The state has no unknown"
    assert await server.control() == before


async def test_forgets_everything(server: Server) -> None:
    """The next test starts without anything."""
    await server.front.delete("/control/test")
    state = await server.control()
    assert state["app"]
    assert not state["users"]
    await server.front.delete("/control")
    state = await server.control()
    sessions = state.pop("sessions")
    assert list(sessions) == [OWNER_SESSION]
    assert not any(state.values())


async def test_finds_devices(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server has the devices of the machine, so it can tell which there are."""
    monkeypatch.setattr(devices, "MACHINE", Path("/"))
    paths = ["/dev/null", "/dev/gone"]
    response = await server.front.post("/control/devices", json=paths)
    assert response.json() == {"/dev/null": "mem"}


def test_finds_the_port_of_ipv4() -> None:
    """Without a choice, a server can get another port for each kind of address."""
    runner = Mock(addresses=[("::", 1, 0, 0), "/run/some.sock", ("127.0.0.1", 2)])
    assert find_port(runner) == 2
