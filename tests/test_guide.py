"""Tests that keep the guide honest."""

from __future__ import annotations

import inspect
import re
from importlib.resources import files
from pathlib import Path
from typing import Any, get_type_hints

import pytest

import pytest_homeassistant_app
from pytest_homeassistant_app import basics, plugin
from pytest_homeassistant_app.reference import (
    CLASSES,
    INTERNAL,
    find_members,
    make_reference,
)

GUIDE = (files("pytest_homeassistant_app") / "guide.md").read_text(encoding="utf-8")
README = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
EXAMPLES = re.findall(
    r"^```python\n(.*?)^```$", GUIDE + README, re.DOTALL | re.MULTILINE
)

MEMBERS = [
    f"{cls.__name__}.{name}" for cls in CLASSES.values() for name in find_members(cls)
]


@pytest.mark.parametrize("name", MEMBERS)
def test_describes_every_member(name: str) -> None:
    """Everything that tests can use is in the guide."""
    assert re.search(rf"\b{name.partition('.')[2]}\b", GUIDE)


@pytest.mark.parametrize("name", pytest_homeassistant_app.__all__)
def test_describes_every_import(name: str) -> None:
    """Everything that can be imported is in the guide."""
    assert re.search(rf"\b{name}\b", GUIDE)


def test_describes_every_fixture() -> None:
    """All fixtures are in the guide."""
    names = [
        name
        for name, value in vars(plugin).items()
        if type(value).__name__ == "FixtureFunctionDefinition" and name[0] != "_"
    ]
    assert "app" in names
    assert [name for name in names if f"| `{name}` " not in GUIDE] == []


def test_describes_every_option(pytester: pytest.Pytester) -> None:
    """All options are in the guide."""
    pytester.makeini("[pytest]")
    text = pytester.runpytest("--help").stdout.str()
    options = re.search(r"Home Assistant apps:\n(.*?)\n\n", text, re.DOTALL)
    assert options
    names = re.findall(r"^\s+(--[a-z-]+)", options[1], re.MULTILINE)
    assert len(names) == 7
    assert [name for name in names if f"`{name} " not in GUIDE] == []


@pytest.mark.parametrize("example", EXAMPLES)
def test_has_examples_with_types(example: str) -> None:
    """The examples can be copied: they import what they use, and have types."""
    names: dict[str, Any] = {}
    exec(compile(example, "example", "exec", dont_inherit=True), names)  # noqa: S102
    functions = [
        value
        for name, value in names.items()
        if name.startswith("test_") and name not in basics.__all__
    ]
    for function in functions:
        hints = get_type_hints(function)
        assert hints.keys() == {*inspect.signature(function).parameters, "return"}


def test_refers_to_everything() -> None:
    """The reference has everything that tests can use, with the defaults."""
    text = make_reference()
    for name in MEMBERS:
        assert re.search(rf"^- `.*\.{name.partition('.')[2]}\b", text, re.MULTILINE)
    assert (
        "- `await app.wait_for_log(text: str, *, times: int = 1, timeout: float = 60)`:"
        " Wait until the app has logged something, one or more times.\n"
    ) in text
    assert "- `async with client.stream(method: str, path: str, *, " in text
    assert "- `await app.run(*command: str)`: " in text
    assert "- `await wait_until(condition: " in text
    assert "- `app.ingress`: The app like users see it" in text
    assert "- `response.status: int`\n" in text


def test_knows_what_is_internal() -> None:
    """A name that is gone should not stay in the list."""
    for name in INTERNAL:
        cls, _, member = name.partition(".")
        owner = next(one for one in CLASSES.values() if one.__name__ == cls)
        known = {*vars(owner), *owner.__init__.__code__.co_names}
        assert member in known | {*getattr(owner, "__annotations__", {})}
