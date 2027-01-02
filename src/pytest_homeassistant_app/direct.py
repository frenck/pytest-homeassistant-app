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

    for name in used:
        if problem := await _check_port(supervisor, app, name):
            problems[name] = problem
    # Some ports can be without it on purpose, but the option has to do something
    if app.options.get("ssl") is True and len(problems) == len(ports):
        _fail("No port has the certificate of the user, with `ssl` on", problems)

    if only_ipv4 := await app.find_ports_without_ipv6():
        _fail("Not everyone can use the app without Ingress", only_ipv4)


def _fail(what: str, problems: dict[str, str]) -> NoReturn:
    """Fail because of these ports."""
    pytest.fail("\n".join([f"{what}:", *problems.values()]), pytrace=False)


async def _check_port(supervisor: Supervisor, app: App, name: str) -> str | None:
    """Check what a port gives, and return why it can't be used with SSL if that is on.

    Anything can use a port, so it doesn't have to be a web server.
    """
    client = app.port(name)
    webui = app.config.webui
    if webui and webui.port == name:
        client.start = webui.path
    try:
        response = await client.get(client.start, timeout=TIMEOUT)
    except aiohttp.ClientConnectorCertificateError:
        return f"Port {name} has another certificate"
    except (aiohttp.ClientConnectorError, TimeoutError):
        return f"Port {name} does not use SSL"
    except aiohttp.ClientError:
        # There is a connection, but not with a web server
        return None

    if response.status >= 500 and response.status != NOT_IMPLEMENTED:
        pytest.fail(response.describe(), pytrace=False)
    login = response.headers.get("WWW-Authenticate", "")
    if (
        response.status == 401
        and login.lower().startswith("basic")
        and app.config.cleaned.get("auth_api")
    ):
        await check_login(supervisor, client, client.start)
    elif response.ok:
        await check_page(client)
    return None
