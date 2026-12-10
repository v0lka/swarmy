# Built-in Modules

## Role

The three shipped reference implementations of the module contract (`agents/crawler`, `agents/xss-detector`, `agents/race-detector`) plus the platform virtual `generalist` — the roster every session starts from, and the templates to copy when writing a new module.

## Key Files

- `agents/crawler/AGENT.md`, `agents/crawler/tools/parsers.py`, `agents/crawler/guardrails.yaml` — the passive recon module.
- `agents/xss-detector/AGENT.md`, `agents/xss-detector/tools/marker.py`, `agents/xss-detector/tools/reflection.py`, `agents/xss-detector/guardrails.yaml` — the reflected/stored-XSS detector.
- `agents/race-detector/AGENT.md`, `agents/race-detector/tools/diff.py` — the race-condition detector (no `guardrails.yaml`).
- `src/swarmy/modules/generalist.py` — the virtual generalist constants and `generalist_manifest`.

## Behavior

### crawler — passive reconnaissance

Manifest (`agents/crawler/AGENT.md`, verbatim frontmatter):

```yaml
---
name: crawler
description: Passive reconnaissance crawler. Maps the target's endpoints, parameters and forms from robots.txt, sitemap.xml and linked pages, and records the endpoint map into shared memory. GET-only, no payload probing.
events:
  - EndpointsDiscovered
  - EndpointUpdated
---
```

- **Tools** (`tools/parsers.py`, all pure-local analysis, all `swarmy_risk_class = passive`): `parse_robots_txt`, `parse_sitemap_xml`, `extract_links`, `extract_forms`. No network tool of its own — it drives the platform `http_get` and records through `memory_upsert_endpoint`.
- **Events**: `EndpointsDiscovered` / `EndpointUpdated` are declared (declarable data-record built-ins) but **emitted by the platform** `memory_upsert_endpoint` wrapper — the system prompt forbids emitting them by hand.
- **Guardrails** (`guardrails.yaml`): one rule, `max-crawl-depth` — `applies_to: ["http_get"]`, condition `url_matches: "^https?://[^/]+(?:/[^/?#]+){6,}"`, `action: block`: the agent-side shallow-crawl politeness is backed by a deterministic deny.
- **Method**: robots.txt → sitemaps → linked pages (≤ 5 path segments) → forms, recording `(host, method, path)` endpoint rows with `query`/`body` parameter locations.

### xss-detector — reflected and stored XSS

Manifest (verbatim frontmatter):

```yaml
---
name: xss-detector
description: Reflected and stored XSS detector. Probes in-scope endpoint parameters with unique inert markers, classifies reflection contexts, verifies with safe (non-executing) payloads and records justified candidates into shared memory. For stored XSS it plants markers via POST, sweeps render pages and verifies persisted reflections independently; also re-verifies candidates and builds attack trees.
events:
  - FindingCandidate
interrupt_on:
  http_post: true
---
```

- **Tools** (all `swarmy_risk_class = passive`, no network, no storage): `make_marker`, `build_probe_url`, `build_form_body`, `plan_payloads` (`tools/marker.py`); `analyze_reflection`, `safe_payload_report` (`tools/reflection.py`). `build_form_body` produces the percent-encoded `application/x-www-form-urlencoded` body for the stored flow's POSTs. The only gated call is the platform `http_post` — the manifest's add-only gate, needed because body-parameter verification and stored-marker/payload planting are network-write calls.
- **Events**: `FindingCandidate` declared; published by the platform `memory_save_finding` wrapper, never emitted by hand.
- **Guardrails** (`guardrails.yaml`), both `applies_to: ["http_get", "http_post"]`, `action: block`, `severity: high`:
  - `no-true-constructions` — `any_param_matches` over SQLi-style TRUE probes (out of the module's mandate, target-state risk);
  - `no-executing-payloads` — `any_param_matches` over script tags, `javascript:` URIs, inline event handlers, `alert`/`eval`, DOM/network access: reflection is proven with inert context-breaking payloads only.
- **Method (reflected)**: mark a parameter with a session-unique token → analyze the reflection context (`html_text`, `inside_tag`, `attribute_value`, `script_code`, `comment`) → verify with `plan_payloads`' safe payloads → record via `memory_save_finding` (`type: "xss"`, evidence refs from the http tools).
- **Method (stored)**: pick a submission endpoint with a `location: body` parameter → plant a session-unique marker via `build_form_body` + the gated `http_post` → record the campaign as a memory fact (`memory_add_fact` with `subject: "endpoint:<submit id>"`, `predicate: "xss-marker-planted"`, `obj` = the marker, `tags: ["xss-stored"]` — the campaign channel every later sweep finds by) → sweep render candidates with `http_get` + `analyze_reflection` (marker in a GET body after the submit means persisted; marker only in the POST response itself is plain reflection, handled by the reflected method) → verify with a safe payload planted through the same channel and checked on the re-swept render with `safe_payload_report` → record via `memory_save_finding` (`type: "stored_xss"`, severity `high`, `endpoint_ref` = the render endpoint, `evidence_refs` = the submit + render requests). A marker that never renders anywhere is not a finding.
- **Re-verification (RD-5)**: repeat the probe independently — for a stored candidate, plant a **fresh marker** through the submit endpoint of its reproduction chain — and settle the outcome with `update_finding_status` (`verified`/`rejected` with a reason; a chain that reproduces only with the originally planted value is not re-verified).
- **Attack-tree consolidation**: verified findings consolidate via three `memory_link_attack_node` calls (precondition → finding → goal); for a stored finding the precondition node is the **persisted** attacker input, not a request parameter.

### race-detector — race conditions

Manifest (verbatim frontmatter):

```yaml
---
name: race-detector
description: >-
  Blackbox race-condition detector. Predicts collision candidates from the
  endpoint map, probes them with sequential baselines and synchronized
  last-byte bursts, differentiates burst responses against the baseline,
  proves findings with minimized reproduction and state-after checks, and
  records only reproduced results with raw evidence.
interrupt_on:
  http_race: true
platform_tools:
  - http_race
---
```

- **Platform tools opt-in**: the manifest declares `platform_tools: [http_race]` — the only opt-in platform tool of v1 — **and** its own gate `interrupt_on: {http_race: true}`: the burst is a verify-class tool gated under every profile, including `yolo` (an opted-in verify/destructive tool must self-gate; see [README.md](README.md)).
- **Tools** (`tools/diff.py`): `diff_group_responses` (async, `swarmy_risk_class = passive`) — differentiates a synchronized burst against its sequential baseline: strips §6.8 untrusted markers from the input envelopes, compares per-index status/body/timing, and reports `{verdict, clues, warnings, timing, technique, n, host, release_jitter_ms, comparisons}`; a clue is *any* divergence, the input to Prove. No `guardrails.yaml` — its risk is bounded by the `http_race` gate, not module rules.
- **Events**: none declared. `RaceBurstExecuted` is platform-only (journaled by the platform for every burst; a module can neither emit nor suppress it).
- **Method**: Predict → Probe → Prove. Candidates pass three filters (server-side persistent state, a security-relevant control, collision potential); the sequential baseline always precedes the burst; `diff_group_responses` names the divergences; proofs minimize the group (probe n = 6, reproduction 2, overrun confirmation up to the engine cap 30). Class playbooks C1 (limit overrun/TOCTOU), C2 (rate-limit/lockout bypass — multi-session groups via per-element `<masked:secret-name>` header references), C3 (multi-endpoint, ≤ 3 delay variants), C4 (single-endpoint misrouting).

### generalist — the platform virtual agent

Not a module: no directory, no `AGENT.md`, no `tools/`, no `guardrails.yaml`. Its manifest and system prompt are code constants in `src/swarmy/modules/generalist.py`, assembled by the loader through the ordinary `SubAgent` pipeline (platform toolset, middleware stack, risk-class gates) — no privilege beyond the platform tools.

- `GENERALIST_NAME = "generalist"` — reserved; a user module with this name is a fail-fast collision, the same AD-4 reasoning as built-ins.
- `GENERALIST_EVENTS = ("FindingCandidate",)` — the only module-level event a general detector produces; verification outcomes are published by the platform `update_finding_status`.
- `GENERALIST_GATED_TOOLS = ("http_post", "http_put", "http_delete")` — add-only operator gates on the state-changing HTTP methods, like the reference XSS detector's POST gate; a gate is declared only when the tool is actually in the platform toolset.
- Always in the roster (loaded even when `include_builtins=False`) — the orchestrator's prescribed fallback when no loaded module's declared specialization covers a task; a specialist is never retasked outside its declared scope.
- Its manifest is built by `generalist_manifest(gated_tools=…)` — the same strict `AgentModuleManifest` validation as a loaded `AGENT.md` (description cap, event declaration), so a defect in the constants surfaces fail-fast at session start.

## Error Handling

- A missing/empty built-in module directory is a load problem attributed to source `"builtins"` (broken installation — reinstall the package), not a silent empty roster.
- A user module colliding with a built-in name (AD-4) or with `generalist` is a single collected problem naming both sides; the whole load then fails with `ModuleLoadError` and nothing is registered.
- Each module's tool-validation, scan and cross-check problems carry the module's source label (`builtin` / `module:<dir>`), aggregated into the one `ModuleLoadError` report rendered at session start.

## Invariants

- The three built-in modules are package data (shipped inside the wheel as `swarmy/agents` via hatch force-include); their absence is a fail-fast installation error.
- Built-in names cannot be overridden by user modules (AD-4); the `generalist` name is reserved by the platform.
- Every built-in module tool is pure local analysis (`passive`, never HITL-gated); all network effects ride the platform HTTP tools or the gated `http_race`.
- Every event the built-ins rely on for recording (`EndpointsDiscovered`, `EndpointUpdated`, `FindingCandidate`) is published by the platform memory wrappers — the prompts forbid emitting them by hand, and `RaceBurstExecuted` is structurally undeclarable.
- The reference modules are the canonical structure to copy: `AGENT.md` + `tools/` (+ `guardrails.yaml` where module rules add value; none where the platform gates already bound the risk).

## Related Specs

- [README.md](README.md) — the loader pipeline these modules pass through, and the manifest field semantics.
- [../http-perimeter/race-burst.md](../http-perimeter/race-burst.md) — the `http_race` primitive behind the race-detector's opt-in.
- [../guardrails/README.md](../guardrails/README.md) — the module-rule DSL the two `guardrails.yaml` files use.
- [../guardrails/hitl.md](../guardrails/hitl.md) — how the manifest `interrupt_on` additions (`http_post`, `http_race`, the generalist gates) become approval interrupts.
- [../memory.md](../memory.md) — the read-model platform tools the built-ins record through.
