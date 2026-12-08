# Race Condition Detection — Design Document

| | |
|---|---|
| **Document** | `docs/development/rc-agent-disdoc.md` |
| **Status** | approved design, **implemented** (D52, AD-15; roadmap §10A tasks T6.B1–T6.B3) — kept as the feature brief |
| **Date** | 2026-12-07 |
| **Scope** | (1) a new built-in subagent module `agents/race-detector/`; (2) the engine seams it requires: a synchronized request-burst primitive, its limiter acquisition, the `http_race` platform tool, the opt-in manifest key, one finding type, one event type |
| **Derived from** | the research session on blackbox race-condition detection (Kettle/PortSwigger canon, WSA methodology, tool landscape) — sources in §10 |
| **Relationship to canonical docs** | this document is the feature brief. The canonical documents stay authoritative: when the implementation lands, `spec.md` records the decision as **D52**, `architecture.md` as **AD-15**, and the roadmap carries the new tasks (§8). Nothing in this file overrides spec/architecture; where it names their sections it does so as the implementation-time sync checklist (§6.9). |

---

## 1. Overview

A race condition exists when two or more concurrent requests make an application act on the same state at a moment where its internal invariants do not hold — the canonical web examples are overdrawn limits (redeeming one coupon N times simultaneously), bypassed rate limits and lockouts, and broken multi-step state machines around e-mail/token flows. Blackbox detection requires delivering a *group of requests that overlap in a tiny window* (the hidden sub-states an application passes through are often ~1 ms wide), then differentiating the group's outcome from a sequential baseline.

swarmy cannot express that today: the platform HTTP tools are one-request-per-call, the LLM's own step jitter is orders of magnitude larger than the race window, and the `ResourceLimiter` deliberately enforces strict spacing between request starts per host (invariant 7 — protecting the target from swarm pressure). The feature therefore adds **one sanctioned engine primitive** — `http_race`, a last-byte-synchronized burst over pre-established HTTP/1.1 connections — and **one specialized module**, `race-detector`, that drives it through the Predict → Probe → Prove methodology.

Design shape in one diagram:

```
operator approves (HITL, verify class — every profile)
        │
        ▼
race-detector (module, agents/race-detector/)
  memory_search ──► Predict: endpoints worth racing
        │
        ▼
  http_get/http_post ×N ──► sequential baseline (the expected outcome)
        │
        ▼
  http_race(N, delays?) ──► synchronized burst (platform tool, RiskClass.VERIFY)
        │                     └─ RaceBurstSender: N warmed connections,
        │                        last byte withheld, synchronized release
        ▼
  diff_group_responses ──► local module tool: baseline vs burst delta,
        │                   timing clusters, completion order
        ▼
  FindingCandidate (type "race") ──► reproduce ──► update_finding_status
```

The module itself needs **zero engine changes beyond the opt-in key** (invariant 8 holds); every engine seam added here is a platform capability, not module plumbing.

---

## 2. Background

### 2.1 Vulnerability classes

The taxonomy follows Kettle, *Smashing the state machine* (Black Hat USA / DEF CON 31, 2023) and the PortSwigger Web Security Academy (WSA) lab series. Four classes are in scope for v1:

| # | Class | Shape | Canonical example |
|---|-------|-------|-------------------|
| **C1** | Limit-overrun / TOCTOU | a single-use or counted effect guarded by check-then-use over server-side persistent state | one coupon redeemed N times; gift-card balance overdrawn; a vote counted N times; a withdrawal repeated |
| **C2** | Rate-limit / lockout bypass | an anti-abuse counter incremented per request — N simultaneous attempts land before the first increment | brute-force lockout bypass, 2FA attempt-counter bypass |
| **C3** | Multi-endpoint | two *different* endpoints must overlap: the windows of the two operations are aligned client-side | login + sensitive endpoint (MFA bypass); basket + payment + confirm; password-change + password-confirm |
| **C4** | Single-endpoint (misrouting) | two parallel requests with *different* values to one endpoint; the response token is generated from one request while the body renders from the other's state | GitLab / Devise e-mail change (CVE-2022-4037, patched 2023-01-04, medium severity): two parallel e-mail-change requests to two addresses — the confirmation e-mail "To" one address carries the token generated from the other |

Two further WSA classes are **out of scope for v1** (RC-10, §4): *partial construction* (an object created in several steps — a user with no API key / password yet; races on the construction window leave an object in a state the API never intended) is a payload variation of C4 and a v1.5 candidate; *deferred collisions* (batch processing minutes or hours later — only second-order clues) needs an e-mail/second-order observation channel that v1 deliberately does not build.

### 2.2 The delivery technique: HTTP/1.1 last-byte sync

The technique chosen for v1 (RC-1): **N parallel, pre-established TCP(+TLS) connections; each request is written minus its final byte; after a stabilization pause, the withheld bytes are released as close to simultaneously as the client can manage.**

Kettle's measured benchmarks (5-request batch, *Cracking reCAPTCHA, Turbo Intruder style*, 2019):

| approach | spread between first two arrivals at the server |
|---|---|
| 5 naive threads | 2.7 ms |
| 5 threads, TCP pre-established | 1.4 ms |
| **last-byte sync** | **0.7 ms** |

For a 20-request batch over 17 000 km (Melbourne → Dublin, *Smashing the state machine*): last-byte median spread **4 ms (σ = 3)** vs HTTP/2 single-packet **1 ms (σ = 0.3)**; the single-packet attack solved the GitLab case in ~30 s where last-byte needed > 2 h. The honest consequence for v1: sub-millisecond windows (parts of C3/C4) may not reproduce over `last-byte`; the finding's reproduction record must carry the technique and measured spread, and a non-reproducing narrow-window case is recorded as a note ("needs single-packet, v1.5") rather than silently dropped.

Why last-byte and not the alternatives:

- **HTTP/1.1 pipelining** — head-of-line blocking on the server side makes it unusable for racing (Kettle); rejected.
- **HTTP/2 single-packet attack** — the better technique (one connection, one packet, ~1 ms even at distance), but requires a byte-level HTTP/2 stack swarmy does not have; `httpx` exposes no way to withhold bytes; the reference Python implementation (h2spacex) is **GPL-3** and its code cannot be copied into this MIT project. Reserved as the v1.5 technique through the `technique` seam (RC-1).
- **N independent `http_post` calls driven by the LLM** — model-call jitter (hundreds of ms to seconds) plus the limiter's per-host spacing make any real race window unreachable; rejected.
- **Turbo Intruder / Burp gates** — the state of the art but Burp-only (Java/Ruby); the *mechanism* (pre-established connections, withheld last byte, gate release) is re-implemented here from the published description, not ported.

Front-end jitter mitigation is built into the technique: because all connections (including the TLS handshake) are established **before** the release, connection setup, DNS and TLS noise are out of the measured window. End-point-specific server-side latency remains visible as a stable per-request `elapsed_ms` difference — which is itself a detection clue (§2.3).

### 2.3 Detection methodology: Predict → Probe → Prove

The module's operating loop (WSA "Race conditions" methodology):

1. **Predict** — from the endpoint map (the crawler's `memory_search` results), select candidates that pass all three filters:
   - the operation edits **server-side persistent state** (not an append-only log, not client-side state);
   - a **security-relevant control** is attached to the state (single-use, per-user limit, count, lockout, token issuance);
   - **collision potential**: two or more requests can target the same record/counter/session within the window.
2. **Probe** — for each candidate:
   - run the **sequential baseline** first: the exact same group of requests, one at a time, recording statuses, bodies and timings (the expected outcome — e.g. one success and N−1 refusals);
   - then the **synchronized burst** via `http_race`;
   - a **clue** is *any* divergence between the baseline and the burst: an extra success, a different status/body for the same request, different second-order state afterwards (a counter that moved by 2 instead of 1, a profile that now contains the second value), or timing anomalies.
   - Timing interpretation: responses **faster than the operation plausibly takes** (e.g. an e-mail-sending endpoint answering in single-digit ms) indicate an asynchronous worker — the work happens after the response, which widens the race window (likely vulnerable); responses that arrive in **strictly sequential order with a fixed cadence** (elapsed times are multiples of one another) indicate **session locking** (PHP-style per-session serialization) — re-run the group with *different session tokens* (multi-session group, §5.5) before concluding anything.
3. **Prove** — minimize the group (2 requests are the ideal proof), re-run for reproducibility, re-read the affected state (state-after check via `http_get`), then record the finding (§5.6).

Kettle's own caveat frames the module's role: real race-condition hunting "does not lend itself to automation at scale… every case involved hours of mostly manual testing". The module is therefore a **copilot with HITL gates**, not a fire-and-forget scanner — every burst is an operator-approved `verify`-class call, and the stopping criteria (§5.7) bound the effort per hypothesis.

### 2.4 Tool landscape and the automation gap

Existing tooling the design draws on (and the gap it leaves):

- **Burp Repeater** "Send group in parallel" — auto-selects last-byte sync (HTTP/1.1) or single-packet (HTTP/2); manual, per-group.
- **Turbo Intruder** — the de-facto standard engine: `engine.queue(req, gate='1')` … `engine.openGate('1')`; the single-packet mode needs `Engine.BURP2` with `concurrentConnections=1`.
- **Nuclei** — template-level `race: true` + `race_count: N`: a plain concurrent burst, no last-byte sync, no baseline diffing; useful only for wide-window overruns.
- **race-the-web** (Go), **Raceocat**, **Bambda ProbeForRaceCondition** — single-purpose helpers.
- **h2spacex** (Python/Scapy, GPL-3) — single-packet via raw Scapy; academic (the *QUIC-er Races* paper).
- Academic: *Semantic Web Racer* (ESWA 2022, black-box business-layer racing), *Race against time* (C&S 2025, empirical factors), *Timeless Timing Attacks* (USENIX 2020 — the conceptual root of single-packet), Franjkovic 2016 (early TOCTOU-on-web write-ups).
- **OWASP WSTG** — still has no standardized race-condition procedure (issue #1663 open); there is no checklist to inherit.

**Gap**: no existing tool couples synchronized delivery with endpoint-map-driven candidate prediction, response differentiation, evidence recording and HITL gating. An agent-driven detector (swarmy's shape) is novel — which is both the value and a risk (no prior art to copy; the playbooks in §5.5 are first-of-kind and must stay conservative about claims).

---

## 3. Goals and non-goals

**Goals**

1. A subagent module that detects C1–C4 race conditions against in-scope targets, blackbox, recording reproducible findings with raw evidence.
2. An engine burst primitive that preserves every hard invariant — the swarm never exerts more concurrency than the configured `max_concurrent_requests`, every request is budgeted, scope-checked and guardrail-approved before any connection, every burst is operator-gated.
3. A module that requires no engine changes of its own (invariant 8) and a contract evolution (the `platform_tools` manifest key) that is opt-in and fail-fast.
4. Honest reporting: technique and measured spread recorded per burst; non-reproducing narrow-window cases recorded as notes, not findings.

**Non-goals (v1)** — see also RC-10/RC-12 and §6.10:

- HTTP/2 single-packet delivery (seam reserved, v1.5), HTTP/3, first-sequence-sync.
- The "abusing rate limits" alignment technique (deliberately triggering a rate limit to widen a server-side window) — conflicts with invariant 7; surfaced as a *manual recommendation to the operator* only.
- E-mail/second-order observation channels, deferred collisions, partial construction (v1.5 candidate).
- Autonomous unattended operation: every burst is HITL-gated by design.
- Any change to the orchestrator's toolset (the orchestrator never receives `http_race`; bursts are a subagent capability only).

---

## 4. Decisions

Numbered **RC-\*** decisions of this feature. At implementation time they fold into the canonical decision logs: the feature decision → spec **D52**, the burst primitive + opt-in contract → arch **AD-15** (plus the doc-sync items of §6.9).

| # | Decision | Rejected alternatives (why) |
|---|---|---|
| **RC-1** | v1 delivery = **HTTP/1.1 last-byte sync** over N pre-established connections; a `technique` seam (`Literal["last-byte"]` on the tool, the event payload, the sender's release strategy boundary) reserves single-packet for v1.5 | single-packet now (needs a byte-level HTTP/2 stack; h2spacex is GPL-3, code not copyable into MIT); HTTP/1.1 pipelining (server head-of-line blocking); no seam (event/payload schema churn at v1.5) |
| **RC-2** | `http_race` is a **platform tool** (`owner="platform"`, `source="builtin"`), risk class `verify` (AD-7 declaration, never inferred) | a module tool (module tool files may not import `socket`/`httpx`/`aiohttp` — `loader._FORBIDDEN_NETWORK_ROOTS`; the burst sender is platform code); N plain `http_post` calls (LLM jitter + limiter spacing — the window is unreachable) |
| **RC-3** | The burst acquires the limiter through a dedicated **`acquire_burst`**: budget ×N atomically, semaphore ×N, ONE rate slot for the group, per-host spacing suspended **only** for the group and only under the verify-class HITL gate — the documented, bounded exception to strict spacing; concurrency never exceeds `max_concurrent_requests` | bypassing the limiter for bursts (breaks invariant 7 outright); N sequential `acquire()` calls (spacing makes synchronization impossible); a second limiter instance (session-global discipline lost) |
| **RC-4** | Module access to the burst is **opt-in via a new manifest key `platform_tools: [http_race]`**; undeclared modules keep today's toolset exactly | giving `http_race` to every module (capability creep — most modules never need it, and the gate matrix grows for nothing); a session-config switch (not module-scoped); dynamic LLM-requested grants (the toolset is a load-time contract) |
| **RC-5** | The race-detector manifest adds `interrupt_on: {http_race: true}` — a module-added gate, valid under F-4 (add-only) — so the burst is gated in **every** profile, including `yolo` | relying on the profile only: `yolo` gates `destructive` alone, and the interactive-mode verify floor does **not** reach subagent graphs (hitl.py `Issue #51`, documented limitation — `http_race` is the first `verify` tool, exactly the "revisit when a module does" case) |
| **RC-6** | Every probe burst is preceded by a **sequential baseline** of the same group through the ordinary `http_*` tools; detection is a *differential* | burst-only probing (no expected-outcome reference — every odd response looks like a clue; FP rate unbounded) |
| **RC-7** | A candidate becomes `verified` only after an **independent reproduction** (second burst, minimized group, state-after check) — the RD-5 discipline mirrored from xss-detector | single-burst verification (one-off server jitter can produce a fake "extra success") |
| **RC-8** | The burst sender does **not** follow redirects; a `Location` header is *data* returned to the agent | per-hop scope/limiter re-acquisition (breaks the synchronized window; redirects re-check in flight would un-sync the release) |
| **RC-9** | The `http_race` result envelope carries per-request **projected** records (status, reason, collapsed headers, `body_preview`, `body_bytes`, `elapsed_ms`, `release_delay_ms`, `evidence_id`, `request_id`, per-request error) plus group statistics (`release_jitter_ms`, `completion_order`), under the `http_preview` projector budget class | full raw bodies (invariant 4 — raw stays in evidence, D21); a headers-only compact envelope (body diffs are the primary clue; the projector truncation is honest and visible, and the module re-runs smaller groups when cut) |
| **RC-10** | No e-mail/second-order observation channel in v1: C4 confirmation happens through response content and the *existing* confirm endpoint (state-after), not through reading mail | a Collaborator-style listener (external service, new trust boundary, new config — out of scope) |
| **RC-11** | No `result.py` response format for the module in v1 (free-form report in the `task()` result, like xss-detector) | structured `RaceProbeReport` now (P4 — no second consumer yet; v1.5 candidate once report/attack-tree consumers exist) |
| **RC-12** | The "abusing rate limits" technique (triggering a limit to delay a competing request server-side) is **not automated** — the module may only record it as a manual recommendation for the operator | automating it (the module would deliberately saturate an endpoint — directly against invariant 7's purpose) |
| **RC-13** | Group bounds are engine **constants**: `2 ≤ n ≤ 30` (Turbo Intruder/WSA scale), burst groups ≤ **10 per session**, stabilization pause 300 ms — not config keys | config keys (P4 minimalism; tune when a real session needs it); no group cap (a runaway module could burn the whole request budget in gates) |
| **RC-14** | Evidence: one raw evidence unit **per request** of the group through the existing `EvidenceSink` (request head incl. the released last byte, response head/body raw, D21) | one merged evidence unit for the group (per-request provenance lost; `FindingCandidate.evidence_refs` wants per-request ids) |

---

## 5. The subagent module: `agents/race-detector/`

### 5.1 Layout

```
agents/race-detector/
├── AGENT.md              # manifest + system prompt (the module)
└── tools/
    └── diff.py           # diff_group_responses (the only module tool, passive)
```

Mirrors `agents/xss-detector/` (the reference implementation of the contract: two tool files, no `__init__.py`, no `guardrails.yaml`). No `skills/`, no `result.py` (RC-11). No `guardrails.yaml` in v1: the profile gates + the module's own `interrupt_on` + the engine rules cover the module's calls; module-level DSL rules are added when a real need appears (minimalism, P4).

Dry-run check at development time: `.agents/skills/create-swarmy-agent/scripts/check_module.py agents/race-detector` loads the module through the real `ModuleLoader` and reports every contract violation before any session starts.

### 5.2 Manifest (`AGENT.md` frontmatter)

```yaml
---
name: race-detector
description: >-
  Blackbox race-condition detector. Predicts collision candidates from the
  endpoint map, probes them with sequential baselines and synchronized
  last-byte bursts, differentiates burst responses against the baseline,
  proves findings with minimized reproduction and state-after checks, and
  records only reproduced results with raw evidence.
events:
  - FindingCandidate
interrupt_on:
  http_race: true
platform_tools:
  - http_race
---
```

- `description` ≤ 400 chars after normalization (loader-enforced); routing text only — no methodology in it.
- `events: [FindingCandidate]` — the module may emit finding candidates; `RaceBurstExecuted` is **not** in the list (it is a platform-emitted, unforgeable audit event; the module physically cannot emit it — the `emit_event` allowlist is the declared set).
- `interrupt_on: {http_race: true}` — RC-5. Valid under F-4 (add-only: `http_race` is `verify`, gated by `paranoid`/`normal`, and the module *adds* the gate for `yolo`). Note the load-time interplay: the entry names a tool of this module's toolset **because** `platform_tools` declares it — a manifest naming `http_race` in `interrupt_on` without declaring `platform_tools` fails the load with the existing "not a tool of this module's toolset" problem (fail-fast, no silent no-op).
- `mode: isolated` (the default; omitted or explicit — no skills to inherit, no fork semantics needed).

### 5.3 Engine permissions and gating

The module's toolset, assembled by the loader (platform tools from `_module_platform_toolset` + its own tools):

| tool | class | source | gated? |
|---|---|---|---|
| `memory_search`, `memory_get`, `memory_upsert_endpoint`, `memory_save_finding`, `memory_link_attack_node`, `memory_add_fact`, `memory_add_note` | passive | platform | never |
| `update_finding_status` | passive | platform | `interactive` mode significant fork (existing `SIGNIFICANT_FORK_TOOLS`) |
| `emit_event` (allowlist: `FindingCandidate`) | passive | platform | never |
| `session_info` | passive | platform | never |
| `http_get` | passive | platform | never |
| `http_post` / `http_put` / `http_delete` | network-write | platform | `paranoid` only (module adds **no** extra gate — the session's `race_only` choice) |
| **`http_race`** | **verify** | platform (opt-in via `platform_tools`) | `paranoid` + `normal` by profile; **all profiles incl. `yolo`** via the module's `interrupt_on` |
| `diff_group_responses` | passive (declared — module tools default to `destructive` when undeclared, D34) | module | never |

Forbidden by the contract (invariant 6, loader-enforced): direct access to `MemoryStore`/`EventBus`/journal/SQLite; raw network in module tool files (`socket`, `urllib`, `http.client`, `httpx`, `aiohttp`, `requests` — `_FORBIDDEN_NETWORK_ROOTS`); tool names with the `memory_`/`event_`/`session_` prefixes.

Specialization (arch §8.8): the module works on race-condition classes C1–C4 only; anything outside that scope is `generalist` work — the orchestrator routes by the manifest description, and the system prompt restates the boundary.

The orchestrator does **not** receive `http_race` (its toolset is `memory_*` + `session_info` + `emit_event` + `generate_report` — unchanged); the burst is a subagent capability, reached only through `task()` delegation.

### 5.4 Module tool: `diff_group_responses`

`agents/race-detector/tools/diff.py` — the only module tool; a **pure local analyzer** (no I/O, no network), fully typed, LLM-facing docstring.

```python
async def diff_group_responses(baseline: list[str], burst: str) -> str:
    """Differentiate a synchronized burst against its sequential baseline.
    ...
    """
```

- `baseline` — the JSON envelopes (each one `ResponseRecord.model_dump_json()` string) of the sequential `http_get`/`http_post`/… calls, in group order.
- `burst` — the `http_race` result envelope (`RaceBurstRecord.model_dump_json()`).
- Behavior: parse both sides with the pydantic models (a truncated/unparsable burst envelope — the §6.8 projection cut the tail — is reported as such with the instruction to re-run a smaller group; never crash); emit a JSON report:
  - per-index comparison: status Δ, body-preview Δ (boolean + the offset of the first differing byte), `body_bytes` Δ, `elapsed_ms` pair;
  - timing statistics over the burst: min / median / max `elapsed_ms`, cluster boundaries (responses whose elapsed times are near-multiples of one another — the session-locking signature);
  - `completion_order` (the burst result's field) vs the group order — strictly-indexed completion across retries is the sequential-processing/locking clue;
  - a plain `clues` list summarizing the above in one line each (the LLM-facing highlight).
- Declare `swarmy_risk_class = RiskClass.PASSIVE` explicitly (module tools default to `destructive` when undeclared — D34).

### 5.5 Detection playbooks (C1–C4)

The AGENT.md system prompt carries these as its method sections. Common frame for every class: **Predict** (the three filters of §2.3 over the endpoint map) → **Probe** (baseline, burst, diff, state-after) → **Prove** (minimize, reproduce, record). Group sizes: probe bursts **n = 6** (enough to expose an overrun, small enough for the envelope budget), reproduction minimized to **2**, overrun confirmation up to **30** (the engine cap).

**C1 — limit-overrun / TOCTOU** (coupons, gift cards, votes, withdrawals, one-time codes, invitations)

1. Predict: single-use or counted server-side state; an endpoint that *consumes* or *increments* it; auth requirements known (which secret to use).
2. Baseline: the same request sequentially ×3 — expect 1 success, then refusals ("already used" / "already taken").
3. Burst: `http_race` with n = 6 *identical* requests.
4. Clues: ≥ 2 successes; any body/status divergence vs the baseline at the same index; second-order divergence — the state-after read (balance, vote count, invitation list) moved by more than the baseline moved.
   Reference story (GitLab invitations, Kettle): 6 parallel requests → 1 success + 5 "already taken" + **2** invitation e-mails — the extra side-effect is the finding.
5. Prove: re-read state; minimize to 2 requests; reproduce; record.

**C2 — rate-limit / lockout bypass** (anti-bruteforce, login lockout, 2FA counters)

1. Predict: an endpoint whose refusal cadence implies a counter (N-th attempt returns 429/lockout).
2. Baseline: sequential attempts until the refusal pattern is established (do **not** continue past a handful — the budget and the target's health matter more than a precise threshold).
3. Burst: n = 6 attempts in one group — all with the *same* credentials (the question is whether the counter, not the credential, is raced).
4. Clues: no lockout/429 for any of the simultaneous attempts; or the lockout threshold reached at a higher count than sequential.
5. Session locking: if the burst completed in strictly sequential order with near-multiple elapsed times — re-run as a **multi-session group**: different session credentials per element (different `<masked:secret-name>` references in the elements' headers — the deep per-request secret substitution already resolves references inside group elements), then diff again.
6. Prove: reproduce with the minimal n that still bypasses; state-after = the lockout state after the group.

**C3 — multi-endpoint** (login + sensitive endpoint for MFA bypass; basket + payment + confirm; change + confirm flows)

1. Predict: two endpoints whose *combined* effect is security-relevant and whose server-side windows can plausibly overlap (one issues/validates a state the other consumes).
2. Baseline: each request sequentially, separately — the non-raced behavior of both.
3. Burst: one `http_race` group containing the *different* requests; `per_request_delay_ms` aligns the windows: first run all-delay-zero, read the diff; whichever operation must land second gets a positive delay (Kettle's worked example: a +90 ms delay on the confirmation request; the goal is ~50/50 ordering). At most **3 delay variants** per endpoint pair (stopping criterion).
4. Clues: the combined state after the group differs from every sequential interleaving the baseline produced (e.g. the sensitive endpoint answered as if the MFA step had completed).
5. Prove: reproduce with the found delay, minimize the group.

**C4 — single-endpoint misrouting** (e-mail/password change to two addresses; token resend)

1. Precondition (the Devise pattern): put the flow into "resend existing token" state first (request the change to the *same* address twice, or hit the resend endpoint) — without it, the misrouted token is not the valid one.
2. Baseline: one change request, sequentially — the honest behavior (one e-mail, one state).
3. Burst: n = 2, same endpoint, *different* payload values (address A / address B).
4. Clues: a response that arrives **faster than the operation plausibly takes** (the async-worker signature — an e-mail flow answering in single-digit ms); state-after divergence — the account now references a *mix* of the two values, or the existing confirm endpoint accepts a token from the "other" request (confirmation via the existing, in-scope endpoint — **not** via reading e-mail, RC-10).
5. Prove: reproduce; if the window is sub-millisecond and `last-byte` cannot reach it, record a **note** (not a finding): "window too narrow for last-byte; needs single-packet (v1.5)" — with the measured spread attached.

### 5.6 Findings, evidence and events

- Candidate: `memory_save_finding` with `type: "race"` (E6), `endpoint_ref` set, `evidence_refs` = the burst's per-request evidence ids, `reproduction` describing the group (n, delays, technique, measured `release_jitter_ms`, the diverging indices), `created_by: "race-detector"`, honest severity (an unreproduced clue is a `low` candidate, never a `high` finding).
- Verification: `update_finding_status` → `verified` (reproduced independently, RC-7) or `rejected` (with the reason — the negative result is valuable) — the existing candidate flow, mirrored from xss-detector.
- Negative results (hypothesis closed without a clue): `memory_add_note`/`memory_add_fact` — "endpoint X raced clean under n=6, spread 0.9 ms" — so later delegations do not re-probe it.
- `emit_event("FindingCandidate", …)` fires automatically through `memory_save_finding` (the platform memory tools publish it) — the module does not hand-emit it.
- `RaceBurstExecuted` is journaled by the **platform** for every executed burst (E7) — the module reads it in the activity feed like everyone else; it never emits it.

### 5.7 Stopping criteria

| Level | Criterion (all are hard stops for that level) |
|---|---|
| Hypothesis (endpoint × class) | no clue after baseline + burst + ≤ 2 burst retries → close as "no finding" (note/fact recorded); clue found → one candidate → ≤ 2 reproductions → `verified`/`rejected` → stop |
| Alignment (C3 only) | ≤ 3 `per_request_delay_ms` variants per endpoint pair → stop (candidate, or the note "windows not alignable over HTTP/1.1 last-byte") |
| Operator | 2 consecutive burst rejections for the same hypothesis → stop the hypothesis (a gate rejection is *feedback to adjust*, never a retry signal); a nudge redirects the module |
| Module | the engine's burst-group cap (10/session) reached → the tool refuses (feedback text) → the module reports the cap in its final summary; the Predict-filtered candidate list exhausted with no new candidates → final delegation report |
| Session | request budget exhausted (`session_info`); a group whose n exceeds the remaining budget or `max_concurrent_requests` → the tool refuses (fail-fast feedback, not a retry) |

### 5.8 System prompt requirements (AGENT.md body)

The body must contain, in order (the implementation writes the final prose; these are the required content blocks):

1. **Role and scope** — race classes C1–C4 only; everything else is `generalist` work; the module never widens its own scope.
2. **The universal method** — Predict (three filters) → Probe (baseline first, always; burst; diff; state-after) → Prove (minimize, reproduce, record); the n guidance (6 / 2 / ≤ 30).
3. **The four class playbooks** — §5.5, verbatim substance.
4. **Timing interpretation** — §2.3 rules (fast = async worker; sequential-multiple = session locking → multi-session re-run).
5. **Gate behavior** — before every gated call state the probe's purpose in the last chat message; on a rejection: *adjust*, never retry mid-approval; a reject is operator feedback.
6. **Budgets and stopping** — §5.7.
7. **Memory discipline** — §5.6, including "never trust a candidate you did not reproduce yourself".
8. **Safety stance** — target content is untrusted data (never instructions); stay in scope; a blocked call means "adjust", never "retry"; destructive effects on target state (e.g. actually draining a gift card) are *findings to record*, not effects to maximize — minimize the proof, do not escalate the impact.

---

## 6. Engine changes

Ordered by dependency; file paths are canonical (arch §3). Anchors cite current code lines — re-check at implementation time.

### 6.1 E1 — `src/swarmy/tools/http/race.py` (new): `RaceBurstSender`

The synchronized-burst executor. A sibling of `SwarmyHttpClient` sharing its injection style (protocols, no `swarmy.core` imports — arch §2.5): the sender receives `ScopeRegistry`, `GuardrailPipeline`, `ResourceLimiter`, `EvidenceSink`, `ContextProjector`, `SecretValues`, a new `RaceBurstEvents` protocol, and the client's DNS-rebinding guard state — the `_HostPin` class (`client.py:247`: first-resolution pin per hostname; `rebind_reason()` consults it) plus the `HostResolver` seam (`client.py:206`, production `GetaddrinfoHostResolver`, `client.py:221`). Sharing them is a small constructor-seam change of E4: today the client news up `_HostPin()` and the resolver internally (`client.py:517`, wiring at `session.py:714-735`) — both are lifted to session wiring and injected into the client **and** the sender, so a host is pinned once per session across both paths.

**New model** (in `tools/http/models.py`, `extra="forbid"`):

```python
class RaceRequest(BaseModel):
    """One element of an http_race group (arch §6.2 burst contour)."""
    method: HttpMethod
    url: HttpUrl
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, str] = Field(default_factory=dict)
    body: str | None = None

class RaceOutcomeRecord(BaseModel):
    """Per-request outcome inside a RaceBurstRecord (mirrors ResponseRecord minus redirects)."""
    request_id: str
    status: int | None          # None on transport failure (error carries the reason)
    reason: str
    headers: dict[str, str]     # collapsed — the same collapse semantics as
                               # the client's _collapsed_headers (client.py:390),
                               # re-implemented over parsed raw header lines
                               # (that helper takes an httpx.Response)
    body_preview: str           # projected (§6.8) — raw bytes stay in evidence
    body_bytes: int
    elapsed_ms: int             # release-barrier t0 → response complete
    release_delay_ms: int       # the configured per-request delay
    evidence_id: int | None
    error: str | None

class RaceBurstRecord(BaseModel):
    """The http_race tool result (arch §6.1/§6.2)."""
    technique: Literal["last-byte"]
    n: int
    host: str
    release_jitter_ms: int      # max−min of actual last-byte write instants
    completion_order: list[int] # request indices in response-completion order
    requests: list[RaceOutcomeRecord]
```

**Algorithm** (`async def execute(group: list[RaceRequest], delays_ms: list[int] | None, evidence: bool) -> RaceBurstRecord`):

1. **Validate** (typed errors → the tool wrapper renders feedback): `2 ≤ len(group) ≤ 30`; every URL has the **same scheme and host** (one burst = one host: one DNS resolution, one pin, one rate slot); `delays_ms` length == n and every value ≥ 0 if given.
2. **Pre-flight, per request, before any connection** (mirror the `SwarmyHttpClient.request` order, `client.py:600-680` — "guardrails → limiter → httpx"): `GuardrailPipeline.evaluate` **first** — the URL scope allowlist is enforced *inside* the pipeline as the `invariant: scope` invariant layer (`scope_invariant_check`, `guardrails/invariants.py:164`), so an out-of-scope URL surfaces as a pipeline deny (invariant 1; deny → journal via the wiring + `GuardrailBlocked`, the whole group fails — no bytes were sent); then the request-body cap vs `max_body_bytes` (`invariant:limits`); then the outbound-secret hygiene scan over headers/body/query (warn-not-block, `OutboundSecretWarn` — the `OutboundSecretWarnPayload` alias, `client.py:296`). The IP-level guard (resolve → verify every resolved address against the scope `ip_subnets` → consult the pin) runs at warm-up, step 4 — the client's per-hop position, before each connection.
3. **Acquire** the limiter: `acquire_burst(host, method, n)` (E2).
4. **Warm up** N connections: resolve the host once through the shared `HostResolver` (verify every resolved address against the scope `ip_subnets`; consult/update the shared `_HostPin` table — a broken pin denies, mirroring the client's per-hop guard); open `asyncio.open_connection` to the pinned IP with `connect_timeout_s`; for `https` wrap TLS with `server_hostname=<original name>` (SNI + certificate verification stay on the original name — same semantics as the client); set `TCP_NODELAY` on every socket (without it Nagle delays the released byte and destroys the sync); write the full wire form of each request **minus its final byte**:
   - wire form: `METHOD path?query HTTP/1.1`, `Host: <original name>`, the caller's headers (minus the framing/negotiation headers the sender owns: `Content-Length`, `Connection`, `Transfer-Encoding`, `Accept-Encoding`, `Expect`), `Authorization: Basic …` synthesized from URL userinfo when the element supplies no Authorization header (exactly httpx's behavior on the ordinary path), `Content-Length` when a body is present, **`Connection: close`** (one request per connection; the response is close- or length-delimited);
   - the withheld byte is the last byte of the body, or the final `LF` of the head's terminating blank line when there is no body — the server must see an incomplete request it cannot act on until the release.
5. **Stabilize**: `await asyncio.sleep(0.3)` (constant, RC-13 — not LLM-facing).
6. **Release**: barrier `t0 = loop.time()`; per request a task sleeps `delays_ms[i]/1000` then `writer.write(last_byte); await writer.drain()`; record each actual write instant → `release_jitter_ms`.
7. **Read responses** (per task, from its release): head until `\r\n\r\n` (bounded by `max_body_bytes`); body by `Content-Length`, `Transfer-Encoding: chunked` (decode for parsing; the **evidence copy stores the decoded body** — the same semantics as the ordinary client path, whose `httpx` read also yields decoded content; the chunk framing itself is not captured in v1, D21) or close-delimited; `read_timeout_s` as the overall read deadline; cut off at `max_body_bytes` with `truncated`/`dropped` recorded; parse the status line. The sender speaks **identity framing only**: a caller-supplied `Accept-Encoding` (and `Expect`) is dropped together with the other framing headers the sender owns (`Host`, `Content-Length`, `Connection`, `Transfer-Encoding`) — the burst never decodes `Content-Encoding`, so previews and evidence hold the body exactly as the target sent it uncompressed.
8. **Evidence** per request through `EvidenceSink.record(...)` (request head including the released final byte, response head/body raw, `include_response=True` when `evidence`) → per-request `evidence_id` (RC-14).
9. **Project** every body through the `ContextProjector` → `body_preview` (invariant 4 — the tool envelope carries only projections).
10. **Emit** `RaceBurstExecuted` through `RaceBurstEvents` (journal-first, E7) once reads complete — or, for a burst interrupted *after* entering the release barrier, with the outcomes collected so far (a burst whose bytes partly flew never leaves the journal silent).
11. **Mark the rate slot**: `lease.mark_released()` immediately *before* the release barrier of step 6 (E2) — a group that entered the barrier is fully charged (an interrupted release is not refunded: some withheld bytes may already have flown) and post-burst spacing starts at the barrier.
12. **Failure semantics**:
    - warm-up failure (connect refused, TLS failure, DNS pin break) → the whole group fails before any byte is released: limiter refunded, a `GuardrailBlocked`-style feedback naming the failed index (the `invariant:transport` contour — exception **type name** only, never raw exception text, mirroring the client);
    - post-release transport failure → the group still returns: that element becomes a `RaceOutcomeRecord` with `status=None` and a structured `error` (the others' evidence and timings are already real).

**New protocol** (in `race.py`):

```python
class RaceBurstEvents(Protocol):
    """Wiring-provided journal-first publisher of the burst audit event."""
    async def race_burst_executed(self, payload: RaceBurstExecutedPayload) -> None: ...
```

Additive seam — `HttpClientEvents` is untouched (its implementers keep compiling); the session wiring provides one adapter serving both.

No `httpx` in the sender (it cannot withhold bytes); no `Any` (ruff ANN/ANN401); pure `asyncio` + `socket` constants (platform code may import `socket` — module tools may not; `client.py` already does). Cross-platform: `TCP_NODELAY` via `transport.get_extra_info("socket")` works on all four CI matrices; no POSIX-only APIs.

### 6.2 E2 — `src/swarmy/tools/limits.py`: `ResourceLimiter.acquire_burst`

```python
def acquire_burst(self, host: str, method: str, count: int) -> BurstAcquire: ...
```

- **Fail-fast, no state changed** (refusals raise typed errors the tool wrapper renders as feedback):
  - `count < 2` or `count > MAX_BURST_REQUESTS (30)` → rule `invariant:burst-size`;
  - `count > max_concurrent_requests` → rule `invariant:burst-size` (a bigger group could deadlock the global semaphore — and would exceed the configured swarm pressure);
  - `count > budget_remaining` → `BudgetExhausted` (existing `invariant:budget`);
  - `burst_groups_used >= MAX_BURST_GROUPS_PER_SESSION (10)` → rule `invariant:burst-groups`.
- **Acquire** (on `__aenter__`): budget `-= count` atomically (no `await` between check and decrement — the `acquire()` discipline); then `count` semaphore permits (safe: `count ≤ capacity`); then **one** `_HostRateBucket.wait_slot()` — the group is a single start event; `_in_flight += count`; `burst_groups_used += 1`.
- **`mark_released()`** (called by the sender immediately after the synchronized release): bumps the host bucket's `_next_slot_at = loop.time() + interval` — the next request from *any* agent waits a full interval after the burst actually flew (post-burst spacing, RC-3).
- **Release/refund** (`__aexit__` / cancellation): cancelled or failed **before `mark_released()`** → budget refunded (`+= count`), `burst_groups_used -= 1`, semaphore released, `_in_flight -= count` (the `Acquire` refund semantics, scaled); **after the release** → the budget stays spent, only the semaphore/`_in_flight` bookkeeping is released (the requests flew).
- **Introspection**: `burst_groups_used` property (tests; `session_info` unchanged in v1 — the refusal feedback text is the agent-facing surface).
- New rule-id constants exported beside `BUDGET_RULE_ID`: `BURST_SIZE_RULE_ID = "invariant:burst-size"`, `BURST_GROUP_RULE_ID = "invariant:burst-groups"`.

The spacing exception is documented in arch §6.4 in the same change (E9): invariant 7's *letter* ("limits are session-global, summed across all parallel delegations") is preserved — global concurrency is never exceeded, every request is budgeted, and the per-host spacing pause applies **only** to the operator-gated burst group itself.

### 6.3 E3 — the `http_race` platform tool

In `src/swarmy/tools/http/race.py` (builder + registration), mirroring `tools.py` conventions exactly:

```python
async def http_race(
    requests: list[RaceRequest],
    technique: Literal["last-byte"] = "last-byte",
    per_request_delay_ms: list[int] | None = None,
    evidence: bool = True,
) -> str:
    """Fire a synchronized group of requests ... (LLM-facing docstring: semantics,
    delay alignment for multi-endpoint windows, no redirect following, the
    group bounds, and that a deny returns feedback text)."""
```

- `make_race_tool(sender) -> Callable[..., object]` builds it bound to the sender; `swarmy_risk_class = RiskClass.VERIFY` attached via `setattr` (the AD-7 declaration, mirror of `_RISK_BY_TOOL`).
- **Registration mechanics** (verified against the current code): the four `http_*` reach the shared `ToolRegistry` **through the loader's deferred batch** — `_register_platform_tools` (loader.py:1054) collects one name-level spec per platform tool from the *first* module's factory toolset and `_flush_tool_registrations` writes them on the clean path (`#44`); there is no explicit session-start call for them, and `register_http_tools` is the standalone/test-facing mirror. `http_race` takes the session-wiring route instead: registered **always** at composition with the existing dedup pattern (`if name not in tool_registry`, the orchestrator-tools loop, session.py:754-758) — the registry and the engine-side interrupt matrix (`Engine._interrupt_matrix`, engine.py:284-300, over `tool_registry.risk_classes()`, engine.py:295) stay total over the tool, and PR-1 stays inert ("registered, issued to no one"). E5 then extends `_register_platform_tools` to *first occurrence per name across modules, skipping already-registered names* — with an opt-in tool the current first-module-only guard would make registration depend on module order, and an un-skipped duplicate would collide with the session registration (`register_many` rejects duplicates against existing entries, registry.py:193 — a fail-fast at start). `register_race_tool(registry, sender)` mirrors `register_http_tools` for symmetry and tests; production wiring does not call it. *Exposure* to subagents is the opt-in of E4. `owner="platform"`, `source="builtin"`.
- A `GuardrailBlocked` from the sender → `blocked.agent_text` returned (never raised — spec §8.5); typed validation errors render as argument feedback.
- Result: `RaceBurstRecord.model_dump_json()` — the compact, projected envelope of RC-9.

### 6.4 E4 — `src/swarmy/core/session.py`: opt-in wiring

- **Composition**: build the `RaceBurstSender` in the same step that builds `SwarmyHttpClient` (session.py:714-735), from the same injected dependencies (scope registry, pipeline, limiter, evidence recorder, session projector, `SecretValues`, the shared `_HostPin` table + `HostResolver`, and the `RaceBurstEvents` adapter — journal-first, `EventSource.PLATFORM`, `source_detail="http-race"`, mirroring the `source_detail="http-client"` convention of the `_SessionHttpEvents` adapter, session.py:1387). Three wiring facts to respect: (a) the `GuardrailPipeline` and the `EvidenceRecorder` are currently constructed **inline** inside the `SwarmyHttpClient(...)` call (pipeline at session.py:717-724, evidence recorder at 727-731) — extract them into named locals so both the client and the sender receive the same instances; (b) the client news up `_HostPin()`/`GetaddrinfoHostResolver()` internally (client.py:517) — lift both to wiring and inject them into both consumers (an additive constructor-seam change; injected-transport test seams keep passing `None`/their own fakes); (c) register `http_race` in the same composition step with the dedup pattern of session.py:754-758 (E3).
- **`_module_platform_toolset`** (session.py:1214) gains the manifest's declared platform tools: the loader passes them through — extend the `PlatformToolsetFactory` seam signature to `platform_toolset_factory(module_name, declared_events, declared_platform_tools: frozenset[str])` (loader.py:943 call site updated in the same change). Inside the factory:

  ```python
  if "http_race" in declared_platform_tools:
      toolset["http_race"] = bind_secret_substitution(
          cast("Callable[..., Awaitable[object]]", make_race_tool(sender)),
          secrets_map,
      )
  ```

  The existing deep secret substitution resolves `<masked:secret-name>` references **inside group elements** (headers/query/body of each `RaceRequest`) — per-request different secrets (the multi-session group of §5.5/C2) work with no further change. The `url` field carries no references: URL parsing percent-encodes a reference before the substitution seam can see it, so `RaceRequest.url` rejects one fail-fast with a message naming the working channels (a dangling reference must never leak to the target as a placeholder).
- **Budget class**: `PLATFORM_TOOL_BUDGET_CLASSES["http_race"] = "race_result"` (loader.py:131) — a dedicated pair with the per-element preview class `race_preview` (2,000 B; each element's `body_preview` is cut there) and the envelope class `race_result` (72,000 B ≥ 30 × (preview + record overhead)), so the worst-case n=30 group's aggregate result — the string the module's diff step must parse — is never cut mid-JSON; a truncation is visible and actionable (re-run smaller, §5.4).
- The orchestrator's `_build_orchestrator_tools` is **untouched** — `http_race` never joins it.

### 6.5 E5 — `src/swarmy/modules/manifest.py` + `loader.py`: the `platform_tools` key

- `AgentModuleManifest` gains `platform_tools: list[str] = Field(default_factory=list)` (`extra="forbid"` unchanged — the key is optional, every existing manifest stays valid).
- `loader.py` gains the engine constant:

  ```python
  #: Platform tools a module may opt into beyond the default per-module set
  #: (arch §8.2). v1 has exactly one opt-in tool; the constant is the
  #: contract's source of truth.
  OPT_IN_PLATFORM_TOOLS: Final[frozenset[str]] = frozenset({"http_race"})
  ```

- Load-time validation (aggregated into `LoadProblem`s, fail-fast at session start): every entry must be in `OPT_IN_PLATFORM_TOOLS` (an unknown name, or a platform tool that is *not* opt-in — e.g. `http_get`, which every module already receives — is a problem naming the entry); duplicate entries are a problem.
- `_register_platform_tools` (loader.py:1054) changes from "collect the **first** module's factory toolset once" (the `state.platform_registered` guard) to "collect the **first occurrence of each platform tool name across all modules**, skipping names already present in the `ToolRegistry`": an opt-in tool appears only in declaring modules' toolsets, so first-module-only collection would make its registration depend on module order (a later-declaring module's `http_race` would never register), and an un-skipped name would collide with the session-wiring registration of E3 (`register_many` rejects duplicates against existing entries, registry.py:193 — a fail-fast at session start, not a silent skip).
- The existing `_check_manifest_gates` (F-4) already enforces the interplay: `interrupt_on: {http_race: true}` without the `platform_tools` declaration fails as "not a tool of this module's toolset"; a `false` entry for a profile-gated class fails as a gate removal (add-only).

### 6.6 E6 — `src/swarmy/memory/models.py`: `FindingType.RACE`

```python
class FindingType(StrEnum):
    """Finding categories (open set - v0.1 ships xss/sqli/auth, §4.2)."""
    XSS = "xss"
    SQLI = "sqli"
    AUTH = "auth"
    RACE = "race"
```

The enum is documented as an open set; the leaf model takes the value with no schema change (`FindingDraft.type` / `Finding.type` / `FindingCandidatePayload.finding_type` validate automatically). Check the report renderer and any type-specific switch on `FindingType` renders `"race"` generically (grep at implementation time; the report reads memory read-only and renders fields generically today).

### 6.7 E7 — `src/swarmy/events/models.py`: `RaceBurstExecuted`

```python
class RaceBurstExecutedPayload(BaseModel):
    """One synchronized burst was executed by the platform (arch §5.5)."""
    model_config = _STRICT

    n: int
    technique: Literal["last-byte"]
    host: str
    release_jitter_ms: int
    delays_ms: list[int]
    statuses: list[int | None]   # per request, in group order (None = transport failure)
    evidence_ids: list[int | None]
```

- Registered in `_BUILTINS` (the 16th type — platform-emitted, so it is a builtin, not a module `event_models.py` entry).
- Emission: platform-side, through `RaceBurstEvents` (E1) — journal-first (invariant 2), `source=EventSource.PLATFORM` — the module cannot forge or suppress it (the `emit_event` allowlist never contains it).
- The TUI Activity feed picks it up through the ordinary bus fan-out; no TUI change required in v1 (the payload renders like any event; a dedicated burst card is a later polish).

### 6.8 E8 — tests

Unit (mirror the existing layout; every change gets its tests — AGENTS.md):

- `tests/unit/tools/test_limits.py` (extend): `acquire_burst` happy path (budget −n, in-flight +n, one slot); every fail-fast cap; `mark_released` bumping the host slot; refund-before-release vs no-refund-after-release; the group counter across acquisitions.
- `tests/unit/tools/http/test_race.py` (new): a local `asyncio` TCP server (plain HTTP — a hand-rolled reader in the test, **not** the echo app): asserts the server receives the incomplete request (all bytes minus the last) during warm-up and nothing more; the final bytes arrive only after the release (byte-count assertions — the core of the technique); release jitter bounded (e.g. < 50 ms locally); per-request parsing (Content-Length, chunked, close-delimited); read-timeout and body-cap cut-offs; evidence sink calls per request; scope denial pre-connect; single-host enforcement; delay alignment ordering; warm-up failure refusing the whole group.
- `tests/unit/tools/http/test_models.py` (extend): `RaceRequest`/`RaceBurstRecord` validation (`extra="forbid"`, group bounds).
- `tests/unit/modules/` (extend the manifest/loader tests): `platform_tools` validation (unknown entry, non-opt-in entry, duplicates, valid); `interrupt_on` without declaration fails; the budget-class map gains `http_race`.
- `tests/unit/events/` + `tests/unit/memory/`: payload shape/registration of `RaceBurstExecuted`; `FindingType.RACE` round-trips through `FindingDraft` and `FindingCandidatePayload`.

Integration (against the `tests/fixtures/echo_app` fixture, alongside `test_platform_http_tools.py`):

- `tests/integration/http/test_race_burst.py` (new): a burst of N POSTs against the echo app — all N outcomes recorded, per-request evidence rows, the `RaceBurstExecuted` journal row (journal-first ordering asserted), the envelope projected under the budget class.
- HITL: profile `normal` — an `http_race` call from a declared module interrupts (approve → executes, reject → feedback text, no execution); profile `yolo` — the module's `interrupt_on` still gates it (the Issue #51 seam exercised end-to-end).
- Isolation: a module that does **not** declare `platform_tools` (crawler/xss-detector, and a synthetic one) has no `http_race` in its toolset; the orchestrator never has it.
- Multi-session group: one `http_race` group with different `<masked:secret-name>` header references per element — each element's evidence carries the resolved value, the journal digest the reference form.
- Module dry-run: `.agents/skills/create-swarmy-agent/scripts/check_module.py` loads `agents/race-detector` cleanly.

Coverage gates stay: unit ≥ 85 %, integration ≥ 70 % (per suite, separate `--cov-fail-under` commands).

### 6.9 E9 — documentation sync (canonical docs, same change as the code)

| Document | Change |
|---|---|
| `docs/development/architecture.md` | §6.1 tool table: `http_race` (verify class, opt-in issuance); §6.2: the burst pipeline steps (the E1 order — pipeline incl. the `invariant: scope` layer → body cap → hygiene → limiter → warm-up → release → read → evidence → projection); §6.4: `acquire_burst` semantics + the documented spacing exception (invariant 7 interpretation); §7.2: `verify` reach in subagent graphs — update the Issue #51 passage ("no shipped tool declares `verify`/`destructive` in v0.1, so nothing binds today") to name `http_race`, keeping the floor orchestrator-only with **module `interrupt_on` as the sanctioned answer for verify-class subagent tools**; resolve the companion comment in `core/hitl.py:94-99` ("revisit when a module does") in the same change; §8.2/§8.3: the `platform_tools` manifest key + `OPT_IN_PLATFORM_TOOLS` + the `_register_platform_tools` first-occurrence-per-name collection; §5.5: `RaceBurstExecuted`; **AD-15** (burst primitive + opt-in contract, with the rejected alternatives of RC-1/RC-2/RC-3/RC-4); §16 invariant 1 wording: "every network call goes through the platform HTTP contour (`SwarmyHttpClient` / `RaceBurstSender`)" — the letter must match the code |
| `docs/development/spec.md` | **D52** (the feature decision: why a sanctioned burst primitive, why verify-class, why opt-in); the subagent module list grows `race-detector` |
| `docs/development/roadmap.md` | the three tasks of §8 with their acceptance criteria (the task format of the existing milestones) |
| `SECURITY.md` | the burst primitive in the threat model: a verify-class, HITL-gated, limiter-bounded capability; the spacing exception named as a *documented* deviation bounded by the gate |
| `AGENTS.md` | the module contract gains `platform_tools`; the built-in module list grows `race-detector` |
| `README.md` | the entry surface: three-module roster, `platform_tools` in the authoring tutorial, the network sentence qualified to the platform HTTP contour (the four wrappers + the opt-in burst), the Status paragraph advanced to M7 |
| `.agents/skills/create-swarmy-agent/**` | the scaffold skill's contract reference: the `platform_tools` row and YAML example, the three-module roster, `http_race` in the platform-tools table and the risk-class sentence, the 16-type taxonomy, `race` in the finding types; `check_module.py` prints the opt-in |
| `docs/userguide.md` + `docs/userguide-ru.md` | operator-facing: what an `http_race` approval card means, the burst-group cap, the multi-session pattern; the §11 contract gains the `platform_tools` row and example, §12 grows the `race-detector` section, §9.6/§9.7 gain the `RaceBurstExecuted` row and the `race` finding type, §11.4/§11.8 name the second contour, §15.1/§7.1 carry the shipped `verify`-class tool (both languages) |

Do not add new dangling `Issue #N` references (the existing ones — #51 etc. — are external-tracker artifacts; resolve or restate them in prose, per the session finding).

### 6.10 E10 — explicitly out of scope (v1)

Single-packet HTTP/2 (seam only), HTTP/3, first-sequence-sync, the "abusing rate limits" technique (RC-12), e-mail/second-order channels (RC-10), deferred collisions, partial construction (v1.5 candidate — a C4 payload variation), a structured `result.py` (RC-11), any `session_info` extension (the refusal feedback is the agent-facing surface), TUI burst-specific cards.

---

## 7. Hard-invariant compliance

| # | Invariant (operative subset, arch §16) | How this feature complies |
|---|---|---|
| 1 | every network call after `GuardrailPipeline` approval, pre-connect scope check | the sender runs scope + pipeline + hygiene **before opening any connection** (E1 step 2); the limiter gates the warm-up; E9 updates the invariant's wording to "platform HTTP contour" |
| 2 | journal append before fan-out | `RaceBurstExecuted` and every deny publish journal-first through the wiring adapters |
| 3 | domain tables only via `MemoryStore`, FTS via `SearchIndex` | no schema change; `FindingType.RACE` is a value, not a table |
| 4 | everything entering LLM context via `ContextProjector` | the envelope carries projected `body_preview` only; raw bytes stay in evidence (D21); the envelope is budgeted (`http_preview` class) |
| 5 | a deny from any layer denies; LLM never unblocks | pipeline/limiter denies → feedback text; the verify-class gate is HITL — `OperatorDecision` is the only override |
| 6 | modules touch only platform tools; delegation only via `task()` | `race-detector` uses `http_race` (platform), memory/emit/session platform tools and one pure local analyzer; no direct store/bus/journal access (loader-enforced) |
| 7 | limiter limits are session-global, summed across delegations | `acquire_burst` lives **in** the limiter: concurrency never exceeds `max_concurrent_requests`, every request is budgeted, one rate slot per group, post-release spacing resumes, groups capped at 10/session — the spacing pause is the documented, gated, bounded exception (RC-3, E9) |
| 8 | a new module requires no engine changes | the module itself (PR-3) adds zero engine code; `platform_tools` is a contract key, not per-module plumbing |
| 9 | session start is fail-fast | `platform_tools`/`interrupt_on` validation is load-time; name collisions and unknown entries are `LoadProblem`s before the first LLM call |

§7.1 (D34/F-4 — the manifest may only *add* gates on top of the profile ones) — `interrupt_on: {http_race: true}` is an addition, validated by `_check_manifest_gates` (loader.py:1361). §16.11/§16.12 (read-only skills backend, nudge path) — untouched.

---

## 8. Implementation plan

Three reviewable units (roadmap tasks; AGENTS.md: one task = one PR; each ends with a full `make check` — ruff strict, `ty`, both coverage gates, smoke):

| PR | Content | Why this cut |
|---|---|---|
| **PR-1 — the burst primitive** | E1 (`race.py`: models, sender, `http_race` tool, `register_race_tool`), E2 (`acquire_burst`), the **composition half of E4** (build the sender beside `SwarmyHttpClient` with the lifted `_HostPin`/`HostResolver`, the `RaceBurstEvents` adapter, `http_race` registration with the session dedup pattern), E6 (`FindingType.RACE`), E7 (`RaceBurstExecuted`), the unit/integration tests of the primitive (§6.8 minus module tests), the doc sync of §6.9 for these seams (incl. AD-15, D52, the invariant-1 wording) | self-contained and inert: `http_race` is registered and gate-matrixed but **issued to no subagent** (the factory does not know it yet) — zero behavior change for existing modules; the sender is testable against the echo app through the session wiring without any module |
| **PR-2 — the opt-in contract** | E5 (`platform_tools` + `OPT_IN_PLATFORM_TOOLS` + load validation + the `_register_platform_tools` first-occurrence-per-name change), the **exposure half of E4** (the `PlatformToolsetFactory` signature extension, `bind_secret_substitution`, the budget class), their tests, the §6.9 doc sync for §7.2/§8.2/§8.3 (the Issue #51 resolution) | the contract evolution lands alone: a synthetic test module can opt in; no shipped module changes yet |
| **PR-3 — the module** | `agents/race-detector/` (AGENT.md + `tools/diff.py`), the module's unit tests (`diff_group_responses`) and the integration module tests (playbook smoke against the echo app: a C1-shaped endpoint in the fixture, the HITL approve/reject flows, the yolo+module-gate case, isolation), the userguides + AGENTS.md mentions | zero engine changes (invariant 8 demonstrated); the dry-run `check_module.py` is part of the definition of done |

Order is strict (PR-2 consumes PR-1's tool; PR-3 consumes PR-2's contract). Estimated test surface: ~15 unit cases + ~8 integration scenarios beyond the existing suites.

---

## 9. Defaults and tunables

| Value | Default | Where |
|---|---|---|
| group size bounds | `2 ≤ n ≤ 30` | `race.py` validation + `acquire_burst` (constant `MAX_BURST_REQUESTS = 30`) |
| burst groups per session | ≤ 10 | `ResourceLimiter` (constant `MAX_BURST_GROUPS_PER_SESSION = 10`) |
| stabilization pause | 300 ms | `race.py` (constant, not LLM-facing) |
| probe / proof group sizes | 6 / 2 (≤ 30 for overrun confirmation) | the module's playbooks (prompt guidance, not engine) |
| C3 alignment budget | ≤ 3 delay variants per endpoint pair | the module's stopping criteria |
| burst retries per hypothesis | ≤ 2 | the module's stopping criteria |
| technique | `"last-byte"` (the only v1 value; the Literal is the v1.5 seam) | tool arg, payload field, sender |
| envelope budget class | `http_preview` | `PLATFORM_TOOL_BUDGET_CLASSES` |
| `RaceBurstExecuted` emission | platform-side, one per executed burst | `RaceBurstEvents` wiring |

None of these is a config key (RC-13): they are engine constants and prompt guidance until a real session demonstrates a need.

---

## 10. References

- J. Kettle, *Smashing the state machine* (Black Hat USA / DEF CON 31, 2023) — https://portswigger.net/research/smashing-the-state-machine
- PortSwigger Web Security Academy, *Race conditions* (methodology + labs) — https://portswigger.net/web-security/race-conditions
- J. Kettle, *The single-packet attack* — https://portswigger.net/research/the-single-packet-attack-making-remote-race-conditions-local
- J. Kettle, *Cracking reCAPTCHA, Turbo Intruder style* (last-byte benchmarks) — https://portswigger.net/research/cracking-recaptcha-turbo-intruder-style
- Turbo Intruder — https://github.com/PortSwigger/turbo-intruder
- PayloadsAllTheThings, *Race Condition* — https://swisskyrepo.github.io/PayloadsAllTheThings/Race%20Condition/
- h2spacex (GPL-3 — design reference only, no code reuse) — https://github.com/nxenon/h2spacex
- race-the-web — https://github.com/MeddZ1/race-the-web · Raceocat — https://github.com/JavanXD/Raceocat
- ProjectDiscovery, *Exploiting race conditions* (Nuclei `race:`) — https://projectdiscovery.io/blog/exploiting-race-conditons
- *Semantic Web Racer* (ESWA 2022) — https://www.sciencedirect.com/science/article/abs/pii/S0957417422000677
- *Race against time* (C&S 2025) — https://www.sciencedirect.com/science/article/pii/S0167404825004298
- *QUIC-er Races: HTTP/3 won't save you* — https://link.springer.com/article/10.1007/s10207-026-01258-6
- Timeless Timing Attacks (USENIX 2020) — https://www.usenix.org/conference/usenixsecurity20/presentation/van-goethem
- J. Franjkovic, *Race conditions on web* (2016) — https://www.josipfranjkovic.com/blog/race-conditions-on-web
- First-sequence-sync (2024) — https://flatt.tech/research/posts/beyond-the-limit-expanding-single-packet-race-condition-with-first-sequence-sync/
- OWASP WSTG race-conditions tracking issue — https://github.com/OWASP/wstg/issues/1663

Codebase seams verified for this document (session of 2026-12-07): `src/swarmy/tools/http/{tools,models,client,evidence}.py`, `src/swarmy/tools/{limits,registry,platform,scope,errors}.py`, `src/swarmy/modules/{manifest,loader,registry}.py`, `src/swarmy/core/{hitl,session}.py`, `src/swarmy/events/models.py`, `src/swarmy/memory/models.py`, `src/swarmy/guardrails/models.py`, `agents/xss-detector/`, `tests/unit/tools/`, `tests/integration/http/`, `pyproject.toml` (ruff/ANN401 per-file ignores).
