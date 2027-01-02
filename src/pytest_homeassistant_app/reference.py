"""Make a reference of everything that tests can use, from the code itself."""

from __future__ import annotations

import inspect
from typing import Any

import pytest_homeassistant_app

from .access import Access
from .app import App
from .browser import OpenPage
from .homeassistant import Flow, HomeAssistant
from .http import Client, Response
from .start import StartApp
from .supervisor import Request, Supervisor

# The classes that tests get, by the name that their fixture or variable often has
CLASSES: dict[str, type] = {
    "app": App,
    "client": Client,
    "response": Response,
    "supervisor": Supervisor,
    "request": Request,
    "homeassistant": HomeAssistant,
    "flow": Flow,
    "access": Access,
}

# What the plugin uses itself, and tests have no use for
INTERNAL = {
    "Access.host_namespaces",
    "Access.namespaces",
    "App.control",
    "App.earlier_logs",
    "App.errors",
    "App.refresh",
    "Client.browser_url",
    "Client.cookies",
    "Client.errors",
    "Client.follow",
    "Client.headers",
    "Client.root",
    "Client.start",
    "HomeAssistant.add_user",
    "HomeAssistant.attach",
    "HomeAssistant.close",
    "HomeAssistant.connect",
    "HomeAssistant.find_user",
    "HomeAssistant.reset",
    "HomeAssistant.wait_until_running",
    "Supervisor.check_user",
    "Supervisor.close",
    "Supervisor.homeassistant",
    "Supervisor.host",
    "Supervisor.network_name",
    "Supervisor.remove_app",
    "Supervisor.remove_shared_app",
    "Supervisor.reset",
    "Supervisor.shared",
    "Supervisor.start",
    "Supervisor.start_app",
    "Supervisor.tell",
}


def find_members(cls: type) -> dict[str, Any]:
    """Return everything of a class that tests can use, by its name.

    That is the type as a text, for something without any code.
    """
    members = {**getattr(cls, "__annotations__", {}), **vars(cls)}
    return {
        name: member
        for name, member in members.items()
        if not name.startswith("_") and f"{cls.__name__}.{name}" not in INTERNAL
    }


def describe_call(name: str, function: Any) -> str:
    """Return how to call a function, with its arguments and defaults."""
    function = inspect.unwrap(function)
    arguments: list[str] = []
    for argument in inspect.signature(function).parameters.values():
        if argument.name == "self":
            continue
        if argument.kind is argument.VAR_KEYWORD:
            arguments.append(f"**{argument.name}")
            continue
        if argument.kind is argument.KEYWORD_ONLY and not any(
            one.startswith("*") for one in arguments
        ):
            arguments.append("*")
        text = f"{argument.name}: {argument.annotation}"
        if argument.kind is argument.VAR_POSITIONAL:
            text = f"*{text}"
        if argument.default is not argument.empty:
            text += f" = {argument.default!r}"
        arguments.append(text)
    return f"{name}({', '.join(arguments)})"


def describe_member(owner: str, name: str, member: Any) -> str:
    """Return one line about something that a class has."""
    call = f"{owner}.{name}"
    if isinstance(member, property):
        return f"- `{call}`: {_summarize(member)}"
    if not callable(member):
        return f"- `{call}: {member}`"
    how = describe_call(call, member)
    if inspect.iscoroutinefunction(member):
        how = f"await {how}"
    elif inspect.isasyncgenfunction(inspect.unwrap(member)):
        how = f"async with {how}"
    return f"- `{how}`: {_summarize(member)}"


def _summarize(member: Any) -> str:
    """Return the first line of what the code says about something."""
    return (inspect.getdoc(member) or "").partition("\n")[0]


def make_reference() -> str:
    """Return the reference, as a part of the guide."""
    lines = ["## Reference", "", "Everything with its arguments and defaults."]
    for owner, cls in CLASSES.items():
        lines += ["", f"### {cls.__name__}", "", _summarize(cls), ""]
        lines += [
            describe_member(owner, name, member)
            for name, member in find_members(cls).items()
        ]
    lines += ["", "### Functions", ""]
    for name, cls in (("start_app", StartApp), ("open_page", OpenPage)):
        call = cls.__call__
        lines.append(f"- `await {describe_call(name, call)}`: {_summarize(call)}")
    for name in pytest_homeassistant_app.__all__:
        member = getattr(pytest_homeassistant_app, name)
        if inspect.iscoroutinefunction(member):
            how = describe_call(name, member)
            lines.append(f"- `await {how}`: {_summarize(member)}")
    return "\n".join(lines) + "\n"
