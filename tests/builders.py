"""Build what many tests start with."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

from multidict import CIMultiDict, CIMultiDictProxy

from pytest_homeassistant_app import App, AppConfig, Client, Response
from pytest_homeassistant_app.supervisor import AppSetup

LOGIN = ("me", "secret")
TOKEN = "supervisor-token"


def make_config(folder: Path = Path(), **data: Any) -> AppConfig:
    """Return the configuration of an app, with something special."""
    basics = {
        "arch": ["aarch64", "amd64"],
        "description": "An example",
        "name": "Example",
        "slug": "example",
        "version": "1.0.0",
    }
    return AppConfig(folder=folder, data=basics | data)


def make_setup(
    folder: Path = Path(), data: dict[str, Any] | None = None, **arguments: Any
) -> AppSetup:
    """Return the setup of an app, with something special in its configuration."""
    config = make_config(folder, **(data or {}))
    return AppSetup(config=config, **{"image": "", **arguments})


def make_response(
    status: int = 200, body: bytes = b"", kind: str = "text/plain"
) -> Response:
    """Return an answer of an app."""
    headers = CIMultiDictProxy(CIMultiDict({"Content-Type": kind}))
    return Response(status=status, url="http://app/", headers=headers, body=body)


def make_app(
    *,
    ports: dict[str, int] | None = None,
    states: list[dict[str, Any]] | None = None,
    container_config: dict[str, Any] | None = None,
    logs: str = "",
    **data: Any,
) -> App:
    """Return an app, in a container that only has a state, a configuration and a log.

    The last state stays. An app runs if there are no states.
    """
    left = [{"Running": True, "ExitCode": 0}, *reversed(states or [])]
    left = left[1:] or left

    async def show() -> dict[str, Any]:
        state = left.pop() if len(left) > 1 else left[0]
        state = {"Running": True, "ExitCode": 0, **state}
        return {"Config": container_config or {}, "State": state}

    container = AsyncMock()
    container.log.return_value = [logs]
    container.show.side_effect = show
    config = make_config(**data)
    app = App(
        container=container,
        config=config,
        host="localhost",
        control=AsyncMock(
            find_browser_address=Mock(return_value=None),
            find_port_inside=Mock(return_value=80),
            setup=AppSetup(config=config, image=""),
        ),
        certificate=Path(),
    )
    app._ports = ports or {}
    return app


class Server:
    """The simulated Supervisor, and how to reach it."""

    def __init__(self, socket: Path, api: int, front: int) -> None:
        """Remember where it is."""
        self.socket = socket
        self.api = Client(
            f"http://127.0.0.1:{api}", headers={"X-Supervisor-Token": TOKEN}
        )
        self.stranger = Client(f"http://127.0.0.1:{api}")
        self.front = Client(f"http://127.0.0.1:{front}")

    @property
    def core(self) -> Client:
        """Home Assistant, used by an app that logs in with a token."""
        headers = {"Authorization": f"Bearer {TOKEN}"}
        return Client(f"{self.api.url}/core", headers=headers)

    async def control(self, **changes: Any) -> dict[str, Any]:
        """Change what it knows, and return that."""
        response = await self.front.patch("/control", json=changes)
        assert response.ok, response.text
        state: dict[str, Any] = response.json()
        return state

    async def change_app(self, **changes: Any) -> None:
        """Change only some things in the configuration of the app."""
        app = (await self.control())["app"]
        await self.control(app=app | changes)
