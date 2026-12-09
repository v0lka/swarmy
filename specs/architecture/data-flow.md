# Data Flow

## Context

This document traces the six canonical flows through the system: starting a
session, the lifecycle of one subagent HTTP request, emitting an event, the HITL
interrupt/resume cycle, delivering an operator nudge, and resuming a session
after a restart. Every flow below was verified against the current code
(`src/swarmy/cli.py`, `src/swarmy/core/session.py`, `src/swarmy/core/runtime.py`,
`src/swarmy/tools/http/client.py`, `src/swarmy/events/emit.py`,
`src/swarmy/core/hitl.py`, `src/swarmy/core/nudges.py`); section references like
"arch §13.1" point at `docs/development/architecture.md`, the historical design
canon these flows implement.

## Session Start (fresh)

`python -m swarmy` → `cli.main` → one of three dispatch paths; the no-argument
launch opens the start screen. The full path to the first LLM call:

```
swarmy ─► cli.main (argparse; L0/Textual still unimported)
  │
  ├─ no config ─► _welcome ─► SwarmyHome start screen ─► chosen config path
  │                (terminal required; exit 2 without one)
  ├─ --resume DIR ─► _launch_resume (see "Session Resume")
  └─ config path ─► _open_config
                       │
                       ▼
        SessionConfig.load (fail-fast: every config problem in one report)
        _resolve_opening_goal (goal file problems surface here, too)
        load_secrets (secrets.yaml beside the config, if present)
                       │
                       ▼
        _launch_fresh ─► Session.open ─► Session._compose (11 steps, below)
                       │   └─ _write_snapshot: session.yaml audit snapshot
                       │   └─ on SessionExistsError + terminal: existing-session
                       │      dialog (continue = resume path / start anew =
                       │      old folder renamed to a timestamped sibling)
                       ▼
        _persist_secrets (secrets.yaml copied into the folder, mode 600)
                       │
                       ▼
        _run_console ─► SwarmyTui(session, opening_goal?) ─► on_mount
                       │
                       ▼
        SessionView.send_operator_message (opening_goal, or operator-typed text)
          └─ runtime.deliver_operator_message:
               project (mask/budget/normalize, trusted stream, D25)
               ─► journal OperatorMessage ──► queue for next step boundary
                       │
                       ▼
        TUI worker ─► runtime.run_step
          ├─ drain queued injections + the operator message into HumanMessages
          ├─ invoke the L0 graph under the single-writer lock (checkpointer on)
          └─ after the step: poll checkpointed interrupts into the approval queue
                       │
                       ▼
        FIRST LLM CALL (orchestrator model; subagents only via L0 task())
```

Start failures are one aggregated report, exit code 2, no UI
(`_start_error_types`: `SessionError`, `ModuleLoadError`, `SecretsConfigError`,
`ToolRegistryError`, `DatabaseSchemaError`). The console seeds no first chat
message (D15): without an opening goal the mission waits for the operator's
first composer message.

### The 11 composition steps (`Session._compose`, shared by open and resume)

1. `Database` — opens `memory.sqlite` (WAL) and applies `MIGRATIONS`; resume
   skips already-applied versions.
2. `JournalWriter` + `JournalReader` (on the `events` connection), `EventBus`,
   `ScopeRegistry(config.scope)`, `ResourceLimiter(config.limits)`,
   `ToolRegistry`.
3. `Fts5SearchIndex` (search connection), `MemoryStore`, `ContextProjector`
   (config budgets + secret values), and the platform `emit_event` tool.
   3b. Scope contours re-wired: persisted out-of-scope flags re-mark the
   registry (open **and** resume), before any agent can run.
   3c. `DelegationRegistry` + `NudgeInbox` — session-global, in-memory; the
   journal carries the audit trail.
4. LLM judge + `ApprovalQueue` (its digest sanitizer projects with
   `mark_untrusted=False` — the digest never reaches a model), then persisted
   judge gates replayed fail-fast.
5. HTTP perimeter: `HostPin` + resolver (session state shared by the ordinary
   client **and** the race-burst sender), `GuardrailPipeline` with the
   invariant layer (scope + limiter), `EvidenceRecorder`,
   `SwarmyHttpClient`.
   5b. `RaceBurstSender` built from the same perimeter instances; its tool is
   registered always, issuance is the manifest `platform_tools` opt-in.
6. `ModuleLoader.load()` — all modules validated, fail-fast.
7. Orchestrator toolset registered (name collisions with module tools fail).
   7b. Remote MCP tools listed fail-fast and registered as
   `destructive`-class orchestrator-only platform tools.
8. Orchestrator skills container validated fail-fast.
9. `Engine.build` — `create_deep_agent` + the SQLite checkpointer (on the
   `checkpointer` connection).
10. `OrchestratorRuntime` (single-writer step loop) subscribed to the bus.
11. Fresh sessions only: the target row is saved and `TargetSet` is emitted.

## Subagent HTTP Request Lifecycle

Every network call to the target from any subagent goes through one contour —
`SwarmyHttpClient.request` (`src/swarmy/tools/http/client.py:610`; the
`RaceBurstSender` runs the same stages per burst element). The order is fixed:
guardrails → limiter → httpx, with scope/DNS/pin checks per hop.

```
subagent tool call (http_get / http_post / … or http_race)
        │
        ▼
(1) request_id (uuid4) + masked args digest (projector secret rules; no
    verbatim secret can reach the journal)
(2) GuardrailPipeline.evaluate ── BLOCK ─► GuardrailBlocked
    │           (raise: the journal event is published first)
    ▼
(3) request-body cap: len(body) > max_body_bytes ─► deny, "no byte was sent"
(4) outbound secret scan (headers + body + query, F-8): hits ─►
    OutboundSecretWarn event (warn + mask in preview — never gates)
    │
    ▼
┌─ hop loop (httpx follow_redirects=False; the loop owns every hop) ──────┐
│ (5) redirect depth > max_redirect_depth ─► deny                         │
│ (6) scope.check(url) — allowlist domains/ip_subnets ─► deny on miss     │
│     + out-of-scope-target flags (guardrail-marked hosts)                │
│ (7) DNS-rebinding guard (per hop): resolve the name; every address      │
│     must sit in scope ip_subnets; first resolution must match the       │
│     session HostPin; IP literals skip; a hanging resolver denies        │
│     (fail closed)                                                       │
│ (8) pipeline re-evaluation on the hop's (method, url) — a redirect can  │
│     rewrite both (F-7)                                                  │
│ (9) limiter slot acquired for the whole hop (async with                 │
│     limiter.acquire(host, method)); BudgetExhausted ─► deny             │
│ (10) connection pinning: socket dials a verified/pinned IP while        │
│     Host/SNI/certificate keep the original name; a failed connect       │
│     tries the next verified address, a timeout does not                 │
│ (11) response read capped at max_body_bytes; timeout/transport errors   │
│     ─► agent-facing feedback text (raw exception never escapes)         │
│ (12) redirect? ─► join Location (untrusted; unparseable = stop with     │
│     feedback), capture the hop's raw traffic, depth++, loop             │
└─────────────────────────────────────────────────────────────────────────┘
        │  final hop
        ▼
(13) evidence (only for completed calls): raw, byte-for-byte traffic into
     evidence/<request_id>/ + an Evidence row via MemoryStore
        │
        ▼
(14) projection: detected secrets masked, then ContextProjector
     (mask → budget → untrusted wrapper → normalization) ─► ResponseRecord
     with body_preview; the agent sees only the preview, full content
     stays raw in evidence
```

A deny at any stage raises `GuardrailBlocked` (after its journal event is
published) or returns textual agent feedback; the raw exception never escapes
the client. A blocked call leaves no evidence. `ResourceLimiter` limits are
session-global and summed across all parallel delegations — the loop above is
what protects one target from swarm pressure.

## Event Emit

`emit_event(type, payload)` — the only way anything becomes an event
(`src/swarmy/events/emit.py`; the platform emits through the same factory):

```
emit_event(type, payload)
  │
  ├─ type is platform-only (RaceBurstExecuted, GuardrailBlocked,
  │  OperatorDecision, …) and source ≠ PLATFORM ─► ValueError
  ├─ type not in this agent's manifest 'events' allowlist ─► ValueError
  ├─ EventRegistry.create: unknown type / invalid payload ─► ValueError
  │  (every rejection is a message addressed to the agent)
  ▼
journal.append — INSERT-only, committed before the call returns;
  envelope carries id/ts/type + source/source_detail/correlation_id
  (source is bound by the factory, correlation comes from the delegation
  context — an agent can never forge an origin)
  │
  ▼  (only after the row exists)
bus.publish(envelope) ─► subscribers: runtime policy reactions,
  TUI session view, mid-session scope contour updates
```

Journal-first, fan-out second: the audit trail never depends on in-memory
subscribers. The journal table is append-only (`JournalWriter` performs exactly
one operation, INSERT).

## HITL Interrupt and Resume

```
tool call hits an interrupt_on gate (profile × mode × module overlay)
  │
  ▼
L0 graph interrupts (Command(resume=…) expected) ─► AsyncSqliteSaver
checkpoints the state ─► the graph suspends — persistently, so the
interruption survives a process restart
  │
  ▼
ApprovalQueue.refresh(snapshot.interrupts) (polled after every runtime step)
  ─► FIFO of ApprovalRequests: head pinned as a card in the chat column,
     whole queue on the Approvals tab
  │
  ▼
operator decision: approve / edit / reject (no modal; 'respond' is not offered)
  │
  ▼
submit_decision:
  ├─ journals an OperatorDecision event per action
  └─ Command(resume={interrupt_id: decision}) ─► the graph resumes:
     approve runs the call, edit rewrites the arguments, reject returns the
     fixed rejection feedback to the agent as an errored ToolMessage
```

Gates come from the strictness profile matrix (`paranoid` gates
network-write+verify+destructive, `normal` verify+destructive, `yolo`
destructive only; `passive` is never gated), the autonomy mode (`interactive`
adds significant-fork gates and a verify/destructive floor on the orchestrator
graph; `mission` keeps profile gates only), and module `interrupt_on` overlays
(add-only). A deny from any guardrail layer is deterministic — the LLM judge can
escalate or flag but never unblocks it; a forced override is an
`OperatorDecision` (this queue) only. Parallel delegations queue FIFO; deciding
one never blocks the others.

## Nudge Delivery

The operator steers a **running** delegation from the chat (delegation chip →
nudge mode); there is no `nudge_subagent` tool:

```
Session.nudge_subagent(correlation_id, text)        [trusted operator stream]
  │
  ▼
DelegationRegistry.lifecycle_lock (critical section vs. the delegation's exit)
  ├─ unknown or already-finished delegation ─► ValueError, nothing journaled
  ├─ projector.project(text, mark_untrusted=False)   (mask/budget/normalize)
  ├─ journal SubagentNudged (status=queued, digest = the projection)
  ├─ NudgeInbox.put(correlation_id, projected)       (in-memory, keyed)
  └─ release lock
  │
  ├─► runtime.enqueue_notification("Operator nudged crawler #1: …")
  │     (injected to the orchestrator at the next step boundary)
  ▼
the subagent's next model call: NudgeMiddleware (L0 abefore_model hook on
every subagent) drains the inbox for the current correlation_id and injects
one HumanMessage per nudge, prefixed "[operator nudge]"
  │
  ▼
delegation exit (CorrelationMiddleware, same lock): nudges still in the inbox
are appended to the task() ToolMessage and the TaskCompleted digest as
"[undelivered operator nudge]" — the orchestrator learns its steering never
reached the model
```

The inbox is not a storage engine: the journal `SubagentNudged` row is the audit
trail, the inbox only carries text between the operator action and the next
model call of that delegation. Because the check, the journal append and the put
run under the same lock the delegation's exit takes, a journaled nudge is always
delivered or reported undelivered — never orphaned.

## Session Resume

```
swarmy --resume <session-dir>          (goal file rejected: no auto-start on
  │                                     resume; only --model is honored)
  ▼
_launch_resume ─► Session.resume
  ├─ _require_resumable: memory.sqlite present; a newer schema version is
  │    rejected later by Database.open during _compose (DatabaseSchemaError)
  ├─ _config_from_snapshot(session.yaml): the snapshot is the config source of
  │  truth (its secrets reference map is dropped before validation)
  ├─ load_secrets(secrets.yaml) if the file exists (fail-fast on error)
  ├─ Session._compose(fresh=False): the same 11 steps — migrations skipped
  │  when the version matches, scope flags re-marked, judge gates replayed
  └─ runtime.restore(reader.range): the full journal from id 0 is replayed to
     seed the dispatch watermark (notifications are not re-injected; operator
     messages the checkpoint proves undelivered are re-queued) and the
     interrupted approvals are restored into the FIFO
  │
  ▼
_run_console ─► SwarmyTui mounts on the checkpointed L0 thread
("orchestrator") — the conversation, todos and pending interrupts continue
from the SQLite checkpoint; the operator's next message is a normal chat step
```

## Invariants

- Session start is fail-fast: every config, manifest, guardrail, MCP and
  name-collision problem surfaces in one aggregated report before the first LLM
  call, and a failed composition leaves no leaked database or HTTP resources
  (`Session.open` closes on failure before re-raising).
- Every network call to the target runs guardrails → limiter → httpx, in that
  order; the pipeline is evaluated before anything touches the network and
  re-evaluated on every redirect hop.
- Every hop is scope-checked and DNS-pinned before the socket dials; the socket
  dials a verified address while TLS/SNI/Host keep the original name.
- Every deny is journaled before the caller learns of it; a blocked call
  leaves no evidence and sends no byte.
- Every event is appended to the journal before any subscriber sees it; the
  journal is INSERT-only.
- Event origin is unforgeable: `source`/`source_detail` are bound by the emit
  factory and `correlation_id` comes from the delegation context.
- HITL interruptions are persistent (L0 checkpointer) and resumable both
  in-process (`Command(resume=…)`) and across restarts
  (`runtime.restore`).
- An approval decision journals `OperatorDecision` before the graph resumes.
- The runtime invokes the graph under a single-writer lock; operator text is
  projected (trusted-stream rules) before it is journaled or injected.
- A nudge is journaled before it enters the inbox, and a journaled nudge is
  either delivered or reported undelivered with the delegation result.
- A resumed session rebuilds its config from `session.yaml` (never from the
  original config file) and never auto-starts a goal.
- All limiter state (rps per host, concurrency, redirect depth, body size,
  session request budget) is session-global and summed across parallel
  delegations.

## Anti-Patterns

- **Bypassing the client contour** — module code using `httpx`, `urllib`,
  `socket` or `requests` directly skips scope, the limiter, evidence and
  projection; only `SwarmyHttpClient`/`RaceBurstSender` (and the MCP servers
  the operator explicitly configured) reach the network.
- **Journaling after fan-out** — publishing to the bus before the INSERT
  commits breaks the audit guarantee; subscribers must always trail the
  journal.
- **Returning raw exceptions or raw bodies to the model** — transport errors
  become agent-facing feedback text, response bodies become the projected
  `body_preview`; anything else leaks unprojected target content into LLM
  context.
- **Raising `GuardrailBlocked` before publishing its event** — the deny trail
  must exist in the journal before the caller observes the deny.
- **Re-merging the original query on redirect hops** — hops 1..n follow the
  target's `Location` verbatim; re-applying the caller's query would revert the
  rewrite and can loop the chain.
- **A modal approval screen** — approvals live on the pinned chat card and the
  Approvals tab; blocking the whole console on one decision stalls the other
  parallel delegations.
- **Re-sending the goal on resume** — the goal is already in the journal;
  re-sending it restarts the mission.
- **Letting the TUI invoke the graph directly** — every step goes through
  `SessionView.run_step` → `OrchestratorRuntime.run_step`, the single-writer
  seam that drains injections and polls interrupts.

## Related Specs

- [layers.md](layers.md) — the layer boundaries these flows cross.
- [security-model.md](security-model.md) — the trust model the request
  lifecycle and projection steps enforce.
- [../decisions/007-journal-first-event-fan-out.md](../decisions/007-journal-first-event-fan-out.md) — the
  journal-first ordering behind the event emit flow.
- [../decisions/003-guardrail-and-composition.md](../decisions/003-guardrail-and-composition.md) — the guardrail
  ordering in the request lifecycle.
- [META.md](../META.md) — document formats and update rules (this file follows
  the Architecture template).
