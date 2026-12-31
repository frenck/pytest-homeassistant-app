"""Checks values with the code of the real Supervisor and with ours, to find differences.

This needs the code of the Supervisor: run it with `just test-validation`.
"""

from __future__ import annotations

import itertools
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from pytest_homeassistant_app.options import InvalidOptionsError, System, clean_options
from pytest_homeassistant_app.validation import (
    InvalidConfigError,
    clean_config,
    read_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytest.importorskip("supervisor", reason="Needs the Supervisor, see `just`")

import voluptuous as vol
from supervisor.apps.options import AppOptions
from supervisor.apps.validate import SCHEMA_APP_CONFIG_QUIET
from supervisor.exceptions import HardwareNotFound

CONFIG = {
    "name": "App",
    "version": "1",
    "slug": "app",
    "description": "An app",
    "arch": ["amd64"],
}
# These are tried for everything
# fmt: off
ODD_VALUES: list[Any] = [
    None, True, False, 0, 1, -1, 1.5, "", " ", "yes", "no", "on", "off", "true", "false",
    "enable", "disable", "maybe", "1", "0", "text", "Some Text", [], ["a"], ["a", "a"],
    [1], [None], {}, {"a": 1}, {"a": "b"}, {1: "b"}, "ü", "a\n",
]
SWITCHES = [
    "advanced", "apparmor", "audio", "auth_api", "devicetree", "docker_api", "full_access",
    "gpio", "hassio_api", "homeassistant_api", "homeassistant_api_proxy", "host_dbus",
    "host_ipc", "host_network", "host_pid", "host_uts", "ingress", "ingress_stream", "init",
    "journald", "kernel_modules", "legacy", "panel_admin", "realtime", "stdin",
    "supervisor_api_tcp", "uart", "udev", "usb", "video",
]
# And these for a field of `config.yaml`
FIELDS: dict[str, list[Any]] = {
    "arch": [
        ["amd64"], ["armv7", "i386", "armhf"], ["riscv64"], "amd64", ["amd64", "amd64"],
    ],
    "auto_uart": [],
    "backup": ["hot", "cold", "warm"],
    "backup_exclude": [["*.log"]],
    "backup_post": ["x"],
    "backup_pre": ["x"],
    "boot": ["auto", "manual", "manual_only", "later"],
    "breaking_versions": [["1", 2], "1"],
    "codenotary": [],
    "description": [],
    "devices": [["/dev/ttyS0"], ["/dev/a:/dev/b:rwm"], ["/dev/a", "/dev/b:/dev/c"]],
    "discovery": [[""]],
    "environment": [{"A": "b"}, {"A B": "c"}, {"A": 1}, {"A-B": "c"}, {"": "x"}, {1: "x"}],
    "hassio_role": ["default", "homeassistant", "backup", "manager", "admin", "owner"],
    "homeassistant": ["2024.1.0", 2024],
    "image": [
        "a", "a/b", "ghcr.io/a/b", "ghcr.io/a//b", "ghcr.io/a/b:1", "GHCR.io/a/b", "Foo/bar",
        "localhost/a", "localhost:5000/a", "localhost:5000", "[::1]:5000/a", "a/{arch}-b",
        "{arch}/b", "a_b", "a__b", "a___b", "a--b", "a.-b", "-a", "a-", "a.b/", "ghcr.io/",
        "a@sha256:abc", "ghcr.io:x/a", "-x.io/a", "index.docker.io/a/b", "a/b c",
        "ghcr.io/A/b",
    ],
    "ingress_entry": ["a"],
    "ingress_port": [8099, "8099", 65536, 0.0],
    "log_format": ["plain", "timestamp", "verbose", "json", "bogus"],
    "machine": [
        ["green"], ["!green"], ["green", "green"], ["!", "green"], [""], ["toaster"],
        ["odroid-xu", "tinker"], ["intel-nuc"], "green", ["raspberrypi5"], ["Green"],
    ],
    "map": [
        ["ssl"], ["ssl:rw"], ["ssl:ro"], ["ssl:xx"], ["nope"], ["config", "app_config"],
        [{"type": "ssl"}], [{"type": "nope"}], [{"path": "/x"}], [["ssl"]], "ssl",
        [{"type": "ssl", "read_only": "no"}], [{"type": "ssl", "path": 1}], ["ssl "],
        [{"type": "ssl", "read_only": False, "path": "/x"}], [{"type": "ssl", "other": 1}],
        [1, None, "ssl"], {"ssl": "rw"}, ["data:ro"], ["SSL"],
        ["ssl:rw\n"],
    ],
    "name": [],
    "options": [{"a": None}, {"a": {"b": [1]}}],
    "panel_icon": ["mdi:home"],
    "panel_title": ["a"],
    "ports": [
        {"80/tcp": 80}, {"80": 80}, {80: 80}, {"80/udp": None}, {"80/http": 80},
        {"80/tcp": "80"}, {"80/tcp": 0}, {"80/tcp": 65536}, {"80/tcp": "x"},
        {"80/tcp": 80.5}, {"80/tcp": True}, {"80/TCP": 1}, {"99999/tcp": 1},
    ],
    "ports_description": [
        {"80/tcp": "a"}, {"80/tcp": None}, {"80/tcp": 1}, {"x": "a"}, {"80": "a"},
    ],
    "privileged": [
        ["NET_ADMIN"], ["CHOWN"], ["net_admin"], ["NET_ADMIN", "NET_ADMIN"],
        ["SYS_ADMIN", "BPF", "MKNOD", "SETFCAP", "AUDIT_WRITE", "CHECKPOINT_RESTORE"],
    ],
    "schema": [
        *({"a": kind} for kind in (
            "str", "str?", "str??", " str", "STR", "str(1,2)", "str(1)", "str(,)", "str()",
            "str(-1,2)", "int(-1,2)", "int(1.5,2)", "int(,)", "int(,5)?", "float(1.5,)",
            "float(-.5,2)", "float(1.,2)", "bool()", "list", "list()", "list(a)",
            "list(a|b)?", "match", "match()", "match(a)?", "match(()", "device",
            "device(subsystem=tty)", "device(subsystem=TTY)", "device(x=y)",
            "device(subsystem=tty)?", "password(8,)", "email?", "email(a)", "url", "port?",
            "port(1,2)", "", "?", [], ["str"], ["str", "int"], ["str", "x"], [["str"]], {},
            {"b": "str"}, {"b": {"c": ["int"]}}, [{"b": "str"}], [{"b": [["int"]]}],
        )),
        {1: "str"},
    ],
    "services": [
        ["mqtt:want"], ["mysql:need", "mqtt:provide"], ["mqtt"], ["redis:want"],
        ["mqtt:have"],
    ],
    "slug": ["a", "a-b", "a_b.c", "A", "a b", "a/b"],
    "snapshot": ["cold", "warm"],
    "snapshot_exclude": [],
    "snapshot_post": ["x"],
    "snapshot_pre": ["x"],
    "something_else": [],
    "stage": ["stable", "experimental", "deprecated", "beta"],
    "startup": [
        "initialize", "system", "services", "application", "once", "before", "after",
        "later", "Once",
    ],
    "timeout": [10, 300, 9, 301, "20", 20.7],
    "tmpfs": ["size=64m"],
    "ulimits": [
        {"nofile": 1}, {"nofile": "1"}, {"nofile": {"soft": 1, "hard": 2}},
        {"nofile": {"soft": 1}}, {"nofile": {"soft": 1, "hard": 2, "x": 3}},
        {"a": 1, "b": {"soft": "1", "hard": 2}}, {"a": None}, {"a": 1.5},
    ],
    "url": ["https://example.com", "example.com", "http://", "ftp://x/y", "https://"],
    "version": ["dev", "latest"],
    "watchdog": [
        "http://[HOST]:[PORT:80]", "https://[HOST]:80/x", "tcp://[HOST]:[PORT:80]",
        "[PROTO:ssl]://[HOST]:[PORT:80]/", "http://[HOST]", "http://localhost:80",
        "udp://[HOST]:80",
    ],
    "webui": [
        "http://[HOST]:[PORT:80]", "http://[HOST]:80", "[PROTO:ssl]://[HOST]:[PORT:80]/x?y",
        "tcp://[HOST]:[PORT:80]", "[PROTO:my-ssl]://[HOST]:[PORT:80]",
    ],
    **{name: [] for name in SWITCHES},
}

DEVICES = {"/dev/ttyS0": "tty", "/dev/sda": "block", "/dev/null": "mem"}
SECRETS = {"text": "value", "number": 5, "empty": "", "flag": True, "port": "80"}
KINDS: list[Any] = [
    "str", "str?", "str(1,3)", "str(2,)?", "str(,2)", "str(5)", "bool", "bool?", "int",
    "int(1,10)", "int(-5,)", "int(,0)?", "float", "float(-1.5,2)", "float(,.5)", "email",
    "url", "port", "port?", "match(^[a-z]+$)", "match(a)", "match()", "list(a|b|1)",
    "list(True|x)?", "password", "password(3,)", "device", "device(subsystem=tty)",
    "device(subsystem=block)?", "nope", "nope?", "", "?", None, 5,
    [], ["str"], ["str?"], ["int(1,5)"], ["str", "int"], [""], ["nope?"], [["str"]],
    [{"a": "str", "b": "int?"}], [{}], {}, {"a": "str", "b": "int?"}, {"a": {"b": "bool"}},
    {"a": ["device?"]}, {"a": "?"},
]
MISSING = object()
VALUES: list[Any] = [
    *ODD_VALUES, MISSING, 5, 10, 11, "5", "abc", "ab", "a b", "3.5", 0.5, 2.5, float("inf"),
    10**20, "me@example.com", "me@x", "https://example.com", "http://localhost:80/x", "//x",
    "80", 80, 65535, 65536, "b", "x", "True", "/dev/ttyS0", "/dev/sda", "/dev/null",
    "/dev/nope", "ttyS0", "!secret text", "!secret number", "!secret empty", "!secret flag",
    "!secret port", "!secret nope", "!secret ", "!secret", "!secret  text", ["abc", "def"],
    ["!secret text"], [5, 6], ["/dev/sda"], [{"a": "x"}], [{"a": "x", "b": 2, "c": 3}],
    [{"b": 2}], {"a": "x"}, {"a": "x", "b": "2"}, {"a": {"b": "yes"}}, {"a": ["/dev/sda"]},
    {"b": 1}, [[]],
]
# fmt: on


# The Supervisor also refuses some things by crashing, but we should say what is wrong
REFUSALS = (vol.Invalid, AttributeError, OverflowError, TypeError)


def _run(
    check: Callable[[Any], Any], value: Any, *refusals: type[Exception]
) -> tuple[bool, Any]:
    """Tell if a value is fine, and what it became or why not."""
    try:
        return True, check(deepcopy(value))
    except refusals as err:
        return False, str(err)


def _as_plain(value: Any) -> Any:
    """Return a value with only the types that are in JSON."""
    if isinstance(value, dict):
        return {str(key): _as_plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_as_plain(item) for item in value]
    # Theirs has enums, that are text as well
    return str(getattr(value, "value", value)) if isinstance(value, str) else value


def _as_comparable(config: dict[str, Any]) -> dict[str, str]:
    """Return the fields as text, so that 1 and True differ."""
    config = _as_plain(config)
    for name in ("version", "homeassistant"):
        if config.get(name) is not None:
            config[name] = str(config[name])
    if "breaking_versions" in config:
        config["breaking_versions"] = [
            str(item) for item in config["breaking_versions"]
        ]
    if "map" in config:
        # We leave out what has the default value
        config["map"] = [
            dict(sorted(({"read_only": True} | item).items())) for item in config["map"]
        ]
    return {name: repr(value) for name, value in config.items()}


def _compare_config(config: dict[str, Any]) -> Iterator[str]:
    """Return how the outcome for a configuration differs."""
    is_valid, theirs = _run(SCHEMA_APP_CONFIG_QUIET, config, *REFUSALS)
    is_valid_for_us, ours = _run(clean_config, config, InvalidConfigError)
    if is_valid_for_us and repr(read_config(config)) != repr(ours):
        yield f"We use {read_config(config)}, but check {ours}"
    if is_valid != is_valid_for_us:
        yield f"The Supervisor: {theirs}, we: {ours}"
    elif is_valid:
        theirs, ours = _as_comparable(theirs), _as_comparable(ours)
        for name in ours.keys() | (theirs.keys() & config.keys()):
            if theirs.get(name) != ours.get(name):
                yield f"{name}: {theirs.get(name)} there, {ours.get(name)} here"


@pytest.mark.parametrize("name", CONFIG)
def test_requires_the_same(name: str) -> None:
    """What a configuration can't do without is the same."""
    config = {field: value for field, value in CONFIG.items() if field != name}
    assert not list(_compare_config(config))


@pytest.mark.parametrize("name", FIELDS)
def test_checks_fields_the_same(name: str) -> None:
    """Every field of `config.yaml` accepts the same, and turns it into the same."""
    assert not [
        f"{value!r}: {difference}"
        for value in [*FIELDS[name], *ODD_VALUES]
        for difference in _compare_config({**CONFIG, name: value})
    ]


@pytest.mark.parametrize(
    ("old", "new", "values"),
    [
        ("auto_uart", "uart", [True, False]),
        ("snapshot", "backup", ["hot", "cold"]),
        ("snapshot_exclude", "backup_exclude", [["a"], ["b"]]),
        ("snapshot_post", "backup_post", ["a", "b"]),
        ("snapshot_pre", "backup_pre", ["a", "b"]),
    ],
)
def test_reads_old_names_the_same(old: str, new: str, values: list[Any]) -> None:
    """If a field is there with its old and its new name, the same one counts."""
    assert not [
        difference
        for one, two in itertools.permutations(values)
        for config in ({old: one, new: two}, {new: two, old: one})
        for difference in _compare_config(CONFIG | config)
    ]


def test_checks_ports_for_ingress_the_same() -> None:
    """Ports in the range that is for Ingress are refused in the same cases."""
    ports = ["61999/tcp", "62000/tcp", "65500/udp", "65501", "65000"]
    assert not [
        f"{config}: {difference}"
        for ingress, ingress_port, port in itertools.product(
            [True, False, "yes", "no"], [0, 8099], ports
        )
        for config in [
            {"ingress": ingress, "ingress_port": ingress_port, "ports": {port: 1}}
        ]
        for difference in _compare_config(CONFIG | config)
    ]


def _find_device(path: Any) -> str:
    """Return a device of the machine, like the Supervisor."""
    if str(path) not in DEVICES:
        raise HardwareNotFound
    return str(path)


def _filter_devices(subsystem: Any = None) -> list[str]:
    """Return the devices of a kind, like the Supervisor."""
    return [path for path, kind in DEVICES.items() if kind == subsystem]


@pytest.mark.parametrize("resolve_secrets", [True, False])
@pytest.mark.parametrize("kind", KINDS, ids=str)
def test_checks_options_the_same(kind: Any, *, resolve_secrets: bool) -> None:
    """Every kind of option accepts the same, and turns it into the same."""
    supervisor = SimpleNamespace(
        homeassistant=SimpleNamespace(secrets=SimpleNamespace(get=SECRETS.get)),
        hardware=SimpleNamespace(
            get_by_path=_find_device, filter_devices=_filter_devices
        ),
    )
    theirs = AppOptions(
        supervisor, {"x": kind}, "App", "app", resolve_secrets=resolve_secrets
    ).validate
    system = System(DEVICES, SECRETS)

    def ours(options: dict[str, Any]) -> dict[str, Any]:
        return clean_options(
            {"x": kind}, options, system, resolve_secrets=resolve_secrets
        )

    differences = []
    for value in VALUES:
        # What is not in the schema is a part of it as well
        options = {"other": 1} if value is MISSING else {"x": value, "other": 1}
        there = _run(theirs, options, *REFUSALS)
        here = _run(ours, options, InvalidOptionsError)
        # As text, because 1 and True are equal
        if there[0] != here[0] or (there[0] and repr(there[1]) != repr(here[1])):
            differences.append(f"{options}: {there[1]} there, {here[1]} here")
    assert not differences
