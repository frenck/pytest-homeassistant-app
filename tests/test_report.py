"""Tests for what is in the report of a test that failed."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from builders import make_app, make_response
from pytest_homeassistant_app.report import UsedByTest

if TYPE_CHECKING:
    from pathlib import Path


async def test_has_all_logs(tmp_path: Path) -> None:
    """A restart gives the app another log, and the problem can be in an older one."""
    used = UsedByTest(AsyncMock(logs=AsyncMock(return_value={})), tmp_path)
    used.own_app = make_app(logs="Third")
    used.own_app.earlier_logs = ["First", "Second"]
    await used.collect()
    assert used.sections == [
        ("Log of the app, until start 2", "First"),
        ("Log of the app, until start 3", "Second"),
        ("Log of the app", "Third"),
    ]
    # Those of before are still there if the app is not
    used.own_app._container.log.side_effect = TimeoutError
    await used.collect()
    titles = ["until start 2", "until start 3", "TimeoutError"]
    found = [" ".join(section) for section in used.sections]
    assert all(title in text for title, text in zip(titles, found, strict=True))


async def test_saves_server_errors(tmp_path: Path) -> None:
    """All of it is in a file, as a page with an error can be long."""
    used = UsedByTest(AsyncMock(logs=AsyncMock(return_value={})), tmp_path)
    used.shared_app = make_app()
    for number in range(2):
        response = make_response(500, f"Error {number}".encode())
        used.shared_app.errors[f"http://app/{number}"] = response
    await used.collect()
    _, *errors = used.sections
    assert len(errors) == 2
    title, path = errors[-1]
    assert title == "Error 500 of http://app/"
    assert (tmp_path / "error-2.txt").read_bytes() == b"Error 1"
    assert path == str(tmp_path / "error-2.txt")
