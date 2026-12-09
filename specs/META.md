# Specification System

This document defines the format, rules, and procedures for creating and maintaining project specifications. It is the source of truth for how specs are structured.

## Purpose

Specifications provide AI coding agents with deterministic context about system behavior, interfaces, and architectural decisions. They enable agents to make safe, informed changes without extensive codebase exploration.

## Principles

1. **Self-standing documents** — specs are NOT generated from code. They describe intended behavior; a discrepancy between spec and code indicates a bug (in the code or the spec — determine by context).
2. **Agent-optimized** — predictable structure, explicit cross-references, no filler prose. Every section has a purpose.
3. **Living documents** — updated after code changes that alter documented behavior. Never silently drifting.
4. **Domain-based** — organized by conceptual domains, NOT by file/directory structure.
5. **Contracts are first-class** — cross-boundary interfaces deserve their own documents.

## File Organization

```
specs/
├── META.md                          this file
├── INDEX.md                         navigation: task -> spec file(s)
│
├── architecture/                    system-level (layers, flows, security)
│   ├── layers.md                    L0/L1/L2 layer hierarchy and import rules
│   ├── data-flow.md                 request lifecycle and event flow
│   └── security-model.md            trust boundaries, secrets, untrusted content
│
├── domains/                         by business domain (NOT file structure)
│   ├── session/
│   │   ├── README.md                domain overview (entry point)
│   │   ├── engine.md                deepagents engine wiring (the L0 seam)
│   │   └── runtime.md               orchestrator runtime, autonomy modes, limiter wiring
│   ├── events.md                    event envelope, journal, bus (single-file domain)
│   ├── memory.md                    memory store, schema, FTS search (single-file domain)
│   ├── context-projection.md        ContextProjector LLM-context sanitization (single-file domain)
│   ├── http-perimeter/
│   │   ├── README.md                domain overview (entry point)
│   │   └── race-burst.md            synchronized burst sender (AD-15)
│   ├── guardrails/
│   │   ├── README.md                domain overview (entry point)
│   │   └── hitl.md                  human-in-the-loop gates and approval queue
│   ├── modules/
│   │   ├── README.md                domain overview (entry point)
│   │   └── builtins.md              crawler, xss-detector, race-detector reference modules
│   ├── skills.md                    orchestrator skills container (single-file domain)
│   ├── mcp.md                       remote MCP servers (single-file domain)
│   ├── nudges.md                    operator nudges to running subagents (single-file domain)
│   ├── report.md                    report generation (single-file domain)
│   ├── tui/
│   │   ├── README.md                domain overview (entry point)
│   │   ├── chat-column.md           chat column, agent chips, composer, HITL card
│   │   └── start-screen.md          start screen and config picker
│   ├── cli.md                       argparse CLI entry point (single-file domain)
│   └── configuration.md             session.yaml resolution (single-file domain)
│
├── contracts/                       interfaces between layers
│   ├── l0-deepagents.md             L1 domain core <-> L0 deepagents harness
│   ├── session-view-tui.md          SessionView facade <-> L2 TUI
│   └── module-platform.md           subagent modules <-> platform tools
│
└── decisions/                       Architecture Decision Records
    ├── _template.md                 ADR template
    ├── 001-deepagents-harness-pin.md
    ├── 002-single-file-sqlite-session-storage.md
    ├── 003-guardrail-and-composition.md
    ├── 004-in-process-isolation-perimeter.md
    ├── 005-raw-storage-projected-llm-context.md
    ├── 006-data-only-module-contract.md
    ├── 007-journal-first-event-fan-out.md
    └── 008-remote-mcp-trust-boundary.md
```

There is no `WORKFLOW.md`: the repository's `AGENTS.md` is the documented entry point for how agents work with specs. This tree is self-standing — `docs/development/` (spec.md, architecture.md, roadmap.md) remains the historical design canon; the specs describe current behavior and do not duplicate it.

## Naming Conventions

- Files: `kebab-case.md`
- Directories within `domains/`: created when a domain requires multiple files
- `README.md` inside a domain directory: overview and entry point for that domain
- `_template.md` prefix: template files (not actual specs)
- ADR files: `NNN-kebab-case-slug.md` (three-digit number, kebab-case slug; numbers are unique tree-wide — a duplicate reaching the tree is resolved by renumbering the second-landed record)

## Document Formats

### Domain README (`domains/*/README.md` or `domains/*.md`)

Required sections in order:

```markdown
# [Domain Name]

## Purpose

1-3 sentences. What this domain does in the system.

## Key Files

- `path/from/repo/root/file.ext` — role description

## Core Types

Key type definitions (code blocks) with brief explanations.

## Flow

ASCII diagram or numbered sequence showing the primary happy path.

## Invariants

Bullet list of properties that ALWAYS hold. Use affirmative phrasing.

## Configuration

Key parameters from configuration with defaults and valid values.

## Extension Points

How to add new behavior without breaking existing functionality.

## Related Specs

- [link](relative/path.md) — context of relationship
```

### Domain Detail (`domains/*/<name>.md`)

For individual components within a domain:

```markdown
# [Component Name]

## Role

1 sentence: what this component does within its domain.

## Key Files

- `path/to/file.ext` — description

## Behavior

Detailed description. May include:
- State machines (ASCII)
- Decision tables
- Pseudocode
- Sequence diagrams

## Error Handling

How this component handles and propagates errors.

## Invariants

Properties that always hold for this component.

## Related Specs

- [link](relative/path.md) — relationship context
```

### Contract (`contracts/*.md`)

```markdown
# Contract: [Layer A] <-> [Layer B]

## Boundary Rule

One sentence: direction of dependency and what is NOT allowed.

## Interfaces

| Interface | Package | Consumed By | Purpose |
| --------- | ------- | ----------- | ------- |

## Initialization

How components are wired together at startup.

## Data Flow Across Boundary

What data crosses the boundary, in what form, in which direction.

## Error Propagation

Rules for wrapping/transforming errors at this boundary.

## Breaking Change Checklist

If you change X, you MUST also update Y.
```

### Architecture (`architecture/*.md`)

```markdown
# [Topic]

## Context

Why this architectural aspect matters.

## [Main Content]

Diagrams, rules, descriptions. Structure varies by topic.

## Invariants

Architectural rules that must never be violated.

## Anti-Patterns

What NOT to do, with brief explanation of why.
```

### ADR (`decisions/NNN-slug.md`)

```markdown
# ADR-NNN: [Title]

## Status

Accepted | Superseded by [NNN](./NNN-slug.md)

## Context

The problem or question that required a decision.

## Decision

What was decided.

## Consequences

Positive and negative impacts on the codebase.

## Alternatives Considered

What was evaluated and why it was rejected.
```

## Cross-References

- Always use relative paths from `specs/` directory
- Format: `[display text](relative/path.md)`
- For intra-file section references: `[display text](relative/path.md#section-name)` (lowercase, hyphens)
- When referencing source code: backtick path from repo root, e.g. `src/swarmy/core/engine.py`

## Update Protocol

### When to update specs

- After any change that alters documented behavior
- After adding/removing/renaming interfaces that appear in a contract
- After changing architectural boundaries or invariants
- After a decision that passes the ADR bar — constrains work beyond the immediate change (cross-domain, cross-cutting, or hard to reverse) AND had real alternatives considered and rejected, or contradicts/supersedes an existing ADR or documented invariant — create an ADR; otherwise record it in the affected domain spec

### How to update

1. Read the current spec fully before modifying
2. Preserve the document format (sections, ordering) defined in this META.md
3. Update cross-references if file paths changed
4. After adding or removing a spec file, update `INDEX.md`
5. ADRs with `Status: Accepted` are immutable; create a new ADR to supersede

### Validation checklist

- [ ] All sections from the template are present
- [ ] Cross-references point to existing files
- [ ] Code paths in Key Files are accurate
- [ ] Invariants are stated affirmatively
- [ ] INDEX.md reflects the current file set
