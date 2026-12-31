"""Tests for choosing the versions of the real Supervisor and Home Assistant."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pytest_homeassistant_app.real import versions

_download_versions = versions._download_versions


@pytest.fixture(autouse=True)
def channels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide channels that have themselves in their versions."""

    async def download(channel: str) -> dict[str, Any]:
        return {
            "supervisor": f"{channel}.1",
            "homeassistant": {"default": f"{channel}.2", "qemuarm-64": "arm"},
            "images": {"supervisor": "{arch}-supervisor", "core": "{machine}-core"},
        }

    monkeypatch.setattr(versions, "_download_versions", download)


@pytest.mark.parametrize(
    ("supervisor", "homeassistant", "image", "core"),
    [
        ("beta", None, "amd64-supervisor:beta.1", "beta.2"),
        ("1.2.3", None, "amd64-supervisor:1.2.3", "stable.2"),
        ("stable", "4.5.6", "amd64-supervisor:stable.1", "4.5.6"),
        ("1.2.3", "dev", "amd64-supervisor:1.2.3", "dev.2"),
    ],
)
async def test_chooses_versions(
    supervisor: str, homeassistant: str | None, image: str, core: str
) -> None:
    """Both can be a version, or the one that a channel has."""
    chosen = await versions.choose_versions(supervisor, homeassistant, "x86_64")
    assert chosen.supervisor_image == image
    assert chosen.homeassistant == core
    assert chosen.homeassistant_image == "qemux86-64-core"


async def test_knows_other_machines() -> None:
    """A machine can have a version of its own."""
    chosen = await versions.choose_versions("stable", None, "aarch64")
    assert chosen.supervisor_image == "aarch64-supervisor:stable.1"
    assert (chosen.machine, chosen.homeassistant) == ("qemuarm-64", "arm")


async def test_downloads_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every channel has a file with its versions."""

    async def answer(request: web.Request) -> web.Response:
        return web.json_response({"supervisor": request.path})

    server = web.Application()
    server.router.add_get("/{path:.*}", answer)
    async with TestServer(server) as running:
        url = f"{running.make_url('/')}{{channel}}.json"
        monkeypatch.setattr(versions, "VERSIONS_URL", url)
        assert await _download_versions("beta") == {"supervisor": "/beta.json"}
