"""Find the app that users have now, in the store that they get it from."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from .config import CONFIG_FILES, AppConfig, AppNotFoundError


async def find_in_store(store: str, slug: str, folder: Path) -> AppConfig:
    """Find an app in a store: a folder, or a Git repository which is put in a folder."""
    if (path := Path(store)).is_dir():
        folder = path
    else:
        process = await asyncio.create_subprocess_exec(
            *("git", "clone", "--quiet", "--depth=1", "--", store, str(folder)),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        if process.returncode:
            msg = f"The store {store} can't be downloaded:\n{output.decode()}"
            raise AppNotFoundError(msg)

    for name in CONFIG_FILES:
        for path in sorted(folder.glob(f"*/{name}")):
            with contextlib.suppress(AppNotFoundError):
                config = AppConfig.find(path.parent, build=False)
                if config.data["slug"] == slug:
                    return config
    msg = f"There is no app with the slug {slug} in {store}"
    raise AppNotFoundError(msg)
