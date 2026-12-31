"""Tests for checking the configuration of an app.

The cases are in `example/cases.py`, as these are also tested with the official
Supervisor.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from example.cases import INVALID_CONFIGS, VALID_CONFIGS
from pytest_homeassistant_app.validation import (
    InvalidConfigError,
    clean_config,
    read_config,
)

APP = Path(__file__).parent / "example" / "app" / "config.yaml"


@pytest.fixture
def config() -> dict[str, Any]:
    """Provide a configuration that is fine."""
    data: dict[str, Any] = yaml.safe_load(APP.read_text(encoding="utf-8"))
    return data


@pytest.mark.parametrize("change", [{}, *VALID_CONFIGS])
def test_accepts_a_configuration(
    config: dict[str, Any], change: dict[str, Any]
) -> None:
    """An app can have all of this."""
    clean_config(config | change)


@pytest.mark.parametrize("change", INVALID_CONFIGS)
def test_refuses_a_configuration(
    config: dict[str, Any], change: dict[str, Any]
) -> None:
    """The message tells which part is wrong."""
    with pytest.raises(InvalidConfigError, match=next(iter(change))):
        clean_config(config | change)


@pytest.mark.parametrize("name", ["name", "version", "slug", "description", "arch"])
def test_needs_the_basics(config: dict[str, Any], name: str) -> None:
    """These have to be there for every app."""
    del config[name]
    with pytest.raises(InvalidConfigError, match=name):
        clean_config(config)


@pytest.mark.parametrize(
    ("change", "cleaned"),
    [
        ({"ingress": "false"}, {"ingress": False}),
        ({"ingress": "yes", "tmpfs": 1}, {"ingress": True, "tmpfs": True}),
        ({"ports": {"80/tcp": "8080"}}, {"ports": {"80/tcp": 8080}}),
        ({"timeout": "20"}, {"timeout": 20}),
        ({"version": 1.5}, {"version": "1.5"}),
        ({"schema": 0}, {"schema": False}),
        # These are of before the current names
        ({"tmpfs": "size=64m"}, {"tmpfs": True}),
        ({"startup": "before"}, {"startup": "services"}),
        ({"startup": "after"}, {"startup": "application"}),
        ({"auto_uart": True}, {"uart": True}),
        ({"devices": ["/dev/a:/dev/b:rwm"]}, {"devices": ["/dev/a"]}),
        ({"snapshot": "cold"}, {"backup": "cold"}),
        (
            {"map": ["ssl", "share:rw", "gone", {"type": "media"}]},
            {
                "map": [
                    {"type": "ssl", "read_only": True},
                    {"type": "share", "read_only": False},
                    {"type": "media"},
                ]
            },
        ),
    ],
)
def test_reads_it_like_the_supervisor(
    config: dict[str, Any], change: dict[str, Any], cleaned: dict[str, Any]
) -> None:
    """There is more than one way to write something, and some of those are old."""
    found = clean_config(config | change)
    assert {name: found[name] for name in cleaned} == cleaned


@pytest.mark.parametrize("schema", [{1: "str"}, "str", True])
def test_needs_a_schema_with_names(config: dict[str, Any], schema: Any) -> None:
    """Each option has a name, that is text."""
    with pytest.raises(InvalidConfigError, match="schema"):
        clean_config(config | {"schema": schema})


def test_needs_a_list_of_folders(config: dict[str, Any]) -> None:
    """A mistake in `map` is not ignored if it can't be a list at all."""
    with pytest.raises(InvalidConfigError, match="map"):
        clean_config(config | {"map": 1})


def test_reads_what_is_valid(config: dict[str, Any]) -> None:
    """A newer Supervisor can accept more, and the rest still matters then."""
    assert read_config(config) == clean_config(config)
    wrong = config | {"timeout": "never", "ingress": "yes", "map": 1}
    found = read_config(wrong)
    assert found["ingress"] is True
    assert "timeout" not in found
    assert found["map"] == []


@pytest.mark.parametrize(
    "fields",
    [
        {"auto_uart": True, "uart": False},
        {"uart": False, "auto_uart": True},
        {"snapshot": "cold", "backup": "hot"},
        {"map": ["ssl:rw\n"]},
    ],
)
def test_reads_old_names_like_it_checks_them(
    config: dict[str, Any], fields: dict[str, Any]
) -> None:
    """With both an old and a new name, it does not matter which comes first."""
    assert read_config(config | fields) == clean_config(config | fields)
