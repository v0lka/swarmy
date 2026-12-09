# ADR-002: one SQLite file per session for domain, events, FTS and checkpoints

## Status

Accepted

## Context

A swarmy session is one run against one target and must be a **portable, auditable artifact**: the session folder opens on another machine with the same or an older build (arch §3.3), gets copied, archived and reviewed. The session needs durable storage for four kinds of state: domain tables (endpoints, findings, evidence rows, attack trees — `MemoryStore`), the append-only event journal, full-text search over the domain entities, and the LangGraph checkpoints that make HITL interrupts and the conversation resumable. The platform principles apply: P1 (a local tool, no infrastructure), P4 (minimal dependencies, one storage engine), and the hard invariant "no second storage engine for memory or events". Canon: spec.md §13 D2, architecture.md AD-6/AD-2.

## Decision

All four subsystems live in a single `memory.sqlite` file inside the session folder:

- Domain tables (written only by `MemoryStore`), the `events` journal (written only by `JournalWriter`), four FTS5 tables (owned by `Fts5SearchIndex`, kept in sync by schema triggers) and the L0 checkpointer tables (owned by deepagents' `AsyncSqliteSaver`) share the one file.
- Each logical subsystem gets exactly one dedicated aiosqlite connection (`memory`, `events`, `search`, `checkpointer`) through `Database` — WAL mode, a 5 s busy timeout, enforced foreign keys; concurrent multi-step writes serialize under `BEGIN IMMEDIATE` with a bounded retry (exhaustion surfaces as the agent-addressable `MemoryStoreBusy`).
- One migration list (`MIGRATIONS` in `src/swarmy/memory/schema.py`) owns the whole file's DDL except the checkpointer tables, whose owner is the L0 checkpointer; migrations are version-ordered, applied each in its own transaction, never edited in place, and a file written by a newer schema is rejected (`DatabaseSchemaError`).
- Search is SQLite FTS5 (bm25 ranking with a title-column weight) — keyword search, not semantic; `memory.search_backend` is the reserved seam for a future vector backend.
- The session folder is `memory.sqlite` + raw `evidence/<id>/` files + `report.md` + the `session.yaml` snapshot + `secrets.yaml` — everything needed to resume, audit or move the session.

See [memory.md](../domains/memory.md) for the storage layout this decision produces.

## Consequences

**Positive**

- One file = one portable session: copy, archive and audit are directory operations; resume reads one database; there is exactly one storage engine (invariant 3) and one backup point.
- Journal and domain rows are colocated, so cross-referencing an audit row with the domain state it describes is a join, not a file merge.
- FTS5 ships with SQLite — zero additional dependencies; the async driver (`aiosqlite`) and the official LangGraph checkpointer are the only added runtime pieces (AD-2).
- Dedicated per-subsystem connections plus WAL give concurrent readers with a single writer, matching the workload (many reads from the TUI/report, serialized writes from agent tools).

**Negative**

- Single-writer contention: bursts of writes from parallel delegations serialize through the write lock (mitigated by the busy timeout and the bounded retry, but a sustained write storm queues).
- The schema is partially foreign: the checkpointer tables are created and owned by L0, so the migration list must coexist with an externally managed table family.
- The file grows with the journal and domain rows for the whole session (deliberate — it is the audit trail; reads are indexed and ranged, and raw evidence bytes stay in `evidence/`, not the database).
- FTS5 is keyword-only; semantic recall (synonyms, phrasing) is absent until the phase-2 vector seam is used.

## Alternatives Considered

- **Separate files (journal and/or checkpoints in their own databases).** Rejected: the checkpointer needs an SQLite file anyway, so a second file would exist for no benefit; splitting state across files multiplies the consistency surface of every copy/resume/archive (a folder copied between a journal write and a domain write is silently inconsistent), and "one file = a portable session" (AD-6) is the simpler audit story.
- **A server DBMS (PostgreSQL or similar).** Rejected: against P1/P4 — a pentester's local tool must run with zero infrastructure to install, configure and keep secure; a server also breaks single-folder portability (the session would not be self-contained) and contradicts the local-only, NDA-friendly posture behind the model choice (D1).
- **A vector store (LanceDB or similar) for search, with the memory split that implies.** Rejected: "two stores instead of one" (D2) — a second engine violates the single-storage-engine invariant and doubles persistence, backup and consistency concerns; keyword FTS covers the v0.1 recon workflows (exact identifiers, paths, titles), with the `vec` backend reserved as a phase-2 seam rather than a speculative dependency.
