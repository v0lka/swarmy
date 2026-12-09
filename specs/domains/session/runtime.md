# OrchestratorRuntime (single-writer execution, policies, correlation)

## Role

`OrchestratorRuntime` owns graph execution under the single-writer
discipline (AD-8), the declarative event policies, and the delegation
correlation contour; `CorrelationMiddleware` wraps every L0 `task()` call
with the correlation id, the `TaskRequested`/`TaskCompleted` journal pair
and the nudge ledger.

## Key Files

- `src/swarmy/core/runtime.py` — `OrchestratorRuntime`,
  `CorrelationMiddleware`, `ResolvedPolicy`, `resolve_policies`,
  `SubagentThread`, `current_correlation_id`.
- `src/swarmy/core/nudges.py` — `DelegationRegistry`, `NudgeInbox`,
  `format_undelivered_nudges` (the ledger and inbox the middleware keeps).
- `src/swarmy/core/prompts.py` — `render_notification` and
  `GENERIC_NOTIFICATION_TEMPLATE` (policy notification rendering).
- `src/swarmy/core/hitl.py` — `ApprovalQueue`: the FIFO the runtime
  refreshes after every step and serves decisions through.

## Behavior

### Single-writer execution (AD-8)

`OrchestratorRuntime.__init__` takes, all keyword-only: `graph`, `emit`,
`policies`, `projector`, `approvals`, `thread_id` (default
`"orchestrator"`), `notify_tui_sink?`, `reload_skills` (default `False`),
`delegations?` (full signature in `src/swarmy/core/runtime.py`).

`_graph_lock` (an `asyncio.Lock`) serializes every `ainvoke`/`astream` —
at most one active call against the thread's checkpointed state at any
moment (`active_calls` exposes the count, `max_observed_calls` the
high-water mark; parallelism comes from subagents inside one graph step) —
enforced by `TestSingleWriter` (`tests/unit/core/test_runtime.py`). The
three contours meet in `run_step`:

```text
run_step(user_text=None)
  ├─ drain self._queue → list[str] injections
  ├─ messages = [HumanMessage(text) for text in injections]
  ├─ user_text → projected (mark_untrusted=False, trusted operator stream)
  ├─ empty messages → return None (step only serves injections)
  ├─ state = {"messages": messages} (+ "skills_metadata": None when
  │          reload_skills is pending — the documented L0 skill re-list)
  ├─ _invoke_locked(state):
  │     async with _graph_lock:
  │         active_calls += 1 … graph.ainvoke(state, config)
  │     _refresh_approvals()   # aget_state → ApprovalQueue.refresh(interrupts)
  ├─ failure: snapshot post-failure state, re-queue only texts the
  │          checkpoint does not prove delivered (Issue #46), then re-raise
  └─ return the graph result
```

Queue entries always wait for the next step boundary — a bus handler never
re-enters the graph. Projection of injected/operator text is enforced by
`TestRunStepProjection` and `TestOperatorMessageProjection`.

### Policies and notification injection

A `ResolvedPolicy` is `(on: frozenset[str], action, template)` with
`action` one of `notify_orchestrator` / `notify_tui` / `ignore`;
`resolve_policies` renders the configured `PolicySpec` sequence.

An absent/empty config `policies` section activates the built-in defaults
(`FindingCandidate` → `notify_orchestrator`/`verify_finding`;
`FindingVerified`+`FindingRejected` → `notify_orchestrator`/`tree_proposal`;
`GuardrailBlocked`, `ScopeChanged` → `notify_orchestrator`/`generic`;
`AttackTreeUpdated`+`TaskRequested`+`TaskCompleted` → `notify_tui`/
`generic`); a non-empty section replaces them wholesale. A policy **only
injects a notification** — it never calls tools or `task()` itself —
enforced by `TestPolicies` and `TestTuiAndIgnore`.

`_handle_envelope` (the live bus subscription's entry point — resume replay
goes through the separate `_replay_envelope`, both sharing the
`_last_event_id` watermark skip) applies one envelope: envelopes at or
before the watermark are skipped (idempotent); `match_policy` finds the
first policy covering the type; `notify_tui` counts (and delivers via
`notify_tui_sink` when wired); `notify_orchestrator` renders via
`render_policy_notification` (template fields = envelope id/type + payload
fields, unknown field → generic fallback), **projects the rendered text
through the session `ContextProjector`** (target-derived payload content is
untrusted — enforced by `TestUntrustedMarkers`), and queues it for the next
step boundary.

### CorrelationMiddleware — the task() ledger

`CorrelationMiddleware(emit, projector?, *, registry?, inbox?)` wraps the
L0 `AgentMiddleware` (full signature in `src/swarmy/core/runtime.py`).
`awrap_tool_call` intercepts only `task` calls (everything else passes
through) — enforced by `TestCorrelationMiddleware`,
`TestFailedDelegationJournaling` and `TestCorrelationDigestProjection`:

```text
task(subagent_type, description)
  ├─ correlation_id: the running record's id when the tool call replays a
  │   HITL-paused delegation (same id, nudges stay addressed), else
  │   f"task-{uuid.uuid4().hex[:12]}"
  ├─ _correlation_id.set(correlation_id)       # BEFORE the TaskRequested emit
  ├─ registry.start(tool_call_id, correlation_id, subagent, description_digest)
  ├─ emit TaskRequested {correlation_id, subagent, "requested", summary_digest}
  ├─ handler(request)
  │    ├─ GraphInterrupt → re-raise: ledger stays running, nudges queued
  │    ├─ Exception → _finish_delegation("failed") → emit TaskCompleted
  │    │              {status: "failed"} → re-raise (no dangling TaskRequested)
  │    └─ result → _with_correlation_artifact(result, correlation_id)
  ├─ _finish_delegation("completed"): under registry.lifecycle_lock —
  │      drain undelivered nudges, registry.complete()   (the D47 race window)
  ├─ notice → _with_undelivered_notice(result, notice)   (notice at the HEAD:
  │      budgets cut the tail, steering must survive)
  └─ emit TaskCompleted {…, summary_digest: projector.project(_result_text(result))}
finally: _correlation_id.reset(token)
```

The contextvar is inherited by the awaited subagent graph, so every event,
evidence record and HTTP request of the delegation carries the id
(`current_correlation_id` is the provider the session injects into
`make_emit_tool` and `SwarmyHttpClient`). Parallel `task()` calls run as
separate asyncio tasks, so their contexts cannot cross (D19). The
`correlation_id` is also stamped into the `task()` ToolMessage's
`artifact` next to `checkpoint_ns`, so a finished delegation's thread stays
addressable after a restart when the in-memory ledger is gone.

### Thread reads via L0 checkpoint stamps (AD-13)

A `SubagentThread` is the NamedTuple
`(checkpoint_ns, tool_call_id, subagent, correlation_id, status, label,
source)` with `source` one of `ledger` / `artifact` / `checkpointer`.

- `thread_messages(checkpoint_ns="")` — the documented `aget_state` read of
  one thread's checkpointed messages (raw; display projection is the
  reader's job).
- `subagent_threads()` — discovery via the documented
  `BaseCheckpointSaver.alist` over the thread id (newest-first, reversed to
  oldest-first). Subagent checkpoints carry the L0 stamps
  `ls_agent_type == "subagent"`, `lc_subagent_tool_call_id`,
  `lc_agent_name` — L0-internal data read by name, not a documented L0 API
  and not a private import; `test_l0_checkpoint_stamps_are_pinned`
  (`tests/unit/core/test_runtime.py`) reads the installed deepagents
  source and fails loudly if an upgrade renames them (the failure would
  otherwise be a silent empty transcript). Namespaces join with the ledger
  (`source="ledger"`); after a restart the `task()` ToolMessage artifact
  (its `checkpoint_ns` + stamped `correlation_id`) recovers finished
  delegations (`source="artifact"`, status `completed`); a namespace with
  neither record reports `source="checkpointer"`, status `unknown`.
- `subagent_messages(correlation_id)` — resolves the namespace live through
  the ledger, else through the artifact; raises `KeyError` when the id
  answers to no thread of this session.

### Decisions and resume

`submit_decision(request_id, decision, edited_args=None)` hands the
decision to the approval queue (which journals `OperatorDecision` first),
then invokes the returned `Command(resume=…)` under the single-writer
lock; a failed resume re-enqueues the retired requests
(`ApprovalQueue.reinstate`) before re-raising — the interrupt stays
answerable (enforced by `TestResumeFailureReinstatement`,
`tests/unit/core/test_hitl.py`). Judge-escalation requests carry an empty
resume mapping (the registry resolution happened in the queue) and return
`None`.

`restore(journal_tail)` (called by `Session.resume` with
`JournalReader.range`): `_refresh_approvals` re-enqueues pending
interrupts, then the whole journal is scanned through `_replay_envelope` —
the watermark is seeded by the scan (no stale-notification flood,
Issue #27) and `OperatorMessage` rows the checkpointed message history does
not prove delivered are re-queued (Issue #46) — enforced by
`TestResumeWatermark` and `TestRestoreOperatorMessages`. `swap_graph`
installs a recompiled graph with the same thread id (exercised by the
mode-switch tests in `tests/unit/core/test_session.py`).

## Error Handling

- A failed delegation emits `TaskCompleted` with `status: "failed"` and
  re-raises the original error — no dangling `TaskRequested` in the journal
  (cancellation stays unjournaled: interrupted, not failed) — enforced by
  `TestFailedDelegationJournaling`.
- A failed `run_step` re-queues only the drained injections the checkpoint
  does not prove delivered; if the state snapshot itself fails, the
  fallback re-queues everything (never silently lose steering input) and
  logs under the `swarmy.core.runtime` logger.
- The synchronous `wrap_tool_call` raises `RuntimeError` — the correlation
  contour exists only on the async path.
- Resume diagnostics (failed resume invocation, snapshot failure) log with
  tracebacks under `swarmy.core.runtime` and surface the exception to the
  caller.
- Skills reload through `reload_skills` is enforced by `TestSkillsReload`.

## Invariants

- At most one `ainvoke`/`astream` against the orchestrator graph is active
  at any moment (AD-8); `active_calls` never exceeds 1 — enforced by
  `TestSingleWriter`.
- A policy reaction is a projected notification queued for the next step
  boundary — policies never call tools, `task()` or re-enter the graph —
  enforced by `TestPolicies`.
- Every injected text (notification, operator message, direct `user_text`)
  passes through the session `ContextProjector` before entering the graph;
  operator streams use `mark_untrusted=False` (D25), rendered policy
  notifications use the default untrusted marking — enforced by
  `TestOperatorMessageProjection` and `TestUntrustedMarkers`.
- The `_last_event_id` watermark is monotonic: a journal row is dispatched
  at most once per runtime lifetime — enforced by `TestResumeWatermark`.
- One delegation has one correlation id: a HITL-paused replay keeps the
  running record's id and its queued nudges.
- The delegation exit (drain + complete) and the operator nudge
  (check → journal → put) share the registry lifecycle lock — a nudge is
  delivered, named undelivered, or refused; it is never orphaned (D47).
- Undelivered-nudge notices are placed at the head of the text the model
  reads — budgets cut the tail.
- Thread reads use only documented LangGraph APIs (`aget_state`,
  `alist`); the L0 stamp keys are pinned by a test that fails loudly.
- `TaskCompleted` digests come from the delegation's `ToolMessage` text,
  never from `str(Command)` — enforced by `TestCorrelationDigestProjection`.

## Related Specs

- [README.md](README.md) — the compose steps that build the runtime and
  the `nudge_subagent`/`set_mode` seams that talk to it.
- [engine.md](engine.md) — the compiled graph and middleware stack the
  runtime executes; `swap_graph` docks `recompile` output.
- [../events.md](../events.md) — the journal/bus the reactive contour
  subscribes to and the `OperatorMessage` delivery record.
- [../../architecture/data-flow.md](../../architecture/data-flow.md) — the
  HITL interrupt/resume and nudge-delivery flows traced end to end.
