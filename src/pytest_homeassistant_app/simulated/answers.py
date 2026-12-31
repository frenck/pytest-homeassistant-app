"""What the Supervisor answers an app about a system that has nothing special."""

from __future__ import annotations

import re
from platform import machine
from typing import Any

from pytest_homeassistant_app.options import parse_kind

VERSION = "2026.12.0"
TIMEZONE = "Etc/UTC"

# What the Supervisor lets every app do
FOR_EVERYONE = re.compile(
    r"/addons/self/(?!security|update)[^/]+"
    r"|/addons/self/options/config"
    r"|/info"
    r"|/services.*"
    r"|/discovery.*"
    r"|/auth"
)
# And what it needs `hassio_api` for, by its `hassio_role`
INFO = r"/.+/info"
CORE = r"/core/.+|/homeassistant/.+"
FOR_ROLES = {
    "default": INFO,
    "homeassistant": f"{INFO}|{CORE}",
    "backup": rf"{INFO}|/backups.*",
    "manager": (
        rf"{INFO}|{CORE}|/addons(?:/[^/]+/(?!security).+|/reload)?|/auth/cache"
        r"|/available_updates|/backups.*|/mounts.*|/refresh_updates|/store.*"
        r"|/(?:audio|cli|dns|docker|jobs|hardware|host|multicast|network|observer|os"
        r"|resolution|security|supervisor|time)/.+"
    ),
    "admin": r".*",
}


def is_allowed(app: dict[str, Any], path: str) -> bool:
    """Tell if the app may ask this, by what is in its configuration."""
    if FOR_EVERYONE.fullmatch(path):
        return True
    role = FOR_ROLES[app.get("hassio_role") or "default"]
    return bool(app.get("hassio_api")) and bool(re.fullmatch(role, path))


# What an app can have, which is off if it isn't in its configuration
SWITCHES = (
    "advanced",
    "audio",
    "auth_api",
    "devicetree",
    "docker_api",
    "full_access",
    "gpio",
    "hassio_api",
    "homeassistant_api",
    "host_dbus",
    "host_ipc",
    "host_network",
    "host_pid",
    "host_uts",
    "ingress",
    "kernel_modules",
    "stdin",
    "uart",
    "udev",
    "usb",
    "video",
)

WEBUI = re.compile(
    r"(?:(?P<scheme>https?)|\[PROTO:(?P<option>\w+)\])"
    r"://\[HOST\]:\[PORT:(?P<port>\d+)\](?P<path>.*)"
)

# How options are shown to users, by their kind
SHOWN_AS = {
    "bool": {"type": "boolean"},
    "email": {"type": "string", "format": "email"},
    "float": {"type": "float"},
    "int": {"type": "integer"},
    "match": {"type": "string"},
    "password": {"type": "string", "format": "password"},
    "port": {"type": "integer"},
    "str": {"type": "string"},
    "url": {"type": "string", "format": "url"},
}

# What makes an app less safe to use
RISKY_CAPABILITIES = {
    "BPF",
    "CHECKPOINT_RESTORE",
    "DAC_READ_SEARCH",
    "NET_ADMIN",
    "NET_RAW",
    "PERFMON",
    "SYS_ADMIN",
    "SYS_MODULE",
    "SYS_PTRACE",
    "SYS_RAWIO",
}


def describe_app(
    app: dict[str, Any],
    options: dict[str, Any],
    network: dict[str, int | None] | None,
) -> dict[str, Any]:
    """Return all that the Supervisor tells about an app.

    The app is its configuration, with what is only known once it's installed.
    """
    boot = app.get("boot", "auto")
    version = app.get("version")
    entry = None
    if app.get("ingress"):
        entry = f"/api/hassio_ingress/{app['ingress_token']}"
    return {
        **{name: app.get(name, False) for name in SWITCHES},
        "apparmor": _find_apparmor(app),
        "arch": app.get("arch", []),
        "audio_input": None,
        "audio_output": None,
        "auto_update": False,
        "available": True,
        "boot": "auto" if boot == "auto" else "manual",
        "boot_config": boot,
        "build": "image" not in app,
        "changelog": bool(app.get("changelog")),
        "description": app.get("description"),
        "detached": False,
        "devices": app.get("devices", []),
        "discovery": app.get("discovery", []),
        "dns": [f"{app.get('hostname')}.local.hass.io"],
        "documentation": bool(app.get("documentation")),
        "hassio_role": app.get("hassio_role", "default"),
        "homeassistant": app.get("homeassistant"),
        "hostname": app.get("hostname"),
        "icon": app.get("icon", False),
        "ingress_entry": entry,
        "ingress_panel": False if entry else None,
        "ingress_port": app.get("ingress_port"),
        "ingress_url": f"{entry}/{app.get('ingress_entry', '')}" if entry else None,
        "ip_address": app.get("ip_address"),
        "log_format": app.get("log_format", "plain"),
        "logo": app.get("logo", False),
        "long_description": app.get("long_description"),
        "machine": app.get("machine", []),
        "name": app.get("name"),
        "network": network,
        "network_description": app.get("ports_description"),
        "options": options,
        "privileged": app.get("privileged", []),
        "protected": app.get("protected", True),
        "rating": rate_security(app),
        "repository": "local",
        "schema": describe_options(app.get("schema", {})),
        "services": app.get("services", []),
        "signed": False,
        "slug": app.get("slug"),
        "stage": app.get("stage", "stable"),
        "startup": app.get("startup", "application"),
        "state": "started",
        "system_managed": False,
        "system_managed_config_entry": None,
        "translations": app.get("translations", {}),
        "update_available": False,
        "url": app.get("url"),
        "version": version,
        "version_latest": version,
        "watchdog": False,
        "webui": _find_webui(app.get("webui"), options, network),
    }


def _find_apparmor(app: dict[str, Any]) -> str:
    """Return what protects the system against the app."""
    if not app.get("apparmor", True):
        return "disable"
    return "profile" if app.get("has_profile") else "default"


def _find_webui(
    webui: str | None, options: dict[str, Any], network: dict[str, int | None] | None
) -> str | None:
    """Return the link to the web interface, where only the host isn't known yet."""
    if not (match := WEBUI.match(webui or "")):
        return None
    port: Any = match["port"]
    if network is not None:
        # That is `None` for a port that isn't published, also for the real one
        port = network.get(f"{port}/tcp", port)
    scheme = match["scheme"]
    if match["option"]:
        scheme = "https" if options.get(match["option"]) else "http"
    return f"{scheme}://[HOST]:{port}{match['path']}"


def rate_security(app: dict[str, Any]) -> int:
    """Return how safe an app is, where 8 is the best."""
    if app.get("docker_api") or app.get("full_access"):
        return 1
    rating = 5 + {"disable": -1, "default": 0, "profile": 1}[_find_apparmor(app)]
    is_published = any(port is not None for port in app.get("ports", {}).values())
    if app.get("ingress") or not (app.get("host_network") or is_published):
        rating += 2
    elif app.get("auth_api"):
        rating += 1
    privileged = set(app.get("privileged", []))
    if privileged & RISKY_CAPABILITIES or app.get("kernel_modules"):
        rating -= 1
    rating -= {"manager": 1, "admin": 2}.get(app.get("hassio_role", ""), 0)
    if app.get("host_network"):
        rating -= 1
    if app.get("host_pid"):
        rating -= 2
    if app.get("host_uts") and "SYS_ADMIN" in privileged:
        rating -= 1
    return max(1, min(8, rating))


def describe_options(schema: Any) -> list[dict[str, Any]] | None:
    """Return how to show options to a user, or nothing if the app doesn't check them."""
    if not isinstance(schema, dict):
        return None
    described = [_describe_option(name, kind) for name, kind in schema.items()]
    return [option for option in described if option]


def _describe_option(
    name: str, kind: Any, *, multiple: bool = False
) -> dict[str, Any] | None:
    """Return how to show one option."""
    if isinstance(kind, list):
        return _describe_option(name, kind[0], multiple=True) if kind else None
    if isinstance(kind, dict):
        group = describe_options(kind)
        return {
            "name": name,
            "type": "schema",
            "optional": True,
            "multiple": multiple,
            "schema": group,
        }
    if not (parsed := parse_kind(kind)):
        return None
    option: dict[str, Any] = {"name": name}
    if multiple:
        option["multiple"] = True
    option["optional" if kind.endswith("?") else "required"] = True
    kind, arguments = parsed
    if kind == "list":
        return option | {"type": "select", "options": arguments.split("|")}
    if kind == "device":
        # The real one has all devices of the machine here, for the user to choose from
        return option | {"type": "select", "options": []}
    if kind != "match":
        for limit, value in zip(
            ("lengthMin", "lengthMax"), arguments.partition(",")[::2], strict=True
        ):
            if value:
                option[limit] = float(value)
    return option | SHOWN_AS[kind]


REPOSITORIES = {
    "core": {
        "maintainer": "Home Assistant",
        "name": "Official apps",
        "url": "https://home-assistant.io/addons",
    },
    "local": {
        "maintainer": "you",
        "name": "Local apps",
        "url": "https://home-assistant.io/hassio",
    },
}

# What is in the list with all apps, of everything there is to tell about one
SUMMARY = (
    "advanced",
    "available",
    "build",
    "description",
    "detached",
    "homeassistant",
    "icon",
    "logo",
    "name",
    "repository",
    "slug",
    "stage",
    "state",
    "system_managed",
    "update_available",
    "url",
    "version",
    "version_latest",
)
# The same in the details of the Supervisor itself, which only has these
SHORT_SUMMARY = (
    "icon",
    "name",
    "repository",
    "slug",
    "state",
    "update_available",
    "version",
    "version_latest",
)
# The same for the store
STORE_SUMMARY = (
    *(name for name in SUMMARY if name not in ("detached", "state", "system_managed")),
    "arch",
    "documentation",
)
# And what it adds to that for a single app
STORE_DETAILS = (
    *STORE_SUMMARY,
    "apparmor",
    "auth_api",
    "detached",
    "docker_api",
    "full_access",
    "hassio_api",
    "hassio_role",
    "homeassistant_api",
    "host_network",
    "host_pid",
    "ingress",
    "long_description",
    "rating",
    "signed",
)

# What has statistics, besides an app
WITH_STATS = ("audio", "cli", "core", "dns", "observer", "supervisor")
STATS = {
    "blk_read": 1_000_000,
    "blk_write": 1_000_000,
    "cpu_percent": 1.0,
    "cpu_system_usage": 100_000_000_000,
    "cpu_usage": 1_000_000_000,
    "memory_limit": 4_000_000_000,
    "memory_percent": 1.0,
    "memory_usage": 40_000_000,
    "network_rx": 1_000_000,
    "network_tx": 1_000_000,
    "online_cpus": 4,
}


def describe_system(app: dict[str, Any]) -> dict[str, Any]:
    """Return the answers about the system, by the path of the question."""
    arch = {"arm64": "aarch64", "x86_64": "amd64"}.get(machine(), machine())
    # An app that is only for some machines runs on one of those
    board = app.get("board") or (
        "generic-x86-64" if arch == "amd64" else "generic-aarch64"
    )
    version = {
        "update_available": False,
        "version": VERSION,
        "version_latest": VERSION,
    }
    core = {
        **version,
        "arch": arch,
        "audio_input": None,
        "audio_output": None,
        "backups_exclude_database": False,
        "boot": True,
        "duplicate_log_file": False,
        "image": f"ghcr.io/home-assistant/{board}-homeassistant",
        "ip_address": "172.30.32.1",
        "machine": board,
        "port": 8123,
        "ssl": False,
        "watchdog": True,
    }
    # The app has its own address, so it can listen on it
    address = app.get("ip_address", "172.30.33.1")
    gateway = f"{address.rsplit('.', 2)[0]}.32.1"
    config = {"nameservers": [], "ready": True, "route_metric": None}
    privacy = {"addr_gen_mode": "default", "ip6_privacy": "default"}
    interface = {
        "connected": True,
        "enabled": True,
        "interface": "eth0",
        "ipv4": {
            **config,
            "address": [f"{address}/23"],
            "gateway": gateway,
            "method": "auto",
        },
        "ipv6": {**config, **privacy, "address": [], "gateway": None, "method": "auto"},
        "llmnr": "default",
        "mac": "02:42:AC:1E:21:01",
        "mdns": "default",
        "primary": True,
        "type": "ethernet",
        "vlan": None,
        "wifi": None,
    }
    features = ["reboot", "shutdown", "network", "hostname", "timedate", "os_agent"]
    system = {"logging": "info", "supported": True, "timezone": TIMEZONE}
    os = "Home Assistant OS 18.0"
    about = describe_app(app, {}, None)
    summary = {name: about[name] for name in SUMMARY}
    store = {
        "addons": [{name: about[name] for name in STORE_SUMMARY} | {"installed": True}],
        "repositories": [
            {"slug": slug, "source": slug, **repository}
            for slug, repository in REPOSITORIES.items()
        ],
    }
    plugin = {**version, "host": "172.30.32.6"}
    return {
        "/addons": {"addons": [summary]},
        **{f"/{name}/stats": STATS for name in ("addons/self", *WITH_STATS)},
        "/available_updates": {"available_updates": []},
        "/supervisor/available_updates": {"available_updates": []},
        "/backups": {"backups": []},
        "/backups/info": {"backups": [], "days_until_stale": 30},
        "/docker/info": {
            "enable_ipv6": None,
            "logging": "journald",
            "mtu": None,
            "registries": {},
            "storage": "overlayfs",
            "version": "29.0.0",
        },
        "/docker/registries": {"registries": {}},
        # This is what a machine without any speaker has
        "/hardware/audio": {
            "audio": {"input": {}, "output": {"auto_null": "Dummy Output"}}
        },
        "/host/services": {"services": []},
        "/jobs/info": {"ignore_conditions": [], "jobs": []},
        "/mounts": {"default_backup_mount": None, "mounts": []},
        # Most systems don't need this one
        "/multicast/info": {**version, "enabled": False, "version": None},
        "/observer/info": plugin,
        "/resolution/info": {
            "checks": [],
            "issues": [],
            "suggestions": [],
            "unhealthy": [],
            "unsupported": [],
        },
        "/security/info": {"force_security": False, "pwned": True},
        "/audio/info": {
            **version,
            "audio": {"application": [], "card": [], "input": [], "output": []},
            "host": "172.30.32.4",
        },
        "/cli/info": version,
        "/core/info": core,
        "/dns/info": {
            **version,
            "fallback": True,
            "host": "172.30.32.3",
            "llmnr": True,
            "locals": ["dns://172.30.32.1"],
            "mdns": True,
            "servers": [],
        },
        "/hardware/info": {"devices": [], "drives": []},
        "/homeassistant/info": core,
        "/host/info": {
            "agent_version": "1.8.0",
            "all_features": features,
            "apparmor_version": "4.0.0",
            "boot_timestamp": 1767225600000000,
            "broadcast_llmnr": True,
            "broadcast_mdns": True,
            "chassis": "vm",
            "cpe": None,
            "deployment": "production",
            "disk_free": 50.0,
            "disk_life_time": None,
            "disk_total": 100.0,
            "disk_used": 50.0,
            "dt_synchronized": True,
            "dt_utc": "2026-01-01T00:00:00+00:00",
            "features": features,
            "hostname": "homeassistant",
            "kernel": "6.12.0",
            "llmnr_hostname": "homeassistant",
            "operating_system": os,
            "startup_time": 5.0,
            "timezone": TIMEZONE,
            "use_ntp": True,
            "virtualization": "",
        },
        "/info": {
            **system,
            "arch": arch,
            "channel": "stable",
            "docker": "29.0.0",
            "features": features,
            "hassos": "18.0",
            "homeassistant": VERSION,
            "hostname": "homeassistant",
            "machine": board,
            "machine_id": "0123456789abcdef0123456789abcdef",
            "operating_system": os,
            "state": "running",
            "supervisor": VERSION,
            "supported_arch": [arch],
        },
        "/network/info": {
            "docker": {
                "address": f"{gateway.removesuffix('1')}0/23",
                "dns": "172.30.32.3",
                "gateway": gateway,
                "interface": "hassio",
            },
            "host_internet": True,
            "interfaces": [interface],
            "supervisor_internet": True,
        },
        "/network/interface/default/info": interface,
        "/network/interface/eth0/info": interface,
        "/os/info": {
            "board": board,
            "boot": "A",
            "boot_slots": {},
            "data_disk": None,
            "update_available": False,
            "version": "18.0",
            "version_latest": "18.0",
            "version_pending": None,
        },
        # The app is the only one in the store, so the official ones are not installed
        "/store": store,
        "/store/addons": {"addons": store["addons"]},
        f"/store/addons/{app.get('slug')}": {
            **{name: about[name] for name in STORE_DETAILS},
            "installed": True,
        },
        "/store/repositories": store["repositories"],
        "/supervisor/info": {
            **system,
            **version,
            "addons": [{name: about[name] for name in SHORT_SUMMARY}],
            "addons_repositories": [{"name": "Local apps", "slug": "local"}],
            "arch": arch,
            "auto_update": True,
            "channel": "stable",
            "country": None,
            "debug": False,
            "debug_block": False,
            "detect_blocking_io": False,
            "diagnostics": None,
            "feature_flags": {
                "app_drop_net_raw": True,
                "app_reduced_capabilities": True,
                "supervisor_v2_api": False,
                "supervisor_websocket_v2_api": False,
            },
            "healthy": True,
            "ip_address": "172.30.32.2",
            "wait_boot": 5,
        },
    }
