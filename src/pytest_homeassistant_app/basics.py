"""Tests that every app should pass.

Run them for your app, without writing any test yourself:

    pytest --pyargs pytest_homeassistant_app.basics --app <folder>

Or add them to your own:

    from pytest_homeassistant_app.basics import *
"""

from __future__ import annotations

from itertools import count
from typing import TYPE_CHECKING

import pytest

from .access import check_access, check_ingress_port, check_watchdog
from .config import RUNS_ONCE, complete_ports
from .direct import check_direct_access
from .pages import check_page

if TYPE_CHECKING:
    from .app import App
    from .browser import OpenPage
    from .config import AppConfig
    from .http import Client
    from .start import AppDefaults, StartApp
    from .supervisor import Supervisor

# Ports that are off by default are published from here, as others can be in use
FIRST_PORT = 18000

__all__ = [
    "test_direct_access",
    "test_has_what_it_asks_for",
    "test_ingress",
    "test_ingress_port_is_private",
    "test_starts_and_stops",
    "test_updates",
    "test_uses_its_ports",
    "test_watchdog",
    "test_webui",
    "test_works_in_a_browser",
]


@pytest.mark.asyncio
async def test_starts_and_stops(app: App) -> None:
    """The app starts, and stops without an error when asked to."""
    assert await app.stop() == 0, "Stopping the app should not be an error"


@pytest.mark.asyncio
async def test_has_what_it_asks_for(shared_app: App) -> None:
    """The app really has the access that is in its configuration."""
    if shared_app.config.startup == RUNS_ONCE:
        pytest.skip("This app stops by itself, so there is nothing to look inside")
    await check_access(shared_app)


@pytest.mark.asyncio
async def test_ingress(shared_app: App) -> None:
    """The app can be opened in Home Assistant."""
    if not shared_app.config.ingress:
        pytest.skip("This app does not have Ingress")

    response = await check_page(shared_app.ingress)
    # A redirect that loses the path of Ingress ends up at Home Assistant itself
    assert response.url.startswith(f"{shared_app.ingress.root}/")


@pytest.mark.asyncio
async def test_ingress_port_is_private(shared_app: App) -> None:
    """Nobody can go around Home Assistant to get in without a login."""
    config = shared_app.config
    if not config.ingress:
        pytest.skip("This app does not have Ingress")
    if config.ports.get(f"{config.ingress_port}/tcp"):
        pytest.skip("This app publishes the same port for everyone")
    await check_ingress_port(shared_app)


@pytest.mark.asyncio
async def test_watchdog(shared_app: App) -> None:
    """The Supervisor can find out that the app works."""
    if not shared_app.config.watchdog:
        pytest.skip("The config.yaml of this app does not have a `watchdog`")
    await check_watchdog(shared_app)


@pytest.mark.asyncio
async def test_webui(shared_app: App) -> None:
    """The button to open the web interface of the app works."""
    webui = _find_webui(shared_app)
    # It can ask for a login
    if (await webui.get(webui.start)).status != 401:
        await check_page(webui)


def _find_webui(app: App) -> Client:
    """Return the web interface that isn't behind Ingress, if the app has that."""
    webui = app.config.webui
    if not webui:
        pytest.skip("The config.yaml of this app does not have a `webui`")
    if app.config.ports.get(webui.port) is None:
        pytest.skip("The web interface of this app is off by default")
    return app.webui


@pytest.mark.asyncio
async def test_uses_its_ports(shared_app: App) -> None:
    """The app does something with all ports that it publishes by default."""
    if not any(shared_app.config.ports.values()):
        pytest.skip("This app does not publish any ports by default")
    problems = await shared_app.find_unused_ports()
    assert not problems, "\n".join(problems.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("ssl", [False, True], ids=["without_ssl", "with_ssl"])
async def test_direct_access(
    app_config: AppConfig,
    app_defaults: AppDefaults,
    start_app: StartApp,
    supervisor: Supervisor,
    *,
    ssl: bool,
) -> None:
    """The app works without Ingress, also on the ports that are off by default."""
    if app_config.startup == RUNS_ONCE:
        pytest.skip("This app stops by itself, so nobody can use its ports")
    ports = {n: p for n, p in app_config.ports.items() if n.endswith("/tcp")}
    if not ports:
        pytest.skip("This app has no ports for this")
    has_ssl = app_config.has_ssl_option
    if ssl and not has_ssl:
        pytest.skip("This app does not have an option called `ssl`")
    defaults = complete_ports(app_defaults.get("ports", {}))
    if not any(defaults.get(name, True) for name in ports):
        pytest.skip("The `app_defaults` fixture turns all of these ports off")
    taken = {
        *app_config.ports.values(),
        *defaults.values(),
        # It has to be another number, to notice a redirect to the one inside the app
        *(int(name.partition("/")[0]) for name in ports),
    }
    numbers = (number for number in count(FIRST_PORT) if number not in taken)
    added: dict[str, int | None] = {
        name: next(numbers)
        for name, port in ports.items()
        # A port that `app_defaults` turns off as well, is off for a reason
        if port is None and defaults.get(name, True)
    }
    if not has_ssl and not added and not app_config.host_network:
        pytest.skip("This app has all of its ports on by default, as in other tests")

    app = await start_app(ports=added, options={"ssl": ssl} if has_ssl else {})
    await app.wait_until_ready()
    await check_direct_access(supervisor, app)


@pytest.mark.asyncio
async def test_updates(start_app: StartApp, released_app_config: AppConfig) -> None:
    """The version that users have now can be updated, and works after that."""
    app = await start_app(config=released_app_config)
    await app.wait_until_ready()
    await app.update()
    # It could still have trouble with its data after it started
    await app.restart()


@pytest.mark.asyncio
async def test_works_in_a_browser(shared_app: App, open_page: OpenPage) -> None:
    """The page of the app works in a real browser, without any errors."""
    if shared_app.config.ingress:
        await open_page(shared_app.ingress)
        return

    webui = _find_webui(shared_app)
    if (await webui.get(webui.start)).status == 401:
        pytest.skip("The web interface of this app needs a login")
    await open_page(webui)
