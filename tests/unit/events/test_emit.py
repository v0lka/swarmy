"""``emit_event`` factory tests (T1.3.4, arch §5.2).

Acceptance criteria under test: a valid call appends to the journal AND
delivers to subscribers; unknown types and invalid payloads are rejected with
agent-addressable ValueErrors and nothing is appended; ``source`` is bound by
the factory (never taken from the caller); the correlation id comes from the
provider (empty string until the runtime installs the delegation context).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from swarmy.core.database import Database
from swarmy.events import (
    EventBus,
    EventSource,
    JournalReader,
    JournalWriter,
    make_emit_tool,
)
from swarmy.events.models import PLATFORM_ONLY_EVENT_TYPES
from swarmy.memory.schema import MIGRATIONS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    import aiosqlite

    from swarmy.events import EmitEventTool, EventEnvelope


class _Recorder:
    """Subscriber stub collecting envelopes in delivery order."""

    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    async def __call__(self, envelope: EventEnvelope) -> None:
        self.events.append(envelope)


@pytest.fixture
async def emit_env(
    tmp_path: Path,
) -> AsyncIterator[tuple[EmitEventTool, EventBus, JournalReader, _Recorder]]:
    """Real database/journal/bus with a module-bound emit tool and a recorder."""
    db = Database(tmp_path / "memory.sqlite", MIGRATIONS)
    await db.open()
    conn: aiosqlite.Connection = await db.connection("events")
    writer = JournalWriter(conn)
    reader = JournalReader(conn)
    bus = EventBus()
    recorder = _Recorder()
    bus.subscribe(recorder)
    emit = make_emit_tool(
        journal=writer,
        bus=bus,
        source=EventSource.MODULE,
        source_detail="xss-detector",
    )
    yield emit, bus, reader, recorder
    await bus.close()
    await db.close()


_CANDIDATE: dict[str, object] = {
    "finding_id": 1,
    "finding_type": "xss",
    "endpoint_ref": None,
    "evidence_refs": [],
}


async def test_valid_emit_appends_and_delivers(
    emit_env: tuple[EmitEventTool, EventBus, JournalReader, _Recorder],
) -> None:
    """A valid call returns a confirmation; the event is durable and delivered."""
    emit, _bus, reader, recorder = emit_env
    confirmation = await emit("FindingCandidate", _CANDIDATE)
    assert "FindingCandidate" in confirmation
    assert "id=" in confirmation
    journal_tail = await reader.tail(5)
    assert [envelope.type for envelope in journal_tail] == ["FindingCandidate"]
    await asyncio.sleep(0.05)
    assert [envelope.type for envelope in recorder.events] == ["FindingCandidate"]
    envelope = recorder.events[0]
    assert envelope.source is EventSource.MODULE  # bound by the factory, §5.2
    assert envelope.source_detail == "xss-detector"
    assert envelope.correlation_id == ""


async def test_unknown_type_rejected_without_appending(
    emit_env: tuple[EmitEventTool, EventBus, JournalReader, _Recorder],
) -> None:
    """An unregistered type fails loudly; journal and bus stay untouched."""
    emit, _bus, reader, recorder = emit_env
    with pytest.raises(ValueError, match="unknown event type"):
        await emit("NoSuchType", {})
    assert (await reader.tail(5)) == []
    await asyncio.sleep(0.05)
    assert recorder.events == []


async def test_invalid_payload_rejected_without_appending(
    emit_env: tuple[EmitEventTool, EventBus, JournalReader, _Recorder],
) -> None:
    """A payload failing schema validation fails loudly; nothing is stored."""
    emit, _bus, reader, recorder = emit_env
    with pytest.raises(ValueError, match="invalid payload"):
        await emit("FindingCandidate", {"finding_type": "xss"})  # missing finding_id
    assert (await reader.tail(5)) == []
    await asyncio.sleep(0.05)
    assert recorder.events == []


async def test_correlation_provider_feeds_the_envelope(
    tmp_path: Path,
) -> None:
    """The correlation id is taken from the provider (contextvar stand-in)."""
    db = Database(tmp_path / "memory.sqlite", MIGRATIONS)
    await db.open()
    conn = await db.connection("events")
    writer = JournalWriter(conn)
    reader = JournalReader(conn)
    bus = EventBus()
    emit = make_emit_tool(
        journal=writer,
        bus=bus,
        source=EventSource.ORCHESTRATOR,
        source_detail="orchestrator",
        correlation_provider=lambda: "task-42",
    )
    # A module-declarable record type (platform-only audit types are
    # rejected for non-PLATFORM sources — issue 27 of the race review).
    await emit(
        "FindingCandidate",
        {"finding_id": 1, "finding_type": "xss", "endpoint_ref": None, "evidence_refs": []},
    )
    (tail_last,) = await reader.tail(1)
    assert tail_last.correlation_id == "task-42"
    (stored,) = await reader.by_correlation("task-42")
    assert stored.correlation_id == "task-42"
    assert stored.source is EventSource.ORCHESTRATOR
    await bus.close()
    await db.close()


@pytest.mark.parametrize(
    ("source", "allowed"),
    [
        (EventSource.ORCHESTRATOR, None),  # issue 27: the orchestrator tool
        (EventSource.MODULE, None),  # issue 32: a module with no declaration
        (EventSource.MODULE, ["RaceBurstExecuted"]),  # issue 32: a granted allowlist
    ],
    ids=["orchestrator", "module-undeclared", "module-granted"],
)
@pytest.mark.parametrize("event_type", sorted(PLATFORM_ONLY_EVENT_TYPES))
async def test_platform_only_types_rejected_for_non_platform_sources(
    tmp_path: Path,
    source: EventSource,
    allowed: list[str] | None,
    event_type: str,
) -> None:
    """Issues 27/32: no non-platform ``emit_event`` can forge an audit row.

    The platform-only audit types (``RaceBurstExecuted``, the deny/warn
    trail, the operator/HITL rows) promise "platform-emitted, unforgeable":
    a tool call naming one fails with an agent-addressable ``ValueError``
    *before* the registry is consulted — so the payload never validates and
    nothing is appended or delivered. The rejection also holds when the
    allowlist itself names the type (the manifest-driven grant the loader
    now refuses, but the emit side must not rely on it): a grant cannot
    turn a platform-owned row into a module-forgeable one.
    """
    db = Database(tmp_path / "memory.sqlite", MIGRATIONS)
    await db.open()
    conn = await db.connection("events")
    writer = JournalWriter(conn)
    reader = JournalReader(conn)
    bus = EventBus()
    recorder = _Recorder()
    bus.subscribe(recorder)
    emit = make_emit_tool(
        journal=writer,
        bus=bus,
        source=source,
        source_detail="probe",
        allowed_types=allowed,
    )
    try:
        with pytest.raises(ValueError, match="platform-only"):
            # The payload is empty on purpose: the rejection fires before
            # schema validation, so a forged call never gets that far.
            await emit(event_type, {})
        assert (await reader.tail(5)) == []
        await asyncio.sleep(0.05)
        assert recorder.events == []
    finally:
        await bus.close()
        await db.close()


async def test_platform_source_still_emits_platform_only_types(
    tmp_path: Path,
) -> None:
    """The rejection is source-bound: the platform path is unaffected.

    The session wiring (the race-burst adapter, the HITL queue) binds
    ``source=EventSource.PLATFORM`` — those emits must keep working, or the
    audit rows the design *wants* would stop appearing. A
    ``GuardrailBlocked`` deny row is the cheapest platform-only type to
    emit with a valid payload.
    """
    db = Database(tmp_path / "memory.sqlite", MIGRATIONS)
    await db.open()
    conn = await db.connection("events")
    writer = JournalWriter(conn)
    reader = JournalReader(conn)
    bus = EventBus()
    platform_emit = make_emit_tool(
        journal=writer,
        bus=bus,
        source=EventSource.PLATFORM,
        source_detail="http-race",
    )
    try:
        await platform_emit(
            "GuardrailBlocked",
            {
                "tool_name": "http_race",
                "rule_id": "invariant:probe",
                "layer": "invariant",
                "reason": "probe deny",
                "tool_args_digest": "",
            },
        )
        (row,) = await reader.tail(1)
        assert row.type == "GuardrailBlocked"
        assert row.source is EventSource.PLATFORM
        assert row.source_detail == "http-race"
    finally:
        await bus.close()
        await db.close()
