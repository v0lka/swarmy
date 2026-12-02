"""Textual-harness waits: the polling primitive the TUI suites use instead of sleeps.

``Pilot.pause(seconds)`` in Textual is a plain ``asyncio.sleep(seconds)``: it lets
wall-clock time pass and nothing else. A fixed sleep standing in for "the background
step has finished by now" races the runner's speed — it wins on a developer laptop
and loses on a loaded CI box (a model step that takes well under 0.3 s locally
outlasted the 0.6 s a test slept for, on a Windows runner). ``wait_until`` polls the
condition on the harness's own idle wait instead (``pilot.pause()`` with no delay:
it drains the pending messages of every widget, then returns once the process stops
working) and fails loudly — the predicate in the message — when the condition never
arrives, instead of stalling the suite for the hang guard to kill it.

Fixed sleeps keep one legitimate use: letting time pass *is* the thing under test
(an animation frame, an elapsed-time display). Every other ``pause(seconds)`` before
an assertion on background work is a latent CI flake (arch §15.1).
"""

from __future__ import annotations

import asyncio
import inspect
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from textual.pilot import Pilot

    #: A wait condition: a plain check of app state, or an ``async`` function (a
    #: journal read goes through ``session.reader``, an ``async`` API).
    Predicate = Callable[[], bool | Awaitable[bool]]

#: Wall-clock ceiling of one wait. Generous for a slow runner (a step, a decision
#: and the journal write behind it), far below the 120 s hang guard — a condition
#: that never arrives fails here, with its name, not there.
DEFAULT_TIMEOUT = 10.0


async def _holds(conditions: tuple[Predicate, ...]) -> bool:
    """Whether every condition holds (short-circuiting on the first that does not)."""
    for condition in conditions:
        outcome = condition()
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if not outcome:
            return False
    return True


async def wait_until(
    pilot: Pilot,
    predicate: Predicate,
    *more: Predicate,
    timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 - plain deadline by design, see the docstring
    what: str = "condition",
) -> None:
    """Let the app run until ``predicate`` and every predicate in ``more`` hold.

    Args:
        pilot: the harness pilot of the running app.
        predicate: the condition — a plain check of app state, or an ``async``
            function (journal reads go through ``session.reader``, an ``async`` API).
        more: further conditions, all of which must hold (AND).
        timeout: wall-clock ceiling in seconds (10 by default); a condition that
            never arrives raises ``AssertionError`` naming ``what``.
        what: a few words for that message ("the step completed").

    Each poll is ``pilot.pause()``: the harness drains the pending widget messages
    and returns once the process is idle (about 20 ms when nothing happens, up to
    a second while a step keeps the loop busy), so a met condition costs nothing
    and a pending one is re-checked as soon as the app has caught up.

    The ceiling is a plain deadline rather than ``asyncio.timeout`` on purpose:
    nothing the predicate awaits is cancelled at expiry, and an error raised by a
    predicate surfaces as itself, not as "the condition did not arrive".
    """
    conditions = (predicate, *more)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not await _holds(conditions):
        if loop.time() >= deadline:
            raise AssertionError(f"{what} did not happen within {timeout:g} s")
        await pilot.pause()
