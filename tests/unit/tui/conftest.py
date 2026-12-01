"""Fixtures of the TUI unit tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.helpers import sessions as session_registry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture(autouse=True)
async def close_composed_sessions() -> AsyncIterator[None]:
    """Close every session composed during the test — on the failure path too.

    ``make_session`` (the harness) registers its sessions in
    :mod:`tests.helpers.sessions`; a test that fails mid-way never reaches its
    own ``await session.close()``, and a leaked session's non-daemon aiosqlite
    threads are what kept the interpreter alive at exit.
    """
    yield
    await session_registry.close_all()
