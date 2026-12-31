"""Tests for the registry that the real Supervisor gets local images from."""

from __future__ import annotations

from unittest.mock import AsyncMock

import aiodocker
import pytest

from pytest_homeassistant_app.real import registry
from pytest_homeassistant_app.real.registry import Registry


@pytest.fixture
def copy_image(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Provide a machine that has every image."""
    copy = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "copy_image", copy)
    return copy


@pytest.fixture
def inside() -> AsyncMock:
    """Provide the Docker of the Supervisor, that can run a registry."""
    docker = AsyncMock()
    docker.containers.run.return_value.log.return_value = ["listening on :5000"]
    return docker


async def test_publishes_local_images(copy_image: AsyncMock, inside: AsyncMock) -> None:
    """They get another name, and the registry starts only once."""
    images = Registry(AsyncMock(), inside)
    for _ in range(2):
        name = await images.publish("localhost:5000/example:1")
        assert name == "localhost:50005/localhost-5000/example:1"
    assert await images.publish("other") == "localhost:50005/other:latest"

    assert copy_image.await_count == 2
    assert inside.images.push.await_count == 2
    inside.containers.run.assert_awaited_once()


async def test_leaves_other_images_alone(
    copy_image: AsyncMock, inside: AsyncMock
) -> None:
    """The Supervisor can download these itself."""
    copy_image.return_value = False
    assert await Registry(AsyncMock(), inside).publish("example:1") == "example:1"
    inside.containers.run.assert_not_awaited()


@pytest.mark.usefixtures("copy_image")
async def test_does_not_wait_forever(
    inside: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It's reported if the registry doesn't start."""
    inside.containers.run.return_value.log.return_value = ["No memory"]
    monkeypatch.setattr(registry, "START_TIMEOUT", 0)
    with pytest.raises(RuntimeError, match="registry for images did not start"):
        await Registry(AsyncMock(), inside).publish("example")


async def test_gives_an_image_another_tag(
    copy_image: AsyncMock, inside: AsyncMock
) -> None:
    """The Supervisor only updates to another version, also if that is the same image."""
    images = Registry(AsyncMock(), inside)
    assert await images.publish("one:1") == "localhost:50005/one:1"
    assert await images.publish("one:1", "2") == "localhost:50005/one:2"
    inside.images.pull.assert_not_awaited()

    # One that this machine doesn't have is downloaded for that
    copy_image.return_value = False
    inside.images.inspect.side_effect = aiodocker.DockerError(404, "No such image")
    assert await images.publish("two:1", "2") == "localhost:50005/two:2"
    inside.images.pull.assert_awaited_once_with("two:1")
