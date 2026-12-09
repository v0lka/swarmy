# Specification Index

Navigation for the swarmy specification tree: find the spec that governs a change
before making it. Document formats, cross-reference rules, and the update protocol
are defined in [META.md](META.md); all links below are relative to `specs/`. A spec
that disagrees with the code is a defect in one of the two — determine which by
context and resolve it in the same change.

## Task → Spec

| Task | Start with | Also read |
| --- | --- | --- |
| Add a subagent module | [modules](domains/modules/README.md) | [module ↔ platform contract](contracts/module-platform.md), [built-in modules](domains/modules/builtins.md), [ADR-006](decisions/006-data-only-module-contract.md) |
| Add an event type | [events](domains/events.md) | [modules](domains/modules/README.md), [module ↔ platform contract](contracts/module-platform.md), [ADR-007](decisions/007-journal-first-event-fan-out.md) |
| Add a platform tool | [module ↔ platform contract](contracts/module-platform.md) | [modules](domains/modules/README.md) (`platform_tools` opt-in), [guardrails](domains/guardrails/README.md), [ADR-004](decisions/004-in-process-isolation-perimeter.md) |
| Change guardrail rules | [guardrails](domains/guardrails/README.md) | [modules](domains/modules/README.md) (`guardrails.yaml`), [ADR-003](decisions/003-guardrail-and-composition.md), [security model](architecture/security-model.md) |
| Change TUI panels | [operator console](domains/tui/README.md) | [chat column](domains/tui/chat-column.md), [SessionView contract](contracts/session-view-tui.md), [layers](architecture/layers.md) |
| Change memory schema | [memory](domains/memory.md) | [ADR-002](decisions/002-single-file-sqlite-session-storage.md), [session](domains/session/README.md) |
| Change config keys | [configuration](domains/configuration.md) | [session](domains/session/README.md), [cli](domains/cli.md), [start screen](domains/tui/start-screen.md) |
| Upgrade deepagents | [L0 contract](contracts/l0-deepagents.md) | [ADR-001](decisions/001-deepagents-harness-pin.md), [engine](domains/session/engine.md), [layers](architecture/layers.md) (`L0_ROOTS`) |
| Add MCP server handling | [mcp](domains/mcp.md) | [ADR-008](decisions/008-remote-mcp-trust-boundary.md), [configuration](domains/configuration.md), [security model](architecture/security-model.md) |
| Extend the HTTP client | [HTTP perimeter](domains/http-perimeter/README.md) | [race burst](domains/http-perimeter/race-burst.md), [data flow](architecture/data-flow.md), [security model](architecture/security-model.md) |
| Add an orchestrator skill | [skills](domains/skills.md) | [layers](architecture/layers.md) (the `core/skills.py` L0 wrapper) |
| Change HITL gates or strictness profiles | [HITL gates](domains/guardrails/hitl.md) | [guardrails](domains/guardrails/README.md), [ADR-003](decisions/003-guardrail-and-composition.md) |
| Change context budgets or secret masking | [context projection](domains/context-projection.md) | [ADR-005](decisions/005-raw-storage-projected-llm-context.md), [security model](architecture/security-model.md), [configuration](domains/configuration.md) |
| Change report generation | [report](domains/report.md) | [cli](domains/cli.md) (`report_tool_factory`), [session](domains/session/README.md) |
| Change nudge delivery | [nudges](domains/nudges.md) | [runtime](domains/session/runtime.md), [chat column](domains/tui/chat-column.md) |
| Change resource limits (rps, concurrency, request budget) | [HTTP perimeter](domains/http-perimeter/README.md) | [session](domains/session/README.md), [data flow](architecture/data-flow.md) |
| Change engine wiring (middleware, subagent assembly) | [engine](domains/session/engine.md) | [L0 contract](contracts/l0-deepagents.md), [ADR-001](decisions/001-deepagents-harness-pin.md) |
| Change the event journal or bus | [events](domains/events.md) | [ADR-007](decisions/007-journal-first-event-fan-out.md), [data flow](architecture/data-flow.md) |
| Add a CLI flag or start-screen behavior | [cli](domains/cli.md) | [start screen](domains/tui/start-screen.md), [configuration](domains/configuration.md) |
| Change session lifecycle (fresh open, resume, autonomy modes) | [session](domains/session/README.md) | [runtime](domains/session/runtime.md), [cli](domains/cli.md) |

## Domain and Layer Dependencies

```
 L2  cli ──► tui  (tui reads L1 only through the SessionView
      │            facade, plus events.models + memory.models)
      ▼
 L1  session (engine + runtime) — the composition root, the
      only package allowed to import every L1 package; the
      engine-attached features (skills, MCP, nudges, HITL)
      are wired here through the L0 wrapper files
      ├── modules ──► tools, guardrails, events.models,
      │              core.nudges (the loader wires NudgeMiddleware)
      ├── guardrails ──► tools.projector, events.models
      ├── tools ──► events.models, guardrails.models,
      │              guardrails.invariants, memory.models
      │              (HTTP perimeter, projector,
      │              scope, limiter, platform tools)
      ├── events ──► memory.models  (journal + bus)
      ├── memory — the leaf: pydantic + stdlib only
      │
      ▼  only through the nine L0 wrapper files
 L0  deepagents harness — pinned (>=0.7.41,<0.8), never forked
```

All dependencies point strictly downward — L2 → L1 → L0, never the reverse.
`report` is the L1 outlier: it imports only memory models and is composed by
`cli` through the `report_tool_factory` seam; `core` never imports it. The
authoritative, test-enforced import table (`tests/unit/test_architecture.py`)
is [layers.md](architecture/layers.md); the trust model behind it is
[security-model.md](architecture/security-model.md).

## Directory

All 38 files of the specification tree. Keep this listing in sync when files
are added or removed ([META.md](META.md), Update Protocol).

```
specs/
├── INDEX.md                          this file — task → spec navigation
├── META.md                           spec formats and update rules
│
├── architecture/                     system-level concerns
│   ├── layers.md                     L0/L1/L2 hierarchy and import rules
│   ├── data-flow.md                  request lifecycle and event flow
│   └── security-model.md             trust boundaries, secrets, untrusted content
│
├── domains/                          by business domain
│   ├── session/
│   │   ├── README.md                 domain overview (entry point)
│   │   ├── engine.md                 deepagents engine wiring (the L0 seam)
│   │   └── runtime.md                orchestrator runtime, autonomy modes, limiter wiring
│   ├── events.md                     event envelope, journal, bus
│   ├── memory.md                     memory store, schema, FTS search
│   ├── context-projection.md         ContextProjector LLM-context sanitization
│   ├── http-perimeter/
│   │   ├── README.md                 domain overview (entry point)
│   │   └── race-burst.md             synchronized burst sender (AD-15)
│   ├── guardrails/
│   │   ├── README.md                 domain overview (entry point)
│   │   └── hitl.md                   human-in-the-loop gates and approval queue
│   ├── modules/
│   │   ├── README.md                 domain overview (entry point)
│   │   └── builtins.md               crawler, xss-detector, race-detector reference modules
│   ├── skills.md                     orchestrator skills container
│   ├── mcp.md                        remote MCP servers
│   ├── nudges.md                     operator nudges to running subagents
│   ├── report.md                     report generation
│   ├── tui/
│   │   ├── README.md                 domain overview (entry point)
│   │   ├── chat-column.md            chat column, agent chips, composer, HITL card
│   │   └── start-screen.md           start screen and config picker
│   ├── cli.md                        argparse CLI entry point
│   └── configuration.md              session.yaml resolution
│
├── contracts/                        cross-boundary interfaces
│   ├── l0-deepagents.md              L1 domain core ↔ L0 deepagents harness
│   ├── module-platform.md            subagent modules ↔ platform tools
│   └── session-view-tui.md           SessionView facade ↔ L2 TUI
│
└── decisions/                        Architecture Decision Records
    ├── _template.md                  ADR template
    ├── 001-deepagents-harness-pin.md               pinned L0 harness, never forked
    ├── 002-single-file-sqlite-session-storage.md   one SQLite file per session
    ├── 003-guardrail-and-composition.md            three-layer guardrail AND-composition
    ├── 004-in-process-isolation-perimeter.md       in-process isolation via the tool perimeter
    ├── 005-raw-storage-projected-llm-context.md    raw storage, projection at the LLM boundary
    ├── 006-data-only-module-contract.md            data-only module contract
    ├── 007-journal-first-event-fan-out.md          journal-first event fan-out
    └── 008-remote-mcp-trust-boundary.md            remote MCP trust boundary
```

Section counts: root 2 (`INDEX.md`, `META.md`) · architecture 3 · domains 21
(5 domain READMEs + 16 component or single-file specs) · contracts 3 ·
decisions 9 (`_template.md` + 8 ADRs).
