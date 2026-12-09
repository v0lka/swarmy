# Contract: SessionView Facade (L1 Session) <-> L2 TUI

## Boundary Rule

The TUI package (`swarmy.tui`) reads the open session only through the `SessionView` facade plus `events.models` and `memory.models` — annotation-only `TYPE_CHECKING` imports of `swarmy.core.session` and `swarmy.events.bus` (the `subscribe()` return typing) are exempt because they create no runtime coupling — and imports no L0 root and no store/bus/runtime/engine internals; every operator write routes through facade methods so it is journaled exactly like a headless step (arch §10.2/§10.3).

The rule is enforced continuously: `tests/unit/test_architecture.py` bounds `swarmy.tui` to the allowlist `(swarmy.core.session, swarmy.events.models, swarmy.memory.models)` with `forbid_l0`, `tests/unit/tui/test_state.py::test_tui_imports_pull_no_core_or_l0` checks the runtime import surface, and `tests/integration/tui/test_tui_dependency_inversion.py` runs the integration suite with every `swarmy.tui` import blocked by a meta-path finder (the core works without the TUI). The facade surface itself is pinned by the SessionView tests in `tests/unit/tui/test_state.py`.

## Interfaces

The facade lives in `src/swarmy/tui/state.py` (class `SessionView`, composed around one open `Session`); the concrete core classes it wraps stay unimported — `_require` narrows them, their types flow from `Session`'s annotations.

| Interface | Package | Consumed By | Purpose |
| --------- | ------- | ----------- | ------- |
| `SessionView(session)` | `swarmy.tui.state` | `tui/app.py` (`SwarmyTui.__init__`) | bind one OPEN session (composition stays with open/resume) |
| `session` (property) | `swarmy.tui.state` | `tui/app.py`, CLI/tests | lifecycle ownership of the underlying session |
| `uptime`, `target_url`, `profile`, `mode` (properties) | `swarmy.tui.state` | `tui/app.py` (header), `tui/panels/plan.py` (statistics), help modal | header identity row and clock |
| `subscribe(handler, types=None) -> UiSubscription` | `swarmy.tui.state` | `tui/state.py` (`TuiState.start`) | subscribe a UI handler to the session bus; `UiSubscription.unsubscribe()` cancels delivery (bus types stay internal) |
| `mask(text)` | `swarmy.tui.state` | every panel via `display`/`display_parts` | project one display text — secret masking and normalization apply, no untrusted markers added (the TUI renders markers itself) |
| `display(text) -> Text` | `swarmy.tui.state` | `tui/chat/approvals.py`, `tui/app.py` | the single display entry point: masking stays, §6.8 markers render as a red background (`tui/render.py`) |
| `display_parts(text)` | `swarmy.tui.state` | `tui/panels/chat.py` | markdown-aware segmentation into `(rendered, untrusted)` parts — target content never parses as markup |
| `endpoints()`, `findings()`, `finding(finding_id)`, `evidence(refs)`, `evidence_paths(refs)`, `attack_nodes()`, `attack_edges()` | `swarmy.tui.state` | `tui/state.py` (`TuiState.refresh`), `tui/app.py` (finding card, evidence viewer) | raw memory rows (ascending by id; `KeyError` on a missing finding) — raw values, rendered through `display` |
| `journal_tail(n=200)`, `journal_count(up_to=None)` | `swarmy.tui.state` | `tui/state.py` (`TuiState.preload`) | journal envelopes ascending (session open/resume) and the session-total count |
| `thread_messages()`, `subagent_threads()`, `subagent_messages(correlation_id)` | `swarmy.tui.state` | `tui/state.py` (`TuiState.load_thread`) | the inspected agent's full context window as `MessageInfo`/`ThreadInfo` (L0 messages projected, arch §10.2); `KeyError` when no thread answers the correlation id |
| `session_summary()` | `swarmy.tui.state` | `tui/panels/session.py` | the `SessionSummary` projection (target, scope, profile, mode, model, modules, budget, in-flight) |
| `profile_label()` | `swarmy.tui.state` | `tui/app.py` (header) | `"profile=<p> mode=<m>"` |
| `pending_approvals()` | `swarmy.tui.state` | `tui/state.py` | the visible FIFO of approval requests as `ApprovalItem`s |
| `submit_decision(request_id, decision, edited_args=None)` | `swarmy.tui.state` | `tui/app.py` (ApprovalCard decisions) | serve one operator decision through the queue/runtime — journals `OperatorDecision`, resumes the graph interrupt |
| `send_operator_message(text)` | `swarmy.tui.state` | `tui/app.py` (composer, opening goal on mount) | journal an `OperatorMessage` and queue it for the next step |
| `nudge_subagent(correlation_id, text)` | `swarmy.tui.state` | `tui/app.py` (composer nudge mode) | steer a running delegation (arch §9.4); `ValueError` for an unknown or finished delegation |
| `run_step()` | `swarmy.tui.state` | `tui/app.py` (`_run_step`) | one orchestrator step (drains queued injections first) |
| `pending_injections()` | `swarmy.tui.state` | `tui/app.py` | queued notifications/messages awaiting the next step |
| `close()` | `swarmy.tui.state` | `tui/app.py` (app close) | checkpoint the WAL and release the session (idempotent) |

The `TuiState` co-consumer is not part of the contract surface: it is the TUI's own state container (coalescing, tab bookkeeping, agent chips) that calls the facade — see [../domains/tui/README.md](../domains/tui/README.md).

## Initialization

`SwarmyTui.__init__(session, opening_goal=None)` (after `register_swarmy_theme`) constructs the facade and the state container in one place: `SessionView(session)` and `TuiState(view)`. `SwarmyTui.on_mount` then starts the consumption side: `state.start()` subscribes `TuiState._on_event` to the session bus via `view.subscribe` (exactly one subscription; `stop()` unsubscribes), the session loop is started through `run_session_loop` (the Textual `@work(exclusive=True)` worker `_session_worker`, settled on quit via `_settle_workers`), and the opening goal — the mission goal from a goal file — is journaled as the first `OperatorMessage` through `view.send_operator_message` (the same path as a typed message). The console mounts only against an already-open session; opening/resuming is the CLI's job.

## Data Flow Across Boundary

Events (L1 → L2, push): the bus delivers each envelope to `TuiState._on_event`, which buffers it and sets the wake event; `wait_batch(poll_after)` returns every buffered envelope as ONE coalesced batch (each exactly once, an empty batch on poll expiry), `kick()` wakes the consumer after operator actions, and `drain_pending()` is the non-blocking drain used while an orchestrator step runs — the loop keeps folding the events the bus dispatcher delivers mid-step into the feed without waiting. Batches drive the bounded windows (`FEED_MAX`, `REPLIES_MAX`, `SYSTEM_ERRORS_MAX=20`), the dirty-tab model, and the agent chips — enforced by the state and chat-column tests (`tests/unit/tui/`).

Threads (L2 → L1, pull): `TuiState.load_thread` reads `view.thread_messages()` / `view.subagent_threads()` / `view.subagent_messages(correlation_id)` when the operator selects an agent chip or delegation; every L0 message is projected into `MessageInfo` inside the facade so no panel touches the L0 stack.

Decisions and mentions (L2 → L1, write seams): the ApprovalCard posts its decision → `view.submit_decision(request_id, decision, edited_args)`; the composer → `view.send_operator_message(text)` or, in nudge mode, `view.nudge_subagent(correlation_id, text)`; both journal first (the write is audit-equivalent to a headless step) — enforced by `tests/unit/tui/chat/` and `tests/integration/hitl/`.

Steps: the worker runs one orchestrator step at a time — `asyncio.create_task(view.run_step())` — while `drain_pending` keeps folding batches; the step result is absorbed by `TuiState.absorb` (orchestrator reply/todos projection).

Rendering: memory rows and journal text are RAW (pentesters need raw data); every screen projection goes through `mask`/`display`/`display_parts` so no secret reaches the screen and §6.8 markers never parse as markup — enforced by `tests/unit/tui/test_render.py`.

## Error Propagation

- Facade methods raise the core's own exceptions across the boundary: `KeyError` for an unknown finding id or correlation id, `ValueError` from `nudge_subagent` for an unknown or already-finished delegation. The app reports these on the system line (`TuiState.report_error`, the bounded `system_errors` deque) — nothing is journaled or queued for a dead target (fail-closed, Issue #28).
- A facade call on a not-yet-composed session raises `RuntimeError("session component accessed before composition")` from `_require` (unreachable for a normally opened session — composed sessions have all components).
- `close()` is idempotent; the worker's in-flight step is cancelled and settled by the app before the console exits, so the session never closes mid-write.
- Errors crossing the boundary are never swallowed into chat: the system line and the system-errors window are the only sink.

## Breaking Change Checklist

- Renaming or removing a `SessionView` member: update every consumer in `tui/app.py`, `tui/state.py`, `tui/panels/*` (session/plan/chat), `tui/chat/approvals.py` — the facade is the TUI's only core surface, so the rename ripples through exactly these files and nowhere else in `swarmy.tui`.
- Changing a facade method's semantics (return shape, masking behavior, error type): update `tui/state.py` (the projections that feed panels) and the app handlers that catch the exceptions; the architecture tests will NOT catch semantic drift — only import drift.
- Adding a new core read the TUI needs: add it to `SessionView` (and `TuiState` projections/panels); never import the store, bus, or runtime from the TUI.
- Changing the TUI import allowlist: update the `swarmy.tui` rule in `tests/unit/test_architecture.py`, `test_tui_imports_pull_no_core_or_l0`, and the dependency-inversion integration test in the same change.
- Moving `SessionView` to another module: `tui/app.py` and `tui/state.py` import it, and the unit/integration suites import `swarmy.tui.state.SessionView` directly — update them together.

Related domain detail: [../domains/tui/README.md](../domains/tui/README.md) (the console and the full `SessionView`-adjacent state), [../domains/session/README.md](../domains/session/README.md) (the session the facade wraps), [../domains/guardrails/hitl.md](../domains/guardrails/hitl.md) (the approval queue behind `pending_approvals`/`submit_decision`), [../domains/nudges.md](../domains/nudges.md) (the nudge path behind `nudge_subagent`), [../architecture/layers.md](../architecture/layers.md).
