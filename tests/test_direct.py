"""Tests for checking if an app can be used without Ingress, with real servers."""

from __future__ import annotations

import asyncio
import ssl
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp import encode_basic_auth, web

from builders import make_config
from pytest_homeassistant_app import Client, check_direct_access, check_page
from pytest_homeassistant_app import direct as module
from pytest_homeassistant_app.certificates import create_certificate

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

HOST = "127.0.0.1"
# Nothing listens there, like on a port that is only inside the app
NOWHERE = f"http://{HOST}:1/"
LOGINS = web.AppKey("LOGINS", set[str])
AWAY = web.AppKey("AWAY", str)
ASK = {"WWW-Authenticate": 'Basic realm="Home Assistant"'}


async def handle(request: web.Request) -> web.StreamResponse:
    """Be a web server that has a page for everything that can go wrong."""
    path = request.path
    user = request.headers.get("Authorization")
    if path.startswith("/login") and user not in request.app[LOGINS]:
        return web.Response(status=401, headers=ASK)
    if path == "/error":
        return web.Response(status=500, text="Oops")
    if path == "/loop":
        raise web.HTTPFound("/loop")
    if path == "/inside":
        raise web.HTTPFound(NOWHERE)
    if path == "/to-gone":
        raise web.HTTPFound("/status/404")
    if path == "/open" and user:
        raise web.HTTPBadRequest
    if path == "/to-away":
        raise web.HTTPFound("/away")
    if path in ("/away", "/login/away"):
        raise web.HTTPFound(request.app[AWAY])
    if path == "/short":
        response = web.StreamResponse(headers={"Content-Length": "9"})
        await response.prepare(request)
        assert request.transport
        request.transport.close()
        return response
    if path == "/to-login":
        raise web.HTTPFound("/login")
    if path == "/anyone" and not user:
        return web.Response(status=401, headers=ASK)
    if path.startswith("/status/"):
        return web.Response(status=int(path.rpartition("/")[2]))
    text = {"broken": "<script src='gone.js'>", "links": "<img src='open'>"}.get(
        path.rpartition("/")[2], "Hello"
    )
    status = 404 if path.endswith("gone.js") else 200
    return web.Response(text=text, content_type="text/html", status=status)


class Ports:
    """The ports of an app, each with a server."""

    def __init__(self, folder: Path) -> None:
        """Make the certificate of the user, and one of someone else."""
        # Like Home Assistant, this refuses one that it has already
        self.add_user = AsyncMock(side_effect=self._add_user)
        self.users: set[str] = set()
        self.logins: set[str] = set()
        self.stop: list[Callable[[], Awaitable[None]]] = []
        self.numbers: dict[str, int] = {}
        self.starts: dict[str, str] = {}
        self.contexts = {}
        for name in ("user", "other"):
            (folder / name).mkdir()
            authority = create_certificate(folder / name, HOST)
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            context.load_cert_chain(
                folder / name / "fullchain.pem", folder / name / "privkey.pem"
            )
            self.contexts[name] = context
            if name == "user":
                self.certificate = authority

    async def _add_user(self, username: str, password: str) -> None:
        """Add a user, which can be done only once."""
        assert username not in self.users
        self.users.add(username)
        self.logins.add(encode_basic_auth(username, password))

    async def add_website(
        self, name: str, start: str = "/", certificate: str = "", away: str = ""
    ) -> None:
        """Add a web server, that people open at a path, which can send them away."""
        runner = web.AppRunner(web.Application())
        runner.app[AWAY] = away
        runner.app[LOGINS] = self.logins
        runner.app.router.add_get("/{path:.*}", handle)
        await runner.setup()
        context = self.contexts.get(certificate)
        await web.TCPSite(runner, HOST, 0, ssl_context=context).start()
        self.stop.append(runner.cleanup)
        self.numbers[name] = runner.addresses[0][1]
        self.starts[name] = start

    async def add_other(
        self, name: str, *, waits: bool = False, certificate: str = ""
    ) -> None:
        """Add something else than a web server, that waits or leaves."""

        async def talk(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            if waits:
                await reader.read()
            writer.close()

        context = self.contexts.get(certificate)
        server = await asyncio.start_server(talk, HOST, 0, ssl=context)

        async def stop() -> None:
            server.close()

        self.stop.append(stop)
        self.numbers[name] = server.sockets[0].getsockname()[1]

    def make_app(
        self,
        *,
        ssl: bool | None = None,
        unused: dict[str, str] | None = None,
        only_ipv4: dict[str, str] | None = None,
        **data: Any,
    ) -> Mock:
        """Return an app that publishes these ports."""
        if ssl is not None:
            data["schema"] = {"ssl": "bool"}

        def make_client(name: str, *, ssl: bool, verify: bool = True) -> Client:
            return Client(
                f"{'https' if ssl else 'http'}://{HOST}:{self.numbers[name]}",
                certificate=self.certificate if ssl and verify else None,
                verify=verify,
                start=self.starts.get(name, "/"),
            )

        config = make_config(**data)
        webui = config.webui
        if webui:
            client = make_client(webui.port, ssl=webui.ssl)
            client.start = webui.path
        return Mock(
            address=lambda name: (HOST, self.numbers[name]),
            config=config,
            control=Mock(network={**self.numbers, **(unused or {}), "5/tcp": None}),
            find_ports_without_ipv6=AsyncMock(return_value=only_ipv4 or {}),
            find_unused_ports=AsyncMock(return_value=unused or {}),
            options={} if ssl is None else {"ssl": ssl},
            port=make_client,
            webui=client if webui else None,
        )

    async def check(self, **arguments: Any) -> None:
        """Check an app with these ports."""
        supervisor = Mock(add_user=self.add_user, certificate=self.certificate)
        await check_direct_access(supervisor, self.make_app(**arguments))


@pytest_asyncio.fixture
async def ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Ports]:
    """Provide the ports of an app, and don't wait long for those that say nothing."""
    monkeypatch.setattr(module, "TIMEOUT", 0.5)
    instance = Ports(tmp_path)
    yield instance
    for stop in instance.stop:
        await stop()


@pytest.mark.parametrize("option", [None, False, True])
async def test_opens_each_port(ports: Ports, *, option: bool | None) -> None:
    """It can have more than one page, and something else than pages."""
    certificate = "user" if option else ""
    await ports.add_website("80/tcp", certificate=certificate)
    await ports.add_website("81/tcp", "/to-login", certificate=certificate)
    await ports.add_website("82/tcp", "/login", certificate=certificate)
    await ports.add_other("83/tcp")
    ports.numbers["53/udp"] = 1
    await ports.check(ssl=option, auth_api=True)


@pytest.mark.parametrize(
    ("start", "message"),
    [
        ("/broken", "gone.js gave 404"),
        ("/error", "gave 500: Oops"),
        ("/to-gone", "/status/404 gave 404"),
        ("/inside", "page on port 80/tcp does not open: ClientConnector"),
        ("/loop", "page on port 80/tcp does not open: TooManyRedirects"),
        ("/short", "page on port 80/tcp does not open: ClientPayloadError"),
        ("/login/broken", "gone.js gave 404"),
        ("/anyone", "With a wrong password"),
    ],
)
@pytest.mark.parametrize("certificate", ["", "user"])
async def test_finds_what_does_not_work(
    ports: Ports, start: str, message: str, certificate: str
) -> None:
    """A web server that answers has to do that well, also behind a login."""
    await ports.add_website("80/tcp", start, certificate)
    with pytest.raises(pytest.fail.Exception, match=message):
        await ports.check(ssl=bool(certificate), auth_api=True)


async def test_checks_ports_that_stay_without_ssl(ports: Ports) -> None:
    """Another port that does have it, says nothing about this one."""
    await ports.add_website("443/tcp", certificate="user")
    await ports.add_website("80/tcp", "/error")
    with pytest.raises(pytest.fail.Exception, match="gave 500: Oops"):
        await ports.check(ssl=True)


@pytest.mark.parametrize("option", [None, False, True])
async def test_checks_ports_that_always_use_ssl(
    ports: Ports, *, option: bool | None
) -> None:
    """It can have a certificate of its own, so the option is not for this port."""
    await ports.add_website("80/tcp", certificate="user" if option else "")
    await ports.add_website("81/tcp", "/error", certificate="other")
    with pytest.raises(pytest.fail.Exception, match="gave 500: Oops"):
        await ports.check(ssl=option)


async def test_follows_a_redirect_to_another_port(ports: Ports) -> None:
    """One port can only be there to send people to the other one, which has to work."""
    await ports.add_website("443/tcp", certificate="user")
    other = f"https://{HOST}:{ports.numbers['443/tcp']}"
    await ports.add_website("80/tcp", "/away", away=f"{other}/")
    await ports.check(ssl=True)
    await ports.add_website("81/tcp", "/away", away=f"{other}/broken")
    with pytest.raises(pytest.fail.Exception, match=r"gone\.js gave 404"):
        await ports.check(ssl=True)


async def test_checks_the_login_where_it_is(ports: Ports) -> None:
    """A browser doesn't send the login of one port to another one."""
    await ports.add_website("443/tcp", "/login", certificate="user")
    other = f"https://{HOST}:{ports.numbers['443/tcp']}/login"
    await ports.add_website("80/tcp", "/away", away=other)
    await ports.check(ssl=True, auth_api=True)
    assert len(ports.users) == 2
    # And a test can do that again, like after changing an option
    await ports.check(ssl=True, auth_api=True)
    assert len(ports.users) == 4


async def test_keeps_the_login_to_its_own_port(ports: Ports) -> None:
    """Like a browser, as the other port can be of something that should not see it."""
    await ports.add_website("81/tcp")
    other = f"http://{HOST}:{ports.numbers['81/tcp']}/links"
    await ports.add_website("80/tcp", "/login/away", away=other)
    await ports.check(auth_api=True)
    assert ports.users


async def test_finds_what_is_behind_the_login_of_another_port(ports: Ports) -> None:
    """The start of that port says nothing about the page that people get."""
    await ports.add_website("443/tcp", certificate="user")
    other = f"https://{HOST}:{ports.numbers['443/tcp']}"
    await ports.add_website("80/tcp", "/away", away=f"{other}/login/broken")
    with pytest.raises(pytest.fail.Exception, match=r"gone\.js gave 404"):
        await ports.check(ssl=True, auth_api=True)
    await ports.add_website("80/tcp", "/away", away=f"{other}/anyone")
    with pytest.raises(pytest.fail.Exception, match="With a wrong password"):
        await ports.check(ssl=True, auth_api=True)


@pytest.mark.parametrize("start", ["/away", "/to-away"])
@pytest.mark.parametrize("path", ["/broken", "/error", "/status/404"])
async def test_ignores_another_host(ports: Ports, start: str, path: str) -> None:
    """Someone else has to keep that working."""
    await ports.add_website("81/tcp")
    other = f"http://localhost:{ports.numbers['81/tcp']}{path}"
    await ports.add_website("80/tcp", start, away=other)
    await ports.check()


async def test_ignores_the_files_of_another_host(ports: Ports) -> None:
    """A test can also check such a page itself."""
    await ports.add_website("81/tcp")
    other = f"http://localhost:{ports.numbers['81/tcp']}/broken"
    await ports.add_website("80/tcp", away=other)
    client = ports.make_app().port("80/tcp", ssl=False)
    assert (await check_page(client, "/away")).url == other


async def test_ignores_another_host_that_is_down(ports: Ports) -> None:
    """The tests can run without the internet as well."""
    await ports.add_website("80/tcp", "/away", away="http://localhost:1/")
    await ports.check()


@pytest.mark.parametrize("status", [401, 403, 404, 501])
async def test_accepts_a_port_without_a_page(ports: Ports, status: int) -> None:
    """It can be an API, or a proxy for something else."""
    await ports.add_website("80/tcp", f"/status/{status}")
    await ports.check(auth_api=True)


async def test_leaves_another_login_alone(ports: Ports) -> None:
    """An app can have its own users, which we don't know."""
    await ports.add_website("80/tcp", "/anyone")
    await ports.check()


async def test_uses_the_link_to_the_web_interface(ports: Ports) -> None:
    """That has its own path, so nobody sees what is at the start."""
    await ports.add_website("80/tcp", "/error")
    await ports.check(webui="http://[HOST]:[PORT:80]/web")
    with pytest.raises(pytest.fail.Exception, match=r"broken works:\n.*gone\.js"):
        await ports.check(webui="http://[HOST]:[PORT:80]/broken")


async def test_needs_a_web_interface_that_answers(ports: Ports) -> None:
    """Any other port can be for something else, but not this one."""
    await ports.add_other("80/tcp")
    with pytest.raises(pytest.fail.Exception, match="port 80/tcp does not open"):
        await ports.check(webui="http://[HOST]:[PORT:80]/")


@pytest.mark.parametrize("waits", [False, True])
async def test_accepts_something_else_with_ssl(ports: Ports, *, waits: bool) -> None:
    """It can wait for what the other side has to say, which is not a web page."""
    await ports.add_other("80/tcp", certificate="user", waits=waits)
    await ports.check(ssl=True)


async def test_needs_a_port_with_ssl(ports: Ports) -> None:
    """Someone who turns the option on, expects to be safe."""
    await ports.add_website("80/tcp")
    await ports.add_website("81/tcp", certificate="other")
    await ports.add_other("82/tcp", waits=True)
    with pytest.raises(pytest.fail.Exception) as error:
        await ports.check(ssl=True, unused={"83/tcp": "Closed"})
    assert str(error.value).splitlines() == [
        "No port has the certificate of the user, with `ssl` on:",
        "Closed",
        "Port 80/tcp does not use SSL",
        "Port 81/tcp has another certificate",
        "Port 82/tcp does not use SSL",
    ]


async def test_needs_a_port_that_is_used(ports: Ports) -> None:
    """Without SSL to turn on, a port can depend on something that we don't know."""
    unused = {"80/tcp": "Closed"}
    await ports.check(unused=unused)
    with pytest.raises(pytest.fail.Exception, match=r"Nobody can use .*\nClosed"):
        await ports.check(unused=unused, ssl=False)


async def test_needs_ports(ports: Ports) -> None:
    """A test that asks for it expects one."""
    ports.numbers["53/udp"] = 1
    with pytest.raises(pytest.fail.Exception, match="does not publish any TCP ports"):
        await ports.check()


async def test_needs_ipv6(ports: Ports) -> None:
    """The address of Home Assistant can be one of these."""
    await ports.add_website("80/tcp")
    with pytest.raises(pytest.fail.Exception, match=r"Not everyone.*\nOnly IPv4"):
        await ports.check(only_ipv4={"80/tcp": "Only IPv4"})
