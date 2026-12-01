"""Per-test registry of composed sessions, closed by the TUI conftest fixture.

``tests/unit/tui/conftest.py`` closes everything registered here after each
test, on every exit path: a failing assertion used to skip a test's trailing
``await session.close()``, and the leaked session's non-daemon aiosqlite
threads kept the interpreter alive at exit (the intermittent unit-suite
hang). Tests keep their explicit ``close()`` — it is idempotent; the registry
is the failure-path safety net.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from swarmy.core.session import Session

_opened: list[Session] = []


def track(session: Session) -> Session:
    """Register a composed session for the end-of-test close; returns it unchanged."""
    _opened.append(session)
    return session


async def close_all() -> None:
    """Close every registered session (idempotent per session) and forget them."""
    while _opened:
        await _opened.pop().close()
