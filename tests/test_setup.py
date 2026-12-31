"""Tests for the setup of an app."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from builders import make_setup

if TYPE_CHECKING:
    from pathlib import Path


def test_does_not_accept_unknown_options() -> None:
    """A mistake in the name of an option is found, but older ones can be used."""
    setup = make_setup(options={"one": 1, "tow": 2}, old_options={"old": 3})
    setup.config.data["schema"] = {"one": "int", "two": "int?"}
    with pytest.raises(pytest.fail.Exception, match=r"these options: tow\. .*old_opt"):
        setup.check()
    del setup.options["tow"]
    setup.check()
    assert setup.all_options == {"one": 1, "old": 3}


@pytest.mark.parametrize("path", ["/media/file", "/shared/file", "/database/file"])
def test_needs_a_folder_for_files(path: str) -> None:
    """A file that the app never gets is a mistake in the test, or in the app."""
    setup = make_setup(files={"/share": "", "/data/file": "", path: ""})
    setup.config.data["map"] = ["share"]
    with pytest.raises(pytest.fail.Exception, match=f"for {path}.* /data, /share"):
        setup.check()


def test_accepts_files_for_after_an_update() -> None:
    """A folder can be new in the version that is tested."""
    new = make_setup().config
    new.data["map"] = ["media"]
    make_setup(files={"/media/file": ""}, new_config=new).check()


def test_reads_files_from_the_disk(tmp_path: Path) -> None:
    """A file can be its content, a file, or a folder with all that is in there."""
    (tmp_path / "deep").mkdir()
    (tmp_path / "deep" / "file").write_bytes(b"3")
    setup = make_setup(
        files={
            "/data/text": "1",
            "/data/bytes": b"2",
            "/data/file": tmp_path / "deep" / "file",
            "/data/folder/": tmp_path,
        }
    )
    assert setup.read_files() == {
        "/data/text": b"1",
        "/data/bytes": b"2",
        "/data/file": b"3",
        "/data/folder/deep/file": b"3",
    }
