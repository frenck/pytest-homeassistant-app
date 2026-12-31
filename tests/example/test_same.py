"""Tests that both Supervisors do the same, with the example app.

What is in here was found with the real one. If one of these fails there, the real one has
changed, and then the simulated one has to change as well.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from cases import ACCESS, INVALID_CONFIGS, OPTIONS, SCHEMA, VALID_CONFIGS
from record_answers import ANSWERS, ask, compare, describe, find_details

if TYPE_CHECKING:
    from pytest_homeassistant_app import App, AppConfig, StartApp

pytestmark = pytest.mark.docker

MEGABYTE = 1024**2


@pytest.mark.parametrize("name", ACCESS)
async def test_gets_the_same_answers(
    app_config: AppConfig,
    start_app: StartApp,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    name: str,
) -> None:
    """Both Supervisors allow the same, and have the same in their answers."""
    expected = json.loads(ANSWERS.read_text(encoding="utf-8"))
    for field, value in ACCESS[name].items():
        monkeypatch.setitem(app_config.data, field, value)
    app = await start_app()
    await app.wait_until_ready()
    statuses, found = await ask(app)
    assert statuses == expected["statuses"][name]
    different = [
        difference
        for path, data in found.items()
        for difference in compare(describe(data), expected["answers"][path], path)
    ]
    theirs = expected["details"][name]
    different += [
        f"{field} is {value!r} instead of {theirs[field]!r}"
        for field, value in find_details(found).items()
        if field in theirs and value != theirs[field]
    ]
    if pytestconfig.getoption("--supervisor") not in ("stable", None):
        # There can be more in versions that are not released yet
        different = [line for line in different if not line.startswith("+ ")]
    assert different == []


async def test_checks_the_same_options(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both Supervisors accept the same options, and change them in the same way."""
    monkeypatch.setitem(app_config.data, "hassio_role", "manager")
    monkeypatch.setitem(app_config.data, "schema", app_config.data["schema"] | SCHEMA)
    app = await start_app()
    await app.wait_until_ready()

    path = "/supervisor/addons/self/options"
    different = []
    for option, value, cleaned in OPTIONS:
        options = app_config.options | {option: value}
        answer = await app.ingress.post(f"{path}/validate", json=options)
        valid = answer.json()["data"]["valid"]
        found = None
        if valid:
            assert (await app.ingress.post(path, json={"options": options})).ok
            answer = await app.ingress.get(f"{path}/config")
            found = answer.json()["data"][option]
        if (found, type(found)) != (cleaned, type(cleaned)):
            different.append((option, value, cleaned, found))
    assert different == []


@pytest.mark.parametrize(
    "change",
    # The plugin itself needs these two to be right
    [change for change in INVALID_CONFIGS if not {"image", "slug"} & change.keys()],
)
async def test_refuses_the_same_configurations(
    app_config: AppConfig,
    start_app: StartApp,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    """Both Supervisors don't take an app with one of these mistakes."""
    for name, value in change.items():
        monkeypatch.setitem(app_config.data, name, value)
    with pytest.raises(pytest.fail.Exception, match=r"not accept the config\.yaml"):
        await start_app()


async def test_accepts_the_same_configurations(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both Supervisors take an app with these."""
    for change in VALID_CONFIGS:
        # An image would have to be there
        if "image" in change:
            continue
        with monkeypatch.context() as patch:
            for name, value in change.items():
                patch.setitem(app_config.data, name, value)
            if "schema" in change:
                patch.setitem(app_config.data, "options", {"one": [], "two": []})
            app = await start_app()
            assert app.config.data["name"] == "Example"


async def test_has_the_same_details(shared_app: App) -> None:
    """These are more than what is in the configuration."""
    response = await shared_app.ingress.get("/supervisor/addons/self/info")
    info = response.json()["data"]
    entry = info["ingress_entry"]
    assert info["ingress_url"] == f"{entry}/"
    assert info["webui"] == "http://[HOST]:8080/"
    assert info["network"] == {"80/tcp": 8080, "81/tcp": None}
    assert info["schema"] == [
        {"name": "crash", "required": True, "type": "boolean"},
        {"name": "discovery", "required": True, "type": "boolean"},
        {"name": "greeting", "required": True, "type": "string"},
        {"name": "ssl", "required": True, "type": "boolean"},
    ]


async def test_is_the_same_host(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app has a complete name, and very old ones get their options like this."""
    monkeypatch.setitem(app_config.data, "legacy", value=True)
    app = await start_app()
    await app.wait_until_ready()
    name = (await app.run("hostname", "-f")).strip()
    assert name == "local-example.local.hass.io"
    found = [(await app.run("printenv", name)).strip() for name in ("greeting", "ssl")]
    assert found == ["Hello", "False"]


async def test_changes_ports_the_same(app: App) -> None:
    """Those that are left out go back to what they were."""
    path = "/supervisor/addons/self"
    found = []
    for network in (
        {"81/tcp": 8181},
        {"80/tcp": None},
        {"80/tcp": 99999},
        {"82/tcp": 82},
        None,
    ):
        answer = await app.ingress.post(f"{path}/options", json={"network": network})
        info = (await app.ingress.get(f"{path}/info")).json()["data"]
        found.append((answer.status, *info["network"].values()))
    assert found == [
        (200, 8080, 8181),
        (200, None, None),
        (400, None, None),
        (200, 8080, None),
        (200, 8080, None),
    ]


async def test_uses_home_assistant_the_same(shared_app: App) -> None:
    """Home Assistant tells if something was wrong with a request."""
    api = "/supervisor/core/api"
    client = shared_app.ingress
    found = [
        (await client.post(f"{api}/{path}", json=data)).status
        for path, data in (
            ("states/sensor.new", {"state": "1"}),
            ("states/sensor.new", {"state": "2"}),
            ("states/sensor.new", {"attributes": {}}),
            ("states/wrong", {"state": "1"}),
            ("services/nope/nope", {}),
            ("services/homeassistant/check_config", {}),
            ("events/mine", {"one": 1}),
            ("events/mine", [1]),
        )
    ]
    assert found == [201, 200, 400, 400, 400, 200, 200, 400]


async def test_passes_on_the_same(shared_app: App) -> None:
    """Ingress changes some things on the way to the app, and back."""
    client = shared_app.ingress
    # The path is decoded, so a slash that was hidden is one again
    response = await client.get("/request/a%2Fb%2520c?d=%20e")
    assert response.json()["path"] == "/request/a/b%20c?d=+e"
    assert response.headers.getall("X-Twice") == ["one", "two"]
    response = await client.get("/request?empty")
    assert (response.status, response.headers.get("Content-Type")) == (204, None)

    sizes = [
        (await client.post("/request", data=b"x" * size)).status
        for size in (15 * MEGABYTE, 17 * MEGABYTE)
    ]
    assert sizes == [200, 413]
    async with client.stream("GET", "/events") as stream:
        first = await asyncio.wait_for(stream.content.readline(), 10)
    assert first == b"data: first\n"


async def test_connects_the_same(shared_app: App) -> None:
    """A WebSocket can have large messages, and the app can refuse one."""
    client = shared_app.ingress
    async with client.websocket(
        "/echo", protocols=["echo"], max_msg_size=32 * MEGABYTE
    ) as websocket:
        await websocket.send_bytes(b"x" * 15 * MEGABYTE)
        assert len(await websocket.receive_bytes(timeout=20)) == 15 * MEGABYTE
    # By the time that the app refuses it, the connection with us is there already
    async with client.websocket("/headers") as websocket:
        message = await websocket.receive(timeout=10)
    assert message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)


async def test_needs_a_session_the_same(shared_app: App) -> None:
    """Without the cookie, nobody gets to the app."""
    headers = {"Cookie": "ingress_session=wrong"}
    assert (await shared_app.ingress.get("/", headers=headers)).status == 401


async def test_streams_the_same(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app that asks for it can get any upload."""
    monkeypatch.setitem(app_config.data, "ingress_stream", value=True)
    app = await start_app()
    await app.wait_until_ready()
    response = await app.ingress.post("/request", data=b"x" * 17 * MEGABYTE)
    assert response.json()["size"] == 17 * MEGABYTE


async def test_has_the_same_environment(shared_app: App) -> None:
    """The app can find out which container it is, and always has the same timezone."""
    assert (await shared_app.run("printenv", "TZ")).strip() == "Etc/UTC"
    # A container normally has the start of this as its name, but not one of an app
    assert len(await shared_app.read_file("/run/cid")) == 64
