"""Show the logs of an app in the report of a test that failed."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import TYPE_CHECKING

import pytest

from .browser import take_screenshots

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from playwright.async_api import Page

    from .app import App
    from .supervisor import Supervisor


# For how many seconds to try to get a log, as there can be something wrong with Docker
COLLECT_TIMEOUT = 10


class UsedByTest:
    """What a test uses, that is of interest if it fails."""

    def __init__(self, supervisor: Supervisor, folder: Path) -> None:
        """Start without any apps, in the event loop that they will run in."""
        # The one that the test has started, which is removed after it
        self.own_app: App | None = None
        self.shared_app: App | None = None
        # What it opened in a browser
        self.pages: list[Page] = []
        # Where to put pictures of that, and other files
        self._folder = folder
        # Titles and texts for the report
        self.sections: list[tuple[str, str]] = []
        self._loop = asyncio.get_running_loop()
        self._supervisor = supervisor

    async def collect(self) -> None:
        """Get the logs and screenshots. This has to be before the apps are removed."""
        self.sections = []
        for app in filter(None, (self.own_app, self.shared_app)):
            # These are here already, so they don't depend on what goes wrong now
            self.sections += [
                (f"Log of the app, until start {number}", log)
                for number, log in enumerate(app.earlier_logs, 2)
            ]
            await self._collect_from("Log of the app", partial(_find_log, app))
            await self._collect_from("Errors of the app", partial(self._save, app))
        await self._collect_from("Log of the Supervisor", self._find_other_logs)
        await self._collect_from("Screenshots", self._take_screenshots)

    async def _collect_from(
        self, title: str, find: Callable[[], Awaitable[list[tuple[str, str]]]]
    ) -> None:
        """Add sections, or why that is not possible.

        The test has failed already, and that is what has to be in the report. So
        something that fails or hangs here must not get in the way.
        """
        try:
            async with asyncio.timeout(COLLECT_TIMEOUT):
                self.sections += await find()
        except Exception as err:  # noqa: BLE001
            reason = str(err) or type(err).__name__
            self.sections.append((title, f"Not available: {reason}"))

    async def _find_other_logs(self) -> list[tuple[str, str]]:
        """Return the logs of everything around the app."""
        return list((await self._supervisor.logs()).items())

    async def _take_screenshots(self) -> list[tuple[str, str]]:
        """Return where the pictures of all open pages are."""
        return await take_screenshots(self.pages, self._folder)

    async def _save(self, app: App) -> list[tuple[str, str]]:
        """Save what the app answered with a server error, and return where that is."""
        sections = []
        for number, response in enumerate(app.errors.values(), 1):
            path = self._folder / f"error-{number}.txt"
            path.write_bytes(response.body)
            sections.append((f"Error {response.status} of {response.url}", str(path)))
        return sections

    def collect_now(self) -> None:
        """Do the same from a hook of pytest, which is not async."""
        self._loop.run_until_complete(self.collect())


async def _find_log(app: App) -> list[tuple[str, str]]:
    """Return the log of an app."""
    return [("Log of the app", await app.logs())]


USED_BY_TEST = pytest.StashKey[UsedByTest]()
