# swarmy

Extensible agent system for **authorized** web-application penetration testing.
A swarm of functional subagents under an orchestrator deep-agent explores the
target, finds weaknesses and links them into attack trees; a human operator
observes the session in a Textual TUI and steers it through human-in-the-loop
gates.

Built on the [deepagents](https://github.com/langchain-ai/deepagents) harness
(LangChain + LangGraph). The primary use of this codebase is **writing
specialized subagent modules** (recon, vulnerability detectors, attack-tree
builders) — see `docs/development/architecture.md` for the module contract.

[![The swarmy start screen — a Textual TUI with the New scan / Help / Exit menu](docs/screenshots/wide-140x40-start.svg)](docs/screenshots/wide-140x40-start.svg)

More console screenshots — both layout regimes and every tab — in
[`docs/screenshots/`](docs/screenshots/README.md).

## ⚠️ Legal disclaimer

swarmy is a tool for all kinds of **penetration testers**. You are responsible
for ensuring you have **explicit authorization** to test every target you point
it at. Scanning or attacking systems without permission is illegal. The authors
accept no liability for misuse; there is no authorization gate by design —
responsibility for authorized testing lies with the operator.

## Status

v0.1 implementation, complete against `docs/development/roadmap.md` (all 257
acceptance boxes of milestones M1–M5 and the §15 release checklist are checked:
228 task ACs, 22 milestone-DoD items, 7 release items; the post-v0.1 milestones
M6 — console redesign — and M7 — race detection: the `http_race` synchronized
burst, the `platform_tools` opt-in contract and the built-in `race-detector`
module — are recorded with their verification state).
The design documents are canonical:

| Document                                                               | Role                                            |
| ---------------------------------------------------------------------- | ----------------------------------------------- |
| [`docs/development/spec.md`](docs/development/spec.md)                 | WHAT and WHY — principles, decision log, phases |
| [`docs/development/architecture.md`](docs/development/architecture.md) | HOW — packages, pipelines, invariants           |
| [`docs/development/roadmap.md`](docs/development/roadmap.md)           | WORK PLAN — milestones → phases → atomic tasks  |

The operator-facing guide is [`docs/userguide.md`](docs/userguide.md) (Russian
translation: [`docs/userguide-ru.md`](docs/userguide-ru.md)); the module-author
contract in practice: [`agents/README.md`](agents/README.md) and
[`skills/README.md`](skills/README.md); the demo launchers:
[`scripts/run/README.md`](scripts/run/README.md).

## Install from sources

Requirements: Python `>=3.11,<4.0` (runtime target 3.15), [uv](https://docs.astral.sh/uv/).

```sh
git clone <this repository> swarmy && cd swarmy
uv sync            # creates .venv, installs swarmy (editable) + dev tools
uv run swarmy --version
uv run pytest tests/unit       # fast suite
make check                     # full CI-parity gate (lint, typing, coverage, smoke)
```

A released checkout also builds distributable artifacts (sdist/wheel, into
`dist/`):

```sh
make build
```

Installing from git (no PyPI for v0.1; a future distribution would use
the name `swarmy-cli`):

```sh
uv tool install git+<this repository URL>
```

The developer workflow lives in the `Makefile` (`make help`).

## Quickstart: the demo session

One session = one portable folder (config snapshot, `memory.sqlite`,
`evidence/`, `report.md`). The built-in reference swarm — the `crawler`,
`xss-detector` and `race-detector` modules — reproduces the demo: goal →
endpoints → XSS candidate → operator-approved verification → attack tree.

1. **Write a session config** (`demo.yaml`) pointing at your *authorized*
   target (the example uses a loopback placeholder — replace it with a
   target you are allowed to test):

   ```yaml
   target:
     base_url: "http://127.0.0.1:8080/"   # loopback placeholder — use a target you may test
   scope:
     ip_subnets: ["127.0.0.1/32"]
     ports: [8080]
     schemes: ["http"]
   limits:                     # every key is required once the section is present;
     rate_limit: 5             # omit the section to get these same code defaults
     max_concurrent_requests: 8
     max_body_bytes: 5242880
     max_redirect_depth: 5
     total_request_budget: 5000
     connect_timeout_s: 10
     read_timeout_s: 30
   policies:                 # a non-empty section replaces the built-in defaults wholesale;
                              # these are the defaults plus one EndpointsDiscovered nudge
     - {on: EndpointsDiscovered, action: notify_orchestrator, template: generic}
     - {on: FindingCandidate, action: notify_orchestrator, template: verify_finding}
     - {on: [FindingVerified, FindingRejected], action: notify_orchestrator, template: tree_proposal}
     - {on: GuardrailBlocked, action: notify_orchestrator, template: generic}
     - {on: ScopeChanged, action: notify_orchestrator, template: generic}
     - {on: [AttackTreeUpdated, TaskRequested, TaskCompleted], action: notify_tui, template: generic}
   ```

   Remote MCP servers are optional (D50): `mcp_servers: ["https://mcp.example/mcp"]`
   lists http(s) servers whose tools join the orchestrator as `destructive`-class
   tools gated by every profile (an unreachable server fails the start).

2. **Start the console** (the built-in modules load automatically; add your
   own folders with `--agents-dir`):

   ```sh
   swarmy demo.yaml --session-dir demo-session
   ```

3. **Tell the orchestrator what you want** in the chat panel — or pass the goal
   up front with `--goal-file goal.md` (without the flag, a `goal.md` next to
   the session config is picked up by convention and auto-starts the session):

   ```text
   check the target for reflected XSS
   ```

   The swarm then runs the chain: `crawler` maps `robots.txt`,
   `sitemap.xml` and pages into the endpoint memory (`EndpointsDiscovered`);
   the `EndpointsDiscovered → notify_orchestrator` policy (if configured, as
   in the example) nudges the orchestrator; `xss-detector` probes
   parameters with inert markers, classifies reflections and verifies with
   safe (non-executing) payloads. The detector's POST probes are gated by
   the module's `http_post` manifest gate — approve them on the pinned HITL
   card in the chat column (the Approvals tab is the read-only queue
   overview). Later, the built-in `tree_proposal` policy fires on
   `FindingVerified`.

4. **Watch and steer**: the Activity tab (panel title "Swarm Activity") shows
   the live event feed and the `task()` tree; the Findings tab shows the
   finding cards with evidence links and the Endpoints tab the endpoint map;
   Attack Trees grows
   `precondition --enables--> finding --leads_to--> goal`.

5. **Generate the report**: ask the orchestrator to run `generate_report` —
   a deterministic draft lands in `demo-session/report.md` (first line marks
   it as requiring pentester review; findings sorted by severity; evidence
   file links; attack trees as text + mermaid).

The same scenario is exercised headless by the integration suite:
`tests/integration/scenarios/test_demo_f5.py`.

## Writing a module (tutorial)

A module is a folder — no engine changes are needed to add one.
Drop it into a user module directory (for example `my-agents/`, passed via
`--agents-dir` or the config `agents_dirs`) with this layout:

Skills for the **orchestrator itself** (planning/reporting conventions,
engagement methodology) go into the repository-root [`skills/`](skills/README.md)
container instead: every `<skill-name>/SKILL.md` there is loaded automatically into
the orchestrator context at session start, validated fail-fast and mounted read-only.

```
my-agents/my-detector/
├── AGENT.md          # required: YAML frontmatter + system prompt
├── guardrails.yaml   # optional: declarative block rules
└── tools/            # optional: typed Python tool functions
```

**`AGENT.md` frontmatter** maps onto the L0 `SubAgent` dict. The
`events` list is checked against the event registry at load — declaring an
unknown type fails the session start:

```yaml
---
name: my-detector
description: One sentence the orchestrator uses to pick you for a task().
events:
  - FindingCandidate
---
```

Everything below the frontmatter is the subagent's system prompt — write the
method, the boundaries and which platform tools to use. Optional keys refine
the contract: `interrupt_on` adds HITL gates on specific tools, and
`platform_tools` opts into platform tools beyond the default set — v1: only
`http_race`, the synchronized `verify`-class burst (the built-in
`race-detector` module is the worked example, together with its add-only
`interrupt_on` gate).

**Tools** are plain Python functions in `tools/*.py`. The loader enforces the
contract at load time: full type annotations (no `Any`), a
non-empty docstring per tool (it is the LLM-facing description), no
`socket`/`urllib`/`http.client`/`httpx`/`aiohttp`/`requests`/`subprocess`
imports (nor `os.system`/`os.popen`/raw asyncio streams) — network runs only
through the platform HTTP contour: the `http_get`/`http_post`/`http_put`/
`http_delete` wrappers by default, plus the opt-in `http_race` synchronized
burst for a module that declares it in `platform_tools`. The
risk class is a declarative attribute — declare pure local computations
`passive` and they stay ungated (an undeclared module tool defaults to
`destructive`, i.e. gated under every profile):

```python
from swarmy.guardrails.models import RiskClass


def score_response(body: str, marker: str) -> str:
    """Classify a marker reflection; returns a JSON report for the model.

    Args:
        body: the response body the platform http tools fetched.
        marker: your session-unique marker token.

    Returns:
        JSON object with the reflection context and a verdict.
    """
    return '{"context": "html_text"}'  # real logic here


score_response.swarmy_risk_class = RiskClass.PASSIVE  # risk-class declaration
```

**Guardrails** (`guardrails.yaml`) are deterministic pre-call denies — the
LLM is never in the deny path. Conditions are conjunctions of
`any_param_matches` / `url_matches` / `header_matches` / `body_size_above` /
`tool_in`:

```yaml
rules:
  - id: no-executing-payloads
    applies_to: ["http_get", "http_post"]
    condition:
      any_param_matches: "(?i)(<\\s*script|javascript:|\\bon[a-z]+\\s*=|alert\\s*\\()"
    action: block
    severity: high
    message: Executing payloads are forbidden — verify with inert markers only.
```

**State** flows through the platform tools every subagent receives:
`memory_search`/`memory_get`/`memory_upsert_endpoint`/`memory_save_finding`/
`memory_link_attack_node`/`memory_add_fact`/`memory_add_note`,
`update_finding_status` and `emit_event` (restricted to your declared event
types). Modules never touch the bus, journal or SQLite directly.

**Reference implementations**: read the built-ins for the full idiom —
`agents/crawler/` (parsers, depth guardrail, passive recon
prompt), `agents/xss-detector/` (marker/reflection tools,
TRUE-payload block rules, the `http_post` manifest gate, finding + attack-tree
protocol) and `agents/race-detector/` (the `diff_group_responses` analyzer,
the `platform_tools: [http_race]` opt-in with its add-only `verify` gate —
the only built-in intentionally shipping no `guardrails.yaml`). Their
`AGENT.md` and `tools/` are the canonical
examples this tutorial summarized (`crawler`/`xss-detector` add
`guardrails.yaml`); the loader contract is pinned by
`tests/unit/agents/`.

## License

MIT — see [LICENSE](LICENSE).
