"""The API of the simulated Supervisor, that the app uses."""

from __future__ import annotations

import json
import re
from base64 import b64decode
from typing import Any
from uuid import uuid4

import probatio as pb
from aiohttp import hdrs, web

from pytest_homeassistant_app.options import (
    PORT,
    InvalidOptionsError,
    clean_options,
    find_used_devices,
)
from pytest_homeassistant_app.simulated.answers import (
    describe_app,
    describe_system,
    is_allowed,
)
from pytest_homeassistant_app.simulated.state import (
    STATE,
    ServerState,
    by_socket,
    find_token,
    forbidden,
    unauthorized,
)

# What an app can do to the system, which does nothing here. Tests can see that it did.
ACTIONS = {
    "POST /addons/self/rebuild",
    "POST /addons/self/restart",
    "POST /addons/self/stop",
    "POST /addons/reload",
    "POST /core/check",
    "POST /core/restart",
    "POST /core/start",
    "POST /core/stop",
    "POST /host/reboot",
    "POST /host/reload",
    "POST /host/shutdown",
    "POST /store/reload",
    "POST /supervisor/reload",
}

NETWORK = pb.Schema({pb.All(str, pb.Match(r"^\d+(?:/tcp|/udp)?$")): pb.Maybe(PORT)})

# What an app can change about itself, besides its options
SETTINGS = pb.Schema(
    {
        pb.Optional("audio_input"): pb.Maybe(str),
        pb.Optional("audio_output"): pb.Maybe(str),
        pb.Optional("auto_update"): pb.Boolean(),
        pb.Optional("boot"): pb.In(["auto", "manual"]),
        pb.Optional("ingress_panel"): pb.Boolean(),
        pb.Optional("network"): pb.Maybe(NETWORK),
        pb.Optional("options"): pb.Maybe(dict),
        pb.Optional("watchdog"): pb.Boolean(),
    }
)
DISCOVERY = pb.Schema({pb.Required("service"): str, pb.Required("config"): dict})

# What an app has to tell about a service that it provides
LOGIN = {
    pb.Required("host"): str,
    pb.Required("port"): PORT,
    pb.Optional("username"): str,
    pb.Optional("password"): str,
}
SERVICES = {
    "mqtt": pb.Schema(
        {
            **LOGIN,
            pb.Optional("ssl"): pb.Boolean(),
            pb.Optional("protocol"): pb.In(["3.1", "3.1.1"]),
        }
    ),
    "mysql": pb.Schema(LOGIN),
}
# What apps can ask for, and isn't there. This has one app, and one network interface.
MISSING_IN_STORE = re.compile(r"/(?:store/)?addons/([^/]+)/")
MISSING = {
    re.compile(r"/addons/self/(?:icon|logo)$"): "App self does not exist in the store",
    re.compile(r"/addons/(?!self/)([^/]+)/"): "App {} does not exist",
    re.compile(r"/store/addons/([^/]+)"): "App {} does not exist in the store",
    re.compile(r"/network/interface/([^/]+)/"): "Interface {} does not exist",
    re.compile(r"/time/info$"): (
        "Home Assistant OS 18.3 or newer required for NTP settings"
    ),
}
# The apps that normally have these
OFFICIAL_PROVIDERS = {"mqtt": "core_mosquitto", "mysql": "core_mariadb"}


def ok(data: Any = None) -> web.Response:
    """Answer that it worked."""
    return web.json_response({"result": "ok", "data": {} if data is None else data})


def error(message: str, status: int = 400, **kwargs: Any) -> web.Response:
    """Answer that it did not work."""
    return web.json_response(
        {"result": "error", "message": message}, status=status, **kwargs
    )


async def handle_api(request: web.Request) -> web.Response:
    """Answer a request of the app."""
    state = request.app[STATE]
    path = request.path
    # Only the real `self` is always allowed, so this has to be before the next step
    refusal = _refuse(request, path, state)
    if slug := state.app.get("slug"):
        for name in ("addons", "store/addons"):
            path = path.replace(f"/{name}/{slug}/", f"/{name}/self/", 1)
    body = await request.text()
    state.requests.append({"method": request.method, "path": path, "body": body})

    if path == "/supervisor/ping":
        return ok()
    if refusal:
        return refusal
    call = f"{request.method} {path}"
    for key in (call, path):
        if key in state.responses:
            return ok(state.responses[key])
    try:
        answer = await _do_action(request, state, path, body)
    except json.JSONDecodeError:
        return error("Invalid json")
    if answer:
        return answer
    if request.method == hdrs.METH_GET and (answer := _tell(request, state, path)):
        return answer
    if message := _find_missing(path):
        return error(message, 404)
    if path == "/multicast/stats":
        return error("Plugin multicast is disabled")
    state.remember_unanswered(call)
    return error(f"The simulated Supervisor has no answer to {call}", 404)


def _tell(request: web.Request, state: ServerState, path: str) -> web.Response | None:
    """Answer what the app wants to know."""
    # The store only knows the app by its real name
    if (text := _find_text(request.path, state)) is not None:
        return web.Response(text=text)
    answers = _find_answers(state)
    return ok(answers[path]) if path in answers else None


def _refuse(request: web.Request, path: str, state: ServerState) -> web.Response | None:
    """Return an answer to a request that the app may not do."""
    if not by_socket(request):
        token = find_token(request)
        if not token:
            return unauthorized()
        if token != state.token:
            return forbidden()
    return None if is_allowed(state.app, path) else forbidden()


def _find_answers(state: ServerState) -> dict[str, Any]:
    """Return what the Supervisor tells about everything, by the path for that."""
    answers = describe_system(state.app)
    answers["/services"] = _list_services(state)
    if state.app:
        system = state.find_system(state.options)
        devices = find_used_devices(state.app.get("schema"), state.options, system)
        changed = {k: v for k, v in state.settings.items() if k != "network"}
        answers["/addons/self/info"] = {
            **describe_app(state.app, state.options, state.network),
            "devices": [*(state.app.get("devices") or []), *devices],
            **changed,
        }
    return answers


def _find_text(path: str, state: ServerState) -> str | None:
    """Return an answer that is not JSON."""
    slug = state.app.get("slug")
    _, _, name = path.rpartition("/")
    if path in (f"/addons/self/{name}", f"/addons/{slug}/{name}") and name == "logs":
        return "The simulated Supervisor can't see the log.\n"
    if name not in ("changelog", "documentation"):
        return None
    if path in (f"/addons/{slug}/{name}", f"/store/addons/{slug}/{name}"):
        return state.app.get(name) or f"No {name} found for app {slug}!"
    found = MISSING_IN_STORE.match(path)
    return f"App {found[1]} does not exist in the store" if found else None


def _find_missing(path: str) -> str | None:
    """Tell that something does not exist, also if the real one would not have it."""
    for pattern, message in MISSING.items():
        if found := pattern.match(path):
            return message.format(*found.groups())
    return None


async def _do_action(
    request: web.Request, state: ServerState, path: str, body: str
) -> web.Response | None:
    """Do what the app asks for, if it's more than telling something."""
    call = f"{request.method} {path}"
    if path == "/auth":
        return await _check_login(request, state, body)
    if path.startswith("/services/"):
        name = path.removeprefix("/services/")
        return _handle_service(request, state, name, body)
    if path == "/discovery" or path.startswith("/discovery/"):
        return _handle_discovery(request, state, path, body)
    if call == "POST /addons/self/options":
        return _change_options(state, body)
    if call == "GET /addons/self/options/config":
        try:
            return ok(_clean(state, state.options))
        except InvalidOptionsError as err:
            return error(str(err))
    if call == "POST /addons/self/options/validate":
        return _validate_options(state, body)
    if call == "POST /addons/self/stdin" and not state.app.get("stdin"):
        return error(f"App {state.app['slug']} does not support writing to stdin")
    if call in ACTIONS:
        return ok()
    return None


def _read_json(body: str) -> Any:
    """Return what was sent, where nothing is the same as an empty object."""
    return json.loads(body) if body else {}


async def _check_login(
    request: web.Request, state: ServerState, body: str
) -> web.Response:
    """Check the login of a user."""
    realm: dict[str, str] = {
        hdrs.WWW_AUTHENTICATE: 'Basic realm="Home Assistant Authentication"'
    }
    if not state.app.get("auth_api"):
        return error("Can't use Home Assistant auth!", 403)

    data: Any
    headers = None
    scheme, _, credentials = request.headers.get(hdrs.AUTHORIZATION, "").partition(" ")
    if scheme.lower() == "basic":
        headers = realm
        try:
            login = b64decode(credentials, validate=True).decode("latin1")
            username, password = login.split(":", 1)
        except ValueError:
            return unauthorized(realm)
        data = {"username": username, "password": password}
    elif request.content_type == "application/json":
        data = _read_json(body)
        if not isinstance(data, dict):
            return error("Invalid json")
    elif request.content_type == "application/x-www-form-urlencoded":
        data = await request.post()
    else:
        return unauthorized(realm)

    username = data.get("username") or data.get("user")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return error("Username and password must be strings", 401, headers=realm)
    if state.users.get(username) != password:
        return unauthorized(headers)
    return ok({"group_ids": ["system-users"]})


def _clean(
    state: ServerState, options: dict[str, Any], *, resolve_secrets: bool = True
) -> dict[str, Any]:
    """Return options that are checked with the schema of the app."""
    return clean_options(
        state.app.get("schema"),
        options,
        state.find_system(options),
        resolve_secrets=resolve_secrets,
    )


def _validate_options(state: ServerState, body: str) -> web.Response:
    """Tell if options are valid, without saving them."""
    message = ""
    try:
        # Without any, it's about those that the app has now
        _clean(state, _read_json(body) or state.options)
    except InvalidOptionsError as err:
        message = str(err)
    return ok({"message": message, "pwned": False, "valid": not message})


def _change_options(state: ServerState, body: str) -> web.Response:
    """Save other options or settings of the app, or go back to the default ones."""
    data = _read_json(body)
    try:
        changes = SETTINGS(data)
        if changes.get("options") is not None:
            options = changes["options"]
            changes["options"] = _clean(state, options, resolve_secrets=False)
    except (InvalidOptionsError, pb.Invalid) as err:
        return error(str(err))
    if "boot" in changes and state.app.get("boot") == "manual_only":
        return error("The boot config of this app can't be changed")

    if "options" in changes:
        state.saved_options = changes.pop("options") or {}
    if "network" in changes:
        # An app can only publish the ports of its configuration
        ports = state.app.get("network") or {}
        network = changes["network"] or {}
        changes["network"] = {k: v for k, v in network.items() if k in ports}
    state.settings |= changes
    return ok()


def _describe_service(name: str, data: dict[str, Any]) -> dict[str, Any]:
    """Return all that the Supervisor tells about a service, with what has a default."""
    defaults: dict[str, Any] = {"addon": OFFICIAL_PROVIDERS[name]}
    if name == "mqtt":
        defaults |= {"protocol": "3.1.1", "ssl": False}
    return defaults | data


def _handle_service(
    request: web.Request, state: ServerState, name: str, body: str
) -> web.Response:
    """Tell about a service like MQTT, or take one that the app provides."""
    if name not in SERVICES:
        return error("Service does not exist", 404)
    data: dict[str, Any] = {}
    if request.method == hdrs.METH_POST:
        try:
            data = SERVICES[name](_read_json(body))
        except pb.Invalid as err:
            return error(str(err))
    roles = dict(entry.partition(":")[::2] for entry in state.app.get("services") or [])
    if name not in roles:
        return error(f"No access to {name} service!", 403)

    current = state.services.get(name)
    if request.method == hdrs.METH_POST:
        if current is not None:
            provider = _describe_service(name, current)["addon"]
            return error(f"The {name} service is already provided by {provider}", 409)
        state.services[name] = {**data, "addon": state.app["slug"]}
        return ok()
    if request.method == hdrs.METH_DELETE:
        if roles[name] != "provide":
            return error(f"No access to write {name} service!", 403)
        if current is None:
            return error(
                f"The {name} service is not currently provided by any app", 404
            )
        del state.services[name]
        return ok()
    if current is None:
        return error("Service not enabled")
    return ok(_describe_service(name, current))


def _list_services(state: ServerState) -> dict[str, Any]:
    """Tell which services there are."""
    return {
        "services": [
            {
                "available": name in state.services,
                "providers": [_describe_service(name, state.services[name])["addon"]]
                if name in state.services
                else [],
                "slug": name,
            }
            for name in SERVICES
        ]
    }


def _handle_discovery(
    request: web.Request, state: ServerState, path: str, body: str
) -> web.Response:
    """Take what the app wants to tell Home Assistant, or forget that again."""
    uuid = path.removeprefix("/discovery").strip("/")
    if request.method == hdrs.METH_DELETE and uuid:
        if uuid not in state.discovery:
            return error("Discovery message not found", 404)
        state.discovery.remove(uuid)
        return ok()
    if request.method != hdrs.METH_POST or uuid:
        # Only Home Assistant can see what there is
        return unauthorized()
    data = _read_json(body)
    try:
        message = DISCOVERY(data)
    except pb.Invalid as err:
        return error(str(err))
    if message["service"] not in (state.app.get("discovery") or []):
        return error(
            "Apps must list services they provide via discovery in their config!", 403
        )
    state.discovery.append(uuid4().hex)
    return ok({"uuid": state.discovery[-1]})
