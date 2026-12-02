"""``wait_until``: the polling primitive of the TUI suites (no fixed sleeps as waits)."""

from __future__ import annotations

import pytest
from tests.helpers.textual import DEFAULT_TIMEOUT, wait_until
from textual.app import App

pytestmark = pytest.mark.unit


class _Host(App[None]):
    """A bare app: the wait only needs a running harness."""


async def test_an_already_met_condition_costs_no_poll() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        calls = 0

        def condition() -> bool:
            nonlocal calls
            calls += 1
            return True

        await wait_until(pilot, condition)
        assert calls == 1  # checked once, before any pause


async def test_the_app_runs_until_the_condition_holds() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        polls = 0

        def condition() -> bool:
            nonlocal polls
            polls += 1
            return polls >= 3

        await wait_until(pilot, condition)
        assert polls == 3  # re-checked after each harness pause, no fixed sleep


async def test_async_conditions_are_awaited_and_combined_with_and() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        state = {"journaled": False}
        polls = 0

        def ui_is_ready() -> bool:
            # the UI leads; the journal write lands one poll later
            nonlocal polls
            polls += 1
            state["journaled"] = polls >= 2
            return True

        async def journal_has_it() -> bool:
            return state["journaled"]

        await wait_until(pilot, ui_is_ready, journal_has_it)
        assert polls == 2  # the AND waited for the slower (async) half


async def test_a_condition_that_never_arrives_fails_loudly_with_its_name() -> None:
    app = _Host()
    async with app.run_test() as pilot:
        with pytest.raises(
            AssertionError, match=r"the step completed did not happen within 0\.1 s"
        ):
            await wait_until(pilot, lambda: False, timeout=0.1, what="the step completed")


async def test_the_default_ceiling_is_far_below_the_hang_guard() -> None:
    assert 1.0 < DEFAULT_TIMEOUT < 120.0
