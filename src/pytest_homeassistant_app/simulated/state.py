"""What the simulated Supervisor knows, and what its handlers share."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiohttp import ClientSession, hdrs, web

from pytest_homeassistant_app.options import System, find_paths, merge_options
from pytest_homeassistant_app.simulated.core import Core
from pytest_homeassistant_app.simulated.devices import find_devices

if TYPE_CHECKING:
    from collections.abc import Mapping

# The user that opens an app, unless a test asks for another one
OWNER = {
    "id": "0123456789abcdef0123456789abcdef",
    "name": "Me",
    "username": "me",
    "groups": ["system-admin"],
}
OWNER_SESSION = "owner-session"


class ServerState:
    """What the Supervisor knows about the app, and what the test has added to that.

    The tests change this by the name of an attribute, with `/control`.
    """

    def __init__(self) -> None:
        """Start without an app."""
        # The same one for all tests, as the connection of the tests stays open
        self.core = Core()
        self.reset()

    def reset(self) -> None:
        """Forget everything, for a test with another app."""
        self.app: dict[str, Any] = {}
        self.default_options: dict[str, Any] = {}
        # Only what the user or the app has changed
        self.saved_options: dict[str, Any] = {}
        # What else was changed about the app, like `watchdog` or `network`
        self.settings: dict[str, Any] = {}
        # The identifiers of what the app told Home Assistant about itself
        self.discovery: list[str] = []
        self.secrets: dict[str, Any] = {}
        self.services: dict[str, dict[str, Any]] = {}
        self.token = ""
        self.reset_test()

    def reset_test(self) -> None:
        """Forget what the test did, but keep the app and what it's connected to."""
        self.core.clear()
        # Who uses an app with Ingress, by the cookie of their session
        self.sessions: dict[str, dict[str, Any]] = {OWNER_SESSION: OWNER}
        self.users: dict[str, str] = {}
        self.responses: dict[str, Any] = {}
        self.requests: list[dict[str, Any]] = []
        self.unanswered: list[str] = []

    @property
    def options(self) -> dict[str, Any]:
        """The options of the app, with the default of those that nobody changed."""
        return merge_options(self.default_options, self.saved_options)

    @property
    def network(self) -> dict[str, int | None] | None:
        """The ports that the app has, and what they are published as now."""
        ports = self.app.get("network")
        changed = self.settings.get("network") or {}
        if ports is None:
            return None
        return {name: changed.get(name, port) for name, port in ports.items()}

    def find_system(self, options: dict[str, Any]) -> System:
        """Return the devices and secrets that there are, for as far as these matter."""
        paths = find_paths([options, self.secrets])
        return System(devices=find_devices(paths), secrets=self.secrets)

    def remember_unanswered(self, call: str) -> None:
        """Keep what the app asked in vain, so a test can show that."""
        if call not in self.unanswered:
            self.unanswered.append(call)


STATE = web.AppKey("state", ServerState)
SESSION = web.AppKey("session", ClientSession)


def by_socket(request: web.Request) -> bool:
    """Tell if a request came by the socket, which only the app has."""
    transport = request.transport
    return transport is not None and isinstance(
        transport.get_extra_info("sockname"), str
    )


def find_token(request: web.Request) -> str:
    """Return the token of a request, which can be in one of three headers."""
    for name in ("X-Supervisor-Token", "X-Hassio-Key", hdrs.AUTHORIZATION):
        if value := request.headers.get(name):
            return value.rpartition(" ")[2]
    return ""


def unauthorized(headers: Mapping[str, str] | None = None) -> web.Response:
    """Answer that we don't know who this is."""
    return web.Response(status=401, text="401: Unauthorized", headers=headers)


def forbidden() -> web.Response:
    """Answer that the app may not do this."""
    return web.Response(status=403, text="403: Forbidden")
