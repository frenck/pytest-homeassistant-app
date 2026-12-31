"""Choose which versions of the Supervisor and Home Assistant go together."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import aiohttp

CHANNELS = ("stable", "beta", "dev")
VERSIONS_URL = "https://version.home-assistant.io/{channel}.json"

# What Home Assistant calls an architecture and a machine with it, by what Docker says
MACHINES = {
    "aarch64": ("aarch64", "qemuarm-64"),
    "x86_64": ("amd64", "qemux86-64"),
}


@dataclass(frozen=True)
class Versions:
    """What to run in the container of the real Supervisor."""

    channel: str
    machine: str
    # With its version
    supervisor_image: str
    # Without its version
    homeassistant_image: str
    homeassistant: str


async def choose_versions(
    supervisor: str, homeassistant: str | None, architecture: str
) -> Versions:
    """Look up the versions, as both can be the name of a channel instead.

    Without one for Home Assistant, it's the one that is in the same channel.
    """
    arch, machine = MACHINES[architecture]
    channel = supervisor if supervisor in CHANNELS else "stable"
    published = await _download_versions(channel)
    if supervisor in CHANNELS:
        supervisor = published["supervisor"]

    homeassistant = homeassistant or channel
    if homeassistant in CHANNELS:
        by_machine = (await _download_versions(homeassistant))["homeassistant"]
        homeassistant = by_machine.get(machine, by_machine["default"])

    images = published["images"]
    return Versions(
        channel=channel,
        machine=machine,
        supervisor_image=f"{images['supervisor'].format(arch=arch)}:{supervisor}",
        homeassistant_image=images["core"].format(machine=machine),
        homeassistant=homeassistant,
    )


async def _download_versions(channel: str) -> dict[str, Any]:
    """Return the versions that are in a channel now."""
    async with (
        aiohttp.ClientSession(raise_for_status=True) as session,
        session.get(VERSIONS_URL.format(channel=channel)) as response,
    ):
        versions: dict[str, Any] = await response.json()
        return versions
