"""Tests of the example app, which test the plugin with both Supervisors.

Run them with `just test-docker` and `just test-real`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pytest_homeassistant_app import check_login, plugin, wait_until
from pytest_homeassistant_app.basics import (  # noqa: F401
    test_direct_access,
    test_has_what_it_asks_for,
    test_ingress,
    test_ingress_port_is_private,
    test_starts_and_stops,
    test_updates,
    test_uses_its_ports,
    test_watchdog,
    test_webui,
    test_works_in_a_browser,
)

if TYPE_CHECKING:
    from pytest_homeassistant_app import (
        App,
        AppConfig,
        HomeAssistant,
        OpenPage,
        StartApp,
        Supervisor,
    )

pytestmark = pytest.mark.docker

SHARED_APP = pytest.StashKey["App"]()
SHARED_SERVICE = pytest.StashKey["Service"]()

DEMO = Path(plugin.__file__).parent / "simulated" / "homeassistant.json"


async def test_shows_the_greeting(shared_app: App) -> None:
    """The default options are used."""
    response = await shared_app.ingress.get("/")
    assert "<h1>Hello from /api/hassio_ingress/" in response.text


@pytest.mark.app(options={"greeting": "Goedemorgen"})
async def test_shows_another_greeting(app: App) -> None:
    """The marker changes the options."""
    assert "Goedemorgen" in (await app.ingress.get("/")).text
    assert app.options["greeting"] == "Goedemorgen"


async def test_opens_a_page(shared_app: App, open_page: OpenPage) -> None:
    """Scripts and WebSockets of the app work in a real browser."""
    page = await open_page(shared_app.ingress)
    assert await page.title() == "Example"
    await page.get_by_text("Hello", exact=True).wait_for(timeout=5000)
    assert await page.locator("#answer").text_content() == "Hello"


@pytest.mark.app(options={"ssl": True})
async def test_logs_in_with_a_browser(
    app: App, open_page: OpenPage, supervisor: Supervisor
) -> None:
    """A port with SSL and a login works as well."""
    await supervisor.add_user("me", "secret")
    page = await open_page(app.webui, auth=("me", "secret"))
    assert await page.title() == "Example"
    assert page.url.startswith("https://")
    # What a script of the page asks for is logged in too
    script = "async () => (await fetch('/headers')).status"
    assert await page.evaluate(script) == 200


async def test_sees_what_is_wrong_on_a_page(
    shared_app: App, open_page: OpenPage
) -> None:
    """A test can still look at a page that is not right."""
    with pytest.raises(pytest.fail.Exception, match="gave 404"):
        await open_page(shared_app.ingress, "/nope")
    page = await open_page(shared_app.ingress, "/nope", check=False)
    assert "404" in await page.content()


async def test_passes_the_user_to_the_app(shared_app: App) -> None:
    """The app knows who uses it through Ingress."""
    headers = (await shared_app.ingress.get("/headers")).json()
    assert headers["X-Forwarded-Prefix"] in shared_app.ingress.url
    assert headers["X-Remote-User-Name"]


async def test_sends_data(shared_app: App) -> None:
    """What is sent through Ingress arrives in the shared_app."""
    response = await shared_app.ingress.post("/echo", data=b"Hello")
    assert response.body == b"Hello"


async def test_talks_over_a_websocket(shared_app: App) -> None:
    """A WebSocket through Ingress works, for text and for binary data."""
    async with shared_app.ingress.websocket("/echo", protocols=["echo"]) as websocket:
        await websocket.send_str("Hello")
        assert await websocket.receive_str(timeout=5) == "Hello"
        await websocket.send_bytes(b"Hello")
        assert await websocket.receive_bytes(timeout=5) == b"Hello"


async def test_only_lets_in_users(shared_app: App, supervisor: Supervisor) -> None:
    """The port of the app needs a login of Home Assistant."""
    await check_login(supervisor, shared_app.port(80))


@pytest.mark.app(options={"ssl": True})
async def test_uses_ssl(app: App) -> None:
    """The port of the app uses the certificate in the SSL folder."""
    client = app.port(80)
    assert client.url.startswith("https://")
    assert (await client.get("/")).status == 401


@pytest.mark.app(ports={"81": 8181})
async def test_publishes_another_port(app: App) -> None:
    """A port that is off by default can be published."""
    assert "<h1>Hello from /</h1>" in (await app.port("81/tcp").get("/")).text


@pytest.mark.app(
    files={
        "/config/deep/settings.txt": "Mine",
        "/config/files": Path("app"),
        "/share/shared.txt": Path("shared.txt"),
    }
)
async def test_has_files(app: App) -> None:
    """The app starts with the files of the test."""
    assert await app.read_file("/config/deep/settings.txt") == "Mine"
    assert "slug: example" in await app.read_file("/config/files/config.yaml")
    assert await app.read_file("/share/shared.txt") == "Ours\n"


async def test_has_an_address(shared_app: App) -> None:
    """A port can be used by something else than HTTP."""
    _, writer = await asyncio.open_connection(*shared_app.address("80/tcp"))
    writer.close()


@pytest.mark.parametrize("name", ["homeassistant", "supervisor", "local-example"])
async def test_finds_others_by_name(shared_app: App, name: str) -> None:
    """The names that the Supervisor gives to everything can be used."""
    for host in (name, f"{name}.local.hass.io"):
        assert host in await shared_app.run("getent", "hosts", host)


async def test_uses_the_network_of_the_host(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app finds the network of all apps there, and is on the ports of the user."""
    monkeypatch.setitem(app_config.data, "host_network", 1)
    app = await start_app(ports={"80/tcp": 8181})
    await app.wait_until_ready()
    assert (await app.webui.get("/")).status == 401
    assert (await app.ingress.get("/")).ok
    assert "172.30.3" in await app.run("ip", "address", "show", "dev", "hassio")


async def test_has_limits(app: App) -> None:
    """The app has the limits of its configuration."""
    assert (await app.run("sh", "-c", "ulimit -n")).strip() == "4096"


@pytest.mark.parametrize("name", ["mqtt", "mysql"])
async def test_uses_a_real_service(
    start_app: StartApp, supervisor: Supervisor, name: str
) -> None:
    """The app and the test can both connect to it."""
    service = await supervisor.start_service(name)
    app = await start_app()
    await app.wait_for_log("Ready")
    answer = (await app.ingress.get(f"/supervisor/services/{name}")).json()["data"]
    assert (answer["host"], answer["port"]) == (service.host, service.port)
    assert answer["username"] == service.username
    assert answer["password"] == service.password
    await app.run("nc", "-z", service.host, str(service.port))
    _, writer = await asyncio.open_connection(*service.address)
    writer.close()


async def test_refuses_an_invalid_option(start_app: StartApp) -> None:
    """The test can expect that, and start the app in another way after it."""
    with pytest.raises(pytest.fail.Exception, match="crash"):
        await start_app(options={"crash": "maybe"})
    app = await start_app()
    await app.wait_for_log("Ready")


async def test_can_be_updated(app: App) -> None:
    """An older version is replaced by this one, and keeps its data.

    Here it's the same version, like it's most of the time before there is a release.
    """
    await app.run("sh", "-c", "echo mine > /data/kept")
    await app.update()
    assert await app.read_file("/data/kept") == "mine\n"
    assert await app.read_file("/data/starts") == "2"
    assert (await app.webui.get("/")).status == 401


async def test_updates_what_the_user_has(
    start_app: StartApp, released_app_config: AppConfig
) -> None:
    """The user keeps the option and data, and the app gets all that is new."""
    app = await start_app(
        config=released_app_config,
        files={"/config/new.txt": "For the new version"},
        options={"welcome": "Hoi"},
    )
    await app.wait_until_ready()
    await app.run("sh", "-c", "echo mine > /old-share/kept")
    assert "/config" not in (await app.access()).mounts
    assert "Hoi" in (await app.ingress.get("/")).text

    await app.update()
    assert app.config.data["version"] == "1.0.0"
    assert (await app.access()).mounts["/config"]
    assert await app.read_file("/config/new.txt") == "For the new version"
    # The same folder can have another place in the app now
    assert await app.read_file("/share/kept") == "mine\n"
    assert await app.current_options() == {**app.config.options, "greeting": "Hoi"}
    assert "Hoi" in (await app.ingress.get("/")).text
    assert await app.read_file("/data/starts") == "2"


@pytest.mark.parametrize("time", ["first", "second"])
async def test_shares_an_app(
    shared_app: App, request: pytest.FixtureRequest, time: str
) -> None:
    """Tests that change nothing use the same app, so it only starts once."""
    assert time
    assert await shared_app.read_file("/data/starts") == "1"
    first = request.config.stash.setdefault(SHARED_APP, shared_app)
    assert shared_app is first


@pytest.mark.parametrize("time", ["first", "second"])
async def test_shares_a_service(
    shared_app: App, supervisor: Supervisor, request: pytest.FixtureRequest, time: str
) -> None:
    """The service that a shared app uses is there as long as the app itself."""
    assert time
    service = await supervisor.start_service("mqtt")
    first = request.config.stash.setdefault(SHARED_SERVICE, service)
    assert service is first
    answer = (await shared_app.ingress.get("/supervisor/services/mqtt")).json()["data"]
    assert answer["password"] == service.password
    await shared_app.run("nc", "-z", service.host, str(service.port))


async def test_survives_a_backup(app: App) -> None:
    """The app has the same data after restoring its backup."""
    await app.run("sh", "-c", "echo mine > /data/kept")
    await app.restore_backup()
    assert await app.read_file("/data/kept") == "mine\n"
    assert (await app.ingress.get("/")).ok


async def test_restarts(app: App) -> None:
    """The app has the same data after a restart, in a new container."""
    await app.run("touch", "/root/gone")
    token = await app.run("printenv", "SUPERVISOR_TOKEN")
    await app.restart()
    assert await app.read_file("/data/starts") == "2"
    assert (await app.port(80).get("/")).status == 401
    assert await app.run("ls", "/root") == ""
    assert await app.run("printenv", "SUPERVISOR_TOKEN") != token
    assert "Start number 1" in app.earlier_logs[0]
    assert "Start number 1" not in await app.logs()


@pytest.mark.parametrize("time", ["first", "second"])
async def test_leaves_nothing_behind(app: App, time: str) -> None:
    """What an app changes outside of itself is gone in the next test."""
    assert time
    assert await app.run("find", "/share", "/config", "-type", "f") == ""
    await app.run("touch", "/share/left", "/config/left")

    path = "/supervisor/addons/self"
    info = (await app.ingress.get(f"{path}/info")).json()["data"]
    assert info["network"]["81/tcp"] is None
    settings = {"auto_update": True, "network": {"81/tcp": 8181}, "watchdog": True}
    before = {"auto_update": False, "watchdog": False}
    assert {name: info[name] for name in before} == before
    assert (await app.ingress.post(f"{path}/options", json=settings)).ok
    await app.restart()
    assert (await app.port(81).get("/")).ok


async def test_changes_options(app: App) -> None:
    """A user can change the options, and the app gets them when it restarts."""
    with pytest.raises(pytest.fail.Exception, match="refuses these options"):
        await app.set_options({"ssl": "maybe"})
    await app.set_options({"greeting": "Hoi", "ssl": True})
    assert "Hello" in (await app.ingress.get("/")).text
    await app.restart()
    assert "Hoi" in (await app.ingress.get("/")).text
    # It knows that the port has another scheme now
    assert app.port(80).url.startswith("https://")
    assert (await app.webui.get("/")).status == 401


async def test_uses_a_secret(start_app: StartApp, supervisor: Supervisor) -> None:
    """An option can be somewhere else, in the secrets of Home Assistant."""
    await supervisor.add_secret("my_greeting", "Psst")
    app = await start_app(options={"greeting": "!secret my_greeting"})
    await app.wait_until_ready()
    assert "Psst" in (await app.ingress.get("/")).text
    assert (await app.current_options())["greeting"] == "!secret my_greeting"


async def test_takes_input(app: App) -> None:
    """The app gets what someone sends to it with the `hassio.app_stdin` action."""
    await app.write_stdin("something")
    await app.wait_for_log('Heard "something"')


async def test_runs_once(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app that stops by itself is ready once it did that."""
    monkeypatch.setitem(app_config.data, "startup", "once")
    app = await start_app()
    await app.wait_until_ready()
    assert await app.exit_code() == 0
    assert "Done" in await app.logs()


async def test_is_only_for_admins(app: App) -> None:
    """An app can only be opened by admins, unless it's made for everyone."""
    assert (await (await app.ingress_as("someone")).get("/")).status == 403
    assert (await (await app.ingress_as("admin", admin=True)).get("/")).ok


async def test_opens_as_someone_else(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app knows who it is, and it's the same user each time."""
    monkeypatch.setitem(app_config.data, "panel_admin", value=False)
    app = await start_app()
    await app.wait_until_ready()
    someone = await app.ingress_as("someone")
    headers = [(await someone.get("/headers")).json() for _ in range(2)]
    names = ["X-Remote-User-Id", "X-Remote-User-Name", "X-Remote-User-Display-Name"]
    assert headers[0][names[1]] == headers[0][names[2]] == "someone"
    assert headers[0][names[0]] == headers[1][names[0]]
    owner = (await app.ingress.get("/headers")).json()
    assert owner[names[0]] != headers[0][names[0]]


@pytest.mark.app(old_options={"welcome": "Hoi", "ssl": False})
async def test_migrates_its_options(app: App) -> None:
    """An option of an older version gets its new name, and stays that way."""
    options = {**app.config.options, "greeting": "Hoi"}
    assert await app.current_options() == options
    assert "Hoi" in (await app.ingress.get("/")).text

    # Until a restart, it has the file from before the migration
    assert '"greeting": "Hello"' in await app.read_file("/data/options.json")
    assert "welcome" not in await app.read_file("/data/options.json")
    await app.restart()
    assert '"greeting": "Hoi"' in await app.read_file("/data/options.json")
    assert "Hoi" in (await app.ingress.get("/")).text


async def test_has_a_health_check(app: App) -> None:
    """The health is known, and changes when something is wrong."""
    assert await app.run_health_check()
    await app.wait_for_health("healthy")
    assert await app.health() == "healthy"

    await app.run("touch", "/data/sick")
    assert not await app.run_health_check()
    await app.wait_for_health("unhealthy")


async def test_knows_what_the_app_can_do(app: App) -> None:
    """The access of the app is what it really has, also without asking for it."""
    access = await app.access()
    assert "NET_ADMIN" in access.capabilities
    assert "SYS_ADMIN" not in access.capabilities
    assert access.mounts["/config"]
    assert not access.mounts["/ssl"]
    assert access.file_systems["/tmp"] == "tmpfs"  # noqa: S108


async def test_shares_nothing_with_the_host(app: App) -> None:
    """The app has a network and processes of its own."""
    access = await app.access()
    assert not access.host_network
    assert not access.host_pid
    assert not access.host_ipc
    assert not access.host_uts


async def test_starts_fresh(start_app: StartApp) -> None:
    """Every start in a test is a new app, without the data of the other."""
    for _ in range(2):
        app = await start_app()
        await app.wait_for_log("Ready")
        assert await app.read_file("/data/starts") == "1"


async def test_stops_when_something_is_wrong(start_app: StartApp) -> None:
    """The app can stop by itself, with an exit code."""
    app = await start_app(options={"crash": True})
    assert await app.wait_for_exit() == 3
    assert "Something is wrong" in await app.logs()


async def test_knows_about_itself(app: App) -> None:
    """The app can ask the Supervisor who it is."""
    answer = (await app.ingress.get("/supervisor/addons/self/info")).json()
    assert answer["data"]["slug"] == app.config.slug == "local_example"


async def test_uses_home_assistant(app: App) -> None:
    """The app can use the REST and WebSocket API of Home Assistant."""
    answer = (await app.ingress.get("/supervisor/core/api/")).json()
    assert answer == {"message": "API running."}
    config = (await app.ingress.get("/supervisor/core/api/config")).json()
    assert config["state"] == "RUNNING"
    response = await app.ingress.get("/supervisor/core/api/nope")
    assert response.status == 404
    answer = (await app.ingress.post("/supervisor/core/api/events/mine")).json()
    assert answer == {"message": "Event mine fired."}

    login, pong, states, error = (await app.ingress.get("/websocket_api")).json()
    assert login["type"] == "auth_ok"
    assert pong["type"] == "pong"
    assert states["success"]
    assert error["error"]["code"] == "unknown_command"


async def test_needs_permission_for_home_assistant(
    app_config: AppConfig, start_app: StartApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app can't use Home Assistant if it doesn't ask for that."""
    monkeypatch.delitem(app_config.data, "homeassistant_api")
    app = await start_app()
    await app.wait_until_ready()
    assert (await app.ingress.get("/supervisor/core/api/")).status == 401
    # On the socket, it's clear who it is. But that one may not do this.
    assert (await app.ingress.get("/socket/core/api/")).json() == 403
    (login,) = (await app.ingress.get("/websocket_api")).json()
    assert login["type"] == "auth_invalid"


async def test_uses_a_service(app: App, supervisor: Supervisor) -> None:
    """The app can use a service that the test adds."""
    await supervisor.add_service("mqtt", host="core-mosquitto", port=1883)
    answer = (await app.ingress.get("/supervisor/services/mqtt")).json()
    assert answer["data"]["host"] == "core-mosquitto"
    assert answer["data"]["ssl"] is False


async def test_gets_another_answer(app: App, supervisor: Supervisor) -> None:
    """The test can change what the Supervisor answers."""
    await supervisor.respond("/host/info", {"hostname": "elsewhere"})
    answer = (await app.ingress.get("/supervisor/host/info")).json()
    assert answer["data"] == {"hostname": "elsewhere"}


@pytest.mark.app(options={"discovery": True})
async def test_tells_it_is_there(app: App, supervisor: Supervisor) -> None:
    """The app tells the Supervisor how to connect to it."""
    request = await supervisor.wait_for_request("POST", "/discovery")
    assert request.json() == {
        "service": "wyoming",
        "config": {"uri": f"tcp://{app.config.hostname}:10300"},
    }


@pytest.mark.app(options={"discovery": True})
@pytest.mark.parametrize("time", ["first", "second"])
async def test_is_discovered(app: App, homeassistant: HomeAssistant, time: str) -> None:
    """Home Assistant discovers the app each time, and its integration can use it."""
    assert time
    flow = await homeassistant.wait_for_discovery("wyoming")
    assert (flow.type, flow.step) == ("form", "hassio_confirm")
    await flow.submit()
    assert flow.entry.title == app.config.data["name"]
    await homeassistant.wait_for_entry("wyoming")


async def test_connects_an_integration(app: App, homeassistant: HomeAssistant) -> None:
    """A user can set up an integration for the app, and see its entities."""
    flow = await homeassistant.start_flow("wyoming")
    assert flow.type == "form"
    await flow.submit(host=app.config.hostname, port=1)
    assert flow.errors == {"base": "cannot_connect"}
    await flow.submit(host=app.config.hostname, port=10300)
    assert flow.entry.title == "example"

    entry = await homeassistant.wait_for_entry("wyoming")
    state = await homeassistant.wait_for_state("stt.example", "unknown")
    assert state in await homeassistant.states("stt")
    entities = await homeassistant.entities(entry)
    assert [entity.entity_id for entity in entities] == ["stt.example"]
    assert {device.id for device in await homeassistant.devices(entry)} == {
        entity.device_id for entity in entities if entity.device_id
    }

    await homeassistant.reload_entry(entry)
    await homeassistant.wait_for_entry("wyoming")
    await homeassistant.remove_entry(entry)
    assert await homeassistant.entries("wyoming") == []


async def test_changes_home_assistant(app: App, homeassistant: HomeAssistant) -> None:
    """The app sees what a test does in Home Assistant."""
    state = await homeassistant.set_state("sensor.outside", "21", unit="°C")
    assert await homeassistant.state("sensor.outside") == state
    assert state.attributes == {"unit": "°C"}
    path = "/supervisor/core/api/states"
    answer = (await app.ingress.get(f"{path}/sensor.outside")).json()
    assert answer["state"] == "21"

    data = {"state": "22", "attributes": {}}
    await app.ingress.post(f"{path}/sensor.outside", json=data)
    await homeassistant.wait_for_state("sensor.outside", "22")


async def test_has_the_demo(app: App, homeassistant: HomeAssistant) -> None:
    """The entities of the demo are there for the app, and can be used."""
    await homeassistant.add_demo()
    demo, *_ = await homeassistant.entries("demo")
    assert demo.state == "loaded"
    light = "light.kitchen_lights"
    assert light in {entity.entity_id for entity in await homeassistant.entities(demo)}
    assert "Kitchen Lights" in {
        device.name for device in await homeassistant.devices(demo)
    }

    before = await homeassistant.state(light)
    path = "/supervisor/core/api/services/light/toggle"
    assert (await app.ingress.post(path, json={"entity_id": light})).ok
    after = "off" if before.state == "on" else "on"
    await homeassistant.wait_for_state(light, after)
    await homeassistant.perform_action("light.toggle", entity_id=light)
    await homeassistant.wait_for_state(light, before.state)

    _, _, states, _ = (await app.ingress.get("/websocket_api")).json()
    recorded = json.loads(DEMO.read_text(encoding="utf-8"))["demo"]["states"]
    found = {state["entity_id"] for state in states["result"]}
    missing = {state["entity_id"] for state in recorded} - found
    # The dangers around the house are different each time
    assert {name for name in missing if not name.startswith("geo_location.")} == set()


async def test_has_the_version_that_was_asked_for(
    homeassistant: HomeAssistant, pytestconfig: pytest.Config
) -> None:
    """The versions are those of the options, unless these are channels."""
    asked = pytestconfig.getoption("--homeassistant")
    version = await homeassistant.version()
    assert version == asked or not asked or not asked[0].isdigit()


async def test_uses_the_real_supervisor(
    app: App, supervisor: Supervisor, pytestconfig: pytest.Config
) -> None:
    """The API of the Supervisor is there, and has the version that was asked for."""
    info = await supervisor.api.supervisor.info()
    asked = pytestconfig.getoption("--supervisor")
    assert asked in (info.version, info.channel.value)
    addon = await supervisor.api.addons.addon_info(app.config.slug)
    assert addon.name == "Example"


async def test_knows_the_network(app: App) -> None:
    """The app can ask for the address of the system."""
    answer = (await app.ingress.get("/supervisor/network/info")).json()
    (interface,) = answer["data"]["interfaces"]
    assert interface["primary"]
    assert interface["ipv4"]["address"]


async def test_waits_for_anything(app: App) -> None:
    """A test can wait for something of its own."""

    async def answers() -> bool:
        return (await app.ingress.get("/")).ok

    assert await wait_until(answers, "The app did not answer")
