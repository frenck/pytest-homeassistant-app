"""Decide when an app is ready to be used.

There is no single sign for that. An app can answer with an error because it's still
starting, or because that is how it works with these options. Time tells the difference.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

# A closed port can be on purpose. After this many seconds, assume that it is.
SETTLE_SECONDS = 20
# If nothing of the app works, it's a lot more likely that it's still starting.
SETTLE_SECONDS_IF_NOTHING_WORKS = 60
# An app that has nothing to check only has to keep running for this many seconds.
KEEP_RUNNING_SECONDS = 10
# An app that keeps giving the same error won't recover. It gets this part of the time that
# it has to become ready, so an app that is slow gets more.
GIVE_UP_AFTER = 1 / 4


@dataclass(frozen=True)
class Problem:
    """A reason to think that an app is not ready."""

    text: str
    # What it's about. The text can be different each time, like if there is a time in it.
    about: str
    # The app is ready anyway if its problems stay the same for this many seconds
    settles_after: float = math.inf
    # And it will never be ready if this problem stays the same for a while
    is_final: bool = False


class Readiness:
    """Follows the problems of an app, until it's ready."""

    def __init__(self, timeout: float) -> None:
        """Start without knowing anything about the app, and how long it can take."""
        # The problem that it waits for, to tell what is wrong if that takes too long
        self.problem: Problem | None = None
        self._about: set[str] = set()
        self._same_since = 0.0
        self._gives_up_after = timeout * GIVE_UP_AFTER

    def update(self, problems: list[Problem]) -> bool:
        """Tell if the app is ready, now that it has these problems."""
        if not problems:
            self.problem = None
            return True
        self.problem = max(problems, key=lambda problem: problem.settles_after)
        now = time.monotonic()
        # As long as something changes, it's still starting
        if (about := {problem.about for problem in problems}) != self._about:
            self._about, self._same_since = about, now
        return now - self._same_since > self.problem.settles_after

    @property
    def is_hopeless(self) -> bool:
        """Whether it makes no sense to wait any longer."""
        waited = time.monotonic() - self._same_since
        return bool(
            self.problem and self.problem.is_final and waited > self._gives_up_after
        )
