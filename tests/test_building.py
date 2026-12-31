"""Tests for building an app like the Supervisor does."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from builders import make_config
from pytest_homeassistant_app import building
from pytest_homeassistant_app.building import (
    DEFAULT_BASE,
    BuildError,
    describe_build,
    replace_base,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide the folder of an app, on a machine that is always the same."""
    monkeypatch.setattr(building, "ARCHITECTURE", "amd64")
    (tmp_path / "Dockerfile").touch()
    return tmp_path


def test_describes_a_build(folder: Path) -> None:
    """The image tells which app is in there."""
    build = describe_build(make_config(folder, name="Franck's app"))
    assert build.dockerfile == folder / "Dockerfile"
    assert build.arguments == {"BUILD_ARCH": "amd64", "BUILD_VERSION": "1.0.0"}
    assert build.labels == {
        "io.hass.arch": "amd64",
        "io.hass.description": "An example",
        # A quote would end the text too early
        "io.hass.name": "Francks app",
        "io.hass.type": "app",
        "io.hass.version": "1.0.0",
    }


@pytest.mark.parametrize(
    ("content", "base"),
    [
        ("build_from: example/base:1", "example/base:1"),
        ("build_from: {amd64: example/amd64, aarch64: example/arm}", "example/amd64"),
        ("args: {ONE: '1'}", DEFAULT_BASE),
        # The Supervisor warns about these, and continues
        ("build_from: 1", DEFAULT_BASE),
        ("{", DEFAULT_BASE),
    ],
)
def test_reads_how_to_build(folder: Path, content: str, base: str) -> None:
    """The old file with this still works."""
    (folder / "build.yaml").write_text(content, encoding="utf-8")
    config = make_config(folder)
    assert describe_build(config).arguments["BUILD_FROM"] == base
    assert describe_build(config, "my/base").arguments["BUILD_FROM"] == "my/base"


def test_prefers_the_file_for_this_machine(folder: Path) -> None:
    """An app can have another Dockerfile for each processor."""
    for name in ("Dockerfile", "Dockerfile.amd64", "Dockerfile.aarch64"):
        (folder / name).write_text("ARG BUILD_FROM\nFROM $BUILD_FROM\n", "utf-8")
    assert make_config(folder).dockerfile.name == "Dockerfile.amd64"


def test_adds_arguments_and_labels(folder: Path) -> None:
    """An app can have its own."""
    (folder / "build.json").write_text(
        '{"args": {"ONE": "1"}, "labels": {"two": "2"}}', encoding="utf-8"
    )
    build = describe_build(make_config(folder))
    assert build.arguments["ONE"] == "1"
    assert build.labels["two"] == "2"


def test_needs_a_base_for_this_machine(folder: Path) -> None:
    """The one of another machine would not run here."""
    (folder / "build.yaml").write_text("build_from: {aarch64: a/b}", encoding="utf-8")
    with pytest.raises(BuildError, match="no image for amd64"):
        describe_build(make_config(folder))


@pytest.mark.parametrize(
    "line", ["FROM $BUILD_FROM", "FROM ${BUILD_FROM}", "FROM ${BUILD_FROM:-alpine}"]
)
def test_replaces_the_base(line: str) -> None:
    """All ways to write it are replaced, and other names are not."""
    before = f"ARG BUILD_FROM\n{line} AS one\nRUN echo $BUILD_FROMAGE\n"
    after = "ARG BUILD_FROM\nFROM my/base AS one\nRUN echo $BUILD_FROMAGE\n"
    assert replace_base(before.encode(), "my/base") == after.encode()
