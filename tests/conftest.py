"""What the tests of the plugin share."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest_asyncio

from builders import LOGIN, TOKEN, Server
from pytest_homeassistant_app.simulated.server import find_port, start

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytest_plugins = ["pytester"]


@pytest_asyncio.fixture
async def server(tmp_path: Path) -> AsyncIterator[Server]:
    """Provide the simulated Supervisor, that knows an app."""
    socket = tmp_path / "supervisor.sock"
    api, front = await start(socket, 0, 0)
    instance = Server(socket, find_port(api), find_port(front))
    await instance.control(
        app={
            "auth_api": True,
            "discovery": ["example"],
            "hassio_api": True,
            "homeassistant_api": True,
            "schema": {"one": "int"},
            "services": ["mqtt:provide", "mysql:want"],
            "slug": "local_example",
        },
        default_options={"one": 1},
        token=TOKEN,
        users=dict([LOGIN]),
    )
    yield instance
    await front.cleanup()
    await api.cleanup()
