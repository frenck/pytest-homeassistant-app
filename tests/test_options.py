"""Tests for what the Supervisor does with options.

What it does with each kind of option is in `example/cases.py`, as that is also tested
with the official one.
"""

from __future__ import annotations

from typing import Any

import pytest

from example.cases import OPTIONS, SCHEMA
from pytest_homeassistant_app.options import (
    InvalidOptionsError,
    System,
    clean_options,
    find_paths,
    find_used_devices,
    make_schema,
    merge_options,
)

NULL = System(devices={"/dev/null": "mem"}, secrets={})


@pytest.mark.parametrize(("option", "value", "cleaned"), OPTIONS)
def test_checks_options(option: str, value: Any, cleaned: Any) -> None:
    """Each kind of option is changed to what it should be, or refused."""
    options = {option: value}
    if cleaned is None:
        with pytest.raises(InvalidOptionsError, match=option):
            clean_options(SCHEMA, options, NULL)
    else:
        assert clean_options(SCHEMA, options, NULL) == {option: cleaned}


def test_merges_options() -> None:
    """What the user saved wins, also inside a group, but lists are not combined."""
    default = {"one": 1, "group": {"a": 1, "b": 2}, "list": [1], "other": 1}
    saved = {"one": 2, "group": {"b": 3}, "list": [2], "other": {"a": 1}, "new": 1}
    assert merge_options(default, saved) == {
        "one": 2,
        "group": {"a": 1, "b": 3},
        "list": [2],
        "other": {"a": 1},
        "new": 1,
    }
    assert default["group"] == {"a": 1, "b": 2}


@pytest.mark.parametrize("schema", [None, False])
def test_has_no_options_without_a_schema(schema: Any) -> None:
    """The app gets nothing, also if the user did save something."""
    assert clean_options(schema, {"one": 1}) == {}


@pytest.mark.parametrize("schema", [{"one": "text"}, {"one": "str("}, {"one": []}])
def test_needs_a_schema_that_makes_sense(schema: Any) -> None:
    """A kind that doesn't exist is a mistake of the app."""
    with pytest.raises(InvalidOptionsError, match="unknown type"):
        clean_options(schema, {"one": "1"})


def test_makes_a_schema() -> None:
    """The schema has the kind of each option, the way that apps write it."""
    options = {
        "bool": True,
        "empty": [],
        "float": 1.5,
        "group": {"int": 1},
        "list": [{"name": "one"}],
        "str": "text",
    }
    assert make_schema(options) == {
        "bool": "bool",
        "empty": ["str"],
        "float": "float",
        "group": {"int": "int"},
        "list": [{"name": "str"}],
        "str": "str",
    }
    assert clean_options(make_schema(options), options) == options


def test_finds_devices() -> None:
    """Devices can be anywhere in the options."""
    options = {"one": "/dev/one", "group": {"list": ["/dev/two", 1]}, "path": "/data"}
    assert find_paths(options) == ["/dev/one", "/dev/two"]


def test_finds_the_devices_that_are_used() -> None:
    """Only those of options for a device, and not if there is something wrong."""
    schema = {"one": "device", "two": "device?", "name": "str"}
    options = {"one": "/dev/one", "name": "/dev/name"}
    system = System(devices={"/dev/one": "tty", "/dev/name": "tty"}, secrets={})
    assert find_used_devices(schema, options, system) == ["/dev/one"]
    options["two"] = "/dev/gone"
    assert find_used_devices(schema, options, system) == ["/dev/one"]


@pytest.mark.parametrize(("kind", "fits"), [("tty", True), ("usb", False)])
def test_checks_the_kind_of_a_device(kind: str, *, fits: bool) -> None:
    """An app can ask for a serial port, and not get a camera."""
    schema = {"port": f"device(subsystem={kind})"}
    options = {"port": "/dev/one"}
    system = System(devices={"/dev/one": "tty"}, secrets={})
    if fits:
        assert clean_options(schema, options, system) == options
    else:
        with pytest.raises(InvalidOptionsError, match="port"):
            clean_options(schema, options, system)


def test_has_secrets() -> None:
    """The app gets the secret itself, while the reference to it is what is saved."""
    schema = {"password": "password"}
    options = {"password": "!secret mine"}
    system = System(devices={}, secrets={"mine": "1234"})
    assert clean_options(schema, options, system) == {"password": "1234"}
    saved = clean_options(schema, options, system, resolve_secrets=False)
    assert saved == options
    with pytest.raises(InvalidOptionsError, match="nobody"):
        clean_options(schema, {"password": "!secret nobody"}, system)
