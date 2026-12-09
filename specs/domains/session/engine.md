# Engine (L0 deep-agent assembly)

## Role

`Engine` is the typed wrapper around the single L0 `create_deep_agent` call
of the whole codebase: it assembles the orchestrator deep-agent — model,
system prompt, orchestrator tools, subagent dicts, middleware stack, skills
backend, `interrupt_on` matrix and SQLite checkpointer — and rebuilds it
in place for profile/mode switches.

## Key Files

- `src/swarmy/core/engine.py` — the `Engine` class: `build`, `recompile`,
  the middleware stack, the interrupt matrix, the subagent-gate
  normalization, the single `create_deep_agent` call site.
- `src/swarmy/core/hitl.py` — `build_interrupt_config`, `ALLOWED_DECISIONS`,
  the `StrictnessProfile` / `AutonomyMode` types the matrix is rendered from.
- `src/swarmy/core/skills.py` — `build_skills_backend`,
  `module_skills_routes`: the read-only composite skills backend mounted
  into the graph.
- `src/swarmy/guardrails/pipeline.py` — `GuardrailPipeline` /
  `GuardrailMiddleware` (first middleware of the stack).
- `src/swarmy/tools/projector.py` — `ContextProjector` /
  `ProjectorMiddleware` (second middleware).
- `src/swarmy/tools/errors.py` — `ToolErrorFeedbackMiddleware` (the
  innermost middleware).
- `src/swarmy/modules/loader.py` — the loader that produced the subagent
  dicts and `PLATFORM_TOOL_BUDGET_CLASSES` (the tool→budget-class map).

## Behavior

### Build and recompile

`Engine.build` takes, all keyword-only: `system_prompt`,
`orchestrator_tools`, `subagents`, `pipeline`, `projector`,
`correlation_middleware`, `tool_registry`, `profile`, `mode`,
`significant_tools`, `model`, `checkpointer_connection`, `modules`,
`module_overrides?`, `skills?`; `recompile` repeats the subset that can
change on a profile/mode switch (full signatures in
`src/swarmy/core/engine.py`).

`build` runs three steps: `_interrupt_matrix` (render the arch §7.2 gates
over the session registry), `build_skills_backend(skills,
module_skills_routes(modules))` (the composite backend), `_middleware_stack`
(the ordered middleware list), then `_compile`. `recompile` repeats the
same steps **on the same checkpointer connection**, so the thread state and
every pending interrupt survive; the skills composite is kept from the
build (`self._skills`), the module roster is the one the engine was built
with (`self.modules`) — a profile/mode switch never changes the skills
surface. Enforced by the build/recompile/mode-switch tests in
`tests/unit/core/test_session.py`.

### The single L0 call site

`Engine._compile` is the only place swarmy touches the untyped L0 surface
(G3) — enforced by `test_create_deep_agent_has_exactly_one_call_site`
(`tests/unit/test_architecture.py`) — and the only call site in the whole
codebase (the verbatim call lives at `src/swarmy/core/engine.py`). It maps
the assembled parts onto `create_deep_agent` kwargs: `model`,
`system_prompt`, `tools` (the orchestrator tool callables),
`backend=skills_backend`, `skills=skills.sources` (orchestrator container),
`subagents` (gate-normalized by `_normalize_subagent_gates`),
`middleware` (the ordered stack), `interrupt_on` (the rendered matrix),
`checkpointer=AsyncSqliteSaver(checkpointer_connection)`.

The per-file ruff/ty relaxations (`ANN401`, `Any`) exist for
`src/swarmy/core/engine.py` alone; everything else in `swarmy` stays fully
typed. The checkpointer is the L0 `AsyncSqliteSaver` over the session
database's dedicated `checkpointer` connection (checkpoints live in
`memory.sqlite`, AD-6).

### Middleware stack order

```text
orchestrator graph (build and recompile share the stack)
  GuardrailMiddleware(pipeline, projector=projector)
      │  pre-connect guardrail evaluation; deny feedback sanitized by the
      │  session projector (deny bypasses the inner projector, #39)
  ProjectorMiddleware(projector, tool_classes=PLATFORM_TOOL_BUDGET_CLASSES)
      │  §6.8 budgets on tool envelopes (http_preview for http_* tools,
      │  memory_result for read-model tools)
  correlation_middleware            (the orchestrator's CorrelationMiddleware)
      │  task() correlation, TaskRequested/TaskCompleted journaling,
      │  undelivered-nudge notices, delegation ledger
  TodoListMiddleware()
      │  write_todos tool + todos state key (the Progress & Plans panel);
      │  before the error wrapper so that stays innermost
  ToolErrorFeedbackMiddleware()
      │  innermost: recoverable tool-body failures reach the model as
      │  feedback instead of aborting the run
```

Every assembled **subagent** (built by the module loader, not the engine)
carries the same first two and last one, with `NudgeMiddleware` in the
position the orchestrator gives `CorrelationMiddleware` — no
`TodoListMiddleware` and no correlation (delegation is an orchestrator-only
concept):

```text
subagent (assembled in src/swarmy/modules/loader.py)
  GuardrailMiddleware(pipeline, projector=projector)
  ProjectorMiddleware(projector, tool_classes=PLATFORM_TOOL_BUDGET_CLASSES)
  NudgeMiddleware(nudges)          # operator nudges drained before each model call
  ToolErrorFeedbackMiddleware()
```

The order (and `ToolErrorFeedbackMiddleware` innermost) is enforced by the
middleware-stack tests in `tests/unit/core/test_session.py` and
`tests/unit/modules/test_loader.py`.

### Interrupt matrix normalization

`_interrupt_matrix` renders the gates through
`build_interrupt_config(profile, tool_registry.risk_classes(), mode=mode,
significant_tools=significant_tools, module_overrides=module_overrides)` —
the profile × mode × registry matrix of arch §7.2. On top of that,
`_normalize_subagent_gates` (Issue #60) rewrites every subagent's manifest
gates before they reach L0:

- a plain `True` entry becomes an `InterruptOnConfig` offering exactly
  `ALLOWED_DECISIONS` (the platform's `approve`/`reject`/`edit` set — a bare
  `True` in langchain's HITL middleware would additionally enable the L0
  `respond` decision the platform deliberately does not offer);
- explicit dict entries keep their shape but any `"respond"` entry is
  filtered out of `allowed_decisions`;
- `False` passes through; inputs are untouched (copies are returned).

Enforced by `test_subagent_gates_carry_the_swarmy_decision_set`
(`tests/unit/core/test_session.py`) and the decision-vocabulary tests in
`tests/unit/core/test_hitl.py`.

### Skills backend mounting

`build_skills_backend(skills, module_routes)` builds one `CompositeBackend`
over the default `StateBackend` carrying the read-only `/skills/` route of
the orchestrator container plus one `/module-skills/<name>/` route per
module carrying `skills/`. The call passes `backend=` always (when skills
exist) and `skills=skills.sources` for the orchestrator's own
`SkillsMiddleware`; L0 builds every subagent's `SkillsMiddleware` on the
same backend — `mode: fork` subagents inherit the orchestrator sources,
`isolated` ones resolve their module's route. With neither orchestrator nor
module skills the arguments are `None`/omitted and the graph compiles with
the default `StateBackend` (the pre-skills assembly). Disk paths are never
passed as skill sources — the default `StateBackend` cannot read them
(AD-10). Enforced by `tests/unit/core/test_skills.py` and the skills
mounting tests in `tests/unit/core/test_session.py`.

## Error Handling

- A failure inside `build`/`recompile` propagates to `_compose`, which the
  session's open/resume handlers turn into `close()`-then-re-raise — a
  typed start error, no leaked checkpointer connection.
- The untyped L0 seams are marked with `ty: ignore[invalid-argument-type]`
  comments exactly at the `subagents=`/`middleware=` arguments;
  swarmy-side values are validated by the loader/pipeline before reaching
  this point.
- The engine owns no session components itself — it borrows the session's
  (one owner: `Session`); it holds no cleanup responsibility beyond the
  borrowed checkpointer connection.

## Invariants

- `create_deep_agent` is called from exactly one place in the codebase:
  `Engine._compile` — enforced by
  `test_create_deep_agent_has_exactly_one_call_site`.
- `recompile` compiles on the same checkpointer connection the engine was
  built with — thread state and pending interrupts survive a
  profile/mode switch (enforced by `tests/unit/core/test_session.py`).
- The middleware stack order is fixed:
  Guardrail → Projector → Correlation → TodoList → ToolErrorFeedback
  (orchestrator), with `ToolErrorFeedbackMiddleware` always innermost.
- The orchestrator carries the same guardrail/projector middleware pair as
  every subagent; its tools pass the guardrail pipeline on equal terms.
- No subagent gate ever offers the L0 `respond` decision — operator
  feedback rides `reject`/`edit` payloads only — enforced by
  `test_subagent_gates_carry_the_swarmy_decision_set`.
- The skills composite is part of the assembly, not of the profile/mode
  switch: a recompiled graph keeps the orchestrator container and every
  module route — enforced by `tests/unit/core/test_skills.py`.
- `Engine` performs no LLM calls, no I/O and no event emission — it only
  assembles.

## Related Specs

- [README.md](README.md) — the compose step that calls `Engine.build` and
  the `set_mode` seam that calls `recompile`.
- [runtime.md](runtime.md) — the runtime that executes the compiled graph
  and swaps onto the recompiled one.
- [../memory.md](../memory.md) — the `memory.sqlite` subsystem that hosts
  the checkpointer connection.
- [../../architecture/layers.md](../../architecture/layers.md) — the L0
  boundary this module exists to encapsulate.
- [../../decisions/001-deepagents-harness-pin.md](../../decisions/001-deepagents-harness-pin.md) — the
  harness decision (pin, no-fork, wrapper set) behind the seam.
- [../../decisions/002-single-file-sqlite-session-storage.md](../../decisions/002-single-file-sqlite-session-storage.md) — why the
  checkpointer connection points at `memory.sqlite`.
