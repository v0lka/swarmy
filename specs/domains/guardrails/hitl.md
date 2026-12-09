# Human-in-the-Loop Gates

## Role

The HITL subsystem renders the "risk class × strictness profile" matrix into the L0 `interrupt_on` config (via `build_interrupt_config`), maintains the FIFO `ApprovalQueue` of pending approvals polled from the checkpointed graph state, and turns operator decisions into `Command(resume=...)` invocations that continue exactly the addressed interrupt.

## Key Files

- `src/swarmy/core/hitl.py` — `build_interrupt_config`, `merge_interrupt_config`, `build_session_interrupt_config`, `ApprovalQueue`, `ApprovalRequest`, `ALLOWED_DECISIONS`, `SIGNIFICANT_FORK_TOOLS`.
- `src/swarmy/core/runtime.py` — the resume loop: `_refresh_approvals` after every step, `OrchestratorRuntime.submit_decision` (single-writer invocation, reinstate/acknowledge).
- `src/swarmy/core/config.py` — `profile` and `mode` session-config keys.
- `src/swarmy/modules/loader.py` — `_check_manifest_gates`: the add-only module gate enforcement.

## Behavior

**Strictness profiles** (`StrictnessProfile = Literal["paranoid", "normal", "yolo"]`, the `_PROFILE_GATES` matrix — `passive` tools are never gated by a profile):

| Profile | Gated risk classes |
| --- | --- |
| `paranoid` | `network-write`, `verify`, `destructive` (everything except passive) |
| `normal` (default) | `verify`, `destructive` |
| `yolo` | `destructive` |

**`build_interrupt_config(profile, risk_classes, *, mode="interactive", significant_tools=(), module_overrides=None, allowed_decisions=ALLOWED_DECISIONS)`** renders the matrix over a tool registry into `dict[str, bool | InterruptOnConfig]`:

- every registered tool name gets exactly one entry: `False` when its risk class is ungated, otherwise an `InterruptOnConfig` with `allowed_decisions=["approve", "edit", "reject"]` and a description naming the tool, its risk class, the profile and the mode;
- `mode="interactive"` (the session default) layers two things over the profile: the **verify/destructive class floor** (`_INTERACTIVE_CLASS_FLOOR` — gated regardless of the profile, so a `yolo` interactive orchestrator still gates verify-class calls) and every `significant_tools` name (decision-point markers) gated regardless of risk class. The floor's reach is the **orchestrator graph only** (Issue #51): the loader builds each subagent's `interrupt_on` from the profile gates plus module entries with no mode parameter, so subagent-graph verify gating under `yolo` comes from a module-declared gate (the `race-detector` manifest's `http_race` gate is the sanctioned pattern);
- `mode="mission"` keeps the pure profile matrix;
- an unknown profile raises `ValueError` (fail-fast);
- `module_overrides` replace the entries of the tools they name via `merge_interrupt_config` (`dict.update` semantics — an explicit module entry fully replaces the profile entry for that tool, including its allowed decisions);
- the mapping is total over the registry (`False` entries, not absent keys); the result feeds `create_deep_agent(interrupt_on=...)` directly.

`SIGNIFICANT_FORK_TOOLS = frozenset({"update_finding_status"})` — the tools the `interactive` mode gates as significant forks; the session wiring passes them as `significant_tools` on both open and recompile.

**Add-only module gates** (`ModuleLoader._check_manifest_gates`, operator primacy — SECURITY.md ASI02/ASI09): a module manifest's `interrupt_on` map may **add** a gate (`True` for a tool the profile leaves passive) but never **remove** one — a `False` entry for a profile-gated tool fails the load; an entry naming a tool outside the module's toolset fails too (no silent no-ops). A module opting into a profile-ungated verify/destructive platform tool (e.g. `http_race` under `yolo`) must declare its own gate — the fail-open load is rejected.

`build_session_interrupt_config` composes the session-wide views into a frozen `InterruptConfig`: `orchestrator` (the matrix over the whole tool registry) plus `per_module` — for each module with overrides, the full orchestrator view (profile gates plus the interactive-mode floor and significant forks) merged with that module's entries; modules without overrides get no `per_module` entry and inherit the orchestrator view.

**`ApprovalQueue`** — the FIFO of pending approvals:

- `refresh(snapshot)` pulls `snapshot.interrupts` (the L0 state snapshot from `graph.aget_state(config)`) into the FIFO; already-known interrupt ids are skipped, so re-polling and resume are idempotent. A **batched** interrupt (one assistant turn with N gated calls — a `HITLRequest` with N `action_requests`) expands into one `ApprovalRequest` **per action**, each with its own digest/origin/label; the group's resume value is built only once every action is decided. Unknown interrupt shapes degrade to a single `("unknown", {})` view — an operator must stay able to answer even if L0 changes its payload.
- Each `ApprovalRequest{request_id ("apr-%04d"), interrupt_id, tool, args_digest, rule_or_profile, origin}` carries `origin`: `profile` | `module` | `mode` | `judge`.
- `enqueue_external` adds requests not backed by a graph interrupt — judge escalations (`origin="judge"`) stay FIFO-ordered with the graph interrupts; deciding one journals the `OperatorDecision` and runs the injected resolver (the escalation-registry resolution); no `Command(resume)` is built.
- `pending()` hands the ordered view to the TUI's Approvals panel; the pinned approval card in the chat column shows the head.
- `submit_decision(request_id, decision, edited_args=None, *, graph_runner=None)`:
  1. journals the `OperatorDecision` event **first** (journal-first — a failed append leaves the request pending and retriable), via the injected `emit` callable (journal + fan-out) or the direct journal-writer fallback;
  2. retires the request and records the per-action decision in its group (an `asyncio.Lock` serializes the critical section);
  3. builds the resume value once the group is complete: a per-call interrupt answers with the bare decision object; a batched group answers with `{"decisions": [...]}` — one decision object per action, in action order, each carrying **its own** action's tool name and edited args (an operator edit cannot rewrite a sibling call);
  4. returns `Command(resume={interrupt_id: decision_payload})`; with a `graph_runner` injected, the command is handed to it after journaling and retirement (a runner failure re-enqueues the group via `reinstate` before re-raising).

**Decisions** (`ApprovalDecision`): `approve` → `{"type": "approve"}`; `edit` → `{"type": "edit", "edited_action": {"name": <tool>, "args": ...}}` (`name` pinned to the interrupted tool — an edit cannot switch tools; `edited_args` is required, its digest journaled); `reject` → `{"type": "reject", "message": …}` — the L0 middleware converts it into the ToolMessage the agent sees. The L0 `respond` decision is deliberately **not offered** (`ALLOWED_DECISIONS` excludes it): operator feedback reaches the agent through reject/edit payloads, never through a synthetic answer.

**The resume loop** (`OrchestratorRuntime`, `src/swarmy/core/runtime.py`):

```
run_step                          after every step:
  └─ _refresh_approvals()           graph.aget_state(config) → approvals.refresh(snapshot)
                                     (pull new interrupts into the FIFO)

submit_decision(request_id, decision, edited_args)
  ├─ command = approvals.submit_decision(...)     # journal + retire + build
  ├─ command.resume empty?  → return None         # judge request or a
  │                                              # partially-decided group
  ├─ result = _invoke_locked(command)             # graph.ainvoke under the
  │                                              # single-writer lock
  ├─ failure? → approvals.reinstate(request_id)   # re-enqueue fresh ids,
  │              re-raise                          # journaled decisions stay
  └─ success? → approvals.acknowledge_resume(request_id); return result
```

The operator's decision blocks its own subagent only — other delegations keep running. Approve does not cancel guardrails: the resumed tool call passes the same `GuardrailPipeline`. Interruptions are persistent and resumable across process restarts (SQLite checkpointer): `restore` re-reads the checkpointed state and re-enqueues pending interrupts.

## Error Handling

- Unknown strictness profile → `ValueError` from `build_interrupt_config` (known profiles listed in the message).
- Unknown `request_id`, or `edit` without `edited_args` → `ValueError`; the request stays pending and retriable, nothing is journaled or retired.
- A failed resume invocation (the graph invocation raised): the retired group is **reinstated** with fresh request ids (`reinstate`), the recorded decisions are discarded, the journaled decisions of the failed attempt stay (an honest audit trail), and the interrupt stays answerable. `acknowledge_resume` after a successful resume drops the completed-group record so a consumed interrupt cannot be resurrected; reinstating an already-acknowledged group raises `ValueError`.
- `refresh_from_config` without an injected `state_reader` → `TypeError`.

## Invariants

- `passive` tools are never gated by a profile.
- The decisions offered on every swarmy gate are exactly `approve`/`edit`/`reject` — L0 `respond` is never offered.
- Module `interrupt_on` entries can only add gates, never remove a profile gate or name a foreign tool.
- An opt-in verify/destructive platform tool (`http_race`) is gated in every profile — the module must declare the gate itself.
- Every submitted decision is journaled as `OperatorDecision` before any state change.
- A decision addresses exactly one interrupt; a batched group resumes only when every action is decided, each decision carrying its own action's tool name and edited args.
- Approving does not bypass guardrails — the resumed call re-passes the same `GuardrailPipeline`.
- The operator's decision blocks only its own delegation; parallel delegations keep running.
- Interactive mode never weakens the gate matrix: the class floor and significant forks are additive over the profile, and the default mode is `interactive`.

## Related Specs

- [README.md](README.md) — the risk classes and verdicts feeding the gates; judge escalations entering the queue.
- [../session/runtime.md](../session/runtime.md) — the single-writer `run_step` loop hosting `_refresh_approvals` and `_invoke_locked`.
- [../session/engine.md](../session/engine.md) — where `interrupt_on` lands in `create_deep_agent` and how module gates are normalized (`True` → the `ALLOWED_DECISIONS` config).
- [../events.md](../events.md) — the `OperatorDecision` payload.
- [../modules/README.md](../modules/README.md) — the manifest `interrupt_on` and `platform_tools` keys.
- [../http-perimeter/race-burst.md](../http-perimeter/race-burst.md) — the `http_race` verify-class gate the module must declare.
