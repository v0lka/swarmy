# Nudges

## Purpose

The operator's steering of a **running** delegation: a mid-flight instruction that reaches the subagent's model context at its next model call, without waiting for the orchestrator's next step. Three in-memory pieces (delegation registry, session inbox, L0 injection hook) carry the nudge; the journal `SubagentNudged` event is the audit trail.

## Key Files

- `src/swarmy/core/nudges.py` — `DelegationRegistry`, `DelegationRecord`, `NudgeInbox`, `NudgeMiddleware`, the nudge prefixes, `format_undelivered_nudges`.
- `src/swarmy/core/session.py` — `Session.nudge_subagent` (the operator contour: check → journal → put).
- `src/swarmy/core/runtime.py` — `CorrelationMiddleware`: the delegation ledger maintenance (`start`/`complete`), the exit drain, the undelivered notice on the `task()` result and the `TaskCompleted` digest.
- `src/swarmy/tools/projector.py` — the trusted-operator-stream projection (D25) applied to the nudge text.

## Core Types

```python
NUDGE_PREFIX: Final[str] = "[operator nudge]"
UNDELIVERED_NUDGE_PREFIX: Final[str] = "[undelivered operator nudge]"

class DelegationRecord(BaseModel):     # one live or finished task() delegation
    tool_call_id: str                  # registry key (the L0 task call id)
    correlation_id: str                # the operator's nudge key ("task-<hex12>")
    subagent: str
    description: str                   # projected delegation description
    seq: int                           # 1-based ordinal within the subagent
    status: Literal["running", "completed", "failed"]
    started_at: datetime               # UTC
    finished_at: datetime | None = None
    # label = "<subagent> #<seq>"; is_running = status == "running"

class DelegationRegistry:              # in-memory ledger
    lifecycle_lock: asyncio.Lock       # serializes a nudge's check → journal
                                       # → put against the delegation's exit
                                       # drain + complete
    def start(tool_call_id, correlation_id, subagent, description) -> DelegationRecord
    def get(correlation_id) -> DelegationRecord | None
    def get_by_tool_call(tool_call_id) -> DelegationRecord | None
    def complete(correlation_id, outcome) -> DelegationRecord | None   # None = unknown

class NudgeInbox:                       # session-global, keyed by correlation_id
    def put(correlation_id, text) -> None       # text already projected
    def drain(correlation_id) -> list[str]      # atomic pop of the whole queue
    def pending(correlation_id) -> tuple[str, ...]

class NudgeMiddleware(AgentMiddleware):  # on every subagent (module + generalist)
    async def abefore_model(state, runtime) -> dict | None
```

## Flow

```
operator nudges a running delegation (TUI/chat contour → Session.nudge_subagent)
  ├─ async with registry.lifecycle_lock:        # the critical section
  │    ├─ record = registry.get(correlation_id)
  │    │    None → ValueError ("unknown delegation …: running delegations: …")
  │    │    not is_running → ValueError ("delegation <label> already
  │    │      finished with status …")           # fail-closed BEFORE anything
  │    │      is journaled or queued — a nudge never lands in a dead inbox
  │    ├─ projected = projector.project(text, mark_untrusted=False)
  │    │    trusted operator stream (D25): masking/budget/normalization run,
  │    │    the §6.8 untrusted wrapper does not
  │    ├─ journal SubagentNudged{correlation_id, subagent,
  │    │      nudge_digest=projected, origin="operator", status="queued"}
  │    │      — journal-first: appended before the inbox put
  │    └─ inbox.put(correlation_id, projected)
  └─ runtime.enqueue_notification("Operator nudged <label>: <projected>")
       — the orchestrator is told through the notification queue

delivery: NudgeMiddleware.abefore_model (before every subagent model call)
  ├─ correlation_id = current_correlation_id()   # contextvar set by the
  │                                               # correlation middleware and
  │                                               # inherited by the subagent graph
  ├─ nudges = inbox.drain(correlation_id)        # atomic
  └─ {"messages": [HumanMessage("[operator nudge] <text>"), …]} — exactly one
       message per drained nudge; None (no state update) without a delegation
       context or without pending nudges

exit: CorrelationMiddleware around the awaited task()
  ├─ entry: registry.start(tool_call_id, correlation_id, …) BEFORE the
  │    TaskRequested emit — the operator can nudge from that moment. A HITL
  │    resume re-enters through the same tool_call_id: the replay is the
  │    SAME delegation (running record returned unchanged — same correlation
  │    id, same ordinal; queued nudges stay addressed to the inbox the
  │    resumed subagent drains)
  ├─ GraphInterrupt → re-raised: a paused delegation keeps its running
  │    status and its queued nudges for the resume
  └─ _finish_delegation(correlation_id, outcome) — under the same lifecycle
       lock: drain the inbox, complete the ledger record. Drained texts →
       format_undelivered_nudges → the "[undelivered operator nudge]" notice
       heads the text of the task() ToolMessage the orchestrator model reads
       AND the TaskCompleted summary digest (both the completed and the
       failed path — leading, not trailing, because the §6.8 budgets cut
       the tail of long results and a trailing notice would read as
       delivered); the orchestrator is told to relay the steering in a
       follow-up delegation
```

The lock is the race guarantee: a nudge being placed (check → journal → put, under the lock) either lands before the exit drain and is named undelivered, or finds the record finished and is refused — never orphaned in a finished delegation's inbox.

## Invariants

- A nudge may never land in a dead inbox: an unknown or already finished delegation raises `ValueError` **before** anything is journaled or queued.
- Journal-first: the `SubagentNudged` event is appended before the text enters the inbox — the audit trail never depends on the in-memory mailbox.
- The check, the journal append and the inbox put are one critical section (the registry's `lifecycle_lock`), the same lock the delegation exit takes around its drain + complete: a delegation cannot finish in between.
- A journaled nudge is always either delivered (drained by the subagent's next model call) or reported undelivered with the delegation result — never silently dropped.
- The inbox is **not a storage engine** (arch §2.2): it only carries the projected text between the operator action and the next model call; `drain` pops the whole queue atomically.
- There is no `nudge_subagent` tool: the nudge path is an operator contour only (the TUI/chat seam); the model cannot nudge.
- Nudge text is a trusted operator stream (D25): projected with masking/budget/normalization but without the untrusted wrapper; the journal digest and the injected `HumanMessage` carry that projection.
- The injected messages carry the `[operator nudge]` prefix — the model can tell an operator nudge apart from the delegation description and from tool output.
- A delegation paused at a HITL gate stays `running`; the L0 replay through the same tool call id is the same delegation (idempotent `start`, ordinal does not advance).
- The injection hook is async-only (`abefore_model`); swarmy agents run asynchronously.

## Configuration

None — the nudge path has no configuration surface. Its constants are the two message prefixes; the §6.8 budgets applied to the text come from the session projector's defaults.

## Extension Points

None by design: the path is fixed (operator contour → journal → inbox → `abefore_model` injection → undelivered notice). New operator-facing entry points (chat commands, TUI widgets) call `Session.nudge_subagent`; nothing else may write to the inbox.

## Related Specs

- [session/runtime.md](session/runtime.md) — the correlation middleware that owns the ledger and the exit drain.
- [events.md](events.md) — the `SubagentNudged` / `TaskRequested` / `TaskCompleted` payloads.
- [guardrails/hitl.md](guardrails/hitl.md) — the interrupt/resume path whose replays the registry treats as one delegation.
- [context-projection.md](context-projection.md) — the trusted operator stream (D25) projection.
- [modules/README.md](modules/README.md) — where the `NudgeMiddleware` is installed on every assembled subagent.
