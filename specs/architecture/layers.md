# Layers

## Context

swarmy is built on a three-layer architecture whose whole point is isolation: the
L0 agent harness (deepagents over LangChain/LangGraph) is a pinned external
dependency that must never be forked or patched, the L1 domain core carries every
security-relevant behavior (guardrails, scope, memory, projection), and the L2
interface (TUI + CLI) renders without ever touching the harness. The import rules
are not style preferences — they are the mechanism that keeps the security
perimeter out of reach of the presentation layer and the L0 stack confined to a
small set of audited wrapper files.

Every rule in this document is enforced continuously by
`tests/unit/test_architecture.py`: `test_no_import_rule_violations` parses every
`*.py` under `src/swarmy` with `ast` and checks it against the `RULES` table (the
gate is itself tested — a copy of the tree with one injected violation per rule
family must fail it — so it is not a silent no-op).

## The Three Layers

### L0 — agent harness (external, pinned)

The deepagents distribution on top of LangChain + LangGraph, pinned
`>=0.7.41,<0.8` (enforced by `test_deepagents_dependency_pin_is_declared`,
`tests/unit/test_packaging.py`), called from exactly one call site
(`src/swarmy/core/engine.py` — enforced by
`test_create_deep_agent_has_exactly_one_call_site`,
`tests/unit/test_architecture.py`). It is a dependency, never a fork: only the
documented extension points of `create_deep_agent` are used — `model`,
`system_prompt`, `tools`, `backend`, `skills`, `subagents`, `middleware`,
`interrupt_on`, `checkpointer`.

Everything L0 that swarmy touches lives in a closed set of nine module-level
wrapper files plus one lazy function-local import — enforced by
`test_l0_imports_are_confined_to_the_wrapper_set`
(`tests/unit/test_architecture.py`, which pins `L0_WRAPPER_FILES` exactly and
that the module loader imports no L0 root itself):

- `src/swarmy/core/engine.py`, `src/swarmy/core/runtime.py`,
  `src/swarmy/core/hitl.py`, `src/swarmy/core/nudges.py`,
  `src/swarmy/core/skills.py`, `src/swarmy/core/mcp.py`,
  `src/swarmy/guardrails/pipeline.py`, `src/swarmy/tools/projector.py`,
  `src/swarmy/tools/errors.py` — the module-level wrappers; the L0 surface each
  binds is its own import list
- `src/swarmy/core/session.py` (`_chat_model`) — the lazy, function-local
  `init_chat_model` import, the judge model seam

The module loader is *permitted* to import L0 (the `swarmy.modules` rule sets no
`forbid_l0` — L0 is allowed package-wide) but does not need to: it composes
subagents from the wrappers above.

### L1 — domain core

`src/swarmy/{core,events,memory,tools,guardrails,modules,report}` plus the
repository-root `agents/` and `skills/` containers that ship inside the wheel as
`swarmy/agents` and `swarmy/skills` (hatch force-include — pinned by
`tests/unit/test_packaging.py`).

- `memory` — the persistence leaf: Pydantic domain models, `MemoryStore` (domain
  tables), `Fts5SearchIndex`, the single `MIGRATIONS` list in
  `memory/schema.py`.
- `events` — the event envelope/registry, the append-only
  `JournalWriter`/`JournalReader`, the in-process `EventBus`, the
  `make_emit_tool` factory.
- `tools` — the execution perimeter: HTTP client and race-burst sender
  (`tools/http/`), `ContextProjector`, `ScopeRegistry`, `ResourceLimiter`,
  platform tools, `ToolRegistry`.
- `guardrails` — the deterministic deny pipeline, its rule DSL, engine rules,
  invariant layer, and the LLM judge.
- `modules` — the data-only subagent module contract: manifest parsing,
  `ModuleLoader`, registry, the virtual `generalist`.
- `core` — the composition root: `Session` (config → components → engine),
  `Engine` (the L0 seam), `OrchestratorRuntime`, HITL, nudges, MCP, skills,
  prompts, config resolution.
- `report` — reads memory read-only to render `report.md`, wired into the engine
  from the CLI through the `report_tool_factory` seam (RD-7: `core` stays
  report-free).

Within L1 there is an internal sub-layering, visible in the enforced allowlists:
`memory.models` is the leaf; `events.models` sits on it; `tools`/`guardrails` sit
on both plus `core.database`; `modules` sits on `tools`/`guardrails`/`events`;
`core` is the only package allowed to import all of them.

### L2 — interface

- `swarmy.tui` — the Textual operator console. It reads the session exclusively
  through the `SessionView` facade (`src/swarmy/tui/state.py`) plus
  `events.models` and the `memory.models` leaf; the `Session` type itself
  appears only in `TYPE_CHECKING` blocks — enforced by
  `test_tui_imports_pull_no_core_or_l0` (`tests/unit/tui/test_state.py`).
- `swarmy.cli` — the argparse entry point and process composition root: start
  screen, config resolution, fresh-open/resume dispatch, report-tool wiring. L0
  and Textual imports stay lazy so `swarmy --help` never pulls either into the
  process — enforced by `test_cli_help_and_bare_start_pull_no_textual_or_l0`
  (`tests/unit/test_cli.py`).

## Inter-Package Import Rules

The rule table is executable: it is `RULES` in
`tests/unit/test_architecture.py`, and `test_no_import_rule_violations` checks
every file against it (the spec no longer restates the rows). Rules are keyed by
module-path prefixes; a module without its own row falls to the default root
row, so a brand-new package starts failing the moment it violates a boundary —
`test_every_source_has_a_rule` pins that no file is skipped. The direct-import
rule for the L0 stack compares the first dotted component of every import
against `L0_ROOTS` in the same file; the set is pinned to `uv.lock` by
`test_l0_roots_cover_every_locked_l0_distribution`, so a harness upgrade that
adds a new distribution root must update the set. Package layout (the seven L1
packages plus the `agents/` and `skills/` force-includes) is pinned by
`test_package_layout_matches_arch_3_1` (`tests/unit/test_architecture.py`).

### Verified nuances

These are the places where the raw import graph looks like a violation but is
not — each is an explicit rule exemption or a typing-only import:

- **`modules.loader` → `core.nudges` (runtime import)** — imports
  `NudgeInbox, NudgeMiddleware` at runtime to attach the nudge hook to every
  subagent; allowed because the modules rule forbids only `core.engine` and
  `tui`.
- **TUI `Session` references are `TYPE_CHECKING`-only** — `tui/state.py` and
  `tui/app.py` import `Session` solely for annotations; the runtime dependency
  is the `SessionView` facade object, not the Session class.
- **`report` holds `MemoryStore` only for typing** — the runtime call goes
  through an injected read-only store handle.
- **`memory`/`events` may import `core.database`** — the low-level SQLite
  wrapper below the domain packages, which is why both rows list it as allowed.
- **`cli.py` imports `tui` lazily inside functions** — the module-level import
  graph keeps `swarmy --help` free of both the L0 stack and Textual.

## Dependency Diagram

Dependencies point strictly downward; `memory.models` is the bottom of L1
(Pydantic + stdlib only). The full rule table is `RULES` in
`tests/unit/test_architecture.py`; its shape, one line per package:

- `core` — composition root, imports every L1 package
- `modules` — loader + manifest + generalist (→ tools, guardrails, events,
  core.nudges; never `core.engine`, never tui)
- `guardrails` — pipeline + DSL + judge + invariants (→ tools.projector,
  events; never `memory.{store,schema,search}`, never tui)
- `tools` — HTTP perimeter + projector + scope + limits + platform (→ events,
  guardrails, memory models)
- `events` — envelope, journal, bus (→ memory.models, core.database)
- `memory` — models leaf, store, schema, FTS (→ pydantic, core.database)
- `report` — memory read-only (→ memory.models; MemoryStore typing-only)

## Invariants

The import-rule invariants are enforced by `test_no_import_rule_violations`
against the `RULES` table (`tests/unit/test_architecture.py`); the list keeps
only the statements and the two intents no machine checks:

- Dependencies point strictly downward: L2 → L1 → L0, never the reverse. No
  swarmy import exists inside any L0 distribution (not machine-checked — that
  would scan site-packages; the pin and upgrade discipline cover it).
- `swarmy.memory.models` imports only pydantic and the standard library — no
  swarmy import at all, own package included.
- `swarmy.tui` imports exactly three swarmy targets at runtime:
  `swarmy.core.session` (the `SessionView` subject, typing-only),
  `swarmy.events.models`, `swarmy.memory.models`.
- `swarmy.core` never imports `swarmy.tui`, `swarmy.report`, or
  `swarmy.cli`; the report tool reaches the engine only through the
  `report_tool_factory` callable injected by `cli.py`, so `core` stays
  report-free (RD-7).
- `swarmy.modules.*` never imports `swarmy.core.engine`; a subagent module is
  added to a session without engine changes.
- `swarmy.guardrails.*` never imports `memory.store`, `memory.schema`, or
  `memory.search`; guardrail code reads memory models only.
- `swarmy.report` never imports `core`, `tools`, or `tui`, and holds no write
  path into memory.
- Direct L0 imports exist only in the nine wrapper files plus the lazy
  `_chat_model` import in `src/swarmy/core/session.py` (the judge model seam) —
  enforced by `test_l0_imports_are_confined_to_the_wrapper_set`.
- Every `*.py` file under `src/swarmy` maps to a `RULES` row, including files
  of packages that do not exist yet — enforced by `test_every_source_has_a_rule`.
- The L0 stack is pinned (`>=0.7.41,<0.8` — enforced by
  `test_deepagents_dependency_pin_is_declared`,
  `tests/unit/test_packaging.py`) and upgraded only through
  `make upgrade-deepagents`; the harness is never forked or monkey-patched, and
  only its documented extension points are used.
- `swarmy --help` imports no L0 and no Textual code — enforced by
  `test_cli_help_and_bare_start_pull_no_textual_or_l0`
  (`tests/unit/test_cli.py`).

## Anti-Patterns

All import anti-patterns below fail the gate (`test_no_import_rule_violations`);
they are listed for the reasoning, not the detection:

- **Importing the L0 stack outside the wrapper files** — compose through
  `Engine`, the middleware wrappers, or `core/runtime.py` instead.
- **Reaching around `SessionView` from the TUI** — importing `core.engine`,
  `core.runtime`, `events.bus`, or `memory.store` in a `tui` module couples the
  presentation layer to the runtime.
- **Importing `core.engine` from module code** — the module contract is
  data-only; a module that needs engine behavior is a platform change, not a
  module.
- **Letting `core` grow upward imports** — the report seam
  (`report_tool_factory`) exists precisely so `core` stays report-free.
- **Sneaking runtime coupling through `TYPE_CHECKING`** — annotation-only
  imports are exempt because they create no runtime dependency; using one to
  type a class you also instantiate or call breaks the boundary in spirit and
  usually fails `ty`/ruff TC rules.
- **Adding a new L0 distribution without registering its import root** — a
  missing `L0_ROOTS` root lets L0 imports bypass every `forbid_l0` rule;
  `test_l0_roots_cover_every_locked_l0_distribution` pins the set to `uv.lock`.
- **Forking or patching deepagents** — locks the project out of upgrades; every
  extension point used (middleware, `interrupt_on`, `skills`, `subagents`,
  `tools`, `checkpointer`, `response_format`) is documented upstream.

## Related Specs

- [data-flow.md](data-flow.md) — the six canonical flows these layers carry.
- [security-model.md](security-model.md) — the trust model these layers exist
  to protect.
- [META.md](../META.md) — document formats and update rules (this file follows
  the Architecture template).
- `tests/unit/test_architecture.py` — the executable form of the import table.
- [../decisions/001-deepagents-harness-pin.md](../decisions/001-deepagents-harness-pin.md) — the pinned,
  never-forked L0 decision behind the wrapper-set rule.
- [../decisions/006-data-only-module-contract.md](../decisions/006-data-only-module-contract.md) — the data-only
  module contract behind the modules-never-import-engine rule.
