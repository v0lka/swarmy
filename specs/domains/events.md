# Events

## Purpose

The events domain is the session's audit and reaction backbone: every
occurrence worth recording becomes one typed `EventEnvelope` that is
appended to the append-only journal first and fanned out to subscribers
second — the journal-first property that makes anything the bus delivers
already durable.

## Key Files

- `src/swarmy/events/models.py` — `EventEnvelope`, the 16 payload models of
  the v0.1 taxonomy, `EventRegistry`, `PLATFORM_ONLY_EVENT_TYPES`,
  `UnknownEventPayload`.
- `src/swarmy/events/emit.py` — `make_emit_tool`: the session-bound
  `emit_event` tool factory with the identity binding and the platform-only
  / manifest gates.
- `src/swarmy/events/journal.py` — `JournalWriter` (INSERT-only) and
  `JournalReader` (`tail`/`count`/`range`/`by_correlation`/`by_type`) over
  the `events` table.
- `src/swarmy/events/bus.py` — `EventBus`/`Subscription`: in-memory
  fan-out with one queue per subscriber.
- `src/swarmy/memory/schema.py` — the `events` table DDL and the
  `events_no_update` / `events_no_delete` triggers that enforce
  append-only at the storage level.

## Core Types

```python
class EventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int  # journal PK (assigned by JournalWriter.append, arch §5.4)
    ts: datetime  # UTC, timezone-aware
    type: str  # registry key, e.g. "FindingCandidate"
    source: EventSource
    source_detail: str  # module name / platform component name
    correlation_id: str = ""  # delegation or finding chain id; "" outside chains
    payload: BaseModel

class EventSource(StrEnum):
    PLATFORM = "platform"  # L1 platform components (tools, guardrails, TUI bridges)
    ORCHESTRATOR = "orchestrator"  # the orchestrator itself
    MODULE = "module"  # a subagent module; source_detail = module name
```

The 16 payload models of the v0.1 taxonomy (all `extra="forbid"`; payload
shapes — fields and strictness — live in `src/swarmy/events/models.py` and
are pinned by `tests/unit/events/test_models.py`):
`TargetSet`, `ScopeChanged`, `EndpointsDiscovered`, `EndpointUpdated`,
`FindingCandidate`, `FindingVerified`, `FindingRejected`,
`AttackTreeUpdated`, `GuardrailBlocked`, `TaskRequested`, `TaskCompleted`,
`SubagentNudged`, `OperatorMessage`, `OperatorDecision`,
`OutboundSecretWarn`, `RaceBurstExecuted`. Payloads carry domain ids plus
sanitized digests — no nested domain objects, the single documented
exception being `ScopeChangedPayload` (embeds `ScopeEntry` + the operator
comment).

The registry is process-global, with a per-load lifecycle (D32): the module
loader calls `EventRegistry.reset()` at the start of every `load()` so a
failed or repeated load cannot leak its module types into later loads
("one load = one taxonomy"). `EventRegistry` exposes `reset()`,
`register(name, payload_cls)` (duplicates and non-models are errors — the
module-collision guard), `get(name)` (`KeyError` naming the unknown type
and listing what exists) and `create(name, payload_data)` — enforced by
`tests/unit/events/test_models.py`.

Ten built-in types only the platform may append — `TargetSet`,
`ScopeChanged`, `GuardrailBlocked`, `TaskRequested`, `TaskCompleted`,
`SubagentNudged`, `OperatorMessage`, `OperatorDecision`,
`OutboundSecretWarn`, `RaceBurstExecuted` (`PLATFORM_ONLY_EVENT_TYPES`,
pinned by `tests/unit/events/test_models.py`). `make_emit_tool` rejects
them for every non-`PLATFORM` source (module, orchestrator), so a
prompt-injected agent can neither forge nor suppress an audit or control
row — enforced by `tests/unit/events/test_emit.py`.

The reader-side decode fallback (deliberately NOT registered — a marker,
not an emittable type): a journal row whose type is unknown to the current
process decodes as `UnknownEventPayload` (`original_type` + the raw
payload JSON kept raw, D21) instead of raising — enforced by
`tests/unit/events/test_journal.py`.

## Flow

The emit path (agent-side `emit_event` and platform-side emits share it) —
enforced by `tests/unit/events/test_emit.py` and `test_contour.py`:

```text
emit_event(type, payload)
  ├─ source is not PLATFORM and type in PLATFORM_ONLY_EVENT_TYPES
  │      → ValueError (the primary rule, checked before the allowlist)
  ├─ allowed_types (manifest events) given and type not in it
  │      → ValueError addressed to the agent
  ├─ EventRegistry.create(type, payload)
  │      KeyError (unknown type) / ValidationError (invalid payload)
  │      → ValueError addressed to the agent
  ├─ journal.append(...)        INSERT + COMMIT — the row is durable,
  │                             the SQLite-assigned id is the envelope id
  └─ bus.publish(envelope)      fan-out to every matching subscriber queue
                                → per-subscriber dispatcher tasks (FIFO by id)
```

`JournalWriter.append` takes the row id from the INSERT cursor's
`lastrowid` (per-cursor state — not a follow-up `SELECT
last_insert_rowid()`, which a concurrent INSERT between awaits could
hijack) and commits **before** returning the envelope: the journal-first
order of arch §5.3 is a structural property of this code path, not a
convention — enforced by `tests/unit/events/test_journal.py`.

## Invariants

- Every event is appended to the journal before any fan-out; the journal is
  append-only (enforced again by the `events_no_update` /
  `events_no_delete` schema triggers) — enforced by
  `tests/unit/events/test_journal.py` and `tests/unit/memory/test_schema.py`.
- The journal-assigned `id` is monotonic and is the delivery order of the
  bus — every subscriber observes ascending ids — enforced by
  `tests/unit/events/test_bus.py`.
- Events are created only through `emit_event` (agents) or the platform
  emit contour; `source`/`source_detail` are bound by the factory and
  never accepted from an agent — enforced by
  `tests/unit/events/test_emit.py`.
- `EventEnvelope.ts` is timezone-aware UTC (naive datetimes are rejected) —
  enforced by `tests/unit/events/test_models.py`.
- Payloads carry domain ids plus sanitized digests only — no nested domain
  objects, the single documented exception being `ScopeChangedPayload`.
- A module event type collision fails loudly at load time; the registry is
  reset at the start of every module load (D32) — enforced by
  `tests/unit/events/test_models.py` and `tests/unit/modules/test_loader.py`.
- Platform-only types (`PLATFORM_ONLY_EVENT_TYPES`) are rejected for every
  non-platform source regardless of any manifest grant — enforced by
  `tests/unit/events/test_emit.py`.
- A subscriber handler exception is isolated — logged under the
  `swarmy.events` logger, delivery to that subscriber and all others
  continues — enforced by `tests/unit/events/test_bus.py`.
- One journal row whose type is unknown to the current process decodes as
  `UnknownEventPayload` instead of raising — it never bricks
  resume/report/TUI reads; corruption of a known type still fails loudly —
  enforced by `tests/unit/events/test_journal.py`.

## Configuration

This domain has no dedicated `session.yaml` keys — the envelope shape and
taxonomy are fixed by the registry. Adjacent knobs live elsewhere: the
`policies` section configures *reactions* to events (see the session
runtime), and module `events` lists in `AGENT.md` restrict a module's
emittable types at the tool boundary.

## Extension Points

- A module adds a new event type with three pieces: a payload Pydantic
  class in the module's `tools/event_models.py`, the type name declared in
  the module's `AGENT.md` `events` list, and registration (performed by
  the loader when the module loads). No platform change is required.
- Platform code emits through `make_emit_tool` with
  `source=EventSource.PLATFORM` and a `source_detail` naming the component
  (the session uses `core.session`, `core.hitl`, the HTTP perimeter).
- New read models over the journal go into `JournalReader` (the four
  existing ones are `tail`, `range`, `by_correlation`, `by_type` plus
  `count`).

## Related Specs

- [session/README.md](session/README.md) — the composition root that wires
  journal, bus and emit tools, and journals the operator contours.
- [memory.md](memory.md) — the `events` table, its append-only triggers
  and the single-file storage that hosts the journal.
- [session/runtime.md](session/runtime.md) — the reactive contour:
  policies, notification injection and the `OperatorMessage` delivery
  record.
- [../architecture/data-flow.md](../architecture/data-flow.md) — the
  event emit flow traced through the guardrail and projection layers.
- [../decisions/007-journal-first-event-fan-out.md](../decisions/007-journal-first-event-fan-out.md) — the journal-first
  ordering decision and its rejected alternatives.
- [../decisions/002-single-file-sqlite-session-storage.md](../decisions/002-single-file-sqlite-session-storage.md) — the single file
  that hosts the `events` table.
