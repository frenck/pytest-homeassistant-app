"""What the Supervisor does with the options of an app.

The simulated Supervisor uses this inside its container too.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import probatio as pb
from probatio.humanize import humanize_error

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

# Like `str`, `int(1,10)?` or `match(^[a-z]+$)`
KIND = re.compile(r"(?P<name>[a-z]+)(?:\((?P<arguments>.*)\))?\??")

# The kinds of options, with what can be between the brackets. None if there can't be any.
ARGUMENTS = {
    "bool": None,
    "device": r"subsystem=[a-z]+",
    "email": None,
    "float": r"(-?\d*\.?\d+)?,(-?\d*\.?\d+)?",
    "int": r"(-?\d+)?,(-?\d+)?",
    "list": r".+",
    "match": r".*",
    "password": r"\d*,\d*",
    "port": None,
    "str": r"\d*,\d*",
    "url": None,
}
NEED_ARGUMENTS = ("list", "match")

PORT = pb.All(pb.Coerce(int), pb.Range(min=1, max=65535))

# How an option refers to something in the `secrets.yaml` of Home Assistant
SECRET = "!secret "  # noqa: S105


@dataclass(frozen=True)
class System:
    """What options can refer to: the devices and secrets of the system."""

    # Devices by their path, with the kind that the kernel gives them, like `tty`
    devices: Mapping[str, str] = field(default_factory=dict)
    secrets: Mapping[str, Any] = field(default_factory=dict)


def parse_kind(kind: Any) -> tuple[str, str] | None:
    """Return the name and arguments of a kind, or nothing if there is no such kind."""
    match = KIND.fullmatch(kind) if isinstance(kind, str) else None
    if not match or match["name"] not in ARGUMENTS:
        return None
    name, arguments = match["name"], match["arguments"]
    if arguments is None:
        return None if name in NEED_ARGUMENTS else (name, "")
    allowed = ARGUMENTS[name]
    if allowed is None or not re.fullmatch(allowed, arguments):
        return None
    return name, arguments


class InvalidOptionsError(Exception):
    """The Supervisor does not accept these options."""


def merge_options(default: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    """Add what the user saved to the default options, also inside groups."""
    merged = dict(default)
    for name, value in saved.items():
        if isinstance(value, dict) and isinstance(merged.get(name), dict):
            merged[name] = merge_options(merged[name], value)
        else:
            merged[name] = value
    return merged


def clean_options(
    schema: Any,
    options: dict[str, Any],
    system: System | None = None,
    *,
    resolve_secrets: bool = True,
) -> dict[str, Any]:
    """Return the options that the app gets, or raise if these are not valid.

    That is without those that the schema doesn't have, and with each of them as the
    kind it should be. An app without a schema has no options. For options that are saved,
    don't resolve the secrets: these are checked too, but stay a reference.
    """
    if not isinstance(schema, dict):
        return {}
    checker = _Checker(system or System(), resolve_secrets=resolve_secrets)
    try:
        cleaned: dict[str, Any] = checker.make_group(schema)(options)
    except pb.Invalid as err:
        raise InvalidOptionsError(humanize_error(options, err)) from err
    return cleaned


class _Checker:
    """Makes the validators for a schema, and remembers the devices that it finds."""

    def __init__(self, system: System, *, resolve_secrets: bool) -> None:
        """Remember what options can refer to."""
        self.devices: list[str] = []
        self._resolve_secrets = resolve_secrets
        self._system = system

    def make_group(self, schema: dict[str, Any]) -> pb.Schema:
        """Return a schema for options that belong together."""
        return pb.Schema(
            {
                (pb.Optional if _is_optional(kind) else pb.Required)(name): (
                    self._make_validator(kind)
                )
                for name, kind in schema.items()
            },
            extra=pb.REMOVE_EXTRA,
        )

    def _make_validator(self, kind: Any) -> Any:
        """Return what checks one option."""
        if isinstance(kind, dict):
            return self.make_group(kind)
        if isinstance(kind, list) and kind:
            return [self._make_validator(kind[0])]
        if not (parsed := parse_kind(kind)):
            # That is only a problem for an app if it's used
            return _refuse(f"unknown type {kind!r}")
        validator = self._make_typed(*parsed)

        def validate(value: Any) -> Any:
            """Check the value, or what it refers to."""
            # An option without a value is not the same as an option that isn't there
            if value is None:
                msg = "required option is missing"
                raise pb.Invalid(msg)
            if not isinstance(value, str) or not value.startswith(SECRET):
                return validator(value)
            name = value.removeprefix(SECRET)
            if (secret := self._system.secrets.get(name)) is None:
                msg = f"unknown secret '{name}'"
                raise pb.Invalid(msg)
            resolved = validator(secret)
            return resolved if self._resolve_secrets else value

        return validate

    def _make_typed(self, name: str, arguments: str) -> pb.Schema:
        """Return what checks the value of a kind, like `int` with `1,10`."""
        # These have limits, like `int(1,)`
        low, high = (
            float(limit) if re.fullmatch(r"-?\d*\.?\d+", limit) else None
            for limit in arguments.partition(",")[::2]
        )
        validators: dict[str, Callable[[], Any]] = {
            "bool": pb.Boolean,
            "device": lambda: pb.All(str, self._make_device(arguments)),
            "email": pb.Email,
            "float": lambda: pb.All(pb.Coerce(float), pb.Range(min=low, max=high)),
            "int": lambda: pb.All(pb.Coerce(int), pb.Range(min=low, max=high)),
            "list": lambda: pb.All(pb.Coerce(str), pb.In(arguments.split("|"))),
            "match": lambda: pb.All(pb.Coerce(str), pb.Match(arguments)),
            "password": lambda: pb.All(str, pb.Length(min=low, max=high)),
            "port": lambda: PORT,
            "str": lambda: pb.All(str, pb.Length(min=low, max=high)),
            "url": pb.Url,
        }
        return pb.Schema(validators[name]())

    def _make_device(self, arguments: str) -> Callable[[str], str]:
        """Return what checks that a device exists, and is of the right kind."""
        wanted = arguments.removeprefix("subsystem=")

        def validate(path: str) -> str:
            """Check the path of a device."""
            subsystem = self._system.devices.get(path)
            if subsystem is None:
                msg = f"device '{path}' does not exist"
                raise pb.Invalid(msg)
            if wanted and subsystem != wanted:
                msg = f"device '{path}' is not a {wanted} but a {subsystem} device"
                raise pb.Invalid(msg)
            self.devices.append(path)
            return path

        return validate


def _refuse(msg: str) -> Callable[[Any], Any]:
    """Return what refuses any value."""

    def validate(_: Any) -> Any:
        """Refuse the value."""
        raise pb.Invalid(msg)

    return validate


def _is_optional(kind: Any) -> bool:
    """Tell if an option can be left out, which for a list depends on what is in it."""
    if isinstance(kind, list) and kind:
        kind = kind[0]
    return isinstance(kind, str) and kind.endswith("?")


def make_schema(options: dict[str, Any]) -> dict[str, Any]:
    """Return a schema that accepts these options."""
    return {name: _describe(value) for name, value in options.items()}


def _describe(value: Any) -> Any:
    """Return the kind of an option."""
    if isinstance(value, dict):
        return make_schema(value)
    if isinstance(value, list):
        return [_describe(value[0]) if value else "str"]
    # A boolean is a number as well, for Python
    for kind in (bool, int, float):
        if isinstance(value, kind):
            return kind.__name__
    return "str"


def find_used_devices(
    schema: Any, options: dict[str, Any], system: System
) -> list[str]:
    """Return the devices that are the value of an option, which the app gets too."""
    if not isinstance(schema, dict):
        return []
    checker = _Checker(system, resolve_secrets=True)
    with contextlib.suppress(InvalidOptionsError, pb.Invalid):
        checker.make_group(schema)(options)
    return list(dict.fromkeys(checker.devices))


def find_paths(value: Any) -> list[str]:
    """Return everything in options that can be the path of a device."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [path for item in value for path in find_paths(item)]
    return [value] if isinstance(value, str) and value.startswith("/dev/") else []
