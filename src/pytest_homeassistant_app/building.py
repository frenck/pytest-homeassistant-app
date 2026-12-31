"""Build an app from its folder, like the Supervisor does that."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import probatio as pb
import yaml

from .config import ARCHITECTURE, AppConfig

if TYPE_CHECKING:
    from pathlib import Path

# Where a Dockerfile lets others choose the image to start from, and where it uses that
BASE = re.compile(r"^ARG BUILD_FROM\b", re.MULTILINE)
USES_BASE = re.compile(r"\$BUILD_FROM\b|\$\{BUILD_FROM(?::-[^}]*)?\}")

# An old way to choose what to build with. It still works, but it's better to have all of
# this in the Dockerfile.
BUILD_FILES = ("build.yaml", "build.yml", "build.json")
# What the Supervisor uses for an app that has such a file without a base image in it
DEFAULT_BASE = "ghcr.io/home-assistant/base:latest"

IMAGE = pb.Match(r"^([a-zA-Z\-\.:\d{}]+/)*?([\-\w{}]+)/([\-\w{}]+)(:[\.\-\w{}]+)?$")
ARCHITECTURES = pb.In(["aarch64", "amd64", "armhf", "armv7", "i386"])
BUILD = pb.Schema(
    {
        pb.Optional("args"): pb.Schema({str: str}),
        pb.Optional("build_from"): pb.Any(IMAGE, pb.Schema({ARCHITECTURES: IMAGE})),
        pb.Optional("labels"): pb.Schema({str: str}),
        pb.Optional("squash"): pb.Boolean(),
    },
    extra=pb.REMOVE_EXTRA,
)

# What the image tells about the app, where a quote would be a problem
ABOUT = ("description", "name")


class BuildError(Exception):
    """An app can't be built. The message is what Docker said about that."""


@dataclass(frozen=True)
class Build:
    """How to build an app."""

    dockerfile: Path
    arguments: dict[str, str]
    labels: dict[str, str]


def describe_build(config: AppConfig, base: str | None = None) -> Build:
    """Return how the Supervisor builds an app, which can be with another base image."""
    data = config.cleaned
    version = data.get("version") or "dev"
    chosen = _read_build_file(config.folder)
    build_from = base
    if chosen is not None and not base:
        build_from = chosen.get("build_from") or DEFAULT_BASE
        if isinstance(build_from, dict):
            if ARCHITECTURE not in build_from:
                msg = f"The build.yaml has no image for {ARCHITECTURE}"
                raise BuildError(msg)
            build_from = build_from[ARCHITECTURE]
    chosen = chosen or {}
    about = {name: data.get(name, "").replace("'", "") for name in ABOUT}
    about["url"] = data.get("url", "")
    return Build(
        dockerfile=config.dockerfile,
        arguments={
            "BUILD_ARCH": ARCHITECTURE,
            "BUILD_VERSION": version,
            **chosen.get("args", {}),
            **({"BUILD_FROM": build_from} if build_from else {}),
        },
        labels={
            "io.hass.arch": ARCHITECTURE,
            "io.hass.type": "app",
            "io.hass.version": version,
            **chosen.get("labels", {}),
            # Without these, the image keeps those of its Dockerfile
            **{f"io.hass.{name}": text for name, text in about.items() if text},
        },
    )


def replace_base(dockerfile: bytes, base: str) -> bytes:
    """Return a Dockerfile that always starts from this image."""
    return USES_BASE.sub(lambda _: base, dockerfile.decode()).encode()


def _read_build_file(folder: Path) -> dict[str, Any] | None:
    """Return what is in the file with how to build an app, if there is one."""
    path = next(
        (folder / name for name in BUILD_FILES if (folder / name).exists()), None
    )
    if not path:
        return None
    try:
        chosen: dict[str, Any] = BUILD(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (pb.Invalid, yaml.YAMLError):
        # The Supervisor only warns about it, and continues without
        return {}
    return chosen


async def build_app(folder: Path, build: Build, tag: str) -> None:
    """Build an app from its folder.

    This uses the command, as BuildKit is not available through the API of Docker.
    """
    process = await asyncio.create_subprocess_exec(
        "docker",
        "build",
        f"--file={build.dockerfile}",
        *(f"--build-arg={name}={value}" for name, value in build.arguments.items()),
        *(f"--label={name}={value}" for name, value in build.labels.items()),
        f"--tag={tag}",
        str(folder),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    if process.returncode:
        raise BuildError(output.decode())
