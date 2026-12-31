"""Check the configuration of an app like the Supervisor does, and read it the same way.

An app with a configuration that it doesn't accept can't be installed. Others can be
written in more than one way: `ingress: "yes"` is the same as `ingress: true`, and there are
old forms that still work.
"""

from __future__ import annotations

import contextlib
import re
from typing import Any

import probatio as pb
from probatio.humanize import humanize_error

from .options import PORT, parse_kind

MAP_TYPES = (
    "addon_config",
    "addons",
    "all_addon_configs",
    "all_app_configs",
    "app_config",
    "backup",
    "config",
    "data",
    "homeassistant_config",
    "local_apps",
    "media",
    "share",
    "ssl",
)
CAPABILITIES = (
    "AUDIT_WRITE",
    "BPF",
    "CHECKPOINT_RESTORE",
    "DAC_READ_SEARCH",
    "IPC_LOCK",
    "MKNOD",
    "NET_ADMIN",
    "NET_RAW",
    "PERFMON",
    "SETFCAP",
    "SYS_ADMIN",
    "SYS_MODULE",
    "SYS_NICE",
    "SYS_PTRACE",
    "SYS_RAWIO",
    "SYS_RESOURCE",
    "SYS_TIME",
)
MACHINES = (
    "generic-aarch64",
    "generic-x86-64",
    "green",
    "intel-nuc",
    "khadas-vim3",
    "odroid-c2",
    "odroid-c4",
    "odroid-m1",
    "odroid-n2",
    "odroid-xu",
    "qemuarm",
    "qemuarm-64",
    "qemux86",
    "qemux86-64",
    "raspberrypi",
    "raspberrypi2",
    "raspberrypi3",
    "raspberrypi3-64",
    "raspberrypi4",
    "raspberrypi4-64",
    "raspberrypi5-64",
    "tinker",
    "yellow",
)
# The Supervisor picks one of these for apps that don't choose their port for Ingress
DYNAMIC_PORTS = range(62000, 65501)

SWITCHES = (
    "advanced",
    "apparmor",
    "audio",
    "auth_api",
    "devicetree",
    "docker_api",
    "full_access",
    "gpio",
    "hassio_api",
    "homeassistant_api",
    "homeassistant_api_proxy",
    "host_dbus",
    "host_ipc",
    "host_network",
    "host_pid",
    "host_uts",
    "ingress",
    "ingress_stream",
    "init",
    "journald",
    "kernel_modules",
    "legacy",
    "panel_admin",
    "realtime",
    "stdin",
    "supervisor_api_tcp",
    "tmpfs",
    "uart",
    "udev",
    "usb",
    "video",
)


class InvalidConfigError(Exception):
    """The Supervisor does not accept the configuration of the app."""


def _check_kind(value: Any) -> Any:
    """Check the kind of an option, which can be a list or a group as well."""
    if isinstance(value, dict):
        if not all(isinstance(name, str) for name in value):
            msg = "the name of an option has to be text"
            raise pb.Invalid(msg)
        return {name: _check_kind(kind) for name, kind in value.items()}
    if isinstance(value, list):
        if any(isinstance(kind, list) for kind in value):
            msg = "a list can't have another list in it"
            raise pb.Invalid(msg)
        return [_check_kind(kind) for kind in value]
    # An empty one is accepted here, but there is no value that it accepts
    if value not in ("", "?") and not parse_kind(value):
        msg = f"unknown type {value!r}"
        raise pb.Invalid(msg)
    return value


def _check_schema(value: Any) -> Any:
    """Check the kinds of all options. An app can also do without."""
    if isinstance(value, dict):
        return _check_kind(value)
    if isinstance(value, bool | int | float) and not value:
        return value
    msg = "expected the kinds of options by their name, or `false`"
    raise pb.Invalid(msg)


def _check_image(value: Any) -> str:
    """Check the name of an image, which has its version somewhere else."""
    if not isinstance(value, str) or not value:
        msg = "expected the name of an image"
        raise pb.Invalid(msg)
    registry, slash, path = value.partition("/")
    # Otherwise, it's the first part of an image that is on Docker Hub
    if slash and (re.search(r"[.:]", registry) or registry == "localhost"):
        if not REGISTRY.fullmatch(registry):
            msg = f"{registry} is not a registry"
            raise pb.Invalid(msg)
    else:
        path = value
    if ":" in path:
        msg = "an image can't have a tag, as that is the version"
        raise pb.Invalid(msg)
    for part in path.split("/"):
        if not IMAGE_PART.match(part):
            msg = f"{part!r} can't be a part of the name of an image"
            raise pb.Invalid(msg)
    return value


def _check_version(value: Any) -> str | None:
    """Return a version as text, as `1.10` without quotes is a number in YAML."""
    return None if value is None else str(value).strip()


# Lowercase letters and numbers, with one separator in between. `{arch}` is a letter too.
IMAGE_LETTERS = r"(?:[a-z0-9]|\{[a-z]+\})+"
IMAGE_PART = re.compile(rf"{IMAGE_LETTERS}(?:(?:[._]|__|-+){IMAGE_LETTERS})*$")
DOMAIN_PART = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
REGISTRY = re.compile(
    rf"(?:{DOMAIN_PART}(?:\.{DOMAIN_PART})*|\[[a-f0-9:]+\])(?::[0-9]+)?"
)
# What can be in `map` as text. Anything else is ignored.
VOLUME = re.compile(rf"(?P<type>{'|'.join(MAP_TYPES)})(?::(?P<mode>rw|ro))?$")

PORT_NAME = pb.All(str, pb.Match(r"^\d+(?:/tcp|/udp)?$"))
LIMIT = pb.Coerce(int)
LIMITS = pb.Schema({pb.Required("soft"): LIMIT, pb.Required("hard"): LIMIT})
FOLDER = pb.Schema(
    {
        pb.Required("type"): pb.In(MAP_TYPES),
        pb.Optional("read_only"): bool,
        pb.Optional("path"): str,
    }
)
# With a `!` before it, it's not for that machine
MACHINE = pb.Match(rf"^!?(?:{'|'.join(MACHINES)}|)$")

FIELDS: dict[Any, Any] = {
    pb.Required("name"): pb.All(str, pb.Length(min=1)),
    pb.Required("version"): _check_version,
    pb.Required("slug"): pb.Match(r"^[-_.A-Za-z0-9]+$"),
    pb.Required("description"): str,
    pb.Required("arch"): [pb.In(["aarch64", "amd64", "armhf", "armv7", "i386"])],
    **{pb.Optional(name): pb.Boolean() for name in SWITCHES},
    pb.Optional("backup"): pb.In(["cold", "hot"]),
    pb.Optional("backup_exclude"): [str],
    pb.Optional("backup_post"): str,
    pb.Optional("backup_pre"): str,
    pb.Optional("boot"): pb.In(["auto", "manual", "manual_only"]),
    pb.Optional("breaking_versions"): [_check_version],
    pb.Optional("devices"): [str],
    pb.Optional("discovery"): [str],
    pb.Optional("environment"): {pb.Match(r"\w*"): str},
    pb.Optional("hassio_role"): pb.In(
        ["admin", "backup", "default", "homeassistant", "manager"]
    ),
    pb.Optional("homeassistant"): _check_version,
    pb.Optional("image"): _check_image,
    pb.Optional("ingress_entry"): str,
    pb.Optional("ingress_port"): pb.Any(0, PORT),
    pb.Optional("log_format"): pb.In(["plain", "timestamp", "verbose"]),
    pb.Optional("machine"): pb.All([MACHINE], pb.Unique()),
    pb.Optional("map"): [FOLDER],
    pb.Optional("options"): dict,
    pb.Optional("panel_icon"): str,
    pb.Optional("panel_title"): str,
    pb.Optional("ports"): pb.Schema({PORT_NAME: pb.Maybe(PORT)}),
    pb.Optional("ports_description"): pb.Schema({PORT_NAME: str}),
    pb.Optional("privileged"): [pb.In(CAPABILITIES)],
    pb.Optional("schema"): _check_schema,
    pb.Optional("services"): [pb.Match(r"^(?:mqtt|mysql):(?:provide|want|need)$")],
    pb.Optional("stage"): pb.In(["deprecated", "experimental", "stable"]),
    pb.Optional("startup"): pb.In(
        ["application", "initialize", "once", "services", "system"]
    ),
    pb.Optional("timeout"): pb.All(LIMIT, pb.Range(min=10, max=300)),
    pb.Optional("ulimits"): {str: pb.Any(LIMIT, LIMITS)},
    pb.Optional("url"): pb.Url(),
    pb.Optional("watchdog"): pb.Match(
        r"^(?:https?|\[PROTO:\w+\]|tcp)://\[HOST\]:(?:\[PORT:\d+\]|\d+).*$"
    ),
    pb.Optional("webui"): pb.Match(
        r"^(?:https?|\[PROTO:\w+\])://\[HOST\]:\[PORT:\d+\].*$"
    ),
}
CONFIG = pb.Schema(FIELDS, extra=pb.REMOVE_EXTRA)
# The same for one field at a time, so without any that has to be there
LOOSE_CONFIG = pb.Schema(
    {pb.Optional(field.schema): check for field, check in FIELDS.items()},
    extra=pb.REMOVE_EXTRA,
)


def clean_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return the configuration like the Supervisor reads it, or raise if it refuses it."""
    try:
        migrated = _migrate(config)
        _check_ports(migrated)
        cleaned: dict[str, Any] = CONFIG(migrated)
    except pb.Invalid as err:
        raise InvalidConfigError(humanize_error(config, err)) from err
    return cleaned


def read_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return the configuration like the Supervisor reads it, without what is invalid.

    Another version of the Supervisor can accept that, and then the rest still matters.
    """
    cleaned: dict[str, Any] = {}
    try:
        migrated = _migrate(config)
    except pb.Invalid:
        # Only `map` can be that wrong
        migrated = _migrate({k: v for k, v in config.items() if k != "map"})
    for name, value in migrated.items():
        with contextlib.suppress(pb.Invalid):
            cleaned |= LOOSE_CONFIG({name: value})
    return cleaned


def _migrate(config: dict[str, Any]) -> dict[str, Any]:
    """Return the configuration with the current names for what has an old one."""
    config = dict(config)
    startup = config.get("startup")
    if startup in ("before", "after"):
        config["startup"] = "services" if startup == "before" else "application"
    if "auto_uart" in config:
        config["uart"] = config.pop("auto_uart")
    if isinstance(devices := config.get("devices"), list):
        config["devices"] = [
            line.partition(":")[0] if isinstance(line, str) else line
            for line in devices
        ]
    if "tmpfs" in config and not isinstance(config["tmpfs"], bool):
        config["tmpfs"] = True
    for name in ("backup_exclude", "backup_post", "backup_pre", "backup"):
        old = name.replace("backup", "snapshot")
        if old in config:
            config[name] = config.pop(old)

    # The Supervisor takes anything that has items, so text is a list of letters for it
    if not isinstance(volumes := config.get("map", []), list | dict | str):
        msg = "expected a list"
        raise pb.Invalid(msg, path=["map"])
    config["map"] = []
    for entry in volumes:
        if isinstance(entry, dict) and "type" in entry:
            config["map"].append(entry)
        elif isinstance(entry, str) and (match := VOLUME.match(entry)):
            read_only = match["mode"] != "rw"
            config["map"].append({"type": match["type"], "read_only": read_only})
    return config


def _check_ports(config: dict[str, Any]) -> None:
    """Check that no port can be the one that the Supervisor chooses for Ingress."""
    ports = config.get("ports")
    if not config.get("ingress") or config.get("ingress_port") != 0 or not ports:
        return
    for name in ports if isinstance(ports, dict) else ():
        number = str(name).partition("/")[0]
        if number.isdigit() and int(number) in DYNAMIC_PORTS:
            msg = f"port {name} is one that the Supervisor can choose for Ingress"
            raise pb.Invalid(msg, path=["ports", name])
