"""Let the Supervisor download images that only exist on this machine."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pytest_homeassistant_app.docker import copy_image, pull_image, split_image
from pytest_homeassistant_app.helpers import poll

if TYPE_CHECKING:
    import aiodocker

IMAGE = "registry:3"
# Where the Docker of the Supervisor finds it. No app is likely to use this port.
PORT = 50005
START_TIMEOUT = 60


class Registry:
    """A registry next to the Supervisor, for images that were just built.

    The Supervisor always downloads images, also those that Docker already has.
    """

    def __init__(self, outside: aiodocker.Docker, inside: aiodocker.Docker) -> None:
        """Use the Docker of this machine, and the one of the Supervisor."""
        self._outside = outside
        self._inside = inside
        self._is_running = False
        # The name in here of each image that was asked for
        self._names: dict[str, str] = {}

    async def publish(self, image: str, tag: str | None = None) -> str:
        """Return a name that the Supervisor can download an image by.

        That is the same name, for an image that this machine doesn't have. Unless it has
        to get another tag.
        """
        wanted = f"{image} {tag}"
        if wanted not in self._names:
            is_local = await copy_image(self._outside, self._inside, image)
            if not is_local and tag:
                await pull_image(self._inside, image)
            is_pushed = is_local or tag
            self._names[wanted] = await self._push(image, tag) if is_pushed else image
        return self._names[wanted]

    async def _push(self, image: str, tag: str | None) -> str:
        """Put an image in the registry, and return its name in there."""
        await self._start()
        name, own_tag = split_image(image)
        tag = tag or own_tag
        name = f"localhost:{PORT}/{name.replace(':', '-')}"
        await self._inside.images.tag(image, name, tag=tag)
        await self._inside.images.push(name, tag=tag)
        return f"{name}:{tag}"

    async def _start(self) -> None:
        """Start the registry, if it doesn't run yet."""
        if self._is_running:
            return
        await pull_image(self._inside, IMAGE)
        address = {"HostIp": "127.0.0.1", "HostPort": str(PORT)}
        container = await self._inside.containers.run(
            {
                "Image": IMAGE,
                "HostConfig": {"PortBindings": {"5000/tcp": [address]}},
            }
        )

        async def is_ready() -> bool:
            logs = await container.log(stdout=True, stderr=True)
            return "listening on" in "".join(logs)

        if not await poll(is_ready, timeout=START_TIMEOUT):
            msg = "The registry for images did not start"
            raise RuntimeError(msg)
        self._is_running = True
