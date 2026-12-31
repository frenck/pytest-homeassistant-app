"""Tests for what is on top of aiodocker."""

from __future__ import annotations

import asyncio
import io
import tarfile
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock

import aiodocker
import pytest

from pytest_homeassistant_app import docker
from pytest_homeassistant_app.docker import (
    build_image,
    copy_files,
    delete_container,
    delete_volume,
    find_host,
    make_archive,
    pull_image,
    read_folder,
    split_image,
    start_inner_docker,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_makes_an_archive() -> None:
    """Everyone can read the files, and only scripts can be run."""
    content = make_archive({"/config/file": b"Hello", "run": b"#!/bin/sh\n"})
    with tarfile.open(fileobj=io.BytesIO(content)) as archive:
        modes = {member.name: member.mode for member in archive}
        file = archive.extractfile("config/file")
        assert file
        assert file.read() == b"Hello"
    assert modes == {"config/file": 0o644, "run": 0o755}


def test_reads_a_folder(tmp_path: Path) -> None:
    """All files are found, by their path in the folder."""
    (tmp_path / "deep" / "deeper").mkdir(parents=True)
    (tmp_path / "deep" / "deeper" / "file").write_bytes(b"1")
    (tmp_path / "file").write_bytes(b"2")
    assert read_folder(tmp_path) == {"deep/deeper/file": b"1", "file": b"2"}


async def test_copies_nothing() -> None:
    """Docker isn't bothered without files."""
    container = AsyncMock()
    await copy_files(container, {})
    container.put_archive.assert_not_called()


async def test_tells_why_an_image_does_not_build() -> None:
    """Docker reports errors in its output."""
    client = AsyncMock()
    client.images.build.return_value = [{"stream": "Step 1"}, {"error": "No space"}]
    with pytest.raises(RuntimeError, match=r"Building image failed.*No space"):
        await build_image(client, {}, "image")


@pytest.mark.parametrize(
    ("error", "pulls"),
    [(None, 0), (aiodocker.DockerError(404, "No such image"), 1)],
)
async def test_pulls_an_image_once(error: Exception | None, pulls: int) -> None:
    """An image that is there, like one that was just built, is used as it is."""
    client = AsyncMock()
    client.images.inspect.side_effect = error
    await pull_image(client, "image")
    assert client.images.pull.await_count == pulls


@pytest.mark.parametrize("failures", [1, 3])
async def test_tries_again(monkeypatch: pytest.MonkeyPatch, failures: int) -> None:
    """A registry can have a problem, but not forever."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client = AsyncMock()
    client.images.inspect.side_effect = aiodocker.DockerError(404, "No such image")
    broken = aiodocker.DockerError(500, "Too busy")
    client.images.pull.side_effect = [*[broken] * failures, None]
    if failures == 3:
        with pytest.raises(aiodocker.DockerError, match="Too busy"):
            await pull_image(client, "image")
    else:
        await pull_image(client, "image")
    assert client.images.pull.await_count == min(failures + 1, 3)


async def test_reports_problems_with_an_image() -> None:
    """Pulling doesn't help if Docker itself has a problem."""
    client = AsyncMock()
    client.images.inspect.side_effect = aiodocker.DockerError(500, "Broken")
    with pytest.raises(aiodocker.DockerError, match="Broken"):
        await pull_image(client, "image")


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("unix:///run/docker.sock", "localhost"),
        ("tcp://192.168.1.2:2375", "192.168.1.2"),
        (None, "localhost"),
    ],
)
def test_finds_docker(url: str | None, host: str) -> None:
    """Ports are published where Docker runs."""
    assert find_host(Mock(docker_host=url)) == host


@pytest.mark.parametrize(
    ("image", "name", "tag"),
    [
        ("ghcr.io/example/app:1.2.3", "ghcr.io/example/app", "1.2.3"),
        ("example", "example", "latest"),
        ("localhost:5000/example", "localhost:5000/example", "latest"),
        ("localhost:5000/example:1", "localhost:5000/example", "1"),
    ],
)
def test_splits_images(image: str, name: str, tag: str) -> None:
    """The port of a registry is not a tag."""
    assert split_image(image) == (name, tag)


class TestInnerDocker:
    """Tests for a Docker that runs in a container."""

    @pytest.fixture
    def inner(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
        """Provide the Docker that is in there."""
        instance = AsyncMock()
        monkeypatch.setattr(aiodocker, "Docker", Mock(return_value=instance))
        return instance

    @pytest.fixture
    def outer(self) -> AsyncMock:
        """Provide the Docker that it runs in."""
        instance = AsyncMock()
        instance.images.export_image = MagicMock()
        export = instance.images.export_image.return_value
        export.__aenter__.return_value = Mock()
        networks = {"bridge": {"IPAddress": "172.17.0.9"}}
        container = instance.containers.create.return_value
        container.show.return_value = {
            "NetworkSettings": {"Networks": networks},
            "State": {"Running": True},
        }
        return instance

    async def test_starts(self, inner: AsyncMock, outer: AsyncMock) -> None:
        """It takes a moment before it can be used."""
        inner.version.side_effect = [OSError, {}]
        found = await start_inner_docker(outer)
        assert found
        assert found.host == "172.17.0.9"
        await found.close()
        container = outer.containers.create.return_value
        container.delete.assert_awaited_once_with(force=True, v=True)

    async def test_copies_images(self, inner: AsyncMock, outer: AsyncMock) -> None:
        """An image that was built is not in a registry, so it's copied, but once."""
        found = await start_inner_docker(outer)
        assert found
        assert await found.copy_image("example")
        assert await found.copy_image("example")
        inner.images.import_image.assert_awaited_once()
        outer.images.inspect.side_effect = aiodocker.DockerError(404, "No such image")
        assert not await found.copy_image("other")

    @pytest.mark.parametrize("problem", ["start", "reach", "stop"])
    async def test_is_not_possible_everywhere(
        self,
        inner: AsyncMock,
        outer: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
        problem: str,
    ) -> None:
        """It may not be allowed, or the network of containers can't be reached."""
        container = outer.containers.create.return_value
        if problem == "start":
            container.start.side_effect = aiodocker.DockerError(403, "Not allowed")
        else:
            inner.version.side_effect = OSError
        if problem == "reach":
            monkeypatch.setattr(docker.InnerDocker, "START_TIMEOUT", 0.1)
        if problem == "stop":
            # So there is no reason to wait for it any longer
            container.show.return_value["State"]["Running"] = False
        assert await start_inner_docker(outer) is None
        container.delete.assert_awaited_once_with(force=True, v=True)

    async def test_cleans_up_if_it_is_interrupted(
        self, inner: AsyncMock, outer: AsyncMock
    ) -> None:
        """Nobody else knows the container, like with Ctrl+C while it starts."""
        container = outer.containers.create.return_value
        container.start.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await start_inner_docker(outer)
        container.delete.assert_awaited_once_with(force=True, v=True)
        inner.version.assert_not_awaited()


async def test_deletes_a_container_that_is_gone() -> None:
    """Something else can have removed it, but other problems are still problems."""
    container = AsyncMock()
    container.delete.side_effect = aiodocker.DockerError(404, "No such container")
    await delete_container(container)
    container.delete.side_effect = aiodocker.DockerError(500, "Busy")
    with pytest.raises(aiodocker.DockerError, match="Busy"):
        await delete_container(container)


async def test_deletes_a_volume_that_is_gone() -> None:
    """A volume has a name before it's there, so that is no problem."""
    client = AsyncMock()
    client._query_json.side_effect = None
    for status, problem in ((404, False), (409, True)):
        error = aiodocker.DockerError(status, "Volume")
        volume = Mock(return_value=AsyncMock(delete=AsyncMock(side_effect=error)))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(docker, "DockerVolume", volume)
            if problem:
                with pytest.raises(aiodocker.DockerError):
                    await delete_volume(client, "one")
            else:
                await delete_volume(client, "one")
