"""Tests for the helpers."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from pytest_homeassistant_app import Response, check_login, wait_until
from pytest_homeassistant_app.__main__ import main
from pytest_homeassistant_app.helpers import poll, run_all


async def test_waits_until_a_condition_is_true() -> None:
    """The result of the condition is returned, once there is one."""
    condition = AsyncMock(side_effect=[None, [], "Yes"])
    assert await wait_until(condition, "It did not work", interval=0) == "Yes"
    assert condition.await_count == 3


async def test_asks_more_often_at_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most things are there soon, and the others are not worth being busy for."""
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    await poll(AsyncMock(side_effect=[None] * 8 + [1]), timeout=60, interval=0.5)
    waited = [call.args[0] for call in sleep.await_args_list]
    assert waited[0] < 0.1
    assert waited[-1] == 0.5
    assert waited == sorted(waited)


@pytest.mark.parametrize("what", ["It did not work", lambda: "It did not work"])
async def test_does_not_wait_forever(what: Any) -> None:
    """The test fails with what did not happen."""
    with pytest.raises(pytest.fail.Exception, match=r"It did not work within 0\.01"):
        await wait_until(AsyncMock(return_value=False), what, timeout=0.01, interval=0)


@pytest.mark.parametrize(
    ("statuses", "message"),
    [
        ([401, 401, 200], None),
        ([200, 401, 200], "Without a login, / gave 200"),
        ([401, 200, 200], "With a wrong password, / gave 200"),
        ([401, 401, 401], "With the right login, / gave 401"),
    ],
)
async def test_checks_the_login(statuses: list[int], message: str | None) -> None:
    """Only the right login may work."""
    supervisor = AsyncMock()
    client = AsyncMock()
    client.get.side_effect = [
        Response(status=status, url="/", headers=Mock(), body=b"")
        for status in statuses
    ]
    if message:
        with pytest.raises(pytest.fail.Exception, match=message):
            await check_login(supervisor, client)
    else:
        await check_login(supervisor, client)
    supervisor.add_user.assert_awaited_once()


def test_prints_the_guide(capsys: pytest.CaptureFixture[str]) -> None:
    """The guide comes with the package."""
    main()
    assert capsys.readouterr().out.startswith("# ")


async def test_stops_a_condition_that_hangs() -> None:
    """The time limit is also for the condition itself."""
    assert await poll(asyncio.Event().wait, timeout=0.01) is None


async def test_stops_if_nothing_really_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without that, this would use up all memory of the machine."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert await poll(AsyncMock(return_value=False), timeout=0.01) is None


async def test_passes_on_other_timeouts() -> None:
    """Something in the condition that took too long is a problem of its own."""
    with pytest.raises(TimeoutError, match="Mine"):
        await poll(AsyncMock(side_effect=TimeoutError("Mine")), timeout=5)


async def test_runs_all_steps() -> None:
    """One that fails does not stop the others, and the first error is raised."""
    last = AsyncMock()
    with pytest.raises(ValueError, match="One"):
        await run_all(
            AsyncMock(side_effect=ValueError("One")),
            AsyncMock(side_effect=ValueError("Two")),
            last,
        )
    last.assert_awaited_once()


async def test_runs_all_steps_if_it_is_stopped() -> None:
    """Someone who stops the tests should not find containers that are left."""
    steps = [
        AsyncMock(side_effect=ValueError("First")),
        AsyncMock(side_effect=asyncio.CancelledError),
        AsyncMock(),
    ]
    with pytest.raises(asyncio.CancelledError):
        await run_all(*steps)
    assert [step.await_count for step in steps] == [1, 1, 1]
