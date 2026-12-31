"""What we need from Docker, on top of what aiodocker has."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import time
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import aiodocker
from aiodocker.volumes import DockerVolume

from .helpers import poll

if TYPE_CHECKING:
    from aiodocker.containers import DockerContainer


# A Docker to run in a container
INNER_IMAGE = "docker:29-dind"


def make_archive(files: dict[str, bytes]) -> bytes:
    """Put files in an archive. All of them can be read by everyone."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, content in files.items():
            info = tarfile.TarInfo(path.lstrip("/"))
            info.size = len(content)
            info.mode = 0o755 if content.startswith(b"#!") else 0o644
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def read_folder(folder: Path) -> dict[str, bytes]:
    """Read all files in a folder."""
    return {
        str(PurePosixPath(path.relative_to(folder))): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


async def copy_files(container: DockerContainer, files: dict[str, bytes]) -> None:
    """Put files in a container, by their full path in there."""
    if files:
        await container.put_archive("/", make_archive(files))


async def delete_container(container: DockerContainer) -> None:
    """Delete a container with its volumes, if it's still there."""
    try:
        await container.delete(force=True, v=True)
    except aiodocker.DockerError as err:
        if err.status != HTTPStatus.NOT_FOUND:
            raise


async def delete_volume(docker: aiodocker.Docker, name: str) -> None:
    """Delete a volume, if it's there."""
    try:
        await DockerVolume(docker, name).delete(force=True)
    except aiodocker.DockerError as err:
        if err.status != HTTPStatus.NOT_FOUND:
            raise


async def build_image(
    docker: aiodocker.Docker, files: dict[str, bytes], tag: str
) -> None:
    """Build one of the images of this plugin."""
    context = io.BytesIO(make_archive(files))
    output = await docker.images.build(fileobj=context, encoding="identity", tag=tag)
    for line in output:
        if "error" in line:
            msg = f"Building {tag} failed: {json.dumps(line)}"
            raise RuntimeError(msg)


async def pull_image(docker: aiodocker.Docker, image: str) -> None:
    """Download an image, if it isn't there yet."""
    try:
        await docker.images.inspect(image)
    except aiodocker.DockerError as err:
        if err.status != HTTPStatus.NOT_FOUND:
            raise
    else:
        return

    # Registries have a bad moment every now and then
    for wait in (1, 5):
        try:
            await docker.images.pull(image)
        except aiodocker.DockerError:
            await asyncio.sleep(wait)
        else:
            return
    await docker.images.pull(image)


def split_image(image: str) -> tuple[str, str]:
    """Return the name of an image, and its tag."""
    name, separator, tag = image.rpartition(":")
    # That can also be the port of a registry
    if not separator or "/" in tag:
        return image, "latest"
    return name, tag


async def copy_image(
    source: aiodocker.Docker, target: aiodocker.Docker, image: str
) -> bool:
    """Copy an image to another Docker, and tell if it was there."""
    try:
        await source.images.inspect(image)
    except aiodocker.DockerError:
        return False
    async with source.images.export_image(image) as content:
        await target.images.import_image(content.iter_chunked(1024**2))
    return True


def find_host(docker: aiodocker.Docker) -> str:
    """Return where the ports are published, which is not always here."""
    url = str(docker.docker_host or "")
    if url.startswith(("tcp://", "http://", "https://")):
        return url.partition("://")[2].rpartition(":")[0]
    return "localhost"


class InnerDocker:
    """A Docker that runs in a container, with networks and ports of its own."""

    # For how many seconds to try to reach it
    START_TIMEOUT = 30

    def __init__(
        self, outer: aiodocker.Docker, container: DockerContainer, host: str
    ) -> None:
        """Connect to it."""
        self.docker = aiodocker.Docker(url=f"tcp://{host}:2375")
        self.host = host
        self._outer = outer
        self._container = container
        self._copied: set[str] = set()

    async def wait_until_ready(self) -> bool:
        """Tell if it can be reached, which is not possible on every machine."""

        async def find_outcome() -> str | None:
            """Return how it ended, or nothing as long as it's still starting."""
            try:
                async with asyncio.timeout(2):
                    await self.docker.version()
            except (OSError, aiodocker.DockerError, TimeoutError):
                state = (await self._container.show())["State"]
                return None if state["Running"] else "stopped"
            return "ready"

        return await poll(find_outcome, timeout=self.START_TIMEOUT) == "ready"

    async def copy_image(self, image: str) -> bool:
        """Get an image from the outer Docker, and tell if that has it."""
        if image not in self._copied:
            if not await copy_image(self._outer, self.docker, image):
                return False
            self._copied.add(image)
        return True

    async def close(self) -> None:
        """Remove it, with everything that is in there."""
        await delete_container(self._container)
        await self._outer.close()


async def start_inner_docker(outer: aiodocker.Docker) -> InnerDocker | None:
    """Start a Docker in a container, if this machine can do that."""
    await pull_image(outer, INNER_IMAGE)
    container = await outer.containers.create(
        {
            "Image": INNER_IMAGE,
            "Cmd": ["--host=tcp://0.0.0.0:2375", "--tls=false"],
            "Env": ["DOCKER_TLS_CERTDIR="],
            "HostConfig": {"Privileged": True},
        }
    )
    inner = None
    is_ready = False
    try:
        await container.start()
        network = (await container.show())["NetworkSettings"]
        host = next(iter(network["Networks"].values()))["IPAddress"]
        inner = InnerDocker(outer, container, host)
        is_ready = await inner.wait_until_ready()
    except aiodocker.DockerError:
        # Privileged containers are not allowed everywhere
        pass
    finally:
        # Also if it was interrupted, as nobody else knows this container
        if not is_ready:
            if inner:
                await inner.docker.close()
            await delete_container(container)
    return inner if is_ready else None


async def run_command(
    container: DockerContainer, command: list[str]
) -> tuple[int, str]:
    """Run a command in a container, and return its exit code and output as text."""
    exit_code, output = await run_command_raw(container, command)
    return exit_code, output.decode(errors="replace")


async def run_command_raw(
    container: DockerContainer, command: list[str]
) -> tuple[int, bytes]:
    """Run a command in a container, and return its exit code and exact output."""
    execution = await container.exec(command)
    output = b""
    stream = execution.start(detach=False)
    try:
        while message := await stream.read_out():
            output += message.data
    finally:
        await stream.close()
    result = await execution.inspect()
    return result["ExitCode"], output
