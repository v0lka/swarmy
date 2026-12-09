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

The 16 payload models of the v0.1 taxonomy (all `extra="forbid"`):

| Type | Payload model | Fields |
| --- | --- | --- |
| `TargetSet` | `TargetSetPayload` | `target_id`, `base_url` |
| `ScopeChanged` | `ScopeChangedPayload` | `added: list[ScopeEntry]`, `operator_comment` — the only payload embedding a domain model |
| `EndpointsDiscovered` | `EndpointsDiscoveredPayload` | `endpoints: list[int]`, `out_of_scope_count` |
| `EndpointUpdated` | `EndpointUpdatedPayload` | `endpoint_id` |
| `FindingCandidate` | `FindingCandidatePayload` | `finding_id`, `finding_type`, `endpoint_ref`, `evidence_refs` |
| `FindingVerified` | `FindingVerifiedPayload` | `finding_id`, `severity?`, `reason?` |
| `FindingRejected` | `FindingRejectedPayload` | `finding_id`, `severity?`, `reason?` |
| `AttackTreeUpdated` | `AttackTreeUpdatedPayload` | `tree_id`, `op: "add_node"|"add_edge"`, `node_id?`, `edge_id?` |
| `GuardrailBlocked` | `GuardrailBlockedPayload` | `tool_name`, `rule_id`, `layer: "invariant"|"engine"|"module"|"judge"`, `reason`, `tool_args_digest` |
| `TaskRequested` | `TaskRequestedPayload` | `correlation_id`, `subagent`, `status`, `summary_digest` |
| `TaskCompleted` | `TaskCompletedPayload` | `correlation_id`, `subagent`, `status`, `summary_digest` |
| `SubagentNudged` | `SubagentNudgedPayload` | `correlation_id`, `subagent`, `nudge_digest`, `origin="operator"`, `status="queued"` |
| `OperatorMessage` | `OperatorMessagePayload` | `text_digest` |
| `OperatorDecision` | `OperatorDecisionPayload` | `request_id`, `decision: "approve"|"edit"|"reject"`, `edited_args_digest?` |
| `OutboundSecretWarn` | `OutboundSecretWarnPayload` | `tool_name`, `request_id`, `secret_names`, `locations` |
| `RaceBurstExecuted` | `RaceBurstExecutedPayload` | `n`, `technique: "last-byte"`, `host`, `release_jitter_ms`, `delays_ms`, `statuses`, `evidence_ids` |

The registry is process-global, with a per-load lifecycle (D32): the module
loader calls `EventRegistry.reset()` at the start of every `load()` so a
failed or repeated load cannot leak its module types into later loads
("one load = one taxonomy"):

```python
class EventRegistry:
    @classmethod
    def reset(cls) -> None: ...      # drop module-added types, re-register the 16 built-ins
    @classmethod
    def register(cls, name: str, payload_cls: type[BaseModel]) -> None: ...
    #    duplicates and non-models are errors (module-collision guard)
    @classmethod
    def get(cls, name: str) -> type[BaseModel]: ...
    #    KeyError naming the unknown type and listing what exists
    @classmethod
    def create(cls, name: str, payload_data: Mapping[str, object]) -> BaseModel: ...
```

Ten built-in types only the platform may append — `make_emit_tool` rejects
them for every non-`PLATFORM` source (module, orchestrator), so a
prompt-injected agent can neither forge nor suppress an audit or control
row:

```python
PLATFORM_ONLY_EVENT_TYPES: frozenset[str] = frozenset({
    "TargetSet", "ScopeChanged", "GuardrailBlocked", "TaskRequested",
    "TaskCompleted", "SubagentNudged", "OperatorMessage",
    "OperatorDecision", "OutboundSecretWarn", "RaceBurstExecuted",
})
```

The reader-side decode fallback (deliberately NOT registered — a marker,
not an emittable type):

```python
class UnknownEventPayload(BaseModel):
    original_type: str  # the stored (unregistered) event type name
    raw_payload: str  # the stored payload JSON TEXT, kept raw (D21)
```

## Flow

The emit path (agent-side `emit_event` and platform-side emits share it):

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
convention.

## Invariants

- Every event is appended to the journal before any fan-out; the journal is
  append-only (enforced again by the `events_no_update` /
  `events_no_delete` schema triggers).
- The journal-assigned `id` is monotonic and is the delivery order of the
  bus — every subscriber observes ascending ids.
- Events are created only through `emit_event` (agents) or the platform
  emit contour; `source`/`source_detail` are bound by the factory and
  never accepted from an agent.
- `EventEnvelope.ts` is timezone-aware UTC (naive datetimes are rejected).
- Payloads carry domain ids plus sanitized digests only — no nested domain
  objects, the single documented exception being `ScopeChangedPayload`.
- A module event type collision fails loudly at load time; the registry is
  reset at the start of every module load (D32).
- Platform-only types (`PLATFORM_ONLY_EVENT_TYPES`) are rejected for every
  non-platform source regardless of any manifest grant.
- A subscriber handler exception is isolated — logged under the
  `swarmy.events` logger, delivery to that subscriber and all others
  continues.
- One journal row whose type is unknown to the current process decodes as
  `UnknownEventPayload` instead of raising — it never bricks
  resume/report/TUI reads; corruption of a known type still fails loudly.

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
