"""Tests for finding and reading the configuration of an app."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pytest_homeassistant_app import AppConfig
from pytest_homeassistant_app.config import AppNotFoundError


def make_app(folder: Path, name: str = "config.yaml", content: str = "") -> None:
    """Create the files that make a folder an app."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(content or "slug: example\n", encoding="utf-8")
    (folder / "Dockerfile").touch()


def make_config(**data: Any) -> AppConfig:
    """Return a configuration, without having files for it."""
    return AppConfig(folder=Path(), data={"slug": "my_example", **data})


@pytest.mark.parametrize("inside", ["", "example"])
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("config.yaml", "slug: example\n"),
        ("config.yml", "slug: example\n"),
        # Tabs are fine in JSON, but not in YAML
        ("config.json", '{\n\t"slug": "example"\n}'),
    ],
)
def test_finds_the_app(tmp_path: Path, inside: str, name: str, content: str) -> None:
    """An app is found in the folder itself, or one below it."""
    make_app(tmp_path / inside, name, content)
    config = AppConfig.find(tmp_path)
    assert config.folder == tmp_path / inside
    assert config.data == {"slug": "example"}


def test_needs_an_app(tmp_path: Path) -> None:
    """A configuration of something else is not an app."""
    (tmp_path / "config.json").write_text(json.dumps({}), encoding="utf-8")
    with pytest.raises(AppNotFoundError, match="found: none"):
        AppConfig.find(tmp_path)


def test_finds_an_app_to_download(tmp_path: Path) -> None:
    """A store has no Dockerfile, which is fine if there is an image."""
    (tmp_path / "config.yaml").write_text("slug: example\n", encoding="utf-8")
    with pytest.raises(AppNotFoundError):
        AppConfig.find(tmp_path)
    assert AppConfig.find(tmp_path, build=False).slug == "local_example"


@pytest.mark.parametrize("content", ["one: 1\n", "- one\n", ""])
def test_ignores_other_configurations(tmp_path: Path, content: str) -> None:
    """Something else can have a file with the same name."""
    make_app(tmp_path / "app")
    make_app(tmp_path / "other", content=content or "# Nothing")
    assert AppConfig.find(tmp_path).folder.name == "app"


def test_needs_one_app(tmp_path: Path) -> None:
    """It doesn't guess which one of multiple apps to use."""
    make_app(tmp_path / "one")
    make_app(tmp_path / "two")
    with pytest.raises(AppNotFoundError, match=r"one, .*two"):
        AppConfig.find(tmp_path)


def test_has_defaults() -> None:
    """An app doesn't need much in its configuration."""
    config = make_config()
    assert config.slug == "local_my_example"
    assert config.hostname == "local-my-example"
    assert config.options == {}
    assert config.ports == {}
    assert not config.host_network
    assert not config.ingress
    assert config.ingress_port is None
    assert config.maps == {"/data": True}


def test_reads_ports() -> None:
    """A port is TCP, unless it has something else."""
    config = make_config(ports={"80": 8080, "53/udp": 53, "443/tcp": None})
    assert config.ports == {"80/tcp": 8080, "53/udp": 53, "443/tcp": None}


@pytest.mark.parametrize(
    ("data", "port"),
    [({}, 8099), ({"ingress_port": 80}, 80), ({"ingress_port": 0}, 62099)],
)
def test_knows_the_ingress_port(data: dict[str, int], port: int) -> None:
    """Ingress has a default port, and 0 lets the Supervisor choose."""
    assert make_config(ingress=True, **data).ingress_port == port


def test_reads_maps() -> None:
    """Folders can be mapped in two ways, and are read-only by default."""
    config = make_config(
        map=[
            "ssl",
            "share:rw",
            "something:ro",
            {"type": "data"},
            {"type": "app_config", "read_only": False},
            {"type": "media", "path": "/films"},
        ]
    )
    assert config.maps == {
        "/data": True,
        "/ssl": False,
        "/share": True,
        "/config": True,
        "/films": False,
    }


@pytest.mark.parametrize(
    ("maps", "folders"),
    [
        (["data:ro"], {"/data": ("data", True)}),
        ([{"type": "data", "path": "/mine"}], {"/mine": ("data", True)}),
        (
            ["config:rw", "homeassistant_config", "app_config"],
            {"/data": ("data", True), "/config": ("config", True)},
        ),
        (
            ["addon_config", "app_config:rw", "homeassistant_config"],
            {
                "/data": ("data", True),
                "/config": ("app_config", True),
                "/homeassistant": ("homeassistant_config", False),
            },
        ),
        (
            ["addons", "local_apps"],
            {"/data": ("data", True), "/local_apps": ("local_apps", False)},
        ),
    ],
)
def test_maps_folders_like_the_supervisor(
    maps: list[Any], folders: dict[str, tuple[str, bool]]
) -> None:
    """Some leave out others, and an app can always write to its own data."""
    config = AppConfig(folder=Path(), data={"map": maps})
    assert config.folders == folders
    assert folders[config.data_folder][0] == "data"


@pytest.mark.parametrize(
    ("data", "is_protected"),
    [({}, True), ({"host_network": True}, True), ({"docker_api": True}, False)],
)
def test_knows_if_an_app_is_protected(
    data: dict[str, Any], *, is_protected: bool
) -> None:
    """A user only turns that off for an app that can't work with it."""
    assert AppConfig(folder=Path(), data=data).is_protected == is_protected


def test_notices_changes() -> None:
    """A test can change the configuration, to see what an app does without something."""
    config = make_config(ports={"80/tcp": 80}, ingress="yes")
    assert config.ports == {"80/tcp": 80}
    assert config.cleaned is config.cleaned
    config.data["ports"]["80/tcp"] = 81
    config.data["ingress"] = "no"
    assert config.ports == {"80/tcp": 81}
    assert not config.ingress
    # These are equal, but not the same
    for value in (1, True, 1.0):
        config.data["options"] = {"one": value}
        assert type(config.options["one"]) is type(value)


def test_has_ports_without_a_protocol() -> None:
    """These are TCP, and the Supervisor only knows them by the name that they have."""
    config = make_config(ports={"80": 8080, "81/tcp": 81, "53/udp": None})
    ports = {"80/tcp": 8080, "81/tcp": 81, "53/udp": None}
    assert config.ports == ports
    assert config.shorten_ports(ports) == config.data["ports"]


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"ssl": "bool"}, True),
        ({"ssl": "bool?"}, True),
        ({"ssl": "str"}, False),
        ({"ssl": {"on": "bool"}}, False),
        ({}, False),
        (False, False),
    ],
)
def test_knows_if_ssl_is_an_option(schema: Any, *, expected: bool) -> None:
    """It can be called the same, and be something else."""
    assert make_config(schema=schema).has_ssl_option == expected
