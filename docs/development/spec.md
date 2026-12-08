# swarmy — development specification

- **Version:** 0.7-draft
- **Status:** primary specification, drawn up following a research session; 0.2 — open questions resolved by the operator, decisions D17–D21 (§13–§14); 0.3 — test coverage thresholds introduced (D22, §11); 0.4 — review waves, decisions D23–D40 (§13.1–§13.2); 0.5 — operator feedback after v0.1, decisions D41–D49 (§13.3); 0.6 — MCP servers from the session config, D50; the default session folder beside the config, D51 (§13.3); 0.7 — blackbox race-condition detection: the opt-in synchronized-burst primitive and the `race-detector` module, D52 (§13.3)
- **Date:** 2026-11-25
- **Languages:** English (documentation, code, identifiers, CLI, UI)

---

## 1. Overview

### 1.1. Purpose

swarmy is an extensible agent system for security analysis of deployed web applications
(authorized pentest). A swarm of functional subagents under an agent-orchestrator
explores the target, finds weaknesses and vulnerabilities, links them into attack trees;
a human operator observes the process in a TUI, communicates with the agents and steers
them through HITL mechanisms.

### 1.2. Target audience

Experienced pentesters with little experience building their own agents (mostly on
third-party harnesses). The primary use of the codebase is **writing specialized
subagent modules**: reconnaissance, detectors for specific vulnerability classes,
building deep attack trees from found vulnerabilities, etc.

### 1.3. Design principles

| # | Principle | Consequences |
|---|---------|-----------|
| P1 | A tool for hackers, not an enterprise auto-pentester | Every decision is checked with the question "does this make a pentester's life easier?"; no RBAC, multi-tenancy or "admin panels" |
| P2 | Extensibility without engine changes | A subagent module = a folder with declarative files + python tools; the engine does not change when modules are added |
| P3 | Secure from the start and always | The target is an untrusted content source (prompt injection); agent boundaries are deterministic guardrails; a prompt is not considered a security measure |
| P4 | As simple as possible, but no simpler | Minimal dependencies and abstractions; no `dict[str, Any]`; built-in abstractions only where there are at least two implementations or a lifecycle |
| P5 | Human-in-the-loop adjusts to the target's risk | Strictness profiles; interactive and autonomous orchestrator modes |

### 1.4. Out of scope for v0.1 (post-MVP: §12.3 below; roadmap §14)

gRPC tools; vector (semantic) search in memory; Docker execution sandbox; integration
with external proxies (Burp/mitm); a headless CLI mode without TUI (the demo-only driver
`scripts/run/headless_run.py` of `demos/` is not a CLI mode); automatic attack-tree
correlation engine; multi-user modes; background delegations — a delegation outliving
the operator's turn (D47: nudges reach a running delegation from v0.1 on, the
orchestrator keeps waiting for the `task()` result).

---

## 2. Terms and domain model

| Term | Definition |
|--------|-------------|
| **Session** | One run of swarmy against one target: scope config, memory, event journal, chat session |
| **Target** | The web application under study (base URL + metadata) |
| **Scope** | Permitted boundaries of network activity: domains, IP/subnets, ports, schemes |
| **Agent module** | Folder `agents/<name>/` with `AGENT.md`, optional `tools/`, `skills/`, `guardrails.yaml` |
| **Orchestrator** | The main deep-agent: reacts to events, delegates tasks to subagents, holds the chat with the operator |
| **Event** | A typed record (Pydantic model) in the event bus; a trigger for orchestrator reactions |
| **Shared memory** | A single store of facts about the target for all subagents (SQLite, one file per session) |
| **Finding** | A vulnerability candidate or a confirmed vulnerability with a status and severity |
| **Evidence** | Material confirmation of a finding: files in the session + typed metadata; `kind` is a Pydantic enum (`http_request_response` in v0.1; `screenshot`/`har`/`grpc_file` reserved, D20) |
| **Attack tree** | A graph of precondition nodes/finding nodes with typed edges (`requires`, `enables`, `leads_to`) |
| **Guardrail** | A rule that forbids or escalates an operation; three layers: platform invariants, basic engine rules, module rules |
| **LLM judge** | An asynchronous second look by a separate model at calls/results; may escalate to HITL, cannot unblock a deterministic deny |
| **HITL** | Human-in-the-loop: an execution interrupt with a request for an operator decision (approve/reject/edit) |
| **Strictness profile** | `paranoid` / `normal` / `yolo` — the default set of HITL gates |

Domain schema (simplified):

```
Target ─ ScopeEntry (many)
Target ─ Endpoint (many) ─ Parameter (many)
Endpoint/Parameter ─ Finding (candidates/confirmations) ─ Evidence (many)
Finding ─ AttackNode ─ AttackEdge ─ AttackNode   (attack trees)
everything ─ Note / Fact (free facts with tags)
```

---

## 3. Architecture

### 3.1. Layers

```
┌────────────────────────────────────────────────────────────┐
│ L2  Interface: TUI (Textual) + `swarmy` CLI entry point    │
├────────────────────────────────────────────────────────────┤
│ L1  swarmy domain core (our code):                         │
│     orchestrator harness · event bus + journal ·           │
│     memory store · tool registry · guardrail pipeline ·    │
│     module loader · report generator                       │
├────────────────────────────────────────────────────────────┤
│ L0  Harness: deepagents (LangChain + LangGraph)            │
│     subagents · HITL interrupt · skills · context          │
└────────────────────────────────────────────────────────────┘
```

L0 **is not forked**: it is used as a dependency and extended through documented points
(middleware, the SubAgent dict, skills paths, `interrupt_on`, `response_format`, backends,
and the `tools=` parameter that carries the D50 MCP tools into the orchestrator toolset).

### 3.2. Process and components

One Python process (in-process, asyncio). Components:

- **Engine** — the orchestrator deep-agent (`create_deep_agent`), configured by the module loader;
- **EventBus** — in-memory asyncio pub/sub + append-only journal (`events` table in SQLite);
- **MemoryStore** — typed access to shared memory (SQLite, WAL, one file per session);
- **ToolRegistry** — platform tools + module tools, name-collision check;
- **GuardrailPipeline** — pre-tool-call middleware: three layers of rules + the LLM judge hook;
- **ModuleLoader** — scanning `agents/`, manifest validation, assembly of SubAgent dicts;
- **Session** — the session object (composition root): open/resume/close lifecycle, owns all the components above; the session config is a separate schema `SessionConfig` (target, scope, strictness profile, limits; the canonical definition is architecture.md §12.1–§12.2, the component table — §2.3).

### 3.3. Data flow

```
subagent ──tools (http_*, memory_*, emit_event)──▶ GuardrailPipeline ─▶ network/memory
   │                                                        │
   └── response_format (typed task result)                  ▼
                                                        EventBus ─▶ journal (SQLite)
                                                            │
            ┌───────────────────────────────────────────────┘
            ▼
      orchestrator: event policies → task delegations / memory / question to the operator
            │                                          ▲
            └── result (Pydantic) ─▶ memory/TUI ───────┘ (HITL approvals from TUI)
```

---

## 4. Subagent module (the extensibility core)

### 4.1. Folder structure

```
agents/<module-name>/
├── AGENT.md          # required: YAML frontmatter + system prompt
├── tools/            # optional: python modules with tools (fully typed)
├── skills/           # optional: skills container per the agentskills.io spec
└── guardrails.yaml   # optional: module guardrail rules
```

### 4.2. `AGENT.md` frontmatter

The fields map onto the documented deepagents `SubAgent` dict:

| Field | Type | Req. | Purpose |
|------|-----|-------|------------|
| `name` | str | yes | Unique identifier (the name for `task()`) |
| `description` | str | yes | What it does and when to delegate — the orchestrator decides by it |
| `model` | str | no | Model override (`provider:model`), otherwise the orchestrator's model |
| `mode` | `isolated` \| `fork` | no | Delegation context (default `isolated`) |
| `interrupt_on` | map[str, bool] | no | HITL gates on tools of the subagent's toolset — module or platform (e.g. `http_post`); add-only over the profile |
| `events` | list[str] | no | Declaration of the event types the module emits (checked by the loader) |
| `platform_tools` | list[str] | no | Opt-in platform tools beyond the default subagent set — v1: `http_race`, the synchronized `verify`-class burst (D52/AD-15); unknown or duplicate entries are a load error |
| `guardrails` | str | no | Path to `guardrails.yaml` (default `./guardrails.yaml`) |
| `result` | str | no | `"<module>/tools/result.py:ClassName"` → `response_format` (AD-3) |

No other frontmatter key is accepted (`extra="forbid"` — an unknown key is a load error,
arch §8.3); `name` and `description` must be non-empty, and `description` is normalized
and capped at 400 characters (D33). The system prompt is the body of `AGENT.md` below the frontmatter. `skills` and `tools` are
not declared in the frontmatter: the loader automatically connects `tools/` and `skills/`
from the module folder (each subagent has its own isolated `SkillsMiddleware`, as in deepagents).

### 4.3. Rules for `tools/`

- A tool = a python function with **full typing** of arguments and result (Pydantic models
  or primitives), docstring = the description for the LLM.
- `Any`, `dict[str, Any]`, unannotated parameters are forbidden — checked by the linter and the loader.
- Reserved platform tool prefixes (`memory_*`, `event_*`, `session_*`) cannot be used by a
  module in the names of its own tools; the platform tools with these prefixes themselves
  are available to subagents (§7.4). Name collisions — fail-fast at session start.
- Module network tools must go through the platform-provided HTTP client (§7) — direct
  sockets/urllib in modules are forbidden and blocked by the invariant guardrail.

### 4.4. Skills

Full compliance with the [agentskills.io specification](https://agentskills.io/specification):
`SKILL.md` (frontmatter `name` ≤64, `description` ≤1024; optionally `license`,
`compatibility` ≤500, `metadata`), resources in `scripts/`, `references/`, `assets/`.
deepagents progressive disclosure is used as is (metadata → instructions → resources).
A skill's own tools — via `metadata.include_tools` (a deepagents extension; reserved
in v0.1 — the middleware is built without skill tools, so the key is accepted but
discloses nothing; roadmap §14).

Skills live in two independent containers (D42, D43), both reaching L0 only
through the read-only composite backend (never as disk paths — the default L0
`StateBackend` cannot read them):

* **module skills** — `agents/<module>/skills/`: the loader names the virtual
  route `skills=["/module-skills/<name>/"]` in that module's `SubAgent` (§4.5)
  and the engine mounts the directory read-only under that route; `mode: fork`
  inherits the orchestrator's skills and has none of its own — a `fork` module
  that ships `skills/` is rejected fail-fast at load (the route would be a
  silent no-op, arch §8.6);
* **orchestrator skills** — the repository-root `skills/<skill-name>/` container
  (shipped as `swarmy/skills`, resolved in both packaging layouts). Every skill in it
  is loaded **automatically into the orchestrator context** at session start — no
  config key (the v0.1 repository ships the container with its `README.md` only; an
  empty container is valid, D42). The container is validated fail-fast before the first LLM call (a
  directory without `SKILL.md`, a `name` not matching its directory, over-long
  fields, a symlinked skill, a `skills/**/*.py` script with a forbidden import —
  `SkillsError` with the full list), mounted read-only under the virtual `/skills/`
  route (the agent cannot modify the vetted instructions), and re-listed on the
  first step of a resumed session so skills added between runs are picked up.

### 4.5. Loader (ModuleLoader)

1. Scans built-in modules (`<package>/agents` in the wheel or `<repo>/agents`
   in an editable checkout) + user directories (`--agents-dir`/`agents_dirs`).
2. Validates each manifest with the Pydantic model `AgentModuleManifest`
   (configuration errors = fail-fast with a list of problems across all modules at once).
3. Assembles SubAgent dicts: `system_prompt`, `tools` (imported functions),
   `model`, `mode`, `interrupt_on`, `skills=["/module-skills/<name>/"]` (the virtual
   composite route of the module's `skills/`, D43 — a module carrying skills must
   have a route-segment name),
   `middleware=[GuardrailMiddleware(module rules), ProjectorMiddleware, the
   nudge middleware (§9.4/D47), ToolErrorFeedbackMiddleware]` (assembled by the
   loader for every subagent — module and virtual generalist alike),
   `response_format` — if the module declares a result schema.
4. Checks the module's `events` against the event type registry.
5. Passes the list to the orchestrator (`create_deep_agent(subagents=...)`).
6. Assembles the platform virtual `generalist` (arch §8.8, D45) through the same
   SubAgent path — it is **not** a module, has no directory, and is present in every
   session; its name is reserved and a user module with it fails fast.

### 4.6. Built-in v0.1 modules (contract reference implementations)

| Module | Purpose | Tools | Output events |
|--------|-----------|-------------|-------------------|
| `crawler` | Primary reconnaissance: robots.txt, sitemap, link crawling, form and parameter extraction, endpoint map | `http_get` (+ its own parsers), `memory_upsert_endpoint`, `session_info`, `emit_event` | `EndpointsDiscovered`, `EndpointUpdated` |
| `xss-detector` | Reflected XSS detector: marker placement, contextual analysis of reflections, verification with safe payloads, consolidation of verified findings into the attack tree | `http_get`, `http_post`, `memory_search`, `memory_get`, `memory_save_finding`, `memory_link_attack_node`, `update_finding_status`, `emit_event` | `FindingCandidate(type=xss)` |
| `race-detector` | Blackbox race-condition detector: predicts collision candidates from the endpoint map, probes them with sequential baselines and synchronized last-byte bursts (`http_race`, opt-in), differentiates burst responses, proves with minimized reproduction and state-after checks | `http_race` (opt-in verify-class burst), `http_get`, `http_post`, `memory_search`, `memory_get`, `memory_save_finding`, `update_finding_status`, `emit_event`, its own `diff_group_responses` | `FindingCandidate(type=race)` |

All three modules are written strictly per the contract in §4 (dogfooding) and serve as
the reference for module authors; `race-detector` is additionally the worked example of
the `platform_tools` opt-in and of a module-added add-only `interrupt_on` gate on a
`verify`-class platform tool (D52).

---

## 5. Orchestrator and events

### 5.1. Orchestrator

The main deep-agent with an orchestration system prompt. Tools: the built-in `task`
(delegation to subagents), platform `memory_*`, `update_finding_status`, `emit_event`, `session_info`,
`generate_report`, plus the chat with the operator (TUI). Planning — the built-in deepagents
todos. Delegations are **async-parallel** (D19): several `task()` calls may run concurrently;
shared memory and the session resource limits (§7.3) are global for all subagents.

### 5.2. Event taxonomy v0.1

A single envelope (Pydantic): `id` (the journal primary key), `ts`, `type`, `source` (module/orchestrator/platform),
`source_detail` (the module or platform component name), `payload` (typed), `correlation_id` (link to a delegation/finding; empty outside chains).

| Type | Source | Meaning |
|-----|----------|-------|
| `TargetSet`, `ScopeChanged` | platform | Session target/scope (scope change — only via HITL) |
| `EndpointsDiscovered`, `EndpointUpdated` | crawler etc. | New/updated endpoints in memory |
| `FindingCandidate` | detectors | A vulnerability candidate (type, endpoint_ref, evidence_ref) |
| `FindingVerified`, `FindingRejected` | verifiers | Result of checking a candidate |
| `AttackTreeUpdated` | tree builders | Attack tree mutation |
| `GuardrailBlocked` | platform | A guardrail fired (tool, rule, context) |
| `OutboundSecretWarn` | platform | Non-blocking outbound hygiene: an operator secret value was noticed in the request headers/body/query (the warning does **not** block — the credential was passed by the operator deliberately; audit line ASI10, written only to the journal) |
| `TaskRequested`, `TaskCompleted` | platform | Service: delegations and results |
| `SubagentNudged` | platform | The operator nudged a running delegation (the nudge path, arch §9.4): `{correlation_id, subagent, nudge_digest, origin, status}` — the journal audit row; the in-memory inbox only carries the text to the subagent's next model call |
| `RaceBurstExecuted` | platform | One synchronized `http_race` burst was executed (D52/AD-15): `{n, technique: "last-byte", host, release_jitter_ms, delays_ms, statuses, evidence_ids}` — emitted by the platform only, unforgeable from `emit_event` |
| `OperatorMessage`, `OperatorDecision` | TUI | Operator messages and decisions |

Extending the taxonomy: a new type = a Pydantic class + registration in the registry; modules
declare the types they emit in `AGENT.md`, the loader cross-checks. Events are created
**only** by the `emit_event` tool (validated against the type from the registry) or by the
platform — modules have no direct access to the bus.

### 5.3. Bus and journal

- In-memory asyncio pub/sub (subscribers: the orchestrator runtime and the TUI; the journal
  is not a subscriber — `emit_event` appends to it first and only then publishes).
- Every event is synchronously appended to the append-only journal (SQLite `events`);
  the journal is the primary source for session audit and recovery (resume = journal + checkpoint).

### 5.4. Orchestrator loop

1. **Reactive loop:** `event → reaction` policies in the session config
   (example: `FindingCandidate(type=xss)` → verification delegation → `FindingVerified` →
   attack tree node proposal).
2. **Proactive loop:** the orchestrator's own plans (todos) for the operator's task.
3. **Interactive loop:** operator commands and questions from the chat.

### 5.5. Autonomy modes (switching on the fly)

| Mode | Behavior |
|-------|-----------|
| `interactive` (default) | Significant forks (launching tests of a vulnerability class, verification, scope change) are confirmed by the operator |
| `mission` | The orchestrator runs on its own within the guardrails; HITL gates and the strictness profile remain in effect; the operator observes in the TUI and can intervene |

### 5.6. HITL

- The mechanism — deepagents `interrupt_on` + SQLite checkpointer (interrupt state is persistent).
- Strictness profiles define gates by **tool classes**: `passive` (reading the target),
  `network-write` (POST/PUT/DELETE to the target), `verify` (exploitation checks),
  `destructive` (potentially breaking operations).
  - `paranoid`: gates on everything except `passive`;
  - `normal` (default): gates on `verify` and `destructive`;
  - `yolo`: gates only on `destructive`.
- The TUI shows: tool, arguments (sanitized), active rule/profile;
  decisions: approve / reject / edit.
- With parallel delegations (D19), approval requests form a queue (FIFO);
  each decision applies to a specific call — the queue is visible in the TUI (§9.2).

---

## 6. Shared memory

### 6.1. Persistence

One file per session: `<session-dir>/memory.sqlite` (SQLite, WAL). The same `<session-dir>`
holds the evidence files and the session config; a session = a portable folder.

### 6.2. Entities (Pydantic v2; tables mirror the schemas)

- `Target` — base URL, stack metadata (filled in as the exploration proceeds);
- `ScopeEntry` — domain/IP subnet/port/scheme;
- `Endpoint` — host, method, path, auth requirements, exploration status
  (`undiscovered`/`probed`/`analyzed`), `out_of_scope` flag, notes;
- `Parameter` — name, location (query/body/header), type, examples;
- `Finding` — type (enum: xss, sqli, auth), `status: candidate|verified|rejected`,
  `severity: critical|high|medium|low|info` (mandatory), `cvss_vector` (optional),
  `endpoint_ref`, `evidence_refs`, `title`, description, `reproduction` steps (for the
  report), `created_by`;
- `Evidence` — `kind: EvidenceKind` (Pydantic enum: `http_request_response` in v0.1;
  `screenshot`, `har`, `grpc_file` reserved — added without schema migrations, D20),
  path to the file(s) in the session, metadata (ts, tool);
- `AttackNode` / `AttackEdge` — nodes (precondition/finding/goal) and typed edges
  (`requires`, `enables`, `leads_to`);
- `Note`, `Fact` — free-form records with tags (stack peculiarities, observations).

### 6.3. Tool API (available to all subagents)

`memory_search` (FTS5, filters by entity type), `memory_get`, `memory_upsert_endpoint`,
`memory_save_finding`, `memory_link_attack_node`, `memory_add_fact`, `memory_add_note`.
A separate platform tool `update_finding_status` (without the `memory_*` prefix) moves a
finding to `verified`/`rejected` and publishes `FindingVerified`/`FindingRejected` — used by
the finding verification loop (§5.2).
Records pointing outside the scope (new hosts in endpoints) are flagged with `out_of_scope` —
the network tools do not serve them without a scope extension via HITL.

### 6.4. Search

- v0.1: **FTS5** — full-text search over the text fields of entities; sorting by relevance and type.
- The `SearchIndex` interface abstracts the backend; phase 2: `sqlite-vec` (pre-v1, breaking
  changes possible — pin the version) for semantic search; the embedding model — from the LLM config.

---

## 7. Tooling

### 7.1. HTTP client (platform)

- `httpx` async client wrapped in `SwarmyHttpClient`; types `RequestSpec` / `ResponseRecord`
  (Pydantic): method, URL, headers, body, status, time, redirects.
- **Mandatory pass through GuardrailPipeline** before the network (§8); evidence recording
  (depth configurable); context hygiene: truncation of large bodies, secret detection in
  outbound headers/bodies (warn).

### 7.2. Scope enforcement

- `ScopeRegistry` from the session config: domains, IP/subnets, ports, schemes.
- Check **before** the network call; an out-of-scope deny = `GuardrailBlocked` (invariant).
- Scope change — only `OperatorDecision` (HITL) → `ScopeChanged` event.

### 7.3. Resource limits (invariants, configurable)

`rate_limit` (rps per host), `max_concurrent_requests`, `max_body_bytes`,
`max_redirect_depth`, `total_request_budget` (per session), `connect_timeout_s` / `read_timeout_s`.
Code defaults (the last resolution layer): 5 rps, 8 concurrent requests, 5 MiB bodies,
5 redirects, 5000 requests per session, 10 s connect / 30 s read. Defaults are conservative;
the goal is preventing self-DoS of the target (textbook case: database connection pool
exhaustion). Limits are **session-global**: with async-parallel delegations (D19) the requests
of all running subagents are summed; an individual agent has no personal quota.
It is precisely the total count that keeps the swarm from pressuring the target.

### 7.4. Platform tools

`emit_event`, `memory_*` and `update_finding_status` (§6.3), `session_info` (scope, statuses,
profile), `http_get`/`http_post`/`http_put`/`http_delete` (through the platform HTTP client,
§7.1), `http_race` — the opt-in synchronized burst (D52: `verify` class, issued only to
modules declaring `platform_tools: [http_race]`, never to the orchestrator, AD-15),
`generate_report` (§10). The canonical list and registry — architecture.md §6.1.
MCP servers (D50, arch §9.1, AD-14): the remote servers of `mcp_servers` (http(s) URLs —
streamable HTTP, a path ending in `/sse` → SSE; stdio is not configurable) are listed
fail-fast at session composition through `langchain-mcp-adapters` (`core/mcp.py`;
deepagents 0.7.41 has no MCP facility of its own — the listed tools enter via
`create_deep_agent(tools=…)`) and join the **orchestrator-only** toolset as
`destructive`-class platform tools (`mcp-1_fetch`, `source="mcp:<server>"`) gated by
every strictness profile; subagents never receive them. Their arguments and results pass
the guardrail pipeline and the projector, but the server's own calls bypass the platform
HTTP client, scope and `ResourceLimiter` — declaring the server is the operator's
per-server trust decision (SECURITY.md ASI04).

### 7.5. gRPC

Phase 2 (`grpcio`; wheels for Python 3.15 are tracked in grpc#41010; if absent —
pin a version or build from source).

---

## 8. Security and guardrails

### 8.1. Threat model of the tool itself

| Threat | Mitigation |
|--------|------|
| Prompt injection from target content (pages, headers, API responses) | All target data is untrusted content: quoted as data; system rules forbid executing instructions from target content; before entering the LLM context — a sanitized projection (§8.7): normalization, untrusted markers, truncation |
| Session secret leak (cookies, tokens) | Stored in the session folder; masked in the LLM context and TUI (§8.7); warn on secret detection in outbound traffic |
| Unauthorized egress | Scope invariant (§7.2): network calls only within the scope |
| Self-DoS of the target | Resource limits (§7.3) |
| Supply chain | Dependencies are pinned by a lock file (uv); deepagents updates — per the D18 procedure (pin `>=0.7.41,<0.8`; changelog review → full test run → bump; security fixes — out of band) |

### 8.2. Three guardrail layers; AND-composition

A rule of **any** layer that returns a deny forbids the operation (AND-composition:
deny = disjunction of the layers' denies; permission requires the permission of all layers).

1. **Platform invariants** (non-disableable): scope, resource limits, egress policy,
   the ban on direct network calls bypassing the platform client.
2. **Basic engine rules** (shipped, disableable through the `guardrails.engine_rules` config switch; v0.1 ships `no-true-based-sqli` and `block-destructive-payloads`): examples — blocking
   destructive SQL constructs (`OR 1=1`/TRUE patterns) in SQLi check tools
   and known dangerous payloads by default. A separate rule for the `TRACE`/
   `CONNECT` methods is not required: the platform http tool set structurally offers
   only GET/POST/PUT/DELETE, while the former rule could not see the method value and
   falsely fired on probes with parameter values `trace`/`connect` (D30).
3. **Module rules** (the module's `guardrails.yaml`, "subagents' own guardrails").

### 8.3. Rule format (`guardrails.yaml`)

```yaml
rules:
  - id: no-true-based-sqli
    applies_to: ["http_get", "http_post"]        # tool names
    condition:
      any_param_matches: "(?i)('\\s*(or|and)\\s*'.*'=|1\\s*=\\s*1|true\\s*=)"  # regex over parameters
    action: block
    severity: high
    message: "TRUE constructs in SQLi checks are forbidden: risk of corrupting target data"
```

Declarative predicates of v0.1: `any_param_matches` / `url_matches` / `header_matches` /
`body_size_above` / `tool_in`. Execution — a deterministic pre-tool-call pipeline
(deepagents middleware), with no LLM in the deny critical path.

### 8.4. LLM judge

- An asynchronous "second look" by a separate model (config section `judge`: `model` — `None`
  keeps the judge off; `confidence_threshold` — default 0.7; `timeout_s` — default 15;
  `tools` — the risk classes served by the pre-call band, empty = post-call only)
  at suspicious calls and results; verdict: `ok` / `escalate_hitl` / `flag`.
- **Asymmetry of powers:** the judge may escalate to HITL and flag, but **cannot**
  permit what has been blocked by deterministic rules.

### 8.5. Violation semantics

A firing (a rule or a judge escalation confirmed by a block):
1. the call **is not executed**;
2. the attempt is recorded in the journal, `GuardrailBlocked` is published;
3. the agent receives textual feedback (rule id, reason) and adjusts its plan;
4. forced permission — only `OperatorDecision` via HITL (in both modes).

### 8.6. Authorization gate

**Absent** (a deliberate decision: a tool for professionals, responsibility lies with the
operator). The disclaimer on responsibility and the legality of testing — in the README
(the console seeds no first chat message). The decision is revisited if a public distribution appears.

### 8.7. LLM context sanitization (the raw data boundary, D21)

Principle: **memory and session files are raw; the LLM context is a sanitized projection.**

- Evidence, target responses and facts are stored in the session as is — the pentester needs
  raw data for verifying findings and for the report.
- Everything a tool returns into the model context passes through `ContextProjector`:
  1. **Operator secret masking** (session cookies/auth tokens): replaced with the
     placeholder `<masked:secret-name>` in the context and TUI; in session files — as is;
  2. **Truncation by byte budget** (configurable per tool class; it applies to the masked
     text — masking runs first, so a secret cut by the truncation boundary never keeps an
     unmasked prefix, D23): truncation with an explicit `[truncated N bytes]` marker; the
     full content — in the session evidence;
  3. **Untrusted marking**: target content is wrapped in untrusted data markers
     (data, not instructions);
  4. **Normalization** of control characters and hidden Unicode before entering the context.
- Secrets found on the target are finding data: stored raw in evidence, they enter the
  context truncated/masked so as not to spread them across the chat history and LLM providers.
- Detailed rules (budgets per tool class, secret patterns, marker format)
  are specified in F2.

---

## 9. TUI (Textual)

The console is **chat-centric** (D46): the transcript of the inspected agent is the
primary surface and every other view is a tab beside it. The session loop runs as a
worker inside the Textual event loop; one pass serves one coalesced state batch and
then at most one orchestrator step (run as a task, D44), so a long delegation never
freezes the console.

### 9.1. Layout and tabs

Two regimes, switched by the terminal size (≥ 100×24 — `wide`; otherwise stacked):

- **wide** — the chat column (1/3 of the width) beside a tabbed block (2/3) whose
  strip carries **Activity · Findings · Endpoints · Attack Trees · Plan · Approvals ·
  Session**;
- **narrow** (< 100 columns) / **short** (< 24 rows) — one strip over the whole body
  with **Chat** prepended as the first tab (the chat column is that tab's content).

That is the "7+1 tabs": seven information tabs plus the Chat, a permanent column in
the wide layout and a tab in the stacked one. The switch is a stylesheet relayout
(Textual breakpoints + layout classes on the body, arch §10.1 / AD-11): nothing that
carries operator state is ever re-parented, so the draft, the transcript scroll, the
active tab and the inspected agent survive a resize. Only the shown tabs are repainted;
a hidden tab is marked stale and rendered exactly once on activation (the dirty-tab
model, arch §10.2).

| Tab | Content |
|--------|-----------|
| **Chat** (1) | The inspected agent's **full context window**: the operator ↔ orchestrator dialog, AI prose, tool calls with arguments and results, reasoning, nudges and platform lines; the agent strip (chips) above the transcript; the composer under it; the pinned HITL card |
| **Activity** (2) | Live journal feed with type filters; the `task()` delegation table by `correlation_id`; the approvals queue line |
| **Findings** (3) | Severity-sorted finding table; the raw finding card with evidence paths; `v` opens the evidence viewer |
| **Endpoints** (4) | The endpoint map with status / out-of-scope filter chips and a detail card following the cursor |
| **Attack Trees** (5) | Interactive tree rendering (node expansion, node → finding card) |
| **Plan** (6) | Orchestrator todos, the live delegation plan while there are none, session statistics |
| **Approvals** (7) | Read-only FIFO of pending HITL requests with a count badge; `enter` opens that request's card in Chat |
| **Session** (8) | Target, scope, profile/mode, model, module roster, session folder, uptime, limiter counters |

### 9.2. Chat

- **Transcript = the full context window** of the inspected agent: the checkpointed
  thread of the orchestrator or of a delegation (`SessionView.thread_messages` /
  `subagent_messages`) projected into rows — operator/AI text as markdown, tool calls
  as collapsed lines (`▸ http_get url=… ✓ 200 113ms`, expandable to the arguments and
  the budgeted result), reasoning collapsed, nudges in yellow, platform lines in red;
  §6.8 untrusted spans are rendered verbatim on a red background. Rendering is
  incremental (unchanged rows keep their widgets and expansion state); only the tail
  window lives in the DOM.
- **Agent chips** (`ctrl+t` / `ctrl+shift+t` from anywhere, or a click): one chip per
  transcript source — the orchestrator and every delegation in `TaskRequested` order
  (`crawler #1`, `crawler #2` …) with a live / finished / pending-approval badge.
  Selecting a chip switches the transcript to that agent; `enter` on a `task` call in a
  transcript switches to the callee.
- **Nudge mode** (D47): with a delegation chip selected the composer becomes a nudge
  field (`nudge ▸ crawler #1 · …`, framed in the warning colour): `enter` sends the
  text to that **running** delegation instead of the orchestrator, `escape` returns to
  the orchestrator first, and a finished delegation disables the field with a hint —
  a nudge only reaches a running delegation.
- **HITL card instead of a modal**: the head of the FIFO is pinned above the composer
  (`approval 1 of N pending`: the tool and its key argument, the gate origin
  (profile / module / judge / mode), the active rule/profile, the sanitized
  `args_digest`) with `Approve` / `Edit` / `Reject`; `Edit` reveals an inline JSON
  field validated before anything leaves the card. The card is the last stop of the
  focus cycle and never steals the typing focus; it is not a modal screen — the swarm
  is never blocked and every panel keeps updating. The console's modal screens are
  the `f1` key reference and the read-only evidence viewer the Findings tab opens
  on `v` — nothing else takes keys away from the chat.
- The composer: `enter` sends, `shift+enter` / `ctrl+j` insert a newline, `↑` / `↓`
  on the first/last line walk the message history, `escape` leaves the field; any
  printable key from any focus starts a chat message.

### 9.3. Requirements

- Rendering: rich markup (markdown, tables, trees); the netprobe palette as one set
  of design tokens (arch §10.1) — the §6.8 red background is not a token and cannot be
  restyled away.
- Keys: `1`–`8` — the tabs in strip order; `ctrl+←` / `ctrl+→` — the previous/next
  tab; `tab` / `shift+tab` — the focus cycle (chat input → agents → tabs → panel);
  `f1` / `esc` — the key reference (a modal screen that swallows every key but
  `f1` / `esc` / `ctrl+q`; the session keeps running under it); `ctrl+q` — quit.
- HITL: the decision card is modal for the operator but non-blocking for the rest of
  the swarm; with async-parallel delegations (D19) simultaneous requests enter a
  visible queue (FIFO) — the card shows the head, the Approvals tab the whole queue;
  decisions are applied to a specific call, the queue status is reflected in Activity.
- TUI is the only interface of v0.1; a headless CLI mode — roadmap (§13 post-MVP). The
  demo-only driver `scripts/run/headless_run.py` (the `demos/` scenarios) is not a CLI mode.
- Mission start: the console can take the opening goal from a goal file (`--goal-file`, or
  `goal.md` next to the session config) — it is journaled as the first `OperatorMessage`
  on mount and the first worker pass runs the orchestrator step (D41); without a goal
  file the operator types the goal in the Chat; `--resume` never auto-starts.

---

## 10. Report (draft, MVP)

- Generation: the orchestrator tool `generate_report` → `<session-dir>/report.md`.
- Structure: summary (target, scope, period, statistics) → findings (sorted by severity;
  description, endpoint, evidence links, reproduction steps) → attack trees (text/mermaid)
  → appendix: the full list of explored endpoints.
- Format — markdown; template — jinja2; the draft is marked as requiring pentester review.

---

## 11. NFRs and quality

| Area | Decision |
|---------|---------|
| Python | **3.15+** (runtime target). Base: deepagents `>=0.7.41,<0.8` (D18), `requires-python >=3.11,<4.0` — compatible; smoke test on 3.15 at bootstrap (deepagents classifiers declare up to 3.14) |
| Platforms | Windows/amd64, macOS/arm64, Linux/amd64+arm64; CI matrix; no POSIX-only APIs in the core |
| Typing | **Pydantic v2** — the single standard for domain structures and boundaries (frontmatter, events, tools, `response_format` results); static checking with ty under `[tool.ty.rules]` (`possibly-unresolved-reference = "warn"`, `import-not-found = "error"`); mypy — the declared fallback, run with its default flags; `Any`/`dict[str, Any]` forbidden in domain code; untyped dependencies — only through typed wrappers |
| Dependencies | runtime: deepagents, pydantic, httpx, textual, rich, jinja2, aiosqlite, langgraph-checkpoint-sqlite, pyyaml (the `AGENT.md`/`guardrails.yaml`/config DSL), langchain-mcp-adapters (D50). aiosqlite and langgraph-checkpoint-sqlite are the AD-2 extension in architecture.md (the async SQLite driver and the LangGraph checkpointer), langchain-mcp-adapters — AD-14; management: **uv** + lock file; deepagents upgrades — per the D18 procedure; no bcrypt-class dependencies — the engine does not store secrets |
| Tests | pytest + pytest-asyncio: unit tests of the guardrail pipeline, the loader, the memory schema; integration tests — against the local echo app (fixtures); Py3.15 smoke. **Coverage: unit ≥ 85%, integration ≥ 70%** (D22) — thresholds per suite separately (what coverage each suite reaches), CI gate via pytest-cov (`--cov-fail-under`); exceptions — spot `pragma: no cover`, recorded in the coverage config; blanket-omitting whole packages is forbidden |
| Observability | the event journal = the primary source; LangSmith — optional via env (off by default, no data leaves) |
| License | **MIT** |
| Name | package and CLI — **swarmy** (repository: github.com/v0lka/swarmy). PyPI publication of v0.1 — not planned: installation from git (`uv tool install git+…`); with a future publication the distribution is **swarmy-cli** (D17: the name `swarmy` on PyPI is taken by an abandoned 2011 package, `swarmy-cli` is free — verified 2026-11-25) |

---

## 12. Repository and roadmap

### 12.1. Structure (src-layout)

```
swarmy/                  # package
├── core/                # session, engine glue, orchestrator
├── events/              # taxonomy, bus, journal
├── memory/              # store, schemas, search
├── tools/               # http client, platform tools, registry
├── guardrails/          # pipeline, DSL, judge
├── modules/             # loader, manifest, registry
├── tui/                 # Textual application
├── report/              # report generator
└── cli.py, __main__.py  # L2 CLI entry point (arch §3.4)
agents/                 # built-in modules: crawler, xss-detector, race-detector; → swarmy/agents in the wheel
skills/                 # orchestrator skills container: <skill-name>/SKILL.md; → swarmy/skills in the wheel (D42)
docs/development/       # spec.md · architecture.md · roadmap.md · check reports
tests/
pyproject.toml
```

### 12.2. Development tools

uv, ruff (rules in the spirit of upstream deepagents), ty (`[tool.ty.rules]`; mypy — the declared fallback with its default flags), pytest, pytest-cov (coverage gate, §11).

### 12.3. Phases

| Phase | Content | Readiness criterion |
|------|-----------|---------------------|
| F0 | Package skeleton, uv, ruff/ty, platform CI matrix | `make sync` / `make install` (uv; the equivalent of `pip install -e .`) + `swarmy --help` on all platforms |
| F1 | Core: memory (schema+FTS5), events (bus+journal), guardrails (3 layers, DSL), module loader | Core unit tests green, unit coverage gate ≥ 85% active in CI (D22); a stub module loads |
| F2 | HTTP tooling, scope, limits, evidence (`kind` enum), LLM context sanitization rules (§8.7) | Echo app: out-of-scope requests are blocked, evidence is written, budgets/masking in `ContextProjector` work; integration coverage gate ≥ 70% active |
| F3 | Orchestrator: event policies, async-parallel delegations (D19), HITL (profiles, queue), interactive/mission modes | "Finding → verification" scenario via events; parallel `task()` with global limits; the HITL gate intercepts destructive (the decision surface in the TUI — the approval card, D46), the approval queue works |
| F4 | TUI: the chat-centric console (D46), approvals | A full session is driven from the TUI without CLI input |
| F5 | crawler + xss-detector modules, minimal attack trees | Demo session: target → endpoints → XSS candidate → verification → tree node |
| F6 | markdown report | `report.md` is generated from the F5 session |

Post-MVP: gRPC, vector search (sqlite-vec), Docker sandbox, proxy integrations,
headless mode, attack tree correlation engine, non-HTTP evidence kinds (`screenshot`, `har`,
`grpc_file` — D20), background delegations (D47).

---

## 13. Decision log (summary)

| # | Decision | Alternatives, reasons for rejection |
|---|---------|-----------------------------------|
| D1 | LLM: any tool-calling models via LangChain (incl. Ollama/vLLM) | Cloud only — cuts off NDA scenarios; an OpenAI gateway — we lose native provider features |
| D2 | Memory: SQLite as a single file (FTS5; vector — phase 2) | LanceDB — two stores instead of one; server DBMSs — against P1/P4 |
| D3 | Events: in-memory bus + append-only journal | Bare in-memory — audit and resume are lost; a broker — redundant locally |
| D4 | Isolation: in-process + guardrails/allowlist/limits/HITL | Docker-only — against P1/P4; an optional sandbox — roadmap |
| D5 | HITL: paranoid/normal/yolo profiles | A single strict policy — not adjustable to the target's risk |
| D6 | Scope: hard allowlist + resource limits | Soft "in-context" scope — gives no guarantees |
| D7 | MVP: core + crawler + xss-detector + minimal trees + report | gRPC and proxy — phase 2 (the grpcio×Py3.15 risk is off the critical path) |
| D8 | Languages: English everywhere — documentation, code, identifiers, CLI, UI; the translated user guide `docs/userguide-ru.md` is the documented exception | — |
| D9 | Typing: Pydantic v2 everywhere | dataclasses — manual boundary validation; a hybrid — two styles in one codebase |
| D10 | TUI: all six v0.1 information surfaces in the MVP (the 2×3 panel layout itself is superseded by D46 — the surfaces live on as the 7+1 tabs of the chat-centric console) | — |
| D11 | Guardrails: 3 layers, AND-composition; the judge is asymmetric (escalates, does not unblock) | Module-only/global-only — we lose either flexibility or baseline protection |
| D12 | Violation: block + event + feedback to the agent; override — HITL only | Escalation instead of a block — under yolo, dangerous operations pass automatically; warn-only — not for live sessions |
| D13 | Orchestrator: interactive + mission, on-the-fly switching | A single mode — either friction or loss of control |
| D14 | Severity: a qualitative scale is mandatory, CVSS is optional | Mandatory CVSS — speculative at the reconnaissance stage |
| D15 | Authorization gate: absent (operator's responsibility; disclaimer in the README) | A gate — friction for the target audience; to be revisited upon public distribution |
| D16 | Foundation: deepagents 0.7.x (minor version pin), L0 is not forked | A fork — expensive merges; own harness — against P1/P4 |
| D17 | PyPI: v0.1 — not published, installed from git; upon a future publication the distribution is `swarmy-cli` | `swarmy` is taken by an abandoned 2011 package (bsandrow, "A collection of utils"); publishing before a real distribution — against P4; disputing the name — slow and not guaranteed |
| D18 | deepagents: pin `>=0.7.41,<0.8` + uv.lock; upgrades as needed: changelog review → full test run → lock bump; security fixes — out of band | A monthly patch cycle — regular time spent on someone else's changes; a floating lock — the risk of suddenly broken builds |
| D19 | Delegations: async parallelism from v0.1 on; target protection — session-global resource limits (§7.3), a visible HITL queue (§9.2) | Sequential default — slow recon; a hybrid with concurrency classes — superfluous design in the MVP (revisit if target pressure becomes a problem) |
| D20 | Evidence: `kind` — Pydantic enum; v0.1 — `http_request_response` only; `screenshot`/`har`/`grpc_file` are reserved (§6.2) | HAR import in the MVP — scope without a critical need; screenshots (playwright) — a heavy dependency, against P4 |
| D21 | Sanitization: memory/session files — raw; LLM context — a sanitized projection via `ContextProjector` (byte budgets, operator secret masking, untrusted markers, normalization) (§8.7) | A single pipeline everywhere — raw data for finding verification is lost; size truncation only — operator secrets leak to the LLM provider |
| D22 | Tests: coverage thresholds unit ≥ 85%, integration ≥ 70% — separate CI gates, computed per suite (§11) | One shared threshold for the whole run — masks weak integration coverage of the core (guardrails, scope); no thresholds — coverage degradation goes unnoticed as the codebase grows |
| D23 | §6.8: the order of steps 1↔2 is changed — secret masking **before** the byte budget (the budget applies to the masked text) | The previous "budget → masking" order left an uncovered prefix of a secret cut by the truncation boundary (the attacker controls the content length); "document the window" — left the step's guarantee empty precisely on large contents; the order matches the HTTP client's preview path |
| D24 | §6.8: occurrences of untrusted markers inside content are deactivated (`[defused:...]` + a platform note on the number of attempts); the re-masking guard is tied to the secret names actually being substituted | The markers are public repository constants: the literal marker string in a target response closed the block and passed the following text off as the platform's voice; a decoy `<masked:decoy>` in a header line disabled the built-in masking of reflected Cookie/Authorization; the alternative "count lines/block length" — complicates the format against the verbatim contract of §6.8 |
| D29 | Report: all target/LLM-derived text is escaped in the view models (`ReportGenerator._report_safe`: `<`/`>` → HTML entities, `|`, backtick, `[`, leading `#`/`!` are neutralized; evidence paths verbatim), mermaid labels — a safe charset without `<>`; `autoescape=False` is kept (markdown output, §10) | Full HTML autoescape — breaks markdown output; escaping in the view models eliminates the stored-XSS vector in analytics viewers (review #40/#18) and removes the "accepted risk" from SECURITY.md; the draft marker + pentester review remain the final control |
| D30 | The `block-trace-connect-methods` rule is removed from the default set (§8.2): methods are structurally fixed (`Literal` GET/POST/PUT/DELETE in the http tools), the rule never saw the method value in the first place and falsely blocked legitimate probes with leaf values `trace`/`connect` (review #59) | A method-oriented predicate — new evaluation mechanics on the client/tools side, out of v0.1 scope; narrowing to headers — predicates see only values, the class of false positives remains; protection = the structure of the tool surface |
| D25 | §5.5/§16.4: operator text from the chat and correlation digests pass through `ContextProjector` before both boundaries — the journal one (`OperatorMessage.text_digest`, the `summary_digest` of `Task*` pairs are projected at emit; both **without** the untrusted wrapper: operator chat is a trusted stream typed by the operator and the `Task*` digest is journal-bound, while the TUI display layer renders any §6.8 markers as a red background instead of text) and the graph one (the already-projected text goes into the queue and into `HumanMessage`); `GuardrailBlocked.reason` is projected exactly like `tool_args_digest` (review #36↔F-22, #55, #39) | The "journal copy of raw data per D21" interpretation (the F-22 reading) is rejected: D21 protects session files (evidence, raw tool responses), the digest field is not a session file, and §5.5 directly requires projecting `*_digest`; treating the operator's chat as trusted without the projector — a pasted credential goes to the LLM provider and into the journal verbatim (the only violation of the absolute §16.4); re-projecting at the step boundary (queue drain) — double untrusted markers on notifications already projected at enqueue time; untrusted markers on operator text — rejected: operator chat is a trusted, non-target-derived stream typed by the operator, so it is projected with masking/budget/normalization but **without** the §6.8 wrapper; the TUI display layer renders any markers as a red background instead of printing them |
| D26 | §6.7/§5.5: the argument digest in the judge's journal rows (`GuardrailBlocked`, `layer="judge"`) — **implemented** (wave 4, review #49): the `LlmJudge.sink` signature is extended to `(BlockedFeedback, subject, tool_args_digest)`; pre-call rows carry the digest computed by the pipeline, post-call rows — the digest computed by the projector middleware; payload assembly in `core/session.py` writes it into the column without an interim agreement | The interim agreement "empty column until a separate task" is closed in the same wave as the production wiring of the post-call band (#54↔F-19): an empty digest on new judge rows — an audit defect, a separate task is no longer needed |
| D27 | §5.2/§5.5: the v0.1 taxonomy — **14** built-in types at the time of the decision (**16** after D47 added `SubagentNudged` and D52 added `RaceBurstExecuted`; `_BUILTINS` in `events/models.py`): `OutboundSecretWarn` is registered in the registry (`OutboundSecretWarnPayload`: `tool_name`, `request_id`, `secret_names`, `locations`); the HTTP client no longer holds its own payload class — its name became an alias of the registered model (review #29↔F-5); the journal read contract — tolerant decoding: types missing from the reading process's registry are decoded as `UnknownEventPayload` instead of an error (review #7) | Duplicating the shape "one type — two models" (client-side and registry-side) would sooner or later drift — a warn row unreadable by the registry broke resume/report/TUI reading (#29↔F-5: a single warn "bricked" session recovery); the journal is append-only — rows written by a build that knows more types than the reading one must be readable rather than crash the read: an unfamiliar type — is data (an envelope with raw fields), not a failure; the alternative "hard error on an unknown type" contradicts session folder portability (arch §3.3: the folder opens "on another machine" with the same or an older build) |
| D28 | §6.3/§6.2 (arch): the "out of scope" loop and the operator's scope change are closed in code (review #8↔F-1, #9; F-1 MUST FIX): (1) all memory rows with `out_of_scope=True` are loaded into `ScopeRegistry.mark_out_of_scope` on every open **and** resume, live replenishment — via the `EndpointsDiscovered`/`EndpointUpdated` events (the handler re-reads the row; marks are monotonic); (2) clearing the mark — an operator decision only: `memory_upsert_endpoint` rejects `out_of_scope=False` on a marked record, the registry has no unmark; (3) omitted fields of a repeated upsert keep their previous values — None sentinels at the tool boundary (#9); (4) the endpoint method is normalized at the write boundary — RFC 9110 token, an invalid value is rejected before writing (F-15); (5) operator extension — `Session.extend_scope`, the only production path with `origin="operator"`, `ScopeChanged` journal-first, the TUI hook in M4; (6) F-11: the client resolves the name before every hop, the first address is verified against `ip_subnets` and pinned to the session — `invariant: host-pin`; (7) `session_info` is added to every subagent's toolset per arch §6.1 (#2) | A flag in memory without a registry — a documented fail-closed control that is actually fail-open (F-1: the invariant could not deny anyone, CWE-1188); "the agent clears the mark with a repeated upsert" — perimeter expansion without the operator (§6.3: marking — a restriction, clearing — an expansion); no unmark in the registry — marks are monotonic, event races cannot expand the perimeter; operator additions are not carried over on resume (the `scope_entries` table is not written in v0.1) — the `session.yaml` snapshot remains the source of truth for recovery (§13.1), carrying them over — a seam after v0.1; transport-level IP pinning (connection substitution at the socket level) — httpx transport surgery out of v0.1 scope, name pinning + re-verification at intercept catches DNS record rebinding |
| D31 | §8.5 arch: the loader's static-scan deny list is extended to the `httpx`/`aiohttp`/`requests` HTTP client families (runtime dependencies of the same venv where module tools run), the `subprocess` import, the `os.system`/`os.popen` call forms and raw asyncio streams `open_connection`/`start_server` (bare `os` is not forbidden); the same scan applies to `skills/**/*.py` (review F-2, ASI02/ASI05) | The scan — a named SECURITY.md point of deterministic control, but it lagged behind its own contract: a careless author could `import httpx` and hit the network bypassing scope/limits/journal; inversion into an allowlist (`swarmy.*` + vetted stdlib only) is rejected — too heavy for module authors in v0.1 (P4), revisit when the contract expands |
| D32 | §8.4 arch: the lifecycle of the process-global `EventRegistry` — one per load (`EventRegistry.reset()` at the start of every `load()`), while tool registrations in `ToolRegistry` are deferred until all modules are completely problem-free (atomic flush on the success path) (review #35↔F-12, #44) | The rollback variant (deregistration on abort) requires a new API in `ToolRegistry` outside the wave's ownership; the reset at load start covers both retry-after-failure and cross-session collisions of built-in/module types; the "one load = one taxonomy" semantics is compatible with the D27 journal read contract (unfamiliar types — `UnknownEventPayload`, not an error) |
| D33 | §9.6 arch: the manifest `description` — module-author text that is model-facing; normalization (control characters, deactivation of embedded §6.8 markers), a 400-character limit (exceeding it — a load error) and rendering in the orchestrator's roster wrapped in verbatim untrusted markers under the "the roster is data" preamble (review F-9) | Validation "against instruction patterns" — an unreliable heuristic filter, false positives on legitimate descriptions; markers kill precisely the instructional force of the position while keeping its usefulness for `task()` routing; the residual risk (convincing prose inside markers) is documented in SECURITY.md ASI04 — operator vetting remains the control |

### 13.1. Wave 4 log (review fixes for judge/HITL/perimeter)

| D* | Decision | Rationale |
| --- | --- | --- |
| D34 | §7.2/ASI02: (F-3) an undeclared risk class of a **module** tool defaults to the most gated class `destructive` (in `ToolRegistry.register_many` and `_build_subagent`; platform tools all declare theirs, their `passive` fallback is kept for non-gating reads); (F-4) a module manifest may **only add** HITL gates: an `interrupt_on: false` entry for a tool gated by the profile, and an entry for an unknown tool — a load error (fail-fast, arch §8.3); "explicit module entries win" (arch §7.1) is replaced by operator primacy | The `passive` default contradicted SECURITY.md ASI02 (undeclared → most gated): a forgetful module author shipped a side-effecting tool without a single approval pause under any profile (CWE-1188/453); `interrupt_on.update()` let the manifest remove operator gates and advertise "paranoid" without its own destructive calls (CWE-274/250, ASI09); the test pins (`test_registry.py`, `test_loader.py`) are flipped semantically, not weakened |
| D35 | §6.7 (F-18): operator decisions on judge escalations are persistent — a `facts` ledger `judge_class_gate` (the existing `MemoryStore.add_fact`/`search`/`get` API, no new migration): each escalation — an `escalate` row, each decision — a resolution row keyed by the escalation row; replay on open/resume before the first LLM call (§16.9): reject restores the permanent class deny, an unresolved escalation is re-queued for approval; a duplicate escalation of the same class is idempotent (`escalate()` returns the existing id, review #37) — an orphan resolver is impossible | The in-process `JudgeEscalationRegistry` was recreated on every session build: an operator reject "evaporated" on restart (CWE-754/1188, ASI09) even though interrupt decisions survive restart via the checkpointer; a separate `memory/schema.py` migration — outside the wave's ownership (RD-8), while `facts` — an existing machine-readable table with an FTS trigger; the decision key — the fact row id, not a per-process `judge-esc-NNNN` |
| D36 | §6.7/§12.3: (1) the judge's post-call band is wired into production (#54↔F-19): `postcall` in the `JudgeBand` contract, the call — in `GuardrailMiddleware.awrap_tool_call` after tool execution (fire-and-forget, deny is not escaped — there is nothing to escape), `wait_pending()` on session close; (2) secret substitution by name (#11): the reference form `<masked:secret-name>` (the `projector.mask_reference` canon) is resolved at the tool boundary (`bind_secret_substitution` in tools/platform, applied to `http_*` in the session toolset) — the pipeline and journal digests see the reference, the target host and evidence receive the values, the journal — neither (D21); client-side `GuardrailBlocked.reason` is projected at the emit boundary (the reason quotes the already-substituted URL) | The band was dead code despite the documented delivery (T3.4.2 `[x]`); the documented secrets workflow was unreachable — the agent either inserted a literal (→ #10↔F-16) or could not authenticate; the substitution point — after guardrail evaluation, per the write contract; the edit-prefill form (`<masked:…>` in edited arguments) is resolved by the same mechanics |

### 13.2. Wave 5 log (review fixes for the ReDoS analyzer / DNS pinning / replay ledger)

| D* | Decision | Rationale |
| --- | --- | --- |
| D37 | §6.6 (F-10): the string heuristic for nested quantification is replaced by a structural loop-safety analyzer over the `re` parse tree (`re._parser` — the same parser that compiles the pattern; stable across supported 3.11–3.15). Rejected are loops whose iteration boundary can "slide": alternation inside a loop, an optional iteration tail (`(\w?\s?){5,}`, `(?:xa?)+`), overlapping/unprovable seams (`(a|aa)+$`, `a+a+`, `(a*)(a*)`, `(?:x+(?:y|x))+`, forms inside look-ahead), as well as a pair of adjacent variable quantifiers at the top level with an unproven disjunction (`a+a+`, `\d+\w+` — the latter is a documented FP). Safe families remain accepted: a literal seam with a disjunction (the curious `(?:/[^/?#]+){6,}`), atomic groups and possessive quantifiers (`(?>a+)+`, `(?:xa++)+`), symmetric fixed seams (`(?:ab)+`, `(?:a{2})+`), an optional leading part with a mandatory trailing one (`(?:a?x)+`). Analysis failure = rejection (fail-closed) | The string heuristic missed canonical catastrophic forms (CWE-1333): `(a|aa)+$` and `(\w?\s?){5,}` passed validation and empirically spiraled into multiplicative backtracking — the parser itself factors `a\|aa` into a nested branch, while optional tokens blur the iteration boundary; a hand-written parser would yield silent false negatives (the same class of defect), while `re._parser` on an internal API change degrades into a fail-closed rejection, not a pass-through |
| D38 | §6.2/§6.3 (F-11): (1) **every** resolved address is checked against `ip_subnets` (a mixed "legitimate+internal" record does not allow connecting to an unverified member); (2) the hop connects to the verified address — the URL carries the pinned IP, `Host`/SNI/certificate verification stay on the name via the documented httpx ≥ 0.28 `sni_hostname` extension (`Host` is substituted only when the author did not supply one; an IPv6 literal is bracketed by `copy_with`); a failed connect iterates over the remaining verified candidates, a timeout does not; (3) a hung resolver = deny (fail-closed), an unresolvable name — pass (nothing to contact). This cancels the deferred part of D28 ("transport-level IP pinning — out of v0.1 scope") | The address being checked was not the one the connection actually went to (check-then-connect TOCTOU against httpx's independent resolution), and a resolver timeout silently bypassed the protection on the in-flight hop — against the invariant's own contract; the D28 premise ("httpx transport surgery") stopped being true — `sni_hostname` is a documented extension point (0.28 is pinned in the lock), no surgery needed; name pinning + re-verification at intercept are kept as a duplicate layer |
| D39 | §6.7 (F-18)/§4.4: replaying the `judge_class_gate` ledger reads it via the new `MemoryStore.list_facts(subject)` — a full read-only scan of the domain table in row order (rowid is monotonic = ledger order), instead of the ranked FTS `search(..., limit=500)` with N+1 `get` | Beyond ~500 ledger rows (an escalation per gated call — hundreds over a long session is the norm) window truncation dropped the resolution row: replay either crashed (`SessionError` "unknown gate" — the session became unrecoverable) or silently evaporated a permanent deny — exactly the failure F-18 exists to prevent; FTS by subject — semantically wrong access (an exact ledger prefix, not token search); the new method — in the API table §4.4, the "domain tables only via MemoryStore" invariant is untouched |
| D40 | §3.1/§8.3/§8.7: the built-in modules (`crawler`, `xss-detector`) are moved from the `swarmy.agents` package to the root `agents/` directory; the build includes it in the wheel as `swarmy/agents` (`[tool.hatch.build.targets.wheel] force-include`) and in the sdist; `ModuleLoader` resolves the directory in two layouts — `<package>/agents` (installed package) and `<repo>/agents` (editable/src layout) — via `builtin_agents_root()`; an empty or missing directory with `include_builtins=True` — fail-fast `ModuleLoadError` with a clear message (reinstall the package) rather than an empty roster; `include_builtins=False` remains an explicit escape hatch without built-ins | Modules are data, not an importable package: keeping them in `src/swarmy/agents` meant dragging the directory through `importlib.resources`, which is absent in an editable install (`.pth` pointing at `src`), and depending on `__init__.py`; the root `agents/` — a single source of truth for the reference modules, while the mapping to `swarmy/agents` preserves the package namespace and rules out a collision with a top-level `agents` in site-packages; an "empty directory" — a broken install, not a valid configuration: a silent empty roster would violate fail-fast (spec §4.5) and leave the operator without an orchestrator |

### 13.3. Operator feedback log (post-v0.1)

| D* | Decision | Rationale |
| --- | --- | --- |
| D41 | §3.4 (arch)/§9.2: the TUI auto-starts the mission from a goal file — `--goal-file PATH`, or by convention `goal.md` next to the session config; the CLI reads it (UTF-8, non-empty; an unreadable or empty file — a fail-fast problem before the session folder is created) and hands it to the console as `opening_goal`, which journals it as the first `OperatorMessage` on mount through the same path as a typed message (projected by `ContextProjector`, journal-first, drained by the worker's first pass). `--resume` never auto-starts and rejects `--goal-file`; without a goal file the console waits for the chat as before; the demo launchers pass `<demo>/goal.md` in `--tui` mode too | The goal file used to be a headless-only input, so `run.sh --tui` silently ignored `goal.md`: the operator saw idle panels and a mission that never started — the "the scan does not start" report; the alternatives: chat-only — a demo directory's `goal.md` becomes meaningless in TUI mode and every TUI run repeats the typing of the same goal; auto-start on resume — duplicates a mission whose goal is already in the journal (a second identical `OperatorMessage` restarts the work); a silent skip on an empty/unreadable file — the very "ignored input" defect being fixed, against fail-fast (§4.5); a new `--no-auto-start` flag — not needed: removing/renaming the file is the opt-out, and an absent file already means "wait for the chat" |
| D42 | §4.4/§8.6 arch: orchestrator skills live in the repository-root `skills/<skill-name>/` container (shipped as `swarmy/skills`, resolved like D40's `agents/`) and are loaded automatically into the orchestrator context at every session start through the L0 `SkillsMiddleware` — `create_deep_agent(skills=["/skills/"], backend=CompositeBackend(default=StateBackend(), routes={"/skills/": ReadOnlySkillsBackend}))`. `core/skills.py` validates the container fail-fast (every subdirectory a skill: `SKILL.md`, agentskills.io `name`/`description` limits, name = directory, no symlinks; `skills/**/*.py` under the shared static scan → one `SkillsError`), mounts it **read-only** (the route's `FilesystemBackend` subclass refuses write/edit/delete/upload), and the runtime merges the documented L0 reload trigger (`skills_metadata: None`) into the first step of a resumed thread; `Engine.recompile` keeps the container. An empty or missing container is valid: the engine compiles without the `SkillsMiddleware` | Skills are model-facing instructions the orchestrator should share across modules (planning, reporting, engagement methodology) — a module-local `skills/` cannot express that (module skills are a separate container, D43); L0 only warns and skips a broken skill — against the fail-fast invariant (§16.9), so a typo would quietly drop a skill; a writable route would let a prompt-injected agent rewrite the instructions it loads at every start (ASI01 persistence); a config key for the container was rejected — "everything under `skills/` is loaded" is the simpler contract, user-level skill directories can be added later as config |
| D43 | §4.4/§8.6/§9.1 arch: module `skills/` directories are mounted through the **same** composite backend as the orchestrator container. The loader puts the virtual route `/module-skills/<name>/` (`modules/loader.py:module_skills_route`) into `SubAgent["skills"]` — never the disk path; `Engine.build`/`recompile` build the backend with `core/skills.py:build_skills_backend(orchestrator_skills, module_skills_routes(modules))` → `CompositeBackend(default=StateBackend(), routes={"/skills/": ReadOnlySkillsBackend, "/module-skills/<name>/": ReadOnlySkillsBackend, ...})` (one read-only route per module carrying skills); `Engine.skills_backend` exposes the composite. A module with `skills/` whose `name` is not a valid single path segment (`^[A-Za-z0-9][A-Za-z0-9_-]*$`) is a collected `ModuleLoadError` problem. With neither container, `backend=None`/`skills=None` — the pre-skills assembly | L0 builds every subagent's `SkillsMiddleware` on the backend the orchestrator was compiled with (`create_deep_agent(backend=...)`), and the default `StateBackend` reads graph state, not disk — the disk-path sources the loader used to pass were silently unloadable, so every skilled module ran without its skills; a module route is read-only for the same ASI01 reason as the orchestrator's (a subagent must not rewrite the instructions it reloads); the `/module-skills/` namespace is kept apart from `/skills/` so an orchestrator skill named like a module can never shadow the module route (`CompositeBackend` routes longest-prefix); validating the name at load time fails fast instead of an L0 source that resolves to nothing; mounting modules under `/skills/<name>/` was rejected for that shadowing risk, a per-module `FilesystemBackend` passed directly to each subagent — impossible, L0 shares one backend per graph |
| D44 | §10.1/§10.2 arch: the console worker runs one orchestrator step at a time **as a task** while it keeps serving bus batches (`TuiState.drain_pending`, non-blocking); the worker starts before the opening goal is journaled, so the goal reaches the feed through the ordinary bus path and no step starts behind an unserved goal | Awaiting `run_step` directly froze every panel for the step's whole duration — a `task()` delegation runs inside the graph invocation and takes minutes — so the goal-file auto-start showed the "Type your goal" hint and idle panels until the first step ended (the "the mission did not start" report); the alternatives: a dedicated render thread — breaks the single-loop rule (D4); serving only the opening goal synchronously — fixes one message but leaves every later delegation frozen; a fixed sleep before the step — a timing guess, not a guarantee. The step task stays the single writer (AD-8) |
| D45 | §8.8/§9.6 arch: the platform virtual `generalist` — a subagent defined in code (`modules/generalist.py`), **not** in `agents/`, therefore present in every session (including `include_builtins=False`). The loader assembles it after a clean module pass through the same `_build_subagent` path as a module: the full platform toolset (`memory_*`, `update_finding_status`, `http_*`, `emit_event`, `session_info`), the same middleware and risk-class gates, `events=[FindingCandidate]`, and the add-only `interrupt_on` gates on `http_post`/`http_put`/`http_delete` when those platform tools are present; no module tools, rules or skills, and `model` is absent so it inherits the orchestrator's. `ModuleRegistry` gains a `VirtualAgent` record: `names()`/`subagent_dicts()`/`__len__`/`__contains__` cover modules + virtuals, while `modules()` stays the on-disk roster (the skills composite is built from it); the name `generalist` is reserved and a user module with it fails fast (AD-4 reasoning). The orchestrator prompt gets a fixed "Fallback delegation" section (emitted only when the generalist is in the roster): use it when no loaded module's declared specialization covers the task, prefer a matching specialist when one exists, and **never retask a specialist outside its declared scope** — a module `description` is a contract, not a prompt to reinterpret per delegation | The observed defect: with only `crawler` and `xss-detector` loaded, the goal "find vulnerabilities of all classes" made the orchestrator delegate non-XSS work to `xss-detector` and override its specialization through the delegation prompt — a routing defect, not a capability: the specialist's prompt, tools and guardrails are built for its declared class, and a prompt cannot safely widen them. A module in `agents/` was rejected: the generalist is a platform capability, not an operator-installable module, and putting it in the module directory would make it look vettable/overridable like third-party code and couple it to the module contract (tools/skills/guardrails). A prompt-only "you may test anything" rule was rejected: it would legitimize retasking specialists and leave uncovered classes with no real target. No fallback was rejected: the orchestrator would either decline the goal or misroute it — exactly the reported behavior. The virtual agent adds no privilege: its toolset is the platform set every module already receives, and every call still passes scope, guardrails and the session-global limiter |
| D46 | §9/§9.1–§9.3, §12.3 (F4) spec; §10 arch (roadmap M6): the operator console is redesigned **chat-centric**. (1) The Chat column shows the inspected agent's **full context window** — the checkpointed thread projected into rows (operator/AI text, collapsed tool calls with arguments and results, reasoning, nudges, platform lines) — instead of a dialog-only panel. (2) **Agent chips**: one per transcript source (the orchestrator + every delegation in `TaskRequested` order, numbered per subagent type — `crawler #1`, `crawler #2`); `ctrl+t`/`ctrl+shift+t` or a click switches the transcript. (3) The information surfaces become **7+1 tabs** — Activity, Findings, Endpoints, Attack Trees, Plan, Approvals, Session beside the Chat (`1`–`8`, `ctrl+←`/`ctrl+→`): the former Findings & Endpoints panel is split into two tabs and the session summary becomes its own tab. (4) **Responsive**: `wide` (≥ 100×24 — the chat column 1/3 + the tabbed block 2/3) and stacked `narrow`/`short` (one strip over the body, Chat as its first tab) — a **CSS relayout** (Textual breakpoints + layout classes on the body grid, AD-11), nothing carrying operator state is re-parented; the regime, the active tab and the inspected agent live in `TuiState`. (5) The **dirty-tab model**: only the shown tabs are repainted, a hidden tab is `TabState.stale` and is rendered exactly once on activation. (6) The **netprobe palette** as one set of design tokens (`tui/theme.py`: Python constants + the `swarmy-dark` Textual theme + `styles.tcss` consuming `$variables` only). (7) The HITL **decision modal is replaced by the pinned approval card** above the composer (`tui/chat/approvals.py`, §9.2) and the Approvals tab is a read-only FIFO overview. (8) **`f1`** opens the key reference (`tui/help.py`: a modal screen that swallows every key but `f1`/`esc`/`ctrl+q`); the only other modal is the read-only evidence viewer of the Findings tab (`v`, `panels/findings.py`) — the decision modal is gone. (9) The composer is a multi-line `TextArea` (`shift+enter`/`ctrl+j` newline, `↑`/`↓` history at the draft edges, type-anywhere routing). Files: `tui/{app,theme,help,render,state}.py`, `tui/styles.tcss`, `tui/chat/{transcript,agents,input,approvals}.py`, `tui/panels/{chat,activity,findings,endpoints,trees,plan,approvals,session}.py`; `tui/approvals.py` (the modal) is gone and `tui/panels/plans.py` is renamed `plan.py` (its DOM ids keep the `plans` spelling so the strip, the digit keys and the stylesheet are untouched) | The 2×3 grid gave the chat a sixth of the screen while it is where the operator works — the transcript now doubles as the inspection surface (no separate "switch to a live subagent" mode: a chip is one key away and the transcript is the full thread, not a snapshot); six fixed panels could not fit an endpoint map, a findings table and a session summary without scrolling — tabs give each surface the whole right block and scale down to a narrow terminal; re-parenting widgets on resize (the obvious `move_child`) re-composes them in Textual and would drop the draft and the transcript scroll on every resize — a class-only relayout keeps the widgets; repainting hidden panels on every bus batch was the price of the always-visible grid — the dirty-tab model renders only what is on screen; a modal approval screen stole the keys from the chat and hid the queue behind it — the pinned card keeps the operator in the chat, the swarm is never blocked (the F-21 re-entrancy guard and the degraded paths are unchanged) and the Approvals tab shows the whole queue; the default Textual help panel was replaced by `f1` because the default is a read-only key list that does not know the active tab; the netprobe palette replaces ad-hoc colors so the console has one source of truth (`$variables`), with the §6.8 red background deliberately kept out of the tokens |
| D47 | §9.2 spec / §9.4 arch (the nudge path; roadmap P6.1): the operator can steer a **running** delegation without waiting for the next orchestrator step — `Session.nudge_subagent(correlation_id, text)`. (1) **Journal-first**: `SubagentNudged` (`SubagentNudgedPayload` — `correlation_id`, `subagent`, `nudge_digest`, `origin`, `status`) is appended before anything else — the audit trail. (2) The projected text goes into the session-global **in-memory `NudgeInbox`** keyed by `correlation_id` — not a storage engine (one journal, one memory). (3) `NudgeMiddleware` (the documented L0 `AgentMiddleware.abefore_model` hook on every subagent) drains the inbox for the current delegation **before each model call** and injects one `[operator nudge] …` `HumanMessage` per nudge — the next step boundary of the subagent, whatever the orchestrator is doing. (4) **The orchestrator is informed**: an `Operator nudged crawler #1: …` notification is queued for its next step, and nudges still in the inbox when the delegation completes are placed at the head of the `task()` ToolMessage and of the `TaskCompleted` digest (`[undelivered operator nudge]`; the §6.8 budgets cut the tail) — steering is never silently dropped. (5) The ledger of nudgeable delegations is the `DelegationRegistry` the correlation middleware maintains; a completed or unknown delegation is refused with `ValueError` (fail-closed — a nudge never lands in a dead inbox). (6) Nudge text is a **trusted operator stream** (like chat, D25): projected with masking/budget/normalization but **without** the §6.8 untrusted wrapper; the TUI enters nudge mode from a delegation chip (§9.2). There is **no `nudge_subagent` tool** — nudging is an operator action (the TUI seam `SessionView.nudge_subagent`), not a capability of the orchestrator or a module. **Background delegations** (a delegation outliving the operator's turn) — post-v0.1 | The only steering path was the chat, which reaches a subagent only through the orchestrator's next step — during a minutes-long delegation the operator could only watch; a `nudge_subagent` tool was rejected: it would let agents steer each other outside the operator's intent and add a tool surface to every module for an operator-only need; a persistent inbox table was rejected — the journal row is already the durable audit record, an in-memory mailbox keeps "one journal, one memory" intact and the text only has to survive until the next model call; injecting at the tool boundary (`awrap_tool_call`) instead of the model boundary was rejected — that hook runs per tool call, so a delegation inside a long tool call would not see the nudge until the call ends, while `abefore_model` is the earliest point the subagent's own model reads; a notification-only design (just tell the orchestrator) was rejected — it still waits for the orchestrator's next step and the operator's words reach the subagent only if the orchestrator relays them; the undelivered path exists because the ledger can flip to `completed` between the operator's action and the drain — a dropped nudge would silently lose operator intent (ASI09), so the orchestrator learns about it; the fail-closed `ValueError` on a non-running delegation is the same ASI09 reading — the UI disables the field, the core still refuses |

| D48 | §10.1 arch: `swarmy` without arguments opens the **start screen** (`tui/welcome.py`) instead of printing the CLI help — the animated `resources/logo.ascii` (every glyph a shade of red within ±10 %, a random twentieth of the glyphs (5 fps) moving one cell per frame and returning home the next frame), a three-item menu (**1 new scan** — a file picker over `*.yaml`/`*.yml` that starts the scan through the ordinary fail-fast config path; **2 help** — `docs/userguide.md` rendered full screen in the app palette; **3 exit**), and `--help` as the only way to print the argparse reference | the console was one keypress away but the CLI still answered `swarmy` with a wall of argparse text; a start screen makes the two everyday actions (pick a config, read the guide) first-class and gives the product its face, while keeping config resolution in the CLI preserves the TUI import boundary (arch §2.5) and the fail-fast contract (a broken config never opens the console) |
| D49 | §3.4/§10.1/§13.1 arch: a fresh start (`swarmy <config>` or the start screen's "new scan") on a session folder that already holds `memory.sqlite` no longer fails fast — `Session.open` raises the typed `SessionExistsError` (a `SessionError` subclass, so every other caller keeps its fail-fast report), and the CLI opens the **existing-session dialog** (`tui/welcome.py`: the modal `ExistingSessionScreen` — `1 Continue existing session` / `2 Start session anew` / `esc` cancel — run by the one-screen `ExistingSessionApp`, the start-screen pattern). **Continue** = the `--resume` path (the folder's own `session.yaml`, the `--model` override carried, no goal auto-start). **Start anew** = the old folder is **renamed** to `<name>-<YYYYMMDD-HHMMSS>` beside the new one (nothing deleted: the journal, evidence and report stay on disk), then the fresh open is retried with the same config, secrets and opening goal; a failed rename is a start failure, never an open against the old database. **Cancel** = exit 0, nothing touched. Without a terminal the dialog cannot run, so the typed error stays a fail-fast report (exit 2). `secrets.yaml` is written by the fresh open after the decision, so a continued or cancelled session keeps its own copy | the previous behaviour — `error: session directory … already contains memory.sqlite; open a fresh directory or use resume` — pushed a routine situation back to the shell: the operator had to relaunch with `--resume` or move the folder by hand; a CLI flag (`--overwrite`/`--force`) was rejected because the decision is the operator's and belongs in front of them at the moment it matters, not in a flag to remember; asking inside the console was rejected — the console needs a composed `Session`, and composing the old one just to ask whether to keep it is backwards; catching the generic `SessionError` was rejected — the dialog must trigger on exactly one condition, hence the typed subclass; deleting the folder (or just `memory.sqlite`) on "start anew" was rejected — the evidence and the report are the deliverable of a pentest session, a wrong click must not destroy them, so the folder is archived by rename; a prompt on stdin without a TTY was rejected — the Textual driver never starts without a terminal (D48), so the CLI keeps the fail-fast report there |
| D50 | MCP servers from the session config (`mcp_servers`: remote http(s) URLs; streamable HTTP, `/sse` → SSE; stdio not configurable) are listed fail-fast at composition through `langchain-mcp-adapters` and join the orchestrator toolset as destructive-gated platform tools (arch §9.1, AD-14; SECURITY.md ASI04) | post-v0.1 (MCP integration) |
| D51 | §3.4 arch: without `--session-dir` a fresh start (`swarmy <config>` and the start screen's "new scan" alike) creates the session folder `swarmy-session` **next to the session config** — `cli.default_session_dir(config_path)` = `config_path.resolve().parent / "swarmy-session"`, resolved once in `_open_config`; an explicit `--session-dir PATH` is passed through verbatim; the D49 archive of an existing folder stays its sibling there | the previous default — a relative `Path("swarmy-session")`, i.e. the **working directory** — scattered session folders wherever the shell happened to be: `swarmy demos/shop_vault/session.yaml` run from the repository root dropped the folder into the root, and the same config started from another directory produced a second, unrelated session; the `goal.md` and `secrets.yaml` conventions already tie a session's inputs to the config's directory, and the folder is their output — the same rule; a config key `session_dir` was rejected — one more setting to keep consistent while the CLI flag already exists; resolving the default inside `Session.open` was rejected — a layer-2 default belongs to the CLI, where both launch paths meet, while `Session.open` keeps taking an explicit folder (the launchers, `headless_run.py` and the tests pass one) |
| D52 | §4.x/§6.2/§6.4/§8.2 arch (AD-15): blackbox race-condition detection is a first-class capability built as **one sanctioned burst primitive plus one specialized module**. (1) `http_race` is a platform `verify`-class tool delivering 2–30 HTTP/1.1 requests over pre-established connections with **last-byte synchronization** (connections pre-warmed, each request written minus its final byte, a 300 ms stabilization pause, synchronized release; the `technique` Literal reserves the HTTP/2 single-packet seam). (2) The burst acquires the session limiter through `acquire_burst` — budget ×n atomically, n semaphore permits, **one** rate slot; per-host spacing is suspended only for the operator-gated group and resumes one interval after the actual release; caps `2 ≤ n ≤ 30`, `n ≤ max_concurrent_requests`, ≤ 10 groups/session (`invariant:burst-size`, `invariant:burst-groups`). (3) Access is **opt-in**: a module manifest declares `platform_tools: [http_race]` (`OPT_IN_PLATFORM_TOOLS`, fail-fast on unknown/duplicate entries); the tool is always registered and gate-matrixed but issued only to declaring modules, never to the orchestrator. (4) Every element passes the guardrail pipeline (scope included), the body cap and the outbound-hygiene scan before any connection; redirects are not followed; raw traffic is recorded per request through the evidence sink; the envelope carries projected previews and group statistics (`release_jitter_ms`, `completion_order`); one platform `RaceBurstExecuted` event audit-records each burst. (5) `FindingType.RACE` joins the open finding-type set. (6) The `race-detector` module follows Predict → Probe → Prove over four classes (limit overrun/TOCTOU, rate-limit/lockout bypass, multi-endpoint, single-endpoint misrouting), always runs a **sequential baseline** before a burst, differentiates with its passive `diff_group_responses`, verifies only by independent reproduction and state-after, and adds `interrupt_on: {http_race: true}` so the verify gate holds under `yolo` too | N plain `http_post` calls (LLM step jitter and limiter spacing make the ~1 ms window unreachable); a module-tool sender (module tools may not import `socket`/`httpx` — `_FORBIDDEN_NETWORK_ROOTS`); bypassing the limiter (breaks invariant 7); issuing the burst to every module (capability creep); following redirects inside a burst (un-syncs the release); HTTP/2 single-packet now (needs a byte-level HTTP/2 stack; h2spacex is GPL-3, not copyable into MIT); e-mail/second-order observation channels in v1 (new external trust boundary); automating the "abuse the rate limit" alignment (deliberately saturating an endpoint conflicts with invariant 7) |

---

## 14. Open questions (resolved 2026-11-25)

All five version 0.1 questions were put to the operator with answer options and marked
recommendations; the choice is recorded in the decision log:

| # | Question | Decision |
|---|--------|---------|
| 1 | PyPI name | **D17**: v0.1 without publication, installed from git; upon publication — `swarmy-cli` (verified 2026-11-25: `swarmy` is taken by an abandoned 2011 package, `swarmy-cli` is free) |
| 2 | deepagents update policy | **D18**: pin `>=0.7.41,<0.8` + lock; upgrades as needed (changelog → tests → bump), security fixes — out of band |
| 3 | Delegation parallelism | **D19**: async parallelism in the MVP from the start *(the operator's choice differs from the "sequential" recommendation — compensated by global limits and the HITL queue)* |
| 4 | Evidence format for non-HTTP findings | **D20**: the `kind` enum; v0.1 — `http_request_response` only, the other kinds are reserved |
| 5 | LLM context sanitization | **D21**: raw memory + a sanitized projection (§8.7); detailed rules — in F2 |

There are no new open questions as of version 0.3.
