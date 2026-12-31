"""Tests for the API of the simulated Supervisor, that apps use."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from builders import LOGIN, TOKEN

if TYPE_CHECKING:
    from builders import Server


@pytest.mark.parametrize(
    "path",
    ["/addons/self/info", "/addons/local_example/info"],
)
async def test_tells_an_app_about_itself(server: Server, path: str) -> None:
    """An app can ask about itself in different ways."""
    answer = (await server.api.get(path)).json()
    assert answer["result"] == "ok"
    assert answer["data"]["slug"] == "local_example"


async def test_needs_a_token(server: Server) -> None:
    """Only the app gets answers, except for the ping."""
    assert (await server.stranger.get("/info")).status == 401
    assert (await server.stranger.get("/supervisor/ping")).ok
    wrong = {"X-Supervisor-Token": "wrong"}
    assert (await server.stranger.get("/info", headers=wrong)).status == 403
    token = {"Authorization": f"Bearer {TOKEN}"}
    assert (await server.stranger.get("/info", headers=token)).ok


async def test_trusts_the_socket(server: Server) -> None:
    """The socket is of the app, so there is no token needed."""
    connector = aiohttp.UnixConnector(str(server.socket))
    async with (
        aiohttp.ClientSession(connector=connector) as session,
        session.get("http://supervisor/info") as response,
    ):
        assert response.status == 200


async def test_does_not_know_everything(server: Server) -> None:
    """It says so when there is no answer."""
    response = await server.api.get("/something/info")
    assert response.status == 404
    assert "no answer to GET /something/info" in response.json()["message"]
    await server.api.get("/something/info")
    assert (await server.control())["unanswered"] == ["GET /something/info"]


@pytest.mark.parametrize("name", ["default", "eth0"])
async def test_has_a_network(server: Server, name: str) -> None:
    """The app gets its own address, so it can use that."""
    app = {"slug": "local_example", "ip_address": "172.30.33.7", "hassio_api": True}
    await server.control(app=app)
    answer = (await server.api.get(f"/network/interface/{name}/info")).json()
    assert answer["data"]["ipv4"]["address"] == ["172.30.33.7/23"]
    assert answer["data"]["ipv4"]["gateway"] == "172.30.32.1"
    assert (await server.api.get("/network/info")).json()["data"]["interfaces"] == [
        answer["data"]
    ]


async def test_gives_the_answer_of_a_test(server: Server) -> None:
    """A test can choose an answer, for a path or for a method as well."""
    await server.control(responses={"/something/info": 1, "POST /something/info": 2})
    assert (await server.api.get("/something/info")).json()["data"] == 1
    assert (await server.api.post("/something/info")).json()["data"] == 2


async def test_remembers_requests(server: Server) -> None:
    """A test can see what an app asked."""
    await server.api.post("/discovery", data="Hello")
    assert (await server.control())["requests"] == [
        {"method": "POST", "path": "/discovery", "body": "Hello"}
    ]


async def test_answers_without_an_app(server: Server) -> None:
    """It works before there is an app."""
    await server.control(app={})
    assert (await server.stranger.get("/supervisor/ping")).ok
    assert (await server.api.get("/info")).ok
    assert (await server.api.get("/addons/self/info")).status == 404


@pytest.mark.parametrize(
    ("config", "allowed", "refused"),
    [
        (
            {},
            ["/addons/self/info", "/info"],
            ["/host/info", "/addons", "/addons/self/x/y"],
        ),
        ({"hassio_api": True}, ["/host/info"], ["/addons", "/host/reboot"]),
        (
            {"hassio_api": True, "hassio_role": "manager"},
            ["/addons", "/addons/other/restart", "/host/reboot"],
            ["/addons/self/security", "/something"],
        ),
        ({"hassio_api": True, "hassio_role": "backup"}, ["/backups"], ["/addons"]),
        ({"hassio_api": True, "hassio_role": "admin"}, ["/something"], []),
    ],
)
async def test_has_the_permissions_it_asks_for(
    server: Server, config: dict[str, Any], allowed: list[str], refused: list[str]
) -> None:
    """The role of an app decides what it can ask."""
    await server.control(app={"slug": "local_example", **config})
    for path in allowed:
        assert (await server.api.get(path)).status != 403, path
    for path in refused:
        assert (await server.api.get(path)).status == 403, path


async def test_does_what_an_app_asks(server: Server) -> None:
    """Things that would stop the system do nothing here, but can be seen."""
    app = {"hassio_api": True, "hassio_role": "manager", "slug": "local_example"}
    await server.control(app=app)
    assert (await server.api.post("/host/shutdown")).ok
    assert (await server.control())["requests"][-1]["path"] == "/host/shutdown"


async def test_checks_what_an_app_provides(server: Server) -> None:
    """An app has to tell what it does in its configuration."""
    response = await server.api.post(
        "/discovery", json={"service": "other", "config": {}}
    )
    assert response.status == 403
    response = await server.api.post(
        "/discovery", json={"service": "example", "config": {}}
    )
    assert response.json()["data"]["uuid"]
    assert (await server.api.get("/discovery")).status == 401
    assert (await server.api.get("/services/other")).status == 404
    assert (await server.api.delete("/services/mysql")).status == 403
    assert (await server.api.get("/services/mysql")).status == 400


async def test_lists_services(server: Server) -> None:
    """The app can see which services there are."""
    await server.control(services={"mqtt": {}})
    services = (await server.api.get("/services")).json()["data"]["services"]
    assert {service["slug"]: service["available"] for service in services} == {
        "mqtt": True,
        "mysql": False,
    }


async def test_changes_options(server: Server) -> None:
    """An app can change its own options, but not to something that is not valid."""
    await server.control(
        app={"slug": "local_example", "schema": {"one": "int", "two": "int?"}},
        default_options={"one": 1},
        saved_options={"old": 1},
    )

    async def change(options: Any) -> tuple[bool, Any]:
        response = await server.api.post("/addons/self/options", json=options)
        answer = await server.api.get("/addons/self/info")
        return response.ok, answer.json()["data"]["options"]

    assert await change({"boot": "auto"}) == (True, {"one": 1, "old": 1})
    assert await change({"options": {}}) == (False, {"one": 1, "old": 1})
    changed = {"one": 2, "two": 3, "old": 1}
    assert await change({"options": changed}) == (True, {"one": 2, "two": 3})
    assert await change({"options": None}) == (True, {"one": 1})

    # Something that is not valid can still be saved, by an older version
    await server.control(saved_options={"one": "two"})
    response = await server.api.get("/addons/self/options/config")
    assert response.status == 400


async def test_checks_options_without_saving(server: Server) -> None:
    """A manager can ask if options are valid, or if those that are saved are."""
    app = {"hassio_api": True, "hassio_role": "manager", "schema": {"one": "int"}}
    await server.control(app={**app, "slug": "local_example"})
    path = "/addons/self/options/validate"
    valid = (await server.api.post(path)).json()["data"]
    assert valid == {"message": "", "pwned": False, "valid": True}
    wrong = (await server.api.post(path, json={"one": "two"})).json()["data"]
    assert not wrong["valid"]
    assert "one" in wrong["message"]


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        ({"auth": LOGIN}, 200),
        ({"auth": ("me", "wrong")}, 401),
        ({"auth": ("someone", "secret")}, 401),
        ({"json": {"username": "me", "password": "secret"}}, 200),
        ({"json": {"user": "me", "password": "wrong"}}, 401),
        ({"json": {"user": "someone"}}, 401),
        ({"data": {"user": "me", "password": "secret"}}, 200),
        ({"data": {"username": "me", "password": "wrong"}}, 401),
        ({}, 401),
    ],
)
async def test_checks_logins(
    server: Server, arguments: dict[str, Any], status: int
) -> None:
    """An app can send a login in three ways."""
    response = await server.api.post("/auth", **arguments)
    assert response.status == status


async def test_checks_logins_only_if_allowed(server: Server) -> None:
    """An app has to ask for it in its configuration."""
    await server.control(app={"slug": "local_example"})
    assert (await server.api.post("/auth", auth=LOGIN)).status == 403


BROKER = {"host": "example", "port": 1883}


async def test_has_services(server: Server) -> None:
    """An app can provide a service, and others get that with all that has a default."""
    assert (await server.api.get("/services/mqtt")).status == 400
    assert (await server.api.post("/services/mqtt", json=BROKER)).ok
    answer = (await server.api.get("/services/mqtt")).json()
    assert answer["data"] == {
        **BROKER,
        "addon": "local_example",
        "protocol": "3.1.1",
        "ssl": False,
    }
    # There can only be one
    assert (await server.api.post("/services/mqtt", json=BROKER)).status == 409
    assert (await server.api.delete("/services/mqtt")).ok
    assert (await server.api.delete("/services/mqtt")).status == 404
    assert (await server.api.get("/services/mqtt")).status == 400


@pytest.mark.parametrize(
    ("path", "data", "status"),
    [
        ("/services/mqtt", {"host": "example"}, 400),
        ("/services/mqtt", {**BROKER, "port": 0}, 400),
        ("/services/mqtt", {**BROKER, "other": 1}, 400),
        ("/services/other", {}, 404),
        ("/discovery", {"service": "example"}, 400),
        ("/discovery", {"service": "other", "config": {}}, 403),
        ("/addons/self/options", {"other": True}, 400),
        ("/addons/self/options", {"boot": "later"}, 400),
    ],
)
async def test_refuses_what_is_not_valid(
    server: Server, path: str, data: dict[str, Any], status: int
) -> None:
    """The Supervisor checks what an app sends."""
    assert (await server.api.post(path, json=data)).status == status


async def test_needs_access_to_a_service(server: Server) -> None:
    """An app only gets what it has in its configuration."""
    await server.control(services={"mysql": {"host": "example"}})
    answer = (await server.api.get("/services/mysql")).json()
    assert answer["data"] == {"addon": "core_mariadb", "host": "example"}
    await server.control(app={"slug": "local_example"})
    assert (await server.api.get("/services/mysql")).status == 403


async def test_takes_back_a_discovery(server: Server) -> None:
    """An app can tell that something is not there anymore."""
    message = {"service": "example", "config": {"host": "example"}}
    first = (await server.api.post("/discovery", json=message)).json()["data"]["uuid"]
    second = (await server.api.post("/discovery", json=message)).json()["data"]["uuid"]
    assert first != second
    assert (await server.api.delete(f"/discovery/{first}")).ok
    assert (await server.api.delete(f"/discovery/{first}")).status == 404
    # Reading these is only for Home Assistant
    assert (await server.api.get(f"/discovery/{second}")).status == 401


async def test_changes_settings(server: Server) -> None:
    """An app can change more than its options, and that doesn't touch those."""
    settings = {"auto_update": True, "ingress_panel": True, "watchdog": True}
    assert (await server.api.post("/addons/self/options", json=settings)).ok
    info = (await server.api.get("/addons/self/info")).json()["data"]
    assert info.items() >= settings.items()
    assert info["options"] == {"one": 1}

    await server.control(app={"slug": "local_example", "boot": "manual_only"})
    boot = {"boot": "auto"}
    assert (await server.api.post("/addons/self/options", json=boot)).status == 400
    info = (await server.api.get("/addons/self/info")).json()["data"]
    assert (info["boot"], info["boot_config"]) == ("manual", "manual_only")


async def test_only_always_allows_self(server: Server) -> None:
    """With its own slug, an app needs the role for that, like for any other app."""
    app = (await server.control())["app"]
    for changes, status in (
        ({"hassio_api": False}, 403),
        ({"hassio_role": "manager"}, 200),
    ):
        await server.control(app=app | changes)
        for name, expected in (("self", 200), ("local_example", status)):
            response = await server.api.get(f"/addons/{name}/info")
            assert response.status == expected


async def test_has_statistics_and_a_store(server: Server) -> None:
    """Bashio has functions for these."""
    assert (await server.api.get("/addons/self/stats")).json()["data"]["memory_usage"]
    app = (await server.control())["app"]
    await server.control(app=app | {"hassio_role": "manager"})
    assert (await server.api.get("/core/stats")).ok
    (found,) = (await server.api.get("/store/addons")).json()["data"]["addons"]
    assert (found["slug"], found["installed"]) == ("local_example", True)


@pytest.mark.parametrize("name", ["X-Supervisor-Token", "X-Hassio-Key"])
async def test_accepts_old_headers(server: Server, name: str) -> None:
    """Older apps use another name for the same."""
    assert (await server.stranger.get("/info", headers={name: TOKEN})).ok


async def test_tells_how_an_app_looks(server: Server) -> None:
    """These are filled in with what the app has now."""
    await server.control(
        app={
            "hostname": "local-example",
            "ingress": True,
            "ingress_entry": "ui/",
            "ingress_token": "token",
            "network": {"80/tcp": 8080, "81/tcp": None},
            "options": {"one": 1},
            "privileged": ["SYS_ADMIN"],
            "schema": {
                "one": "int(1,10)",
                "group": {"choice": "list(a|b)?"},
                "many": ["device(subsystem=tty)"],
                "tls": "bool",
            },
            "slug": "local_example",
            "webui": "[PROTO:tls]://[HOST]:[PORT:80]/web",
        },
        default_options={"one": 1, "tls": True},
    )
    info = (await server.api.get("/addons/self/info")).json()["data"]
    assert info["webui"] == "https://[HOST]:8080/web"
    assert info["ingress_url"] == "/api/hassio_ingress/token/ui/"
    assert info["ingress_entry"] == "/api/hassio_ingress/token"
    one, group, many, tls = info["schema"]
    limits = {"lengthMin": 1, "lengthMax": 10}
    assert one == {"name": "one", "required": True, "type": "integer", **limits}
    assert group["type"] == "schema"
    assert many["multiple"]
    assert tls["type"] == "boolean"
    assert 1 <= info["rating"] <= 8

    # The user can choose another port
    network = {"network": {"80/tcp": 9000}}
    assert (await server.api.post("/addons/self/options", json=network)).ok
    info = (await server.api.get("/addons/self/info")).json()["data"]
    assert info["webui"] == "https://[HOST]:9000/web"
    assert info["network"] == {"80/tcp": 9000, "81/tcp": None}


@pytest.mark.parametrize(
    ("network", "status", "found"),
    [
        ({"80/tcp": 9000}, 200, {"80/tcp": 9000, "81/tcp": 81}),
        ({"80/tcp": None, "99/tcp": 9}, 200, {"80/tcp": None, "81/tcp": 81}),
        (None, 200, {"80/tcp": 80, "81/tcp": 81}),
        ({"80/tcp": 70000}, 400, {"80/tcp": 80, "81/tcp": 81}),
        ({"80/http": 80}, 400, {"80/tcp": 80, "81/tcp": 81}),
    ],
)
async def test_changes_ports(
    server: Server, network: Any, status: int, found: dict[str, Any]
) -> None:
    """Only the ports of the app can be changed, and only to a real one."""
    await server.change_app(network={"80/tcp": 80, "81/tcp": 81})
    response = await server.api.post("/addons/self/options", json={"network": network})
    assert response.status == status
    info = (await server.api.get("/addons/self/info")).json()["data"]
    assert info["network"] == found


@pytest.mark.parametrize(
    "path",
    [
        "/available_updates",
        "/backups",
        "/backups/info",
        "/docker/info",
        "/jobs/info",
        "/mounts",
        "/multicast/info",
        "/observer/info",
        "/resolution/info",
        "/security/info",
        "/store",
        "/store/repositories",
    ],
)
async def test_tells_about_the_system(server: Server, path: str) -> None:
    """There is an answer for everything that an app can ask."""
    await server.change_app(hassio_role="manager")
    answer = await server.api.get(path)
    assert answer.json()["result"] == "ok", answer.text


async def test_has_texts(server: Server) -> None:
    """These are not JSON, and the store only knows an app by its real name."""
    await server.change_app(changelog="New!", hassio_role="manager")
    for path, text in (
        ("/addons/local_example/changelog", "New!"),
        ("/store/addons/local_example/changelog", "New!"),
        (
            "/addons/local_example/documentation",
            "No documentation found for app local_example!",
        ),
        ("/addons/self/changelog", "App self does not exist in the store"),
        ("/store/addons/other/changelog", "App other does not exist in the store"),
        ("/addons/self/logs", "The simulated Supervisor can't see the log.\n"),
    ):
        response = await server.api.get(path)
        assert response.ok
        assert response.text == text
        assert response.headers["Content-Type"] == "text/plain; charset=utf-8"


@pytest.mark.parametrize(
    ("path", "status", "message"),
    [
        ("/addons/other/info", 404, "App other does not exist"),
        ("/addons/self/icon", 404, "App self does not exist in the store"),
        ("/store/addons/self", 404, "App self does not exist in the store"),
        ("/network/interface/one/info", 404, "Interface one does not exist"),
        ("/multicast/stats", 400, "Plugin multicast is disabled"),
    ],
)
async def test_tells_what_does_not_exist(
    server: Server, path: str, status: int, message: str
) -> None:
    """A real one has no answer either, so this is not something that is missing."""
    await server.change_app(hassio_role="manager")
    response = await server.api.get(path)
    assert (response.status, response.json()["message"]) == (status, message)
    assert (await server.control())["unanswered"] == []


async def test_takes_input(server: Server) -> None:
    """An app can send something to itself, if it has that in its configuration."""
    response = await server.api.post("/addons/self/stdin", data="Hello")
    assert response.status == 400
    await server.change_app(stdin=True)
    # Only something outside of the container can do that, so the report mentions it
    assert (await server.api.post("/addons/self/stdin", data="Hello")).status == 404
    assert (await server.control())["unanswered"] == ["POST /addons/self/stdin"]


async def test_validates_the_current_options(server: Server) -> None:
    """Without options to check, it's about what is saved now."""
    await server.change_app(hassio_role="manager")
    await server.control(saved_options={"one": "two"})
    path = "/addons/self/options/validate"
    for options in ({}, None):
        answer = (await server.api.post(path, json=options)).json()["data"]
        assert not answer["valid"]


async def test_keeps_options_as_they_should_be(server: Server) -> None:
    """A number that is sent as text is saved as a number, but a secret stays."""
    await server.control(secrets={"mine": 5})
    for value, saved in (("42", 42), ("!secret mine", "!secret mine")):
        options = {"options": {"one": value}}
        assert (await server.api.post("/addons/self/options", json=options)).ok
        info = (await server.api.get("/addons/self/info")).json()["data"]
        assert info["options"] == {"one": saved}
    # And the app gets what is behind it
    answer = await server.api.get("/addons/self/options/config")
    assert answer.json()["data"] == {"one": 5}


@pytest.mark.parametrize(
    ("arguments", "status"),
    [
        ({"headers": {"Authorization": "Basic %%%"}}, 401),
        ({"headers": {"Authorization": "Basic a"}}, 401),
        # Only a name, without a colon after it
        ({"headers": {"Authorization": "Basic bmFtZQ=="}}, 401),
        ({"json": []}, 400),
        ({"data": "{", "headers": {"Content-Type": "application/json"}}, 400),
        ({"headers": {"Content-Type": "application/json"}}, 401),
    ],
)
async def test_refuses_what_is_no_login(
    server: Server, arguments: dict[str, Any], status: int
) -> None:
    """An app can make a mistake in how it sends a login."""
    await server.control(users={"name": ""})
    response = await server.api.post("/auth", **arguments)
    assert response.status == status
    assert ("WWW-Authenticate" in response.headers) == (status == 401)


@pytest.mark.parametrize(
    "path",
    [
        "/addons/self/options",
        "/addons/self/options/validate",
        "/discovery",
        "/services/mqtt",
    ],
)
async def test_refuses_what_is_no_json(server: Server, path: str) -> None:
    """An app that sends something else made a mistake, and not the Supervisor."""
    await server.change_app(hassio_role="manager")
    response = await server.api.post(path, data="{")
    assert (response.status, response.json()["message"]) == (400, "Invalid json")
