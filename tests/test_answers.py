"""Tests for the answers of the simulated Supervisor that depend on the app."""

from __future__ import annotations

from typing import Any

import pytest

from pytest_homeassistant_app.simulated.answers import (
    describe_app,
    describe_options,
    rate_security,
)


@pytest.mark.parametrize(
    ("app", "rating"),
    [
        ({}, 7),
        ({"has_profile": True}, 8),
        ({"apparmor": False}, 6),
        ({"ports": {"80/tcp": 80}}, 5),
        ({"ports": {"80/tcp": None}}, 7),
        ({"ports": {"80/tcp": 80}, "auth_api": True}, 6),
        ({"ports": {"80/tcp": 80}, "ingress": True}, 7),
        ({"privileged": ["SYS_ADMIN"]}, 6),
        ({"kernel_modules": True}, 6),
        ({"hassio_role": "manager"}, 6),
        ({"hassio_role": "admin"}, 5),
        ({"host_network": True}, 4),
        ({"host_pid": True}, 5),
        ({"host_uts": True}, 7),
        ({"host_uts": True, "privileged": ["SYS_ADMIN"]}, 5),
        ({"docker_api": True}, 1),
        ({"full_access": True}, 1),
        ({"host_pid": True, "host_network": True, "hassio_role": "admin"}, 1),
    ],
)
def test_rates_an_app(app: dict[str, Any], rating: int) -> None:
    """The more an app can do, the lower it is."""
    assert rate_security(app) == rating


@pytest.mark.parametrize(
    ("webui", "network", "link"),
    [
        ("http://[HOST]:[PORT:80]/", {"80/tcp": 8080}, "http://[HOST]:8080/"),
        ("http://[HOST]:[PORT:80]/", None, "http://[HOST]:80/"),
        ("[PROTO:ssl]://[HOST]:[PORT:80]", {"80/tcp": 1}, "http://[HOST]:1"),
        ("something", {}, None),
        (None, {}, None),
    ],
)
def test_fills_in_the_link(
    webui: str | None, network: dict[str, int | None] | None, link: str | None
) -> None:
    """It depends on the options and ports that the app has now."""
    assert describe_app({"webui": webui}, {"ssl": False}, network)["webui"] == link


@pytest.mark.parametrize(
    ("app", "schema"), [({}, []), ({"schema": {}}, []), ({"schema": False}, None)]
)
def test_tells_if_options_are_checked(app: dict[str, Any], schema: Any) -> None:
    """Without a schema there are no options, and `false` is for any option."""
    assert describe_app(app, {}, None)["schema"] == schema


@pytest.mark.parametrize(
    ("schema", "described"),
    [
        (False, None),
        ({"one": []}, []),
        ({"one": "nope"}, []),
        ({"one": "match(a)?"}, [{"name": "one", "optional": True, "type": "string"}]),
        (
            {"one": "str(,5)"},
            [{"name": "one", "required": True, "type": "string", "lengthMax": 5}],
        ),
    ],
)
def test_describes_options(schema: Any, described: Any) -> None:
    """Home Assistant uses this to show them to the user."""
    assert describe_options(schema) == described
