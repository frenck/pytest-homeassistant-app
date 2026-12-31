"""Record what the official Supervisor answers, to compare the simulated one with.

Run this with `just record-answers`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cases import ACCESS, PATHS

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from pytest_homeassistant_app import App, AppConfig, StartApp

ANSWERS = Path(__file__).parent / "answers.json"


# Something about the app that is different each time, or for each machine
VARIES = {"ingress_entry", "ingress_url", "ip_address"}


def describe(value: Any) -> Any:
    """Return what is in an answer, with the kind of each value instead of the value.

    For a list, that is its first item. Nobody knows what would be in an empty one.
    """
    if isinstance(value, dict):
        return {name: describe(item) for name, item in value.items()}
    if isinstance(value, list):
        return [describe(item) for item in value[:1]]
    return None if value is None else type(value).__name__


def compare(ours: Any, theirs: Any, path: str) -> Iterator[str]:
    """Return how an answer differs from what was recorded.

    Something that is empty in one of them can be of any kind.
    """
    if isinstance(ours, dict) and isinstance(theirs, dict):
        yield from (f"- {path}.{name}" for name in theirs.keys() - ours.keys())
        yield from (f"+ {path}.{name}" for name in ours.keys() - theirs.keys())
        for name in ours.keys() & theirs.keys():
            yield from compare(ours[name], theirs[name], f"{path}.{name}")
    elif isinstance(ours, list) and isinstance(theirs, list):
        for our_item, their_item in zip(ours, theirs, strict=False):
            yield from compare(our_item, their_item, f"{path}[]")
    elif ours != theirs and None not in (ours, theirs):
        yield f"{path} is {ours} instead of {theirs}"


async def ask(app: App) -> tuple[dict[str, int], dict[str, Any]]:
    """Return the status of each answer, and the data in it."""
    statuses = {}
    found = {}
    for path in PATHS:
        response = await app.ingress.get(f"/supervisor/{path}")
        statuses[path] = response.status
        if response.ok and response.headers["Content-Type"].startswith(
            "application/json"
        ):
            found[path] = response.json()["data"]
    return statuses, found


def find_details(found: dict[str, Any]) -> dict[str, Any]:
    """Return what the Supervisor says about the app, which is always the same."""
    info = found.get("addons/self/info", {})
    return {name: value for name, value in info.items() if name not in VARIES}


async def test_record(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ask the same for each kind of app."""
    recorded: dict[str, Any] = {"answers": {}, "details": {}, "statuses": {}}
    for name, access in ACCESS.items():
        # Each of them starts with what is in the `config.yaml`
        with monkeypatch.context() as patch:
            for field, value in access.items():
                patch.setitem(app_config.data, field, value)
            app = await start_app()
        await app.wait_until_ready()
        recorded["statuses"][name], found = await ask(app)
        recorded["answers"] |= {path: describe(data) for path, data in found.items()}
        recorded["details"][name] = find_details(found)
    content = json.dumps(recorded, indent=2, sort_keys=True)
    ANSWERS.write_text(f"{content}\n", encoding="utf-8")
