# Session

## Purpose

The session domain is the composition root and lifecycle owner of one run
against one target: `Session.open` / `Session.resume` build every component
of the platform on one `Database`, wire them together in the canonical
startup order, and `Session.close` releases everything. A session is a
portable folder — `session.yaml` (audit snapshot), `secrets.yaml` (mode 600),
`memory.sqlite` (WAL), `evidence/<id>/`, `report.md`.

## Key Files

- `src/swarmy/core/session.py` — the `Session` composition root: `open`,
  `resume`, `close`, the operator seams (`set_mode`, `extend_scope`,
  `nudge_subagent`) and the `_compose` startup sequence.
- `src/swarmy/core/engine.py` — the typed L0 deep-agent assembly
  (`Engine.build` / `Engine.recompile`); see [engine.md](engine.md).
- `src/swarmy/core/runtime.py` — single-writer graph execution, event
  policies, delegation correlation; see [runtime.md](runtime.md).
- `src/swarmy/core/database.py` — `Database`: connections, pragmas (WAL,
  busy timeout, foreign keys) and the migration applier for `memory.sqlite`.
- `src/swarmy/core/config.py` — `SessionConfig`, `load_secrets`,
  `snapshot_yaml`: session.yaml resolution and the audit snapshot.
- `src/swarmy/core/prompts.py` — `build_orchestrator_prompt`: the assembled
  orchestrator system prompt.
- `src/swarmy/core/hitl.py` — `ApprovalQueue`, strictness profiles, the
  `interrupt_on` matrix builder (`build_interrupt_config`).
- `src/swarmy/core/nudges.py` — `DelegationRegistry` and `NudgeInbox`
  (in-memory, session-global); the journal is the audit trail.
- `src/swarmy/core/skills.py` — `load_orchestrator_skills`,
  `builtin_skills_root`, the read-only composite skills backend.
- `src/swarmy/core/mcp.py` — `load_mcp_tools`: the D50 remote MCP servers,
  fail-fast on unreachable servers.

## Core Types

The owner of every component (built only through `open`/`resume`):

```python
class Session:
    def __init__(self, *, config: SessionConfig, session_dir: Path) -> None: ...

    @classmethod
    async def open(
        cls,
        *,
        config: SessionConfig,
        session_dir: Path,
        secrets: SecretsConfig | None = None,
        model: str | BaseChatModel | None = None,
        judge_model: BaseChatModel | None = None,
        report_tool_factory: ReportToolFactory | None = None,
    ) -> Session: ...

    @classmethod
    async def resume(
        cls,
        *,
        session_dir: Path,
        model: str | BaseChatModel | None = None,
        judge_model: BaseChatModel | None = None,
        report_tool_factory: ReportToolFactory | None = None,
    ) -> Session: ...

    async def close(self) -> None: ...

    # operator seams (arch §9.5, §6.3, §9.4)
    async def set_mode(self, mode: str, *, model: str | BaseChatModel | None = None) -> None: ...
    async def extend_scope(self, entries: ScopeEntries, *, operator_comment: str = "") -> None: ...
    async def nudge_subagent(self, correlation_id: str, text: str) -> None: ...

    @property
    def uptime(self) -> float: ...
```

The typed fail-fast errors:

```python
class SessionError(Exception):
    """A session could not be opened/resumed/closed (fail-fast, arch §4.5)."""

class SessionExistsError(SessionError):
    """``Session.open`` found a session database already in the folder (D49)."""
```

The report seam — `swarmy.core` never imports `swarmy.report`; the
composition root (`cli.py`, L2) injects the report package's factory through
this structural protocol:

```python
class ReportToolFactory(Protocol):
    def __call__(
        self,
        *,
        store: MemoryStore,
        session_dir: Path,
        base_url: str,
        scope_labels: Sequence[str],
        statistics: Callable[[], Awaitable[ReportStatistics]],
    ) -> Callable[..., object]: ...
```

The single SQLite file manager (one dedicated connection per subsystem —
domain memory, event journal, search index, checkpointer):

```python
class Database:
    def __init__(self, path: Path, migrations: Sequence[tuple[int, str]]) -> None: ...
    async def open(self) -> None: ...
    async def connection(self, subsystem: str) -> aiosqlite.Connection: ...
    async def close(self) -> None: ...
    async def checkpoint(self) -> None: ...  # truncating WAL checkpoint

class DatabaseSchemaError(RuntimeError):
    """The session database was written by a *newer* schema (#30)."""
```

## Flow

`Session.open` — compose a brand-new session (the shared `_compose`
sequence, 11 steps):

```text
open(config, session_dir, secrets?, model?, judge_model?, report_tool_factory?)
  ├─ _prepare_session_dir        mkdir; memory.sqlite present → SessionExistsError
  ├─ _compose(fresh=True)
  │    1.  Database(memory.sqlite, MIGRATIONS).open()      WAL + migrations
  │    2.  JournalWriter/Reader (conn "events") · EventBus · ScopeRegistry
  │        · ResourceLimiter · ToolRegistry
  │    3.  Fts5SearchIndex (conn "search") · MemoryStore · ContextProjector
  │        · make_emit_tool(source=PLATFORM, source_detail="core.session")
  │    3b. _wire_scope_contours     persisted out-of-scope flags re-marked
  │    3c. DelegationRegistry + NudgeInbox (in-memory)
  │    4.  LlmJudge + ApprovalQueue (digest via projector, mark_untrusted=False)
  │        · _replay_judge_gates (persisted class gates, fail-fast)
  │    5.  HTTP perimeter: HostPin + resolver · GuardrailPipeline
  │        · EvidenceRecorder · SwarmyHttpClient  (+ 5b RaceBurstSender from
  │        the same perimeter instances; race tool registered always)
  │    6.  ModuleLoader.load()       fail-fast over all modules
  │    7.  orchestrator toolset → ToolRegistry  (+ 7b MCP tools, fail-fast)
  │    8.  load_orchestrator_skills(builtin_skills_root())
  │    9.  Engine.build(...)         create_deep_agent + AsyncSqliteSaver
  │    10. OrchestratorRuntime(...) + runtime.subscribe(bus.subscribe)
  │    11. store.save_target(base_url) + emit TargetSet   (fresh only)
  ├─ _write_snapshot(session.yaml, snapshot_yaml(config, secrets))
  └─ failure anywhere → close() (suppressed) → re-raise the typed error
```

`Session.resume` — restart path:

```text
resume(session_dir, model?, judge_model?, report_tool_factory?)
  ├─ _require_resumable           no memory.sqlite → SessionError
  ├─ _config_from_snapshot        session.yaml is the config source of truth
  │                               (secrets reference map dropped before validation)
  ├─ load_secrets(secrets.yaml)   when the file exists
  ├─ _compose(fresh=False)        same 11 steps; migrations already applied
  │                               are skipped; step 11 (TargetSet) does not run
  ├─ runtime.restore(reader.range)  journal tail replay, approvals re-enqueued
  └─ failure anywhere → close() (suppressed) → re-raise
```

`Session.close` — idempotent, fixed order:

```text
close()
  ├─ judge.wait_pending()      drain off-path judge tasks (#54 ↔ F-19)
  ├─ bus.close()               cancel dispatcher tasks
  ├─ http_client.aclose()      httpx pool must not outlive the session (#41)
  ├─ database.checkpoint()     truncating WAL → portable folder
  └─ database.close()          every subsystem connection + control
```

## Invariants

- One session owns every component: no component outside `Session._compose`
  creates a journal, bus, store, client or engine instance.
- Every component is built on the single `Database`; each logical subsystem
  gets exactly one dedicated connection (`memory`, `events`, `search`,
  `checkpointer`).
- Session start is fail-fast: all config, manifest, guardrail and
  name-collision problems surface before the first LLM call.
- A failed `open`/`resume` leaves no leaked resources behind — the handler
  closes the partially composed session before re-raising the typed error.
- `SessionExistsError` escapes before anything is composed, so no resource
  is open when it does.
- The emit tool wiring is journal-first: `make_emit_tool` closes over
  (journal, bus) and every event is appended to the journal before fan-out.
- `swarmy.core` imports neither `swarmy.tui` nor `swarmy.report`: the report
  tool enters through the `ReportToolFactory` protocol, the TUI through the
  `SessionView` facade.
- Raw secret values live only in `secrets.yaml` (mode 600); the snapshot
  carries the masked reference map, and resume drops it before validation.
- `close` is idempotent and always drains judge tasks before shutting the
  bus and the store down.
- Operator actions journal their decision through the platform emit tool
  (journal row precedes subscriber notification).

## Configuration

Resolved by `SessionConfig` (`session.yaml`, strict `extra="forbid"`):

| Key | Type / values | Default | Role |
| --- | --- | --- | --- |
| `target.base_url` | `HttpUrl` | required | the audited target |
| `scope` | `ScopeEntries` | empty | allowlist (domains, ip_subnets, ports, schemes) |
| `profile` | `paranoid` \| `normal` \| `yolo` | `normal` | HITL strictness |
| `mode` | `interactive` \| `mission` | `interactive` | orchestrator autonomy |
| `model` | `provider:model` \| `None` | `None` | L0 default selection |
| `limits` | `ResourceLimits` | built-in defaults | rps/concurrency/body/redirects/budget |
| `memory.search_backend` | `fts5` | `fts5` | v0.1 accepts `fts5` alone |
| `context.budgets` | `dict[str, int]` | `DEFAULT_BUDGETS` | §6.8 byte budgets |
| `guardrails.engine_rules` | `bool` | `True` | layer-2 engine rules toggle |
| `judge` | `JudgeConfig` | see config | judge model/threshold/timeout |
| `policies` | `list[PolicySpec]` | empty → defaults | event → reaction declarations |
| `mcp_servers` | `list[str]` | empty | remote http(s) MCP URLs (D50) |
| `agents_dirs` | `list[Path]` | empty | user module roots |

## Extension Points

- `Session.set_mode` — the runtime autonomy switch (arch §9.5): rebuilds the
  `interrupt_on` matrix, rebuilds the orchestrator toolset (`session_info`
  carries the mode baked in — Issue #38), recompiles the graph on the same
  checkpointer and swaps the runtime onto it; v0.1 wires no TUI command to
  it yet (the seam is exercised by tests; the operator surface docks at M4).
- `Session.extend_scope` — the operator scope change: merges entries with
  `origin="operator"` (the only origin the registry accepts for widening)
  and journals `ScopeChanged`. Operator entries are journaled for audit but
  not persisted to `scope_entries` in v0.1 — a resumed session restarts
  from the snapshot scope (D28).
- `Session.nudge_subagent` — the operator nudge seam (arch §9.4): journals
  `SubagentNudged` under the delegation lifecycle lock, then puts the
  projected text into the `NudgeInbox`; unknown/finished delegations are
  refused before anything is journaled.
- `report_tool_factory` — inject the `generate_report` tool without
  importing `swarmy.report` from core (omit it for a report-less session).
- `agents_dirs` / `--agents-dir` — drop-in subagent module directories; a
  new module requires no engine changes.
- `mcp_servers` — remote MCP server URLs whose tools join the orchestrator
  toolset as destructive-class platform tools.

## Related Specs

- [engine.md](engine.md) — the L0 `create_deep_agent` assembly this session
  performs at compose step 9.
- [runtime.md](runtime.md) — the single-writer runtime wired at compose
  step 10.
- [../events.md](../events.md) — the journal/bus the session wires at steps
  2–3 of compose.
- [../memory.md](../memory.md) — the store, schema and search index built
  on the session database.
- [../../architecture/data-flow.md](../../architecture/data-flow.md) — the
  session-start and resume flows as traced across all layers.
