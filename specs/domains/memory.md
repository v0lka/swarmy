# Memory

## Purpose

The memory domain is the session's durable knowledge: the single
`memory.sqlite` file hosting the domain tables (owned by `MemoryStore`),
the append-only `events` journal, four FTS5 search tables and the L0
checkpointer tables — one portable file, four subsystem connections, one
migration list.

## Key Files

- `src/swarmy/memory/models.py` — the domain entity models, draft input
  models, enums and `SearchHit`; the leaf module of the import graph.
- `src/swarmy/memory/store.py` — `MemoryStore`: the only writer of the
  domain tables; transaction discipline and `MemoryStoreBusy`.
- `src/swarmy/memory/schema.py` — `MIGRATIONS`: the single DDL migration
  list for the whole file, including the append-only journal triggers and
  the FTS sync triggers.
- `src/swarmy/memory/search.py` — `SearchIndex` protocol and
  `Fts5SearchIndex` (bm25 with a 10x title-column weight).
- `src/swarmy/core/database.py` — `Database`: applies `MIGRATIONS`, hands
  out the dedicated per-subsystem connections.
- `src/swarmy/tools/platform.py` — the `memory_*` platform tools that wrap
  the store and publish the events after a successful mutation.

## Core Types

The value enums (pinned by `tests/unit/memory/test_models.py`):
`Severity` = critical|high|medium|low|info; `FindingStatus` =
candidate|verified|rejected; `FindingType` = xss|stored_xss|sqli|auth|race;
`EvidenceKind` = http_request_response, plus `screenshot`/`har`/`grpc_file`
reserved for phase 2 (D20).

The ten entity models (`_DomainModel` base: `extra="forbid"`, references
are `int` primary keys, never object graphs — fields pinned by
`tests/unit/memory/test_models.py`, shapes in
`src/swarmy/memory/models.py`): `Target`, `ScopeEntry`, `Endpoint`,
`Parameter`, `Finding`, `Evidence`, `AttackNode`, `AttackEdge`, `Note`,
`Fact`. Notables: `Finding.severity` is mandatory (D14); `Evidence`
carries `kind` + `session_paths` relative to the session dir;
`AttackNode.kind` = precondition|finding|goal; `AttackEdge.kind` =
requires|enables|leads_to; `ScopeEntry` carries
`origin: config|operator`.

Draft models validate tool/store input before a mutation (no
server-assigned ids) — `FindingDraft` (severity mandatory, D14),
`EndpointDraft` (parameters appended on upsert), and their siblings, all
in `src/swarmy/memory/models.py`.

The store surface (16 public methods; the platform-tool-wrapped 8 are
`search`, `get`, `upsert_endpoint`, `save_finding`,
`update_finding_status`, `link_attack_node`, `add_fact`, `add_note`;
`save_target`, `add_evidence` and the `list_*` readers have none — they
serve the session composition root, the evidence recorder, `session_info`
and the report generator) — the method surface is pinned by
`tests/unit/memory/test_store.py` and `tests/unit/tools/test_platform.py`.
`get` raises `KeyError` when absent; `update_finding_status` takes an
optional severity. `MemoryStoreBusy(RuntimeError)`: a multi-step memory
mutation could not start its write transaction.

The finding lifecycle transition matrix enforced by
`update_finding_status` (pinned by `tests/unit/memory/test_store.py`):
candidate → verified | rejected; verified → rejected; re-setting the
current status is allowed (the severity-update path); any other
transition raises `ValueError`.

Search: `SearchHit` carries `entity_type` ("endpoints"|"findings"|"facts"|
"notes"), `id`, `title_snippet`, `score` (higher is better: -bm25 with a
title-match boost); `Fts5SearchIndex` implements the `SearchIndex`
protocol (`index_up`, `search`) over the dedicated search connection.

Migrations — `MIGRATIONS` is the single list for the whole file (RD-8;
currently `[(1, _MIGRATION_1_DDL)]`), applied transactionally by
`Database.open()` — enforced by `tests/unit/memory/test_schema.py` and
`tests/unit/core/test_database.py`.

## Flow

A finding flows from a subagent tool call to durable storage and the
journal (the platform tool publishes the event — the store never does) —
enforced by `tests/unit/tools/test_platform.py` and
`tests/unit/memory/test_store.py`:

```text
memory_save_finding(draft)                     src/swarmy/tools/platform.py
  ├─ FindingDraft validation (strict, extra="forbid")
  ├─ store.save_finding(draft)                 src/swarmy/memory/store.py
  │    ├─ endpoint_ref exists? evidence_refs all exist?   (else ValueError,
  │    │    agent-addressable, naming every missing id)
  │    ├─ BEGIN IMMEDIATE (bounded retry + jitter; exhaustion → MemoryStoreBusy)
  │    ├─ INSERT findings (status = "candidate", created_at = now UTC)
  │    ├─ UPDATE evidence SET finding_ref = ?  (attach referenced rows)
  │    └─ COMMIT / ROLLBACK on any error
  └─ emit("FindingCandidate", {...})           platform source, journal-first
```

FTS rows stay in sync automatically — the schema's `AFTER INSERT` /
`AFTER UPDATE` triggers on `endpoints`, `findings`, `facts` and `notes`
rewrite the `fts_*` documents (`index_up` is only the manual repair path)
— enforced by `tests/unit/memory/test_schema.py`. A search query is
tokenized into OR-joined double-quoted FTS5 terms (quoting neutralizes
FTS5 syntax — arbitrary input can never change the shape of the MATCH
expression), ranked by `bm25(fts_*, 10.0, 1.0)` and sorted best-first —
enforced by `tests/unit/memory/test_search.py`.

## Invariants

- `MemoryStore` is the only writer of the domain tables; `Fts5SearchIndex`
  owns the FTS tables; the events journal is written only by
  `JournalWriter`; LangGraph checkpoints only through the L0 checkpointer
  — enforced by `tests/unit/memory/` and the import rules
  (`tests/unit/test_architecture.py`).
- Every logical subsystem of `memory.sqlite` gets exactly one dedicated
  connection (`memory`, `events`, `search`, `checkpointer` — AD-6), all
  opened through `Database` with WAL, a 5 s busy timeout and enforced
  foreign keys — enforced by `tests/unit/core/test_database.py`.
- `MIGRATIONS` is the single migration list for the whole file; migrations
  are version-ordered, applied each in its own transaction, never edited
  in place; a file written by a newer schema is rejected
  (`DatabaseSchemaError`) — enforced by `tests/unit/core/test_database.py`
  and `tests/unit/memory/test_schema.py`.
- Every multi-step store mutation runs under `BEGIN IMMEDIATE` with a
  bounded retry; exhaustion surfaces as `MemoryStoreBusy`, an
  agent-addressable error, never a raw sqlite traceback — enforced by
  `tests/unit/memory/test_store.py`.
- Finding status follows the documented lifecycle — candidate → verified |
  rejected, verified → rejected; re-setting the current status is allowed
  (the severity-update path); any other transition raises `ValueError`.
- Missing reference validation is agent-addressable: `save_finding` lists
  every missing `evidence_refs` id and names a missing `endpoint_ref`
  instead of surfacing a raw FK error — enforced by
  `tests/unit/memory/test_store.py`.
- `link_attack_node` creates the node and its edges in one transaction —
  an unknown reference rolls back the whole operation (no node, no edges).
- `swarmy.memory.models` imports only pydantic and the standard library
  (the leaf of the import graph) — enforced by the `RULES` leaf row
  (`tests/unit/test_architecture.py`).
- The store publishes no events; the platform `memory_*` tools publish
  after a successful mutation (`EndpointsDiscovered`/`EndpointUpdated`,
  `FindingCandidate`, `FindingVerified`/`FindingRejected`,
  `AttackTreeUpdated`) — enforced by `tests/unit/tools/test_platform.py`.
- The DDL does not create the L0 checkpointer tables — their owner is the
  deepagents SQLite checkpointer — enforced by
  `tests/unit/core/test_database.py`.

## Configuration

| Key | Values | Default | Effect |
| --- | --- | --- | --- |
| `memory.search_backend` | `fts5` | `fts5` | v0.1 accepts `fts5` alone; anything else fails fast (the `vec` backend is the phase-2 seam) — enforced by `tests/unit/core/test_config.py` |
| `limits.max_body_bytes` | int | built-in default | evidence recorder body cap (evidence rows reference raw files) |

Multi-value fields (`tags`, `examples`, `evidence_refs`,
`auth_requirements`, `reproduction`, `session_paths`) travel as JSON TEXT;
datetimes as UTC ISO-8601 TEXT; every domain table has
`id INTEGER PRIMARY KEY AUTOINCREMENT` (arch §4.3 field-format rules) —
pinned by `tests/unit/memory/test_schema.py`.

## Extension Points

- A new domain entity requires the full vertical: a model in
  `src/swarmy/memory/models.py`, a new `(version, ddl)` pair appended to
  `MIGRATIONS` (never edit an applied migration), a store method, and a
  platform tool wrapper that publishes the matching event.
- A new search backend implements the `SearchIndex` protocol
  (`index_up` + `search`) — `Fts5SearchIndex` is the v0.1 implementation;
  the `memory.search_backend` key is the reserved seam for a vector
  backend.
- New read models go through `MemoryStore` (list_*/get) or
  `Fts5SearchIndex`; the report reads memory read-only through the store.
- `Database` takes the migration list as a constructor argument — tests
  and embedders inject their own lists; only `core/database.py` itself avoids
  the import — the composition root `core/session.py` imports `MIGRATIONS`
  from `swarmy.memory.schema` and passes it in.

## Related Specs

- [events.md](events.md) — the journal that shares this file, its
  append-only triggers and tolerant decoding.
- [session/README.md](session/README.md) — the compose steps that open the
  database, build the store/search index and save the target row.
- [session/engine.md](session/engine.md) — the L0 checkpointer connection
  on the same file (`AsyncSqliteSaver`).
- [../architecture/security-model.md](../architecture/security-model.md) —
  the raw-storage vs projected-context boundary this domain sits on.
- [../decisions/002-single-file-sqlite-session-storage.md](../decisions/002-single-file-sqlite-session-storage.md) — the single-file
  storage decision this domain implements.
- [../decisions/005-raw-storage-projected-llm-context.md](../decisions/005-raw-storage-projected-llm-context.md) — why memory rows
  stay raw (projection happens at the LLM boundary).
