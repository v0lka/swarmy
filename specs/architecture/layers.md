# Layers

## Context

swarmy is built on a three-layer architecture whose whole point is isolation: the
L0 agent harness (deepagents over LangChain/LangGraph) is a pinned external
dependency that must never be forked or patched, the L1 domain core carries every
security-relevant behavior (guardrails, scope, memory, projection), and the L2
interface (TUI + CLI) renders without ever touching the harness. The import rules
below are not style preferences — they are the mechanism that keeps the security
perimeter out of reach of the presentation layer and the L0 stack confined to a
small set of audited wrapper files. Every rule in this document is enforced
continuously by `tests/unit/test_architecture.py`, which parses every `*.py` under
`src/swarmy` with `ast` and checks it against the dependency table (the gate is
itself tested: a copy of the tree with one injected violation per rule family must
fail the test, so it is not a silent no-op).

## The Three Layers

### L0 — agent harness (external, pinned)

The deepagents distribution `>=0.7.41,<0.8` on top of LangChain + LangGraph. It is
a dependency, never a fork: swarmy uses only the documented extension points of
`create_deep_agent` — `model`, `system_prompt`, `tools`, `backend`, `skills`,
`subagents`, `middleware`, `interrupt_on`, `checkpointer`
(`src/swarmy/core/engine.py:382`). Everything L0 that swarmy touches lives in a
closed set of nine module-level wrapper files plus one lazy function-local
import (verified by grep over `src/swarmy`):

| Wrapper file | L0 surface it binds |
| --- | --- |
| `src/swarmy/core/engine.py` | `create_deep_agent`, `TodoListMiddleware`, `AsyncSqliteSaver` |
| `src/swarmy/core/runtime.py` | `AgentMiddleware`, messages, `RunnableConfig`, `GraphInterrupt`, `Command` |
| `src/swarmy/core/hitl.py` | `langgraph.types.Command` (the resume value) |
| `src/swarmy/core/nudges.py` | `AgentMiddleware.abefore_model`, `HumanMessage` |
| `src/swarmy/core/skills.py` | `deepagents.backends` (`CompositeBackend`, `FilesystemBackend`, `StateBackend`) |
| `src/swarmy/core/mcp.py` | `langchain_mcp_adapters` `MultiServerMCPClient` |
| `src/swarmy/guardrails/pipeline.py` | `AgentMiddleware` (the `GuardrailMiddleware` wrapper) |
| `src/swarmy/tools/projector.py` | `AgentMiddleware`, `ToolMessage`, `Command` (the `ProjectorMiddleware` wrapper) |
| `src/swarmy/tools/errors.py` | `AgentMiddleware`, `ToolMessage`, `GraphBubbleUp` (the `ToolErrorFeedbackMiddleware` wrapper) |
| `src/swarmy/core/session.py` (`_chat_model`) | `langchain.chat_models.init_chat_model` — lazy, function-local (the judge model seam, session.py:1518) |

The module loader (`src/swarmy/modules/loader.py`) is *permitted* to import L0 by
the gate (the `swarmy.modules` rule sets no `forbid_l0` — L0 is allowed
package-wide) but does not need to: it composes subagents
from the wrappers above and imports no L0 root itself.

### L1 — domain core

`src/swarmy/{core,events,memory,tools,guardrails,modules,report}` plus the
repository-root `agents/` and `skills/` containers that ship inside the wheel as
`swarmy/agents` and `swarmy/skills` (hatch `force-include`, pinned by
`tests/unit/test_packaging.py`).

- `memory` — the persistence leaf: Pydantic domain models, `MemoryStore` (domain
  tables), `Fts5SearchIndex`, and the single `MIGRATIONS` list in
  `memory/schema.py`.
- `events` — the event envelope/registry (`events.models`), the append-only
  `JournalWriter`/`JournalReader`, the in-process `EventBus`, and the
  `make_emit_tool` factory.
- `tools` — the execution perimeter: HTTP client and race-burst sender
  (`tools/http/`), `ContextProjector`, `ScopeRegistry`, `ResourceLimiter`,
  platform tools (`tools/platform.py`), and the `ToolRegistry`.
- `guardrails` — the deterministic deny pipeline, its rule DSL, engine rules,
  invariant layer, and the LLM judge.
- `modules` — the data-only subagent module contract: manifest parsing,
  `ModuleLoader`, registry, and the virtual `generalist`.
- `core` — the composition root: `Session` (config → components → engine),
  `Engine` (the L0 seam), `OrchestratorRuntime`, HITL, nudges, MCP, skills,
  prompts, config resolution.
- `report` — reads memory read-only to render `report.md` (wired into the engine
  from the CLI through the `report_tool_factory` seam, RD-7: `core` stays
  report-free).

Within L1 there is an internal sub-layering, visible in the enforced allowlists:
`memory.models` is the leaf; `events.models` sits on it; `tools`/`guardrails` sit
on both plus `core.database`; `modules` sits on `tools`/`guardrails`/`events`;
`core` is the only package allowed to import all of them.

### L2 — interface

- `swarmy.tui` — the Textual operator console. It reads the session exclusively
  through the `SessionView` facade (`src/swarmy/tui/state.py`) plus
  `events.models` and the `memory.models` leaf; the `Session` type itself appears
  only in `TYPE_CHECKING` blocks.
- `swarmy.cli` — the argparse entry point and process composition root: start
  screen, config resolution, fresh-open/resume dispatch, and the report-tool
  wiring. L0 imports stay lazy so `swarmy --help` never pulls the harness into
  the process.

## Inter-Package Import Rules

The table below mirrors `RULES` in `tests/unit/test_architecture.py` (verified
against the actual imports of `src/swarmy` — no violations). Rules are keyed by
module-path prefixes; a module without its own row falls to the default root row,
so a brand-new package starts failing the moment it violates a boundary
(`test_every_source_has_a_rule` pins that no file is skipped).

| Module(s) | Allowed swarmy imports | Forbidden | L0 |
| --- | --- | --- | --- |
| `swarmy.memory.models` | *(leaf — none at all, own package included)* | everything from swarmy | not enforced by the gate (the leaf rule sets no `forbid_l0` — swarmy-import isolation only) |
| `swarmy.events.models` | `swarmy.memory.*` | everything else | forbidden |
| `swarmy.events.*` | `swarmy.events.*`, `swarmy.core.database` | everything else | forbidden |
| `swarmy.memory.{store,schema,search}`, `swarmy.memory.__init__` | `swarmy.memory.*`, `swarmy.core.database` | everything else | forbidden |
| `swarmy.tools.projector` | any swarmy except below | `swarmy.core.*`, `swarmy.modules.*`, `swarmy.tui.*` | **allowed** (L0 middleware wrapper) |
| `swarmy.tools.errors` | any swarmy except below | `swarmy.core.*`, `swarmy.modules.*`, `swarmy.tui.*` | **allowed** (L0 middleware wrapper) |
| `swarmy.tools.*` (default) | any swarmy except below | `swarmy.core.*`, `swarmy.modules.*`, `swarmy.tui.*` | forbidden |
| `swarmy.guardrails.pipeline` | any swarmy except below | `swarmy.memory.{store,schema,search}`, `swarmy.tui.*` | **allowed** (L0 middleware wrapper) |
| `swarmy.guardrails.*` (default) | any swarmy except below | `swarmy.memory.{store,schema,search}`, `swarmy.tui.*` | forbidden |
| `swarmy.modules.*` | any swarmy except below | `swarmy.core.engine`, `swarmy.tui.*` | allowed package-wide (the rule sets no `forbid_l0`) |
| `swarmy.core.*` | any swarmy except below | `swarmy.tui.*`, `swarmy.report.*`, `swarmy.cli.*` | allowed (the wrapper set) |
| `swarmy.report.*` | any swarmy except below | `swarmy.core.*`, `swarmy.tools.*`, `swarmy.tui.*` | forbidden |
| `swarmy.tui.*` | **only** `swarmy.core.session`, `swarmy.events.models`, `swarmy.memory.models` | everything else | forbidden |
| `swarmy.cli` | any swarmy (TUI imports are function-lazy by convention) | *(none)* | forbidden |
| default root row (`swarmy`, `__main__`) | any swarmy | `swarmy.tui.*` | forbidden |

The "L0" column is the direct-import rule for the L0 stack — the first dotted
component of every import is compared against `L0_ROOTS` in
`tests/unit/test_architecture.py` (`deepagents`, `langchain`, `langchain_core`,
`langchain_openai`, `langchain_anthropic`, `langchain_deepseek`,
`langchain_google_genai`, `langchain_mcp_adapters`, `langgraph`,
`langgraph_checkpoint*`, `langgraph_prebuilt`, `langgraph_sdk`, `langsmith`, …).
`L0_ROOTS` is pinned to `uv.lock` by a test, so a harness upgrade that adds a new
distribution root must update the set.

### Verified nuances

These are the places where the raw import graph looks like a violation but is
not — each is either an explicit rule exemption or a typing-only import:

- **`modules.loader` → `core.nudges` (runtime import)** —
  `src/swarmy/modules/loader.py:79` imports `NudgeInbox, NudgeMiddleware` at
  runtime to attach the nudge hook to every subagent. Allowed because the
  modules rule forbids only `core.engine` and `tui`.
- **TUI `Session` references are `TYPE_CHECKING`-only** —
  `src/swarmy/tui/state.py:44` and `src/swarmy/tui/app.py:106` import
  `swarmy.core.session.Session` solely for annotations. The gate treats imports
  inside `if TYPE_CHECKING:` as creating no runtime coupling; the TUI's runtime
  dependency is the `SessionView` facade object, not the Session class.
- **`report` holds `MemoryStore` only for typing** —
  `src/swarmy/report/generator.py:59` imports it inside `if TYPE_CHECKING:`;
  the runtime call goes through an injected read-only store handle.
- **`memory`/`events` may import `core.database`** —
  `src/swarmy/memory/store.py:44` imports `Database` TYPE_CHECKING-only;
  `core/database.py` is the low-level SQLite wrapper below the domain packages,
  which is why both the events and memory rows list it as allowed.
- **`cli.py` imports `tui` lazily inside functions** — the module-level import
  graph keeps `swarmy --help` free of both the L0 stack and Textual.

## Dependency Diagram

```
                     ┌─────────────────────────────┐
   process entry     │  L2  swarmy.cli (argparse)  │
                     │      swarmy.tui (Textual)   │
                     └──────┬───────────┬──────────┘
                            │ lazy      │ SessionView + events.models
                            │ imports   │ + memory.models (leaf types)
                     ┌──────▼───────────▼──────────┐
                     │  L1  domain core            │
                     │                             │
                     │  core ────────────┐         │
                     │   ▲     ▲         │         │
                     │   │     │         ▼         │
                     │ modules  guardrails  tools  │
                     │   │       │    ▲      │     │
                     │   │       │    │      │     │
                     │   ▼       ▼    ▼      ▼     │
                     │  events ──────► memory      │
                     │  report ─► memory (read)    │
                     └──────┬──────────────┬───────┘
                            │ 9 wrappers   │
                     ┌──────▼──────────────▼───────┐
                     │  L0  deepagents harness     │
                     │  (LangChain + LangGraph)    │
                     │  pinned, never forked       │
                     └─────────────────────────────┘

   core        : composition root — imports every L1 package
   modules     : ModuleLoader + manifest + generalist (→ tools, guardrails,
                 events.models, core.nudges; never core.engine, never tui)
   guardrails  : pipeline + DSL + judge + invariants (→ tools.projector,
                 events.models; never memory.{store,schema,search}, never tui)
   tools       : HTTP perimeter + projector + scope + limits + platform
                 (→ events.models, guardrails.models, guardrails.invariants,
                 memory.models)
   events      : envelope, journal, bus (→ memory.models, core.database)
   memory      : models leaf, store, schema, FTS (→ pydantic, core.database)
   report      : memory read-only (→ memory.models; MemoryStore typing-only)
```

Dependencies point strictly downward; `memory.models` is the bottom of L1
(Pydantic + stdlib only). The diagram's "9 wrappers" are the module-level
L0-touching files listed in the layer table above; the table's tenth row is
the lazy `_chat_model` import, not a wrapper.

## Invariants

- Dependencies point strictly downward: L2 → L1 → L0, and never the reverse —
  no `swarmy` import exists inside any L0 distribution.
- `swarmy.memory.models` imports only pydantic and the standard library; it
  contains no swarmy import at all, own package included.
- `swarmy.tui` imports exactly three swarmy targets at runtime:
  `swarmy.core.session` (the `SessionView` subject, typing-only), 
  `swarmy.events.models`, and `swarmy.memory.models`.
- `swarmy.core` never imports `swarmy.tui`, `swarmy.report`, or `swarmy.cli`;
  the report tool reaches the engine only through the `report_tool_factory`
  callable injected by `cli.py`.
- `swarmy.modules.*` never imports `swarmy.core.engine`; a subagent module is
  added to a session without engine changes.
- `swarmy.guardrails.*` never imports `memory.store`, `memory.schema`, or
  `memory.search`; guardrail code reads memory models only.
- `swarmy.report` never imports `core`, `tools`, or `tui`, and it holds no
  write path into memory.
- Direct L0 imports exist only in the nine wrapper files listed above plus the
  lazy `_chat_model` import in `src/swarmy/core/session.py` (the judge model
  seam); every other module reaches L0 through those wrappers.
- Every `*.py` file under `src/swarmy` maps to a row of the import-rule table,
  including files of packages that do not exist yet — the default root row
  catches them.
- The L0 stack is pinned (`>=0.7.41,<0.8`) and upgraded only through
  `make upgrade-deepagents`; the harness is never forked or monkey-patched, and
  only its documented extension points are used.
- `swarmy --help` imports no L0 and no Textual code: the CLI keeps the harness
  and the TUI behind function-local imports.

## Anti-Patterns

- **Importing the L0 stack outside the wrapper files** — a new domain module
  that does `from deepagents import …` (or any `langchain*`/`langgraph*`
  import) fails the gate; compose through `Engine`, the middleware wrappers,
  or `core/runtime.py` instead.
- **Reaching around `SessionView` from the TUI** — importing
  `core.engine`, `core.runtime`, `events.bus`, or `memory.store` in a `tui`
  module couples the presentation layer to the runtime and violates the
  three-target allowlist.
- **Importing `core.engine` from module code** — the module contract is
  data-only; a module that needs engine behavior is a platform change, not a
  module.
- **Letting `core` grow upward imports** — `from swarmy.tui import …` (or
  `report`, or `cli`) inside `core` inverts the layering; the report seam
  (`report_tool_factory`) exists precisely so `core` stays report-free.
- **Sneaking runtime coupling through `TYPE_CHECKING`** — annotation-only
  imports are exempt because they create no runtime dependency; using one as a
  workaround to type a class you also instantiate or call breaks the boundary
  in spirit and usually fails `ty`/`ruff` TC rules.
- **Adding a new L0 distribution without registering its import root** — the
  `L0_ROOTS` set in `tests/unit/test_architecture.py` is pinned to `uv.lock`;
  after a harness upgrade a missing root lets L0 imports bypass every
  `forbid_l0` rule.
- **Forking or patching deepagents** — vendoring the harness or monkey-patching
  its internals locks the project out of upgrades; every extension point used
  (middleware, `interrupt_on`, `skills`, `subagents`, `tools`, `checkpointer`,
  `response_format`) is documented upstream.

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
