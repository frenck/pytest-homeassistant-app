"""Check if an app can be used without Ingress, on the ports that it publishes."""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

import aiohttp
import pytest

from .helpers import check_login
from .pages import check_page

if TYPE_CHECKING:
    from .app import App
    from .supervisor import Supervisor

# How many seconds a port gets to answer. The app is ready by now, so only something that
# isn't a web server takes that long, as it waits for more.
TIMEOUT = 10
# What a proxy for something else than pages can answer, which is fine
NOT_IMPLEMENTED = 501
# Who gets in, if the app asks for a login of Home Assistant
LOGIN = ("someone", "correct horse")


async def check_direct_access(supervisor: Supervisor, app: App) -> None:
    """Check that an app works without Ingress, on its own ports.

    Each web server has to give a page that is complete, or refuse that without an error. If
    it asks for a login of Home Assistant, only its users may get in.

    With an option called `ssl`, there has to be a port that can be used. And if that is on,
    one that has the certificate of the user. On the network of the host, the ports have to
    be there for IPv6 as well.
    """
    unused = await app.find_unused_ports()
    ports = [
        name
        for name, number in app.control.network.items()
        if number and name.endswith("/tcp")
    ]
    if not ports:
        pytest.fail("This app does not publish any TCP ports")
    used = [name for name in ports if name not in unused]
    # What is wrong with each port that can't be used the way it should
    problems = {name: unused[name] for name in ports if name in unused}
    if app.config.has_ssl_option and not used:
        _fail("Nobody can use the app without Ingress", problems)

    if app.options.get("ssl") is True:
        for name in used:
            if problem := await _find_ssl_problem(app, name):
                problems[name] = problem
        # Some ports can be without it on purpose, but the option has to do something
        if len(problems) == len(ports):
            _fail("No port has the certificate of the user, with `ssl` on", problems)

    for name in used:
        await _check_port(supervisor, app, name)
    if only_ipv4 := await app.find_ports_without_ipv6():
        _fail("Not everyone can use the app without Ingress", only_ipv4)


def _fail(what: str, problems: dict[str, str]) -> NoReturn:
    """Fail because of these ports."""
    pytest.fail("\n".join([f"{what}:", *problems.values()]), pytrace=False)


async def _check_port(supervisor: Supervisor, app: App, name: str) -> None:
    """Check what people get on a port, if that is a web server."""
    webui = app.config.webui
    is_webui = webui is not None and webui.port == name
    # The link to the web interface has its own way to choose between HTTP and HTTPS
    client = app.webui if is_webui else app.port(name)
    try:
        # Where it goes to says nothing about the port itself
        response = await client.get(
            client.start, timeout=TIMEOUT, allow_redirects=False
        )
    except (aiohttp.ClientError, TimeoutError) as err:
        # Anything can use a port, but an answer that breaks off is that of a web server
        if is_webui or isinstance(err, aiohttp.ClientPayloadError):
            _fail_request(name, err)
        return

    kind = response.headers.get("WWW-Authenticate", "")
    auth = None
    if (
        response.status == 401
        and kind.lower().startswith("basic")
        and app.config.cleaned.get("auth_api")
    ):
        auth = LOGIN
        username, password = auth
        await check_login(
            supervisor, client, client.start, username=username, password=password
        )

    try:
        response = await client.get(client.start, auth=auth)
        if response.ok:
            await check_page(client, auth=auth)
    except (aiohttp.ClientError, TimeoutError) as err:
        _fail_request(name, err)
    if response.status >= 500 and response.status != NOT_IMPLEMENTED:
        pytest.fail(response.describe(), pytrace=False)


def _fail_request(name: str, err: Exception) -> NoReturn:
    """Fail because a web server does not give what it should."""
    pytest.fail(
        f"The page on port {name} does not open: {type(err).__name__} {err}",
        pytrace=False,
    )


async def _find_ssl_problem(app: App, name: str) -> str | None:
    """Return why a port does not have the certificate of the user, if that is so."""
    client = app.port(name, ssl=True)
    try:
        await client.get(client.start, timeout=TIMEOUT, allow_redirects=False)
    except aiohttp.ClientConnectorCertificateError:
        return f"Port {name} has another certificate"
    except (aiohttp.ClientConnectorError, TimeoutError):
        return f"Port {name} does not use SSL"
    except aiohttp.ClientError:
        # There is a connection with SSL, for something else than a web server
        return None
    return None
