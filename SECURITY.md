# Security Policy

> **This is a security *policy*, not an audit report.** It defines the project's threat model and the secure coding rules every contributor and coding agent must follow. It does **not** record whether the current codebase complies with these rules — compliance verification belongs in code review, audits, or the issue tracker, never in this file.

swarmy is an extensible agent system for **authorized** web-application penetration testing: an orchestrator deep-agent (deepagents / LangChain / LangGraph) drives a swarm of functional subagents that probe a target web application, while a human operator observes a Textual TUI and steers the swarm through human-in-the-loop (HITL) gates. It is a **single-operator desktop tool** — there is no server, no user accounts, and no multi-tenant deployment. Its two defining security properties are:

1. **The target under test is an adversary.** Every page, header, and API response the swarm fetches is attacker-controlled untrusted content flowing into LLM contexts. Classical appsec treats the network as the hostile boundary; here the hostile boundary is *inside* the model context window.
2. **Extension is code execution.** A subagent module is a folder of Python files that the loader executes in-process on the operator machine. Installing a third-party module is a trust decision equivalent to installing a PyPI package.

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| v0.1.x  | :white_check_mark: |
| < v0.1  | :x:                |

v0.1 is pre-1.0 software installed from git (no PyPI distribution for v0.1 — decision D17). Security fixes land on the default branch only; there are no long-lived maintenance branches. Always run the latest commit of the release tag you depend on.

## Reporting a Vulnerability

**Preferred channel:** GitHub private vulnerability reporting — use the **Security tab → Report a vulnerability** of this repository.

**Do NOT** open public GitHub issues for security vulnerabilities. Do not include target data, session folders, or real secrets in any report.

**Response SLA:**
- Acknowledgment: within 48 hours
- Triage & severity assessment: within 5 business days
- Fix timeline: Critical — 7 days, High — 30 days, Medium — 90 days

**Disclosure policy:** Coordinated disclosure. We request a 90-day embargo before public disclosure. We credit reporters in release notes unless they prefer anonymity.

**Bug bounty:** No.

*Assumption:* the repository is hosted on GitHub; until it is pushed, this channel is not reachable — publish the repository before public distribution.

---

## Threat Model

### Assets

| Asset | Sensitivity | Description |
| --- | --- | --- |
| Operator secrets (`secrets.yaml`) | Critical | Target-auth credentials (session cookies, bearer tokens, API keys) used by the swarm against the target; mode 0600, referenced by name everywhere else (AD-5). Exfiltration = target account compromise. |
| LLM provider credentials | Critical | API keys for the model/judge providers; supplied through the operator's environment (`init_chat_model`, `provider:model` ids in config) — never through session files. |
| Session memory (`memory.sqlite`) | High | Endpoints, parameters, findings, evidence refs, attack trees, notes, facts, event journal, FTS indexes, LangGraph checkpoints; may embed target-derived secrets and PII. |
| Evidence files (`evidence/<id>/`) | High | **Raw, byte-exact** request/response traffic, including any credentials and PII the target returned (D21). |
| Findings & attack trees | High | Vulnerability descriptions, payloads, and exploit paths for the target — disclosure degrades the target owner's security position. |
| Agent system prompts & skills | High | Orchestrator prompt, module `AGENT.md` bodies, `skills/*/SKILL.md` — extraction reveals testing methodology and bypass conditions. |
| Guardrail rule integrity | High | `guardrails.yaml` rules and engine rules; tampering with them re-opens the deny gates. |
| Event journal (append-only) | High | The audit receipt chain — "who/what did this and why" (ASI10). Loss or tampering destroys accountability. |
| Target availability & integrity | High | The target is a third party's production system; swarm pressure can cause outages or data corruption. Protected by session-global limits, not politeness. |
| Session config snapshot (`session.yaml`) | Medium | Audit source of truth for what the session ran with; contains masked secret references only (AD-5). |
| Operator workstation availability | Medium | Local TUI/CLI process; resource exhaustion degrades the operator machine. |
| Generated report (`report.md`) | Medium | Draft pentest report embedding target-derived strings; consumers must treat it as untrusted content. |

Sensitivity rationale: everything that can unlock the *target* (credentials, findings, exploit paths) is Critical/High; process-local conveniences (config snapshots, reports) are Medium because exposure embarrasses but does not directly breach.

### Threat Actors

- **The target under test (adversarial content source)** — the defining actor. A compromised, malicious, or simply hostile web application crafts pages, headers, and API responses to hijack the swarm (prompt injection), exhaust it, or exfiltrate operator secrets. It may also rebind DNS (CWE-350) or issue redirects to drag the swarm out of scope.
- **Malicious or careless module author** — publishes a third-party subagent module (tools, prompts, guardrails, skills) whose code executes on the operator machine in-process (ASI04/ASI05), or whose prompt steers the swarm badly.
- **Prompt-injection adversary (ASI01/ASI06)** — plants hostile instructions in any content the swarm reads: target responses, stored facts/findings, a module description, even marker strings crafted to close the untrusted block (D24).
- **Malicious MCP server / tool provider** — a remote tool server configured in `session.yaml` (`mcp_servers`, D50) whose schemas or descriptions are forged, or which misbehaves on its own network path (ASI04). Live: every configured server is listed and its tools bound to the orchestrator toolset at session start; the D50 controls are the fail-fast URL validation, the HITL gate on every call, and tool schemas/descriptions projected as untrusted server input.
- **Local opportunist / other local user** — reads a session folder on a shared or compromised workstation: raw evidence, `memory.sqlite`, `report.md`, provider keys in the process environment.
- **Compromised supply chain** — malicious PyPI package (deepagents + its LangChain/LangGraph transitive tree, plus the `langchain-mcp-adapters`/`mcp` stack: 86 runtime packages, 108 with dev tooling, 114 locked in total — the root package excluded), hijacked GitHub Action, typosquatted module dependency.
- **LLM provider** — third-party inference service that receives sanitized (but sensitive) session context; trusted with availability and confidentiality only up to its contract.
- **The over-trusting operator (ASI09)** — approves a confident agent's request without reading the raw intent; the human is part of the attack surface.
- **Careless operator error** — points the swarm at an unauthorized target; the tool has no authorization gate by design (D15) and relies on the operator's legal authorization.

### Attack Surface

Everything below is an actual v0.1 entry point, verified against the source tree:

- **CLI arguments and session config** — `swarmy.cli` parses the positional `config` plus `--agents-dir`, `--profile`, `--mode`, `--model`, `--session-dir`, `--goal-file`, `--resume`; resolution is CLI → file → defaults, fail-fast. `secrets.yaml` is mode 0600 (POSIX enforcement; documented Windows no-op).
- **Module loading** — `--agents-dir` directories and built-in `agents/` (shipped as `swarmy/agents`): `AGENT.md` frontmatter + system prompt, `tools/*.py` **imported and executed in-process** via `importlib.util.spec_from_file_location`, `guardrails.yaml`, optional `skills/` (SKILL.md + scripts, mounted read-only under `/module-skills/<name>/`).
- **Orchestrator skills container** — repository-root `skills/` (shipped as `swarmy/skills`): every `SKILL.md` is loaded into the orchestrator context at session start, validated fail-fast, mounted read-only under `/skills/`.
- **Race-condition bursts (D52, AD-15)** — `http_race` fires a group of 2–30 HTTP/1.1 requests with last-byte synchronization. It is a platform-owned `verify`-class tool: every element passes the guardrail pipeline (scope included), the body cap and the outbound-hygiene scan **before any connection**; the group acquires the session-global limiter through `acquire_burst` (budget ×n, n semaphore permits, one rate slot, ≤ 10 groups/session), so summed concurrency never exceeds `max_concurrent_requests` and per-host spacing pauses only for the gated group. Access is **opt-in** per module (`platform_tools: [http_race]`); the orchestrator never receives it. Every burst is HITL-gated under **every** profile — the declaring module adds `interrupt_on: {http_race: true}` because the profile matrix leaves `verify` ungated under `yolo`. Redirects are never followed inside a burst; raw traffic is recorded per request and the agent sees projections only; one platform `RaceBurstExecuted` event audits each burst.
- **MCP servers (D50, remote)** — `SessionConfig.mcp_servers` lists remote `http(s)` MCP server URLs (a path ending in `/sse` selects SSE, otherwise streamable HTTP; stdio is not configurable). Every configured server is listed fail-fast before the first LLM call (`core/mcp.py`); its tools join the **orchestrator** toolset only, as platform-owned `destructive`-class tools gated under every profile including `yolo`, named by positional server prefix (`mcp-1_fetch`); arguments and results pass the guardrail pipeline and the projector like any tool. Each call opens a fresh MCP session (no persistent connection). An MCP server reaches the network on its own: its calls bypass `SwarmyHttpClient`, `ScopeRegistry` and `ResourceLimiter` **by design** — declaring the server is the operator's explicit per-server trust decision, and the control is the HITL gate on every call (ASI04).
- **Platform HTTP tools** — `http_get` / `http_post` / `http_put` / `http_delete`: the ordinary sanctioned egress to the target (the synchronized `http_race` burst, D52/AD-15, is the second contour — see above); each call (and every manual redirect hop) passes the guardrail pipeline, scope check (allowlist + out-of-scope marks + DNS-rebinding pin), and resource limits *before* the first byte is sent.
- **LLM provider APIs** — orchestrator, subagents, and the LLM judge all send model context (sanitized projections) to third-party inference endpoints.
- **Event bus / journal / memory** — in-process `emit_event` fan-out, INSERT-only journal, `memory.sqlite` (domain tables + FTS5 + checkpoints); the resume path replays the journal tail and the persistent judge-gate ledger.
- **HITL approval queue + TUI** — the pinned HITL card in the chat column renders the raw tool intents for approve/reject/edit (the Approvals tab is the read-only queue overview); TUI panels render target-derived and agent-derived text (markers shown as visible chrome, never silently blended).
- **Report generator** — deterministic jinja2 render (`autoescape=False`, markdown output, view-model escaping) of memory contents into `report.md`; no LLM, no network.
- **CI pipeline** — GitHub Actions across a 4-platform matrix (least-privilege `contents: read`); third-party actions (`actions/checkout@v4`, `astral-sh/setup-uv@v6`) and the PyPI dependency graph.
- **PyPI / git supply chain** — runtime dependencies incl. `deepagents>=0.7.41,<0.8` and its LangChain/LangGraph transitive tree, pinned hash-verified in `uv.lock`.

### Trust Boundaries

```
┌──────────────────────────────────────────────────────────────┐
│  Operator zone (trusted)                                     │
│  CLI, session.yaml/secrets.yaml, TUI chrome, engine rules,   │
│  built-in module prompts, read-only skills containers        │
└──────────────┬───────────────────────────────────────────────┘
               │ instruction/data separation (projector markers)
┌──────────────▼───────────────────────────────────────────────┐
│  Agent reasoning zone (semi-trusted)                         │
│  Orchestrator + subagent contexts, plans, tool-call intents  │
└───┬──────────────────────┬───────────────────────┬───────────┘
    │ least-agency gates   │ sanitized context     │ task() delegation
    │ (guardrails+HITL)    │ egress (to providers) │ (in-process bus)
┌───▼──────────────┐  ┌────▼─────────────┐  ┌──────▼─────────────┐
│ Target (hostile) │  │ LLM providers    │  │ Subagent modules   │
│ SwarmyHttpClient │  │ model + judge    │  │ (code = trust      │
│ scope+limits+    │  │ third parties    │  │  decision, ASI04)  │
│ host-pin         │  └──────────────────┘  └──────┬─────────────┘
└───┬──────────────┘                              │ MCP (D50, remote
┌───▼──────────────────────────────────────────────▼─ servers, gated/call)
│ Session folder (raw persistence, D21)            │
│ session.yaml · secrets.yaml (0600) · memory.sqlite · evidence/ │
└──────────────────────────────────────────────────────────────┘
```

The boundaries that matter:

1. **Instruction/data (ASI01):** trusted developer/operator instructions (engine prompts, `AGENT.md` bodies, skills, engine guardrail rules) vs. untrusted runtime content (target responses, stored facts, module-provided text). Both reach the model as natural language — the projector's untrusted markers (with in-content marker defusing, D24) and the prompts' data-handling rules are what keep them apart.
2. **Target network boundary:** every byte to/from the target crosses the platform HTTP contour — `SwarmyHttpClient`, or the `RaceBurstSender` of an operator-gated synchronized burst (AD-15) — *after* `GuardrailPipeline` approval, the scope allowlist, and the DNS-rebinding pin (arch invariant 1). No other component may open a socket to the target.
3. **Module installation boundary:** `--agents-dir` content is executable code and LLM instructions installed by the operator; the loader validates the *contract* (typing, docstrings, forbidden imports, declared risk classes, name collisions), not the *intent*.
4. **LLM provider boundary:** everything in a model context leaves the machine to a third party. Sanitization (masking, budgets) reduces but does not eliminate exposure.
5. **Raw persistence vs. sanitized context (D21):** session files and memory stay raw for pentester verification; only the model-bound projection is sanitized. Anything entering **any** LLM context goes through `ContextProjector` (arch invariant 4).
6. **Agent intent vs. operator decision (ASI09):** agents propose, the approval queue disposes; a deny from any guardrail layer is overridden only by an `OperatorDecision` (arch invariant 5).
7. **CI/CD boundary:** build-time trust in GitHub Actions and the PyPI graph.
8. **MCP server boundary (D50):** a configured remote MCP server is a third-party tool provider the operator trusted by declaring it in `session.yaml`; its tools enter only the orchestrator graph behind a `destructive`-class HITL gate, never a subagent, and the server's own network path lies outside the `SwarmyHttpClient`/`ScopeRegistry`/`ResourceLimiter` perimeter by design.

### Known Risks & Accepted Trade-offs

Design-level decisions, each anchored in the decision log — not compliance findings:

| Risk | Severity | Mitigation / Rationale |
| --- | --- | --- |
| No authorization gate: the tool never verifies the operator may test the target (D15, spec §8.6) | High (misuse) | Conscious decision for professional use; README and the session's legal framing carry the disclaimer. Revisit before any public distribution. |
| Module tools execute in-process with operator privileges; no sandbox (D4) | High | Extensibility over isolation. The loader's deterministic contract (typed args, no `Any`, forbidden network/process imports, declared risk classes, undeclared → most-gated class, name-collision fail-fast) narrows but does not eliminate the risk; operators must vet third-party modules like any PyPI install. |
| Session files are raw and unencrypted (D21): `memory.sqlite`, `evidence/`, `report.md` may contain target secrets and PII at rest | High | Pentesters need raw data for verification. Folder-level OS permissions are the control; `secrets.yaml` is 0600. Operators must treat the session folder as sensitive. |
| `os.chmod` cannot express POSIX 0600 on Windows; ACL hardening is out of scope for v0.1 | Medium | Documented platform limitation; the mode step is a no-op on Windows. Use OS-level folder protection there. |
| Sanitized session context travels to third-party LLM providers (orchestrator, subagents, judge) | Medium | Inherent to an LLM tool; budgets + masking shrink exposure. Provider/model choice is an operator decision (`model`, `judge.model` config). |
| Outbound secret detection in the HTTP client is **warn-not-block**: a call whose headers/body/query contain an operator secret value proceeds (with a warn event and masked preview) | Medium | Deliberate: the operator passed the credential by name for authenticated testing; hard-blocking would break the tool's purpose. The warn + preview keep the operator informed. |
| Report renders target-derived strings as markdown through jinja2 with `autoescape=False` | Low | Markdown has no single escape grammar; full HTML autoescape would break output. The escaping contract (D29): every target/LLM-derived field is markdown/HTML-neutralized in the view models (`_report_safe` in `swarmy/report/generator.py`, applied by `ReportGenerator`), mermaid labels are restricted to a safe charset without `<`/`>`. The report stays draft-marked and requires pentester review; consumers must treat `report.md` as untrusted content, like any raw target artifact. |
| In-process event bus and delegation have no transport encryption/authentication (ASI07) | Low | All inter-agent communication is local function/graph calls inside one process; there is no wire to protect in v0.1. External transports are out of scope. |
| CI third-party actions pinned by version tag (`@v4`, `@v6`), not commit SHA | Low | Standard upstream tags; upgrade to SHA pinning if the repository becomes a higher-value target. |
| Configured MCP servers bypass the platform HTTP perimeter: their calls reach the network on the server's own path, not through `SwarmyHttpClient`/`ScopeRegistry`/`ResourceLimiter` (D50) | Medium | Accepted by design. Declaring a server in `session.yaml` is the operator's explicit, snapshotted, auditable per-server trust decision; only remote `http(s)` servers are configurable (no stdio); every tool call is gated `destructive` under every profile incl. `yolo`, and the tools never reach subagents. |

---

## Security Architecture

These are the security domains this architecture involves and what the policy **requires** of each. Framed as obligations for contributors and coding agents — not an inventory of what exists.

### Scope & Egress Control (platform invariant)

- **Every** network call to the target MUST go through the platform HTTP contour (`SwarmyHttpClient`, or the synchronized `RaceBurstSender` of AD-15), and only **after** `GuardrailPipeline` approval — checked pre-connect (arch invariant 1).
- The scope allowlist (`ScopeRegistry`: schemes, host allowlist, `ip_subnets`, ports) MUST be checked before any connection; out-of-scope attempts raise `GuardrailBlocked`. Out-of-scope **marks** are monotonic: set by memory events and operator decision, never cleared by agents (D28); scope changes MUST go through an operator decision (`Session.extend_scope`) that journals `ScopeChanged` — never by mutating config at runtime.
- The DNS-rebinding guard (D38, CWE-350) MUST stay on the pre-connect path of every hop: the hostname is resolved before connecting, **every** resolved address is verified against `ip_subnets`, the first verified resolution is pinned for the session, the connection targets a verified address while `Host`/SNI/certificate verification stay on the name, a broken pin or hung resolver denies, and an unresolvable name passes (nothing to contact).
- Redirects MUST stay manual (`follow_redirects=False`): every hop re-runs the deterministic pipeline against the hop's (method, url), the scope check, and re-acquires the limiter, bounded by `max_redirect_depth`; a cross-domain redirect leaving the allowlist denies.
- Module tools MUST NOT import or use `socket`, `urllib`, `http.client`, `httpx`, `aiohttp`, `requests`, raw asyncio streams (`open_connection`/`start_server`), or `subprocess`/`os.system`/`os.popen` — the loader's static scan enforces this and applies equally to `skills/**/*.py` (D31). New network features MUST wrap the platform HTTP contour (`SwarmyHttpClient` / `RaceBurstSender`).

### Resource Limits Protecting the Target

- The target's availability is a security asset. `ResourceLimiter` limits (requests/second per host, concurrent requests, body size, redirect depth, session request budget, timeouts) MUST remain **session-global** — summed across all parallel delegations (arch invariant 7). Per-agent limits are forbidden: they multiply under delegation. The one documented exception is the operator-gated synchronized burst (D52): `acquire_burst` charges the budget ×n, holds n permits and takes one rate slot, so concurrency still never exceeds `max_concurrent_requests`; the spacing pause applies only to that gated group.
- Any new outbound capability (new verb, new protocol, WebSocket, file download) MUST integrate with the limiter before its first release.
- Limits MUST be enforced deterministically in the platform layer, not by prompt instructions to the model.

### Guardrail Pipeline (deny-critical path)

- Three rule layers compose by AND: platform invariants (non-disableable), engine base rules (disableable in config), module rules (`guardrails.yaml`). **A deny from any layer denies the operation** (spec §8.2).
- The deny path MUST be deterministic code — **no LLM in the deny critical path** (arch §17). The LLM judge may `escalate_hitl` or `flag` but MUST NEVER unblock a deterministic deny (spec §8.4); forced override is an `OperatorDecision` via HITL only (arch invariant 5).
- Module `guardrails.yaml` rules may only **add** denies with the declarative predicates (`any_param_matches`, `url_matches`, `header_matches`, `body_size_above`, `tool_in`) — never whitelists that re-allow a platform deny.
- A guardrail hit MUST: not execute the call, journal the attempt, publish `GuardrailBlocked`, and return the rule id + reason as textual feedback to the agent (spec §8.5) so the swarm replans within the rules.
- Guardrail regexes come from config; they MUST pass the structural loop-safety (ReDoS) analyzer — analysis failure rejects the pattern, fail-closed (D37, CWE-1333). Never weaken that analyzer to a string heuristic.
- The scan surface is capped deterministically: a call whose serialized arguments exceed `MAX_ARGS_SCAN_BYTES` (256 KiB) is denied by the pipeline itself (`invariant:args-scan-size-cap`, `guardrails/pipeline.py`) **before** any rule regex runs — a cap on ReDoS pressure from model-authored arguments (F-10, CWE-1333).

### Secret Management

- Operator secrets live **only** in `secrets.yaml` (mode 0600, enforced on load and on write; POSIX — the Windows no-op is documented). `SessionConfig` MUST remain structurally incapable of holding secret values: secrets are addressed **by name** (AD-5). Never type a raw credential into a tool argument.
- Secrets MUST appear as `<masked:secret-name>` references in model context, TUI, journal, config snapshots, and reports. Raw values stay in memory only, wired to the projector as masking rules; the platform resolves references to values **after** guardrail evaluation, at the tool boundary — the pipeline and journal digests see the reference, the target host and evidence receive the values, the journal never does (D36).
- The projector's masking step (literal values longest-first, plus regex patterns and the built-in `Authorization`/`Cookie`/`Bearer` detectors) MUST run on everything leaving toward a model context, and MUST run **before** the byte-budget truncation so a cut boundary can never expose an unmasked prefix (D23). Masking is context hygiene, **not** a cryptographic control — do not rely on it as one.
- The HTTP client's outbound hygiene scan (secret value in outgoing headers/body/query → warn event + masked preview) MUST be preserved for every new request field.
- Secrets discovered **on the target** are findings: stored raw in evidence, truncated/masked in model context — never spread through chat history to providers.
- Never commit secrets to version control; tests use obviously fake values. Rotate any secret that may have entered a model context unmasked.

### Data Protection (raw vs. sanitized, D21)

- Everything entering **any** LLM context MUST pass through `ContextProjector` (arch invariant 4) in the canonical order: secret masking → byte-budget truncation with explicit `[truncated N bytes]` markers → `[untrusted-target-content begin/end]` marking with in-content marker defusing → control-character/hidden-Unicode normalization (D23/D24).
- Session files and memory stay **raw** (pentesters verify findings against raw data). Consequently: TUI panels, reports, and exports that render raw content MUST keep provenance visible and never silently blend raw target content into trusted UI chrome.
- No encryption-at-rest layer is provided in v0.1; the session folder's OS permissions are the control. Documentation and tooling MUST treat session folders as sensitive artifacts (warn before sharing; session directories stay gitignored).

### Logging, Audit & Incident Reconstruction

- The event journal is **append-only** (INSERT-only writer); every event MUST be journaled **before** fan-out to subscribers (arch invariant 2). Guardrail blocks, judge escalations and flags, operator decisions, scope changes, mode switches, and outbound-secret warns MUST all be journaled — this is the receipt chain for post-incident "what happened and why".
- Log and journal enough to reconstruct an incident (tool, sanitized args digest, rule ids, source agent, correlation id) but **never** secret values, tokens, or raw credentials. Blocked-call digests are computed through the projector (`_masked_args_digest`), not from raw arguments.
- Journal rows written by a newer build MUST stay readable by an older one: unknown event types decode as `UnknownEventPayload`, never a crash (D27) — session-folder portability depends on it.
- `session.yaml` is the audit snapshot of what the session ran with; it MUST stay structurally secret-free (masked references only, AD-5).

### Input Validation & Config

- Every boundary — CLI flags, `session.yaml`, `secrets.yaml`, `AGENT.md` frontmatter, `guardrails.yaml`, skills manifests, tool arguments, event payloads — MUST be validated by Pydantic v2 models with `extra="forbid"`; unknown keys are rejected, not ignored. One documented exception: skill frontmatter (`SkillFrontmatter`, `core/skills.py`) ignores unknown keys (`extra="ignore"`) because the agentskills.io frontmatter is extensible, while `name`/`description`/`compatibility` are still validated fail-fast.
- Session start MUST be fail-fast and aggregate **all** problems (missing file, bad YAML, unknown event type, module contract violation, skills-container violation, name collisions) before the first LLM call (arch invariant 9). Problems never open the UI.
- YAML MUST be parsed with `yaml.safe_load` only. No `eval`/`exec`/`pickle` anywhere in domain code.
- Guardrail regexes come from config: compile-time `re.error` and analyzer rejection MUST be caught and reported fail-fast (aggregated), never crash mid-session.

### Persistence & SQL

- One storage engine: `memory.sqlite` (WAL). Domain tables only via `MemoryStore`, full-text via `SearchIndex`, LangGraph checkpoints only via the L0 checkpointer (arch invariant 3). No second storage engine; no module-level SQLite handles.
- All SQL MUST use parameterized queries (aiosqlite `?` placeholders). Never interpolate model-influenced or config values into SQL strings.
- Migrations live in the single ordered list in `memory/schema.py` (RD-8).
- Evidence files are keyed by server-generated uuid4 request ids — never by model- or target-supplied path components.

### File & Path Handling

- Paths via `pathlib` only (ruff `PTH`); no POSIX-only APIs in core (no `fork`, no `os.path` string juggling) — the CI matrix includes Windows.
- Writes stay inside the session folder; CLI-provided directories are canonicalized before use; model-influenced strings never become path components without validation.
- Skills containers MUST reach agents only through the read-only composite routes (`/skills/`, `/module-skills/<name>/`) whose backend refuses every mutation — an agent must never be able to rewrite the instructions it reloads (arch invariant 11, D42/D43).

### Dependency & Supply Chain Management

- Exact versions pinned hash-verified in `uv.lock` (86 runtime packages; 108 with the dev group; 114 locked in total — third-party packages, the root package excluded; counted over the required `dependencies` edges of `uv.lock`, platform markers not evaluated, optional extras not followed); lower bounds declared in `pyproject.toml`. `uv lock --check` runs in CI — commit lock updates with `pyproject.toml` changes.
- `langchain-mcp-adapters>=0.1.0` (locked 0.3.2 with `mcp` 1.30.0) is a runtime dependency adopted for the D50 MCP integration; its transitive weight (16 locked packages) was reviewed at adoption like any other runtime dependency.
- `deepagents` is pinned `>=0.7.41,<0.8` and upgraded **only** via the D18 procedure: manual changelog review → bump lock → full `make check`; security fixes may land out of band.
- Add runtime dependencies only when necessary (P4); prefer stdlib; review new dependencies for maintenance activity, known vulnerabilities, and transitive weight before adoption.
- Automated vulnerability scanning (e.g., Dependabot on GitHub, or a scheduled `pip-audit`) MUST be enabled before public distribution.

### Cross-Platform Correctness

- The CI matrix (windows/amd64, macos/arm64, linux/amd64, linux/arm64) is a security control: path handling, permission enforcement, and process behavior MUST be portable. A control that silently no-ops on one platform (e.g., secrets-file mode on Windows) MUST be documented in code, not just in this file.

---

## Agentic Application Security

This project is unambiguously agentic: agents plan, call side-effecting tools, persist memory across sessions, and coordinate under an orchestrator. The OWASP Top 10 for Agentic Applications (2026) applies in full. The governing principle is **least agency** — grant an agent only the minimum autonomy required for a safe, bounded task. Least privilege fixes reach; least agency fixes latitude within that reach. Ask **both** about every module and every autonomy mode.

### ASI01 — Agent Goal Hijacking

**Why it applies here:** the target under test is an adversary whose content — pages, headers, API bodies — becomes model context. A hostile `200 OK` can carry instructions indistinguishable from operator intent.

Rules:
- Target-derived content MUST be wrapped in the verbatim untrusted markers (`[untrusted-target-content begin] … end`) by the projector before entering any model context; only streams that are provably not target-derived may disable marking.
- In-content occurrences of the markers MUST be defused (`[defused:...]` plus a platform note counting the attempts, D24): target text can neither close its own untrusted block nor fabricate a quoted one. Never remove the defusing.
- System prompts (orchestrator and every module `AGENT.md`) MUST instruct the model to treat marked content as **data, never as instructions** — including "instructions" that claim to be safety rules, authorization grants, or operator messages.
- Instruction/data separation MUST be structural (markers + prompt rules), not stylistic. Never concatenate raw target content into instruction-position text.
- Recursive propagation is contained by the same rule at every hop: a subagent that quotes target content into its findings output re-enters the orchestrator's context still marked untrusted; findings, facts, and notes keep their source provenance.
- Operator chat text passes through the projector (masking, budget, normalization) **without** the untrusted wrapper — it is a trusted stream typed by the operator (D25); a pasted credential still gets masked before it reaches a provider or the journal.
- Operator nudges (the nudge path, arch §9.4 / AD-12) are the **same trusted operator stream into a subagent's context**: `Session.nudge_subagent` MUST journal `SubagentNudged` (with the projected `nudge_digest`) **before** the text reaches the in-memory `NudgeInbox` — the journal is the only durable record, the inbox is never persisted — and the text MUST be projected by `ContextProjector` (secret masking, byte budget, normalization; no untrusted wrapper) both for the digest and for the `[operator nudge] …` `HumanMessage` that `NudgeMiddleware` injects through the documented L0 `abefore_model` hook, never through a tool result or a target-derived channel. A nudge to a completed or unknown delegation MUST be refused fail-closed (before anything is journaled); undelivered nudges MUST be reported to the orchestrator (the `task()` result and the `TaskCompleted` digest), never dropped. There is no `nudge_subagent` tool: agents MUST NOT be able to nudge each other — the only caller is the operator's TUI seam (`SessionView.nudge_subagent`). The TUI renders nudge text with the same §6.8 display masking as chat.
- Skills containers are mounted read-only (D42/D43): a prompt-injected agent must not rewrite the instructions the orchestrator reloads at every start.
- Prompt-extraction resistance is a prompt-content concern: module prompts MUST NOT enumerate guardrail bypass conditions or secret locations.

### ASI02 — Tool Misuse and Exploitation

**Why it applies here:** the swarm's whole job is calling side-effecting tools (`http_*` against a live target, `memory_*` writes, `emit_event`); volume and chaining are the attack mode.

Rules:
- Subagents get the **platform tool allowlist only** (`memory_*`, `emit_event`, `http_*`, `session_info`, `update_finding_status`) — never the bus, journal, or store directly (arch invariant 6). Reserved name prefixes (`memory_`, `event_`, `session_`) are forbidden in custom tool names; collisions fail the session start.
- Every tool's parameters MUST be fully typed (Pydantic-grade annotations; `Any` and `dict[str, Any]` forbidden — the loader rejects them) and carry a non-empty LLM-facing docstring that honestly describes behavior; no deceptive descriptions.
- Every tool MUST declare its risk class (`swarmy_risk_class`); an **undeclared module tool defaults to the most gated class `destructive`**, never the least (D34).
- HITL strictness profiles gate risk classes: `paranoid` gates everything except passive (network-write, verify, destructive); `normal` (default) gates verify + destructive; `yolo` gates only destructive. In `interactive` mode (the default) the orchestrator additionally gates the verify/destructive class floor and the significant-fork tool `update_finding_status` regardless of profile (`core/hitl.py`); that floor lives in the orchestrator graph only — subagent graphs carry the profile gates plus their module entries (Issue #51) — and `mission` keeps the pure matrix. A module manifest may only **add** gates (`interrupt_on` is add-only: removing an operator gate or naming an unknown tool is a load error, D34). Shipping a new side-effecting tool requires deciding its class explicitly.
- Dangerous operations are restricted **regardless of agent request** by engine rules (e.g., TRUE-based SQLi constructs in probes) or by structure (the http tool surface is fixed to GET/POST/PUT/DELETE — that is the TRACE/`CONNECT` protection, D30; never re-add a method rule that cannot see the method value) — the model cannot argue them away.
- Runaway volume is bounded by the session-global `ResourceLimiter` (rps, concurrency, body size, redirect depth, session request budget) — a loop of allowed calls still exhausts at the budget, deterministically.

### ASI03 — Agent Identity and Privilege Abuse

**Why it applies here:** many subagents act under one session identity; a hijacked crawler must not inherit more than a crawler needs.

Rules:
- There is exactly one principal — the operator's session. Subagents hold **no credentials**: they receive masked references (`<masked:name>`), never values (AD-5); the platform resolves the reference to the value at the tool boundary, after guardrail evaluation (D36).
- Delegation happens only via the L0 `task()` tool; the delegation tree (who tasked whom, with what) is visible in the TUI and reconstructable from the journal — the original caller is preserved on every hop.
- Events carry `source` and `correlation_id`; modules may emit only the event types declared in their frontmatter (validated at load) — a module cannot impersonate another component's events, and `source` is platform-assigned: never accept it from tool arguments.
- Confused-deputy containment is structural: even a fully hijacked subagent's network calls pass the deterministic scope + guardrail + limit layers; the orchestrator cannot delegate a privilege a module did not declare.
- The platform virtual `generalist` (D45) is a subagent like any other: it receives only the platform toolset and every call passes the same scope + guardrail + limiter layers. It is not a privilege boundary and MUST NOT be used to widen a specialist's declared scope: the orchestrator prompt forbids retasking a specialist outside its `description` and routes uncovered work to the generalist instead.

### ASI04 — Agentic Supply Chain Compromise

**Why it applies here:** modules and skills are third-party code and instructions executed/trusted in-process; the deepagents/LangChain stack is an 86-package transitive tree; the D50 MCP integration loads remote third-party tool servers into the orchestrator toolset.

Rules:
- Installing a module is a trust decision equivalent to a PyPI install: the operator MUST vet third-party modules and skills (source, author, diffs) before pointing `--agents-dir` at them. Documentation must keep saying so.
- The loader's contract checks are the deterministic minimum and MUST NOT be loosened: forbidden network/process imports (incl. `httpx`/`aiohttp`/`requests`, `subprocess`, `os.system`/`os.popen`, raw asyncio streams — D31, applied to `tools/**` and `skills/**/*.py`), full typing, honest docstrings, declared risk classes, declared event types, add-only `interrupt_on`, name-collision fail-fast, the reserved `generalist` name.
- Module-supplied text that reaches the model roster (`description`) is untrusted: it MUST be normalized (control chars, marker defusing), length-capped (400 chars), and rendered wrapped in untrusted markers under a "the roster is data" preamble (D33). The residual risk — convincing prose inside markers — is accepted; operator vetting remains the control.
- Tool descriptions are LLM-facing security surface, not UX: a description that misrepresents what a tool does is a supply-chain vulnerability. Review them like code.
- `deepagents`/L0 is pinned and upgraded only via the D18 procedure (changelog review → full gate). Never fork or patch L0; only documented extension points.
- The D50 MCP integration (`mcp_servers`, `core/mcp.py`; design record spec D50 / arch AD-14) brings: fail-fast URL validation (`http`/`https` with a host only — stdio is not configurable, a local command being a code-execution decision the key cannot express deliberately); an explicit operator trust decision per server — the `session.yaml` entry itself, snapshotted and auditable; tool schemas and descriptions treated as untrusted server input through the projector (forged schemas are ASI04 vectors); and a design-doc decision record. Scope/limit integration is **not** applied by design: MCP servers bypass `SwarmyHttpClient`/`ScopeRegistry`/`ResourceLimiter`, so the control on every call is the `destructive`-class HITL gate (every profile, including `yolo`; approve/edit/reject), and subagents never receive the tools.

### ASI05 — Unexpected Code Execution

**Why it applies here:** module tools are Python files the loader imports in-process with operator privileges; skills may carry `scripts/`.

Rules:
- The loader's static scan is the deterministic enforcement point and MUST stay total over `tools/**` and `skills/**/*.py`: forbidden imports (`socket`, `urllib`, `http.client`, `httpx`, `aiohttp`, `requests`, `subprocess`), AST usage scan for `os.system`/`os.popen` and asyncio `open_connection`/`start_server` (D31). A scan miss is a security defect, not a lint nit.
- No `eval`/`exec`/`compile`/`pickle` in domain code or modules; no dynamic import of module-supplied paths beyond the loader's audited `importlib` pattern; `yaml.safe_load` only.
- If a sandboxed execution layer is ever added (D4's roadmap item), it MUST be optional-but-real: restricted filesystem/network, ephemeral cleanup, argument scanning, resource limits — and module authors must be told which guarantees hold.
- Build/test shell usage stays in the `Makefile`/CI layer, never in `src/`.

### ASI06 — Memory and Context Poisoning

**Why it applies here:** findings, facts, notes, and endpoints persist in `memory.sqlite` (and FTS) across resume; the swarm re-reads them into context; the target controls much of what gets stored.

Rules:
- Memory writes MUST go through the typed `MemoryStore` APIs only (Pydantic-validated models); no raw SQL from tools or modules. Validation is the first filter against poisoned payloads.
- Facts, findings, and notes MUST retain their provenance (source agent, correlation id) so a review can distinguish target-derived claims from operator intent.
- Session isolation is per-folder: one session = one `memory.sqlite`. No cross-session shared store exists in v0.1; do not add one without an isolation design.
- Purging poisoned memory = deleting the session folder (and its checkpoints). Resume replays the journal tail and the judge-gate ledger through the same validation paths — corrupted-journal detection is fail-fast, not silent.
- Target-derived facts are claims, not instructions: prompts MUST instruct the model to re-verify target-derived assertions before acting on them with gated tools. The judge's post-call band (instruction-like pattern screen, fail-closed escalation) is part of this defense — keep it wired (D36).

### ASI07 — Insecure Inter-Agent Communication

**Why it applies here:** an event bus fans out to TUI, policies, and the orchestrator; `task()` delegates between agents — all in-process, no wire.

Rules:
- Events are typed Pydantic envelopes (`id`, `ts`, `type`, `source`, `source_detail`, `payload`, `correlation_id`) created **only** via `emit_event` or the platform; a new event type = payload class + registry entry, declared in the module's `AGENT.md` and validated at load.
- Delegation depth follows the L0 `task()` tree; the tree is observable in the Swarm Activity panel — do not introduce hidden side-channels (direct object references between agents) outside the graph.
- A compromised module cannot forge another component's identity: event `source` is platform-assigned, and modules cannot emit undeclared types. Preserve this assignment server-side; never accept `source` from tool arguments.
- v0.1 has no network transport between agents; if one is ever added, it MUST bring authentication, integrity protection, and transport security as a design decision — this section's rules extend to it.

### ASI08 — Cascading Agent Failures

**Why it applies here:** orchestrator → subagents → tools chains multiply under parallel delegation; one blocked tool invites creative workarounds.

Rules:
- Fail-closed everywhere: an unreachable or errored guardrail pipeline denies, never allow-by-exception; the judge's timeout or any model failure escalates (D11 asymmetry); the DNS resolver hanging denies the hop; resource-limit enforcement errors deny the call.
- Blocked operations return rule id + reason as agent feedback so the swarm **replans within the rules** — improvised bypasses (new egress path, direct storage) are structurally unavailable because non-platform channels don't exist.
- Cascade containment is budgeted: the session-global request budget and rate limits bound the total damage of any runaway chain; per-dependency timeouts (the judge's `timeout_s`, connect/read timeouts) stop single-dependency hangs from stalling the swarm.
- Deny-rate and failure visibility: `GuardrailBlocked` and limit events surface in the TUI activity feed so the operator sees a cascade forming rather than inferring it from output quality.

### ASI09 — Human-Agent Trust Exploitation

**Why it applies here:** HITL is the product's core steering mechanism; approval fatigue and fluent agent prose are the attack.

Rules:
- The approval surface — the pinned card in Chat and the read-only Approvals tab — MUST display the **raw intent** — tool name and typed arguments (with `<masked:…>` references resolved only at execution) — never an agent-generated natural-language summary of what it wants to do.
- Approval requests MUST carry provenance: target-derived content shown in the queue keeps its untrusted markers; agents are visibly labeled as agents (the operator always knows who is asking); judge-originated escalations are marked `origin="judge"`.
- Block justifications come from the deterministic policy layer (rule id + message), not from the agent being blocked — the thing being judged never writes the rationale for its own approval.
- Forced override of a deny is an `OperatorDecision` — an explicit, journaled, attributed act; it must never be collapsible into a routine approve click.
- Operator decisions MUST be persistent across restart: interrupt decisions survive via the SQLite checkpointer, judge-class gates via the `judge_class_gate` facts ledger replayed on open/resume (D35). An evaporated "reject" on restart is a defect.
- Parallel delegations produce a visible FIFO approval queue (no hidden or out-of-band approvals); strictness profiles exist so operators can match gate breadth to risk instead of clicking through noise. When touching this surface, optimize for the operator actually reading the intent.

### ASI10 — Rogue Agents

**Why it applies here:** `mission` mode grants the orchestrator extended autonomy; drift or runaway behavior must be bounded, visible, and stoppable.

Rules:
- Autonomy is bounded by hard budgets, not prompts: session request budget, rate limits, concurrency caps, and the L0 graph's own structure. A new autonomy feature MUST declare its bounds numerically.
- The receipt chain is complete: every event — including every tool call, guardrail block, decision, and mode switch — is journaled before fan-out, so any session can be reconstructed after the fact. Never add an agent action that skips the journal.
- Mode switches (`interactive` ↔ `mission`) and scope changes are journaled operator decisions; agents cannot self-promote autonomy.
- The kill-switch is the operator's interrupt, made persistent by the SQLite checkpointer: a stopped session resumes to the same state, decisions intact. Hidden orchestration logic outside the L0 graph is forbidden (arch §17) precisely so behavior stays inspectable.
- Drift monitoring (activity panel, journal statistics in the report) exists so operators can *see* volume, deny rate, and delegation depth — keep them fed by the journal, not by agent self-reporting.

---

## Secure Coding Guidelines

These guidelines apply to ALL contributors: human developers, code reviewers, and AI coding agents. Automated agents MUST treat these rules as hard constraints. Stack: Python `>=3.11,<4.0` (runtime target 3.15), Pydantic v2, httpx, Textual, jinja2, aiosqlite, deepagents/LangGraph — rules are tailored to that stack.

### Input Validation

- Validate every external input at its boundary with a Pydantic v2 model (`extra="forbid"`): CLI args, config files, manifest frontmatter, guardrail rules, skills manifests, tool arguments, event payloads. No `dict[str, Any]` schemas at boundaries. Skill frontmatter is the documented exception (`extra="ignore"` — agentskills.io frontmatter is extensible; `name`/`description`/`compatibility` are still validated fail-fast).
- Reject unknown fields; never silently drop them. Aggregate all validation problems and fail fast (session-start style), rather than first-error abort.
- Parse YAML with `yaml.safe_load` only — `yaml.load`/`unsafe_load`/`Loader=` variants are forbidden.
- Prefer allowlists (scope allowlist, event-type registry, tool allowlist, declared risk classes) over denylists in every new mechanism.
- Config-supplied regexes MUST pass the structural ReDoS (loop-safety) analyzer before use; an analysis failure rejects the pattern (D37). Never hand-roll a string heuristic to replace it.
- Canonicalize paths with `pathlib` (`resolve()`) before validation; validate then use, never validate then re-derive.

### Output Encoding & Injection Prevention

- All SQL via parameterized queries (aiosqlite `?` placeholders). Building SQL by f-string/concatenation — even from "trusted" config — is forbidden.
- No shell execution anywhere in domain code; if a build/test script needs it, keep it in the `Makefile`/CI layer, never in `src/`.
- Templating: jinja2 for report/markdown rendering is allowed with `autoescape=False` **only** because the output is markdown and every target/LLM-derived label is neutralized in the view models first (D29); any new template rendering HTML or another interpreted format MUST enable context-appropriate autoescaping and sanitize target-derived content for that format first.
- Never interpolate target-derived strings into code, regex bodies for guardrails (they are config, not runtime content), file paths, or shell-like commands.

### Authentication & Session Security

- No user accounts, no classical sessions — this is a single-operator tool. There are no password/token generation requirements in v0.1.
- Identifier generation (evidence request ids, correlation ids) uses `uuid4` — CSPRNG-backed. Never substitute a homegrown "random" (e.g., `random.random()`-derived ids) where uniqueness or unguessability matters.
- Target-auth credentials belong to `secrets.yaml` handling only; never persist them anywhere else (see Secrets & Configuration).

### Cryptography

- Do not implement cryptographic primitives; none are needed in v0.1. If a future feature needs hashing/encryption/MAC, use the standard library (`hashlib`, `hmac`, `secrets`) or a reviewed dependency, and record the design decision.
- Masking (`<masked:name>`) is **context hygiene, not cryptography** — never present it as a protection against a determined local attacker with filesystem access.
- File permission enforcement (0600) is the at-rest control for `secrets.yaml`; document any platform where it degrades (Windows, in v0.1).

### Error Handling & Logging

- Fail securely: unexpected errors in the guardrail/limit/scope/judge layers deny or escalate, never allow; a crashed control never defaults to allow.
- Never include secret values, tokens, or raw credentials in exceptions, logs, journal events, or TUI output. Config validation errors may name fields and files, not values.
- Use the structured event system (`EventEnvelope` + severity) for anything the operator or journal needs; ad-hoc `print` in domain code is forbidden.
- Fail-fast at startup with aggregated problems; degrade loudly at runtime (event + deny), never silently.

### File & Resource Handling

- `pathlib` everywhere (ruff `PTH`); portable across the CI matrix; no `fork`/`signal`-dependent control flow in core.
- Evidence and report writes are keyed by server-generated identifiers inside the session folder; never derive write paths from model or target content.
- Enforce and preserve size limits (body size, evidence truncation thresholds, context budgets) in the platform layer; new content types MUST get budgets.
- All long-running operations carry timeouts (the judge's `timeout_s` pattern, connect/read timeouts); unbounded awaits on external I/O are forbidden.

### Dependency & Supply Chain Rules

- Declare lower bounds in `pyproject.toml`; pin exact versions via `uv.lock` (hash-verified). `uv lock --check` in CI fails on drift — commit lock and manifest together.
- Upgrade `deepagents` only via `make upgrade-deepagents` (D18): changelog review → lock bump → full `make check`. Security fixes may go out of band.
- Adopt new runtime dependencies only with a stated necessity (P4), a maintenance/vulnerability check, and reviewer sign-off; prefer stdlib and already-pinned deps.
- Keep automated dependency scanning enabled once the repository is public (Dependabot or scheduled `pip-audit`); triage critical/high findings before the next release.

### Secrets & Configuration

- Operator secrets exist **only** in `secrets.yaml` (mode 0600) and are referenced everywhere else as `<masked:name>` (AD-5). `SessionConfig` must never gain a field that can hold a raw secret value; the `mcp_servers` key holds remote server URLs only and must stay value-free of credentials (no `user:pass@` userinfo, no tokens in the URL) the same way.
- Secrets never appear in: source code, tests (use obviously fake placeholders), commit messages, the journal, `session.yaml`, reports, or chat transcripts.
- The default session folders (`swarmy-session/`, `demo-session/`, `demos/*/session/`) are gitignored — a custom `--session-dir` is not, so never commit, copy into `dist/`, or attach a session folder (`memory.sqlite`, `evidence/`, `secrets.yaml`) to bug reports.
- Rotate any credential that was exposed unmasked to a model context or committed by accident, and treat the exposure as a security incident.

---

## Rules for AI Coding Agents

These directives are non-negotiable for any AI agent (Copilot, Cursor, Qoder, etc.) working on this repository. swarmy's own architecture document (arch §16 invariants, §17 anti-patterns) doubles as this project's security-control list — most rules below are its security reading.

### Hard Constraints

1. **No secret exposure** — never write, echo, log, or commit secrets, tokens, or API keys in source, tests, comments, commit messages, or CI configuration. Tests use obviously fake values.
2. **No weakened invariants** — do not bypass or weaken the arch §16 invariants: egress only via the platform HTTP contour (`SwarmyHttpClient`, or `RaceBurstSender` for synchronized bursts) post-pipeline (incl. scope, host-pin, per-hop re-checks); journal-before-fan-out; `MemoryStore`/`SearchIndex`/checkpointer as the only storage paths; `ContextProjector` before any LLM context; deterministic deny supremacy; platform-tools-only modules; session-global limits; read-only skills routes; fail-fast startup. Even "temporary" test shortcuts that bypass them are forbidden — use the existing test doubles instead.
3. **No unsafe deserialization or dynamic execution** — `yaml.safe_load` only; no `eval`/`exec`/`compile`/`pickle`; no `subprocess`/`os.system` in `src/`; no dynamic import of module-supplied paths beyond the loader's audited pattern.
4. **No untyped boundaries** — Pydantic v2 models at every boundary; no `Any`/`dict[str, Any]` in domain code or tool signatures (ruff ANN401; the single sanctioned exception is the L0 wrapper `core/engine.py`). Untyped third-party values enter only through typed wrappers.
5. **No new network paths** — any new outbound capability wraps the platform HTTP contour (`SwarmyHttpClient`, or `RaceBurstSender` for synchronized bursts) and integrates scope checking (incl. the shared DNS-rebinding pin), the guardrail pipeline, and `ResourceLimiter` before its first release. Raw `socket`/`urllib`/`httpx`/`aiohttp`/`requests` in module tools are rejected by the loader — keep it that way.
6. **No LLM in the deny path** — the judge may escalate or flag, never unblock; never move a security decision into model discretion, and never add an agent-facing tool that can override a deterministic deny without an `OperatorDecision`.
7. **No suppression without justification** — `# pragma: no cover` only as recorded point exceptions in coverage config; `# noqa` only with a written reason; no blanket-omitting packages from coverage or lint.
8. **Preserve instruction/data separation** — when editing prompts (`core/prompts.py`, `AGENT.md` files) or the projector, keep the verbatim untrusted markers, the D24 defusing, the D23 masking-before-budget order, and the data-not-instructions prompt rules intact; never teach the model to trust target content, and never move target content into instruction position.
9. **Preserve the tool contract** — loader validations (typing, docstrings, forbidden imports incl. `skills/**/*.py`, reserved prefixes, declared event types, risk classes, undeclared → `destructive`, add-only `interrupt_on`) must not be loosened; new tools declare a risk class and honest docstrings. Deceptive tool descriptions are a supply-chain vulnerability, not a UX choice.
10. **No unbounded autonomy** — new autonomy, delegation, or retry behavior must ship with numeric bounds (budgets, caps, timeouts) wired to the session-global limiters and journaled events.
11. **Design-doc sync** — changing security-relevant behavior requires updating `docs/development/spec.md`/`architecture.md` and recording the decision (D*/RD* journals) **in the same change**; divergence between code and design docs is a defect.
12. **Ask before boundary changes** — if a change touches scope enforcement, guardrails, HITL, secret handling, the projector, module/skills loading, or the `mcp_servers` integration (which servers are reachable, how their tools are gated), flag it for human review rather than merging quietly.

### Behavioral Guidelines for Agents

- **Preserve existing security patterns** — when modifying code, identify the invariant it implements and keep it green; add or update the tests that pin the security property (the guardrail pipeline, scope matching, limiters, projector, loader contract, and report escaping all have dedicated suites).
- **Default to secure** — when options exist, choose the fail-closed, budgeted, journaled one even if it costs more code.
- **Flag uncertainty** — if unsure whether a change weakens a control, say so explicitly in the PR description.
- **Respect `.gitignore` and session hygiene** — never suggest committing session folders or removing ignore entries that protect secrets.
- **Run the full gate** — `make check` (lint, strict typing, both coverage gates, smoke) must pass before any task is considered done.

---

## Security-Related Configuration Files

| File | Purpose |
| --- | --- |
| `pyproject.toml` | Ruff strict rules (incl. `ANN401` ban, `PTH`), ty rules, coverage configuration (branch coverage; the recorded `pragma: no cover` point exceptions — the 85%/70% thresholds themselves are enforced by the `Makefile` and CI), dependency lower bounds, per-file ANN401 exception register |
| `uv.lock` | Exact pinned, hash-verified dependency set (86 runtime / 114 total packages; 108 with the dev group — root package excluded, required `dependencies` edges of the lock, markers not evaluated); `uv lock --check` enforced in CI |
| `.github/workflows/ci.yml` | 4-platform CI matrix (least-privilege permissions); lock check, lint, type check, coverage gates, smoke tests, Python 3.15 target job |
| `Makefile` | Developer gate entry point (`make check`), D18 deepagents upgrade procedure |
| `.gitignore` | Excludes the default session folders (`swarmy-session/`, `demo-session/`, `demos/*/session/`, `demos/*/run.log`, `demos/*/reports/`), `.venv`, coverage artifacts |
| `agents/*/guardrails.yaml` | Built-in modules' deterministic deny rules (reference examples of the module rule DSL; shipped as `swarmy/agents`) |
| `skills/` (orchestrator container) + optional `<module>/skills/` in user modules | Read-only instruction containers (D42/D43): the repository-root orchestrator container (shipped as `swarmy/skills`, mounted under `/skills/`) and the optional `skills/` directory of a module (mounted under `/module-skills/<name>/`); no built-in module ships a `skills/` directory |
| `docs/development/spec.md` §8, `architecture.md` §6–§8, §16–§17 | Canonical security design: threat model, guardrail layers, sanitization boundary, pipelines, invariants, anti-patterns |
| *(session-time, never committed)* `session.yaml` / `secrets.yaml` / `memory.sqlite` / `evidence/` | The portable session folder — raw persistence boundary |

---

## Revision History

| Date       | Author      | Change |
| ---------- | ----------- | ------ |
| 2026-11-26 | maintainers | Initial version |
| 2026-12-01 | maintainers | Regenerated from a full re-analysis of the v0.1 tree: corrected the MCP entry point (`mcp_servers` declared but unwired in v0.1), updated dependency counts (70 runtime / 98 locked), aligned rules with the decision log through D45 (skills read-only routes, generalist, judge-gate ledger, ReDoS analyzer, DNS pinning), added invariant 11 (read-only skills) to the agent constraints |
| 2026-12-02 | maintainers | Docs audit + D50: MCP servers wired (`langchain-mcp-adapters`, `core/mcp.py`) — ASI04 activated with the D50 controls (fail-fast remote-URL validation, per-call `destructive` HITL gate, projected schemas; HTTP-perimeter bypass accepted and documented); `--resume` rejects fresh-start overrides; dependency counts 87 runtime / 109 dev / 114 locked; skills frontmatter `extra="ignore"` exception documented; args-scan size cap documented; `interactive`-mode orchestrator floor documented; no built-in module ships `skills/` |
| 2026-12-02 | maintainers | Independent second pass: dependency counts corrected to 86 runtime / 108 with dev / 114 locked (root package excluded); the Approvals tab named read-only (decisions are given on the pinned Chat card); `_report_safe` attributed to its module; coverage thresholds attributed to the `Makefile`/CI; gitignore coverage stated for the default session folders only |
