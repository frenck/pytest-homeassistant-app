"""Tests for the script of the GitHub action."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "action.sh"
BASICS = ["--pyargs", "pytest_homeassistant_app.basics"]
INPUTS = (*("APP", "ARGS", "BASE", "HOMEASSISTANT", "IMAGE", "STORE", "SUPERVISOR"),)


@pytest.mark.parametrize(
    ("inputs", "arguments"),
    [
        ({}, []),
        (
            {
                "APP": "my app",
                "HOMEASSISTANT": "dev",
                "BASE": "base:2",
                "IMAGE": "image:1",
                "STORE": "https://example.com/store",
                "SUPERVISOR": "beta",
            },
            [
                *("--app", "my app", "--app-image", "image:1"),
                *("--app-base", "base:2", "--app-store", "https://example.com/store"),
                *("--supervisor", "beta", "--homeassistant", "dev"),
            ],
        ),
        (
            {"ARGS": "-k 'one or two' $(whoami);id"},
            ["-k", "one or two", "$(whoami);id"],
        ),
    ],
)
@pytest.mark.parametrize("has_tests", [True, False])
def test_runs_pytest(
    tmp_path: Path, inputs: dict[str, str], arguments: list[str], *, has_tests: bool
) -> None:
    """The inputs become arguments, and the basics run if there are no tests."""
    (tmp_path / "uvx").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    (tmp_path / "uvx").chmod(0o755)
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    if has_tests:
        (workspace / "tests" / "test_app.py").touch()

    output = subprocess.run(  # noqa: S603
        [str(SCRIPT)],
        cwd=workspace,
        env={
            **dict.fromkeys(INPUTS, ""),
            **inputs,
            "GITHUB_ACTION_PATH": "/action",
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHON_VERSION": "3.14",
        },
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()

    assert output[:6] == [
        *("--python", "3.14", "--with", "/action[browser]"),
        *("pytest", "--color=yes"),
    ]
    rest = output[6:]
    if not has_tests:
        start = rest.index(BASICS[0])
        assert rest[start : start + 2] == BASICS
        del rest[start : start + 2]
    assert rest == arguments
