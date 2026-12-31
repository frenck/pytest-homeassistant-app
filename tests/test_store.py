"""Tests for finding the app that users have now."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from pytest_homeassistant_app.config import ARCHITECTURE, AppNotFoundError
from pytest_homeassistant_app.store import find_in_store

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """Provide a store with two apps, and something else."""
    folder = tmp_path / "store"
    for name, content in {
        "app-one": "slug: one\nversion: 1.2.3\nimage: example/one-{arch}\n",
        "app-two": "slug: two\nversion: 1.0.0\n",
        "docs": "title: Something else\n",
    }.items():
        (folder / name).mkdir(parents=True)
        path = folder / name / "config.yaml"
        path.write_text(content, encoding="utf-8")
    return folder


async def test_finds_an_app_in_a_folder(store: Path, tmp_path: Path) -> None:
    """The slug counts, not the name of the folder."""
    config = await find_in_store(str(store), "one", tmp_path / "unused")
    assert config.folder == store / "app-one"
    assert config.image == f"example/one-{ARCHITECTURE}:1.2.3"
    assert (await find_in_store(str(store), "two", tmp_path)).image == ""


async def test_finds_an_app_in_a_repository(store: Path, tmp_path: Path) -> None:
    """A store usually is a Git repository."""
    git = ("git", "-c", "user.name=Me", "-c", "user.email=me@example.com")
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "Apps"]):
        subprocess.run([*git, *command], cwd=store, check=True)  # noqa: ASYNC221, S603
    folder = tmp_path / "download"
    config = await find_in_store(f"file://{store}", "one", folder)
    assert config.folder == folder / "app-one"


async def test_tells_what_is_wrong(store: Path, tmp_path: Path) -> None:
    """The store or the app may not be there."""
    with pytest.raises(AppNotFoundError, match="no app with the slug three"):
        await find_in_store(str(store), "three", tmp_path)
    with pytest.raises(AppNotFoundError, match="can't be downloaded"):
        await find_in_store(f"file://{tmp_path}/nope", "one", tmp_path / "download")
