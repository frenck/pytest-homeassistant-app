"""Tests for finding the devices of the machine."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pytest_homeassistant_app.simulated import devices

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_finds_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every machine has these, and a file or folder is not a device."""
    monkeypatch.setattr(devices, "MACHINE", tmp_path)
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "null").symlink_to("/dev/null")
    (tmp_path / "dev" / "file").touch()
    paths = ["/dev", "/dev/null", "/dev/file", "/dev/gone"]
    assert devices.find_devices(paths) == {"/dev/null": "mem"}


def test_finds_devices_without_a_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel doesn't tell more about some of them."""
    monkeypatch.setattr(devices, "MACHINE", tmp_path)
    monkeypatch.setattr(devices.os, "major", lambda _: 9999)
    (tmp_path / "null").symlink_to("/dev/null")
    assert devices.find_devices(["/null"]) == {"/null": "char"}
