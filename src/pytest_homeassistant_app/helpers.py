"""Helpers for things many tests need."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .http import Client
    from .supervisor import Supervisor


# How long to wait the first time before asking again
FIRST_INTERVAL = 0.05


async def poll[ResultT](
    condition: Callable[[], Awaitable[ResultT]],
    *,
    timeout: float,
    interval: float = 0.2,
) -> ResultT | None:
    """Ask for a condition until it's true, and return what it gave.

    It asks more often at first, as most things don't take long, and then after each
    `interval`. Returns `None` if that takes too long, also if the condition itself never
    returns. The plugin uses this for its own parts, as these should raise an exception.
    Tests use `wait_until`.
    """
    pause = min(FIRST_INTERVAL, interval)
    clock = asyncio.get_running_loop().time
    end = clock() + timeout
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            while not (result := await condition()):
                # The deadline can only interrupt something that really waits. So without
                # this, a condition that never does that would go on forever.
                if clock() > end:
                    return None
                await asyncio.sleep(pause)
                pause = min(pause * 1.5, interval)
            return result
    except TimeoutError:
        # It can also be something in the condition that took too long
        if not deadline.expired():
            raise
        return None


async def run_all(*steps: Callable[[], Awaitable[object]]) -> None:
    """Run all steps in this order, also if one fails. Then raise what went wrong first.

    This is for cleaning up, as one thing that fails should not leave the rest behind. Nor
    should someone who stops the tests, which is why that has to wait as well.
    """
    errors: list[BaseException] = []
    for step in steps:
        try:
            await step()
        except BaseException as err:  # noqa: BLE001
            errors.append(err)
    # Being stopped is more important than anything that failed
    errors.sort(key=lambda err: isinstance(err, Exception))
    if errors:
        raise errors[0]


async def wait_until[ResultT](
    condition: Callable[[], Awaitable[ResultT]],
    what: str | Callable[[], str],
    *,
    timeout: float = 60,
    interval: float = 0.2,
) -> ResultT:
    """Wait until a condition is true, and return what it gave.

    The test fails if that takes too long. The message starts with `what`, so
    describe what went wrong, like "The scan did not finish". It can be a function
    if the message is only known by then.
    """
    result = await poll(condition, timeout=timeout, interval=interval)
    if not result:
        message = what if isinstance(what, str) else what()
        pytest.fail(f"{message} within {timeout:g} seconds", pytrace=False)
    return result


async def check_login(
    supervisor: Supervisor,
    client: Client,
    path: str = "/",
    *,
    username: str = "someone",
    password: str = "correct horse",  # noqa: S107
) -> None:
    """Check that an app only lets in the users of Home Assistant.

    It tries without a login, with a wrong password, and with the right one.
    """
    await supervisor.add_user(username, password)

    response = await client.get(path)
    if response.status != 401:
        pytest.fail(f"Without a login, {response.url} gave {response.status}")

    response = await client.get(path, auth=(username, f"not {password}"))
    if response.status != 401:
        pytest.fail(f"With a wrong password, {response.url} gave {response.status}")

    response = await client.get(path, auth=(username, password))
    if not response.ok:
        pytest.fail(f"With the right login, {response.url} gave {response.status}")
