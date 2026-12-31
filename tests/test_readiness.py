"""Tests for deciding when an app is ready."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from pytest_homeassistant_app import readiness
from pytest_homeassistant_app.readiness import Problem, Readiness

BROKEN = Problem("Broken", "one")
CLOSED = Problem("Closed", "two", settles_after=20)
SLOW = Problem("Slow", "three", settles_after=60)
HOPELESS = Problem("Error 500", "four", is_final=True)


class Clock:
    """A clock that only moves if the test wants that."""

    now = 100.0

    def wait(self, seconds: float) -> None:
        """Let some time go by."""
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Provide the clock that is used."""
    instance = Clock()
    monkeypatch.setattr(readiness, "time", Mock(monotonic=lambda: instance.now))
    return instance


def test_is_ready_without_problems() -> None:
    """There is no need to wait for anything."""
    assert Readiness(timeout=120).update([])


def test_is_ready_if_a_lasting_error_goes_away(clock: Clock) -> None:
    """It works now, no matter how long that took."""
    state = Readiness(timeout=120)
    state.update([HOPELESS])
    clock.wait(31)
    assert state.update([])
    assert not state.is_hopeless


def test_waits_as_long_as_it_is_broken(clock: Clock) -> None:
    """Some problems never are how an app is meant to be."""
    state = Readiness(timeout=120)
    assert not state.update([CLOSED, BROKEN])
    clock.wait(1000)
    assert not state.update([CLOSED, BROKEN])
    assert state.problem == BROKEN


@pytest.mark.parametrize(
    ("problems", "seconds"), [([CLOSED], 20), ([CLOSED, SLOW], 60)]
)
def test_accepts_what_stays_the_same(
    clock: Clock, problems: list[Problem], seconds: float
) -> None:
    """After a while, a closed port is just what this app does."""
    state = Readiness(timeout=120)
    assert not state.update(problems)
    clock.wait(seconds)
    assert not state.update(problems)
    clock.wait(1)
    assert state.update(problems)


def test_starts_over_if_something_else_breaks(clock: Clock) -> None:
    """The app was still busy, so what it did before that says nothing."""
    state = Readiness(timeout=120)
    state.update([CLOSED])
    clock.wait(30)
    assert not state.update([BROKEN])
    assert not state.update([CLOSED])
    clock.wait(21)
    assert state.update([CLOSED])


def test_starts_over_if_something_changes(clock: Clock) -> None:
    """One part that works now means that the others can still be starting."""
    state = Readiness(timeout=120)
    state.update([CLOSED, SLOW])
    clock.wait(59)
    assert not state.update([CLOSED])
    clock.wait(20)
    assert not state.update([CLOSED])
    clock.wait(1)
    assert state.update([CLOSED])


def test_ignores_other_words_for_the_same(clock: Clock) -> None:
    """There can be something like a time in the message."""
    state = Readiness(timeout=120)
    state.update([CLOSED])
    clock.wait(21)
    assert state.update([Problem("Closed at 12:00", "two", settles_after=20)])


@pytest.mark.parametrize(("timeout", "seconds"), [(120, 30), (600, 150)])
def test_gives_up_on_the_same_error(
    clock: Clock, timeout: float, seconds: float
) -> None:
    """An error that stays does not go away, but a slow app gets more time."""
    state = Readiness(timeout)
    assert not state.is_hopeless
    state.update([HOPELESS])
    clock.wait(seconds)
    assert not state.is_hopeless
    clock.wait(1)
    assert state.is_hopeless
    assert not state.update([HOPELESS])
    # Something else went wrong now, so it's doing something
    state.update([HOPELESS, CLOSED])
    assert not state.is_hopeless
