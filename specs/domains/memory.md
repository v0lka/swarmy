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

The value enums:

```python
class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"

class FindingStatus(StrEnum):
    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REJECTED = "rejected"

class FindingType(StrEnum):
    XSS = "xss"
    SQLI = "sqli"
    AUTH = "auth"
    RACE = "race"

class EvidenceKind(StrEnum):
    HTTP_REQUEST_RESPONSE = "http_request_response"
    SCREENSHOT = "screenshot"  # reserved, phase 2 (D20)
    HAR = "har"  # reserved, phase 2 (D20)
    GRPC_FILE = "grpc_file"  # reserved, phase 2 (D20)
```

The ten entity models (`_DomainModel` base: `extra="forbid"`, references
are `int` primary keys, never object graphs):

| Entity | Fields (beyond `id`) |
| --- | --- |
| `Target` | `base_url: HttpUrl`, `stack_metadata: dict[str, str]` |
| `ScopeEntry` | `kind: "domain"\|"ip_subnet"\|"port"\|"scheme"`, `value`, `origin: "config"\|"operator"` |
| `Endpoint` | `host` (full host:port), `method`, `path`, `auth_requirements`, `research_status`, `out_of_scope`, `notes` |
| `Parameter` | `endpoint_id`, `name`, `location: "query"\|"body"\|"header"`, `type`, `examples` |
| `Finding` | `type`, `status`, `severity` (mandatory, D14), `cvss_vector?`, `endpoint_ref?`, `evidence_refs`, `title`, `description`, `reproduction`, `created_by`, `created_at` |
| `Evidence` | `kind`, `session_paths` (relative to the session dir), `finding_ref?`, `metadata: dict[str, str]`, `created_at` |
| `AttackNode` | `kind: "precondition"\|"finding"\|"goal"`, `finding_ref?`, `title`, `description` |
| `AttackEdge` | `src`, `dst`, `kind: "requires"\|"enables"\|"leads_to"` |
| `Note` | `text`, `tags`, `author`, `created_at` |
| `Fact` | `subject`, `predicate`, `obj`, `tags`, `source`, `created_at` |

Draft models validate tool/store input before a mutation (no
server-assigned ids); representative shapes:

```python
class FindingDraft(_DraftModel):
    type: FindingType
    severity: Severity  # mandatory (D14)
    cvss_vector: str | None = None
    endpoint_ref: int | None = None
    evidence_refs: list[int] = Field(default_factory=list)
    title: str
    description: str
    reproduction: list[str] = Field(default_factory=list)
    created_by: str

class EndpointDraft(_DraftModel):
    host: str
    method: str
    path: str
    auth_requirements: list[str] = Field(default_factory=list)
    research_status: Literal["undiscovered", "probed", "analyzed"] = "undiscovered"
    out_of_scope: bool = False
    notes: str = ""
    parameters: list[ParameterDraft] = Field(default_factory=list)  # appended on upsert
```

The store surface (8 of the 16 public methods map to platform tools; `save_target`, `add_evidence` and the `list_*` readers have none — they serve the session composition root, the evidence recorder, `session_info` and the report generator):

```python
class MemoryStore:
    def __init__(self, db: Database, search: SearchIndex) -> None: ...

    async def save_target(self, base_url: str) -> Target: ...
    async def search(
        self, query: str, entity_types: list[SearchableEntity] | None = None, limit: int = 20
    ) -> list[SearchHit]: ...
    async def get(self, entity_type: EntityType, id: int) -> _DomainModel: ...  # KeyError when absent
    async def upsert_endpoint(self, draft: EndpointDraft) -> Endpoint: ...
    async def save_finding(self, draft: FindingDraft) -> Finding: ...
    async def update_finding_status(
        self, id: int, status: FindingStatus, severity: Severity | None = None
    ) -> Finding: ...
    async def link_attack_node(
        self, node: AttackNodeDraft, edges: Sequence[AttackEdgeDraft] = ()
    ) -> AttackNode: ...
    async def add_fact(self, draft: FactDraft) -> Fact: ...
    async def add_note(self, draft: NoteDraft) -> Note: ...
    async def add_evidence(self, draft: EvidenceDraft) -> Evidence: ...
    async def list_facts(self, subject: str) -> list[Fact]: ...
    async def list_endpoints(self, out_of_scope: bool | None = None) -> list[Endpoint]: ...
    async def list_findings(
        self, status: FindingStatus | None = None, severity: Severity | None = None
    ) -> list[Finding]: ...
    async def list_attack_nodes(self) -> list[AttackNode]: ...
    async def list_attack_edges(self) -> list[AttackEdge]: ...
    async def list_parameters(self, endpoint_id: int) -> list[Parameter]: ...

class MemoryStoreBusy(RuntimeError):
    """A multi-step memory mutation could not start its write transaction."""
```

The finding lifecycle transition matrix enforced by
`update_finding_status`:

```python
_ALLOWED_STATUS_TRANSITIONS: dict[FindingStatus, frozenset[FindingStatus]] = {
    FindingStatus.CANDIDATE: frozenset({FindingStatus.VERIFIED, FindingStatus.REJECTED}),
    FindingStatus.VERIFIED: frozenset({FindingStatus.REJECTED}),
    FindingStatus.REJECTED: frozenset(),
}
```

Search:

```python
class SearchHit(BaseModel):
    entity_type: SearchableEntity   # "endpoints" | "findings" | "facts" | "notes"
    id: int
    title_snippet: str
    score: float  # higher is better (-bm25 with a title-match boost)

class Fts5SearchIndex:
    def __init__(self, search_index_connection: aiosqlite.Connection) -> None: ...
    async def index_up(self, entity_type: SearchableEntity, doc_id: int, text: str) -> None: ...
    async def search(
        self, query: str, entity_types: list[SearchableEntity] | None, limit: int
    ) -> list[SearchHit]: ...
```

Migrations — the single list for the whole file (RD-8), applied
transactionally by `Database.open()`:

```python
MIGRATIONS: list[tuple[int, str]] = [(1, _MIGRATION_1_DDL)]
```

## Flow

A finding flows from a subagent tool call to durable storage and the
journal (the platform tool publishes the event — the store never does):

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
rewrite the `fts_*` documents (`index_up` is only the manual repair path).
A search query is tokenized into OR-joined double-quoted FTS5 terms
(quoting neutralizes FTS5 syntax — arbitrary input can never change the
shape of the MATCH expression), ranked by `bm25(fts_*, 10.0, 1.0)` and
sorted best-first.

## Invariants

- `MemoryStore` is the only writer of the domain tables; `Fts5SearchIndex`
  owns the FTS tables; the events journal is written only by
  `JournalWriter`; LangGraph checkpoints only through the L0 checkpointer.
- Every logical subsystem of `memory.sqlite` gets exactly one dedicated
  connection (`memory`, `events`, `search`, `checkpointer` — AD-6), all
  opened through `Database` with WAL, a 5 s busy timeout and enforced
  foreign keys.
- `MIGRATIONS` is the single migration list for the whole file; migrations
  are version-ordered, applied each in its own transaction, never edited
  in place; a file written by a newer schema is rejected (`DatabaseSchemaError`).
- Every multi-step store mutation runs under `BEGIN IMMEDIATE` with a
  bounded retry; exhaustion surfaces as `MemoryStoreBusy`, an
  agent-addressable error, never a raw sqlite traceback.
- Finding status follows the documented lifecycle — candidate → verified |
  rejected, verified → rejected; re-setting the current status is allowed
  (the severity-update path); any other transition raises `ValueError`.
- Missing reference validation is agent-addressable: `save_finding` lists
  every missing `evidence_refs` id and names a missing `endpoint_ref`
  instead of surfacing a raw FK error.
- `link_attack_node` creates the node and its edges in one transaction —
  an unknown reference rolls back the whole operation (no node, no edges).
- `swarmy.memory.models` imports only pydantic and the standard library
  (the leaf of the import graph).
- The store publishes no events; the platform `memory_*` tools publish
  after a successful mutation (`EndpointsDiscovered`/`EndpointUpdated`,
  `FindingCandidate`, `FindingVerified`/`FindingRejected`,
  `AttackTreeUpdated`).
- The DDL does not create the L0 checkpointer tables — their owner is the
  deepagents SQLite checkpointer.

## Configuration

| Key | Values | Default | Effect |
| --- | --- | --- | --- |
| `memory.search_backend` | `fts5` | `fts5` | v0.1 accepts `fts5` alone; anything else fails fast (the `vec` backend is the phase-2 seam) |
| `limits.max_body_bytes` | int | built-in default | evidence recorder body cap (evidence rows reference raw files) |

Multi-value fields (`tags`, `examples`, `evidence_refs`,
`auth_requirements`, `reproduction`, `session_paths`) travel as JSON TEXT;
datetimes as UTC ISO-8601 TEXT; every domain table has
`id INTEGER PRIMARY KEY AUTOINCREMENT` (arch §4.3 field-format rules).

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
  from `swarmy.memory.schema` and passes it in (session.py:77).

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
