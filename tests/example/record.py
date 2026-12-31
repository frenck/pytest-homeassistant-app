"""Record what is in a real Home Assistant, for the simulated Supervisor.

Run this with `just record`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest_homeassistant_app

if TYPE_CHECKING:
    from pytest_homeassistant_app import HomeAssistant

PATH = Path(pytest_homeassistant_app.__file__).parent / "simulated/homeassistant.json"
REGISTRIES = ("area", "device", "entity", "floor", "label")


async def test_record(homeassistant: HomeAssistant) -> None:
    """Get everything from a fresh Home Assistant, and then what the demo adds."""
    fresh = await read(homeassistant)
    fresh["config"] = await homeassistant.call("get_config")
    fresh["events"] = await homeassistant.get("/api/events")
    fresh["panels"] = await homeassistant.call("get_panels")
    await homeassistant.add_demo()
    demo = await read(homeassistant)

    # What the demo has as well is there already
    for kind, key in (("states", "entity_id"), ("entries", "entry_id")):
        demo[kind] = find_new(fresh[kind], demo[kind], key)
    for name, items in demo["registries"].items():
        before = fresh["registries"][name]
        demo["registries"][name] = find_new(before, items, find_key(name))
    demo["services"] = {
        domain: services
        for domain, services in demo["services"].items()
        if services != fresh["services"].get(domain)
    }

    content = json.dumps(
        {"demo": demo, "fresh": fresh}, ensure_ascii=False, indent=1, sort_keys=True
    )
    # Tokens for cameras are of no use to anyone, but would look like they are
    content = re.sub(r'(access_token": "|token=)[0-9a-f]+', r"\1demo", content)
    PATH.write_text(f"{content}\n", encoding="utf-8")


async def read(homeassistant: HomeAssistant) -> dict[str, Any]:
    """Return everything that the demo can add something to."""
    return {
        "entries": await homeassistant.call("config_entries/get"),
        "registries": {
            name: await homeassistant.call(f"config/{name}_registry/list")
            for name in REGISTRIES
        },
        "services": {
            domain: {name: shorten(service) for name, service in services.items()}
            for domain, services in (await homeassistant.call("get_services")).items()
        },
        "states": await homeassistant.call("get_states"),
    }


def shorten(service: dict[str, Any]) -> dict[str, Any]:
    """Return what matters about a service, as all its texts would be a lot."""
    short: dict[str, Any] = {"fields": {name: {} for name in service["fields"]}}
    return short | {
        name: service[name] for name in ("response", "target") if name in service
    }


def find_key(registry: str) -> str:
    """Return what tells apart the items of a registry."""
    return {"device": "id", "entity": "entity_id"}.get(registry, f"{registry}_id")


def find_new(before: list[Any], after: list[Any], key: str) -> list[Any]:
    """Return the items that were not there before."""
    known = {item[key] for item in before}
    return [item for item in after if item[key] not in known]
