# Race Condition Detection: Methodology and `race-detector` Module Design

Status: research output for the v0.1 scope (same-endpoint limit-overrun race
conditions). This document records the detection methodology, the
experimental validation on the ShopVault demo target, the platform changes
required to support it, and the specification of the `race-detector` module.
Canonical design documents remain `docs/development/spec.md` and
`docs/development/architecture.md`.

## 1. Scope

- **Class:** limit-overrun race conditions — time-of-check to time-of-use
  (TOCTOU) on a counter or limit (coupon `max_uses`, balance, stock, quota,
  one-time tokens, rate limits).
- **Sender:** HTTP/1.1 last-byte synchronization (validated in §3). Plain
  parallel fan-out is *not* sufficient for sub-millisecond race windows.
- **Target:** the ShopVault demo (`demos/shop_vault/target`), coupon
  `WELCOME10` (`max_uses = 100`), endpoints `POST /api/coupons/validate`
  and `POST /api/cart/checkout`.
- **Out of scope (future work):** multi-endpoint and hidden-sub-state races,
  HTTP/2 single-packet attack, first-sequence sync, multi-step workflows.

## 2. Methodology — Boundary-Priming Limit-Overrun Detection (BPLD)

### 2.1 Definitions

- **Race window:** the time between the limit check (read) and the protected
  action (write) inside one request.
- **Boundary priming:** consuming the limit sequentially until exactly one
  unit of allowance remains (`used_count = max_uses − 1`).
- **Oracle:** the observable that distinguishes a collision from serialized
  processing.

### 2.2 Phases

**Phase 0 — Invariant discovery.** Identify endpoints with a check-then-act
pattern on shared state (catalog in §7). For each: the invariant statement,
the oracle (how the counter or state is observed), and the precondition setup
(authentication, resource creation).

**Phase 1 — Baseline and boundary priming (sequential).** Send `K` sequential
requests up to the boundary (`K = max_uses − 1` for a fresh counter). Record
per-request status, body digest and latency. The success→failure transition at
the boundary proves the limit is enforced under serialization, and the latency
percentiles estimate the race window.

**Phase 2 — Synchronization capability check.** Fire a harmless burst on a
read-only endpoint and measure the client-side start spread (max − min of the
per-request start timestamps). Compare it with the handler latency from
Phase 1. If the spread is much wider than the window, mark the window as
likely unreachable with the current sender — the burst may still succeed by
chance, but the result must be reported with the measured spread.

**Phase 3 — Burst probe.** Send `N` identical requests with last-byte sync
(`count = N`, `rounds = R`). Record per-request status, latency, start offset
and evidence id; build a batch summary (spread, status histogram).

**Phase 4 — Oracle and decision.**

- Success statuses (`200`, `201`) count as passed checks.
- Enforcement statuses (`400 "limit reached"`) count as serialized requests.
- Lock/no-signal statuses (`404`, `500` under SQLite contention) are
  inconclusive and must not be counted as enforcement.
- **Violation:** successes > remaining allowance.
- Controls: the sequential run (Phase 1), a spaced "sham" burst, a delayed
  state re-read (rule out asynchronous processing), and separate sessions
  when the endpoint is session-scoped.

**Phase 5 — Minimize and reproduce.** Reduce `N` to the smallest value that
still triggers the collision, repeat `R` rounds, and report the success rate.
Report the **check violation** (concurrent successes) and the **state impact**
(the invariant actually broken, e.g. `used_count > max_uses` or discounted
orders) separately: under write-lock contention the check can be passed
concurrently while some writes fail, so the two signals can diverge.

### 2.3 Sender requirement (validated)

| Sender | Start spread | Violations |
| --- | --- | --- |
| Plain `asyncio.gather` fan-out (httpx) | 0.15–1.3 ms | 0 / 3 runs |
| Barrier burst (event-parked tasks) | 3.3–17 ms | 0 / 4 runs |
| **Last-byte sync (raw asyncio streams), N = 20** | **0.056–0.080 ms** | **4 / 7 runs** |

The minimum viable sender for this class is last-byte synchronization over
HTTP/1.1 (pre-send every request except the final body byte, then flush the
final byte on all connections at once), or the single-packet attack over
HTTP/2.

### 2.4 Safety model

Dedicated test resource (coupon, account), minimal amounts, bounded rounds,
burst-pool caps, HITL approval per series, explicit deny of destructive
endpoints, stop conditions (unexpected 5xx spikes, target unresponsive,
invariant violated beyond the agreed bound).

## 3. Experimental validation on ShopVault

### 3.1 Setup

- Target built from source (`go build ./cmd/server`, pure-Go
  `modernc.org/sqlite`, no CGO), started on `127.0.0.1:3199` with a fresh
  working directory and database per run.
- Client: scratch Python script (httpx for priming and probes, raw asyncio
  streams for last-byte sync), outside the swarmy platform.
- Priming: 99 sequential `POST /api/coupons/validate` requests
  (`WELCOME10`, `max_uses = 100`) leaving one unit of allowance.
- Sequential control: 101 requests → 100 successes, then `400`; p50 latency
  0.65 ms, p95 0.77 ms.

### 3.2 Results (selected runs)

| Run | Sender | N | Successes | Statuses | Spread (ms) | Violation |
| --- | --- | --- | --- | --- | --- | --- |
| B | fan-out | 20 | 1 | 1×200, 19×400 | 1.198 | no |
| C | fan-out | 20 | 1 | 1×200, 19×400 | 1.282 | no |
| D | fan-out | 3 | 1 | 1×200, 2×400 | 0.152 | no |
| E | fan-out, spaced 50 ms | 20 | 1 | 1×200, 19×400 | 976 | no |
| G | barrier | 20 | 1 | 1×200, 19×400 | 3.258 | no |
| H | barrier | 50 | 1 | 1×200, 49×400 | 8.664 | no |
| I | barrier | 100 | 1 | 1×200, 99×400 | 17.071 | no |
| K | last-byte | 20 | 1 | 1×200, 13×400, 6×404 | 0.075 | no |
| M | last-byte | 20 | **16** | 16×200, 4×404 | 0.061 | **yes** |
| P1 | last-byte | 20 | 1 | 1×200, 13×400, 6×404 | 0.056 | no |
| P2 | last-byte | 20 | **14** | 14×200, 6×404 | 0.060 | **yes** |
| P3 | last-byte | 20 | **8** | 8×200, 12×404 | 0.080 | **yes** |
| P4 | last-byte | 20 | 1 | 1×200, 12×400, 7×404 | 0.078 | no |
| P5 | last-byte | 20 | **16** | 16×200, 4×404 | 0.063 | **yes** |
| Q | last-byte | 2 | 1 | 1×200, 1×404 | 0.004 | no |
| R | last-byte checkout | 3 | 1 discounted order | 1×201, 2×500 | 0.010 | no (impact) |

### 3.3 Findings

1. **The documented race is real and reproducible** with a precise sender:
   4 of 7 last-byte runs with `N = 20` produced 8–16 concurrent successes
   when only one unit of allowance remained.
2. **Plain fan-out is insufficient**: 0 violations in 7 runs (3 plain
   fan-out, 4 barrier); the start spread (0.15–17 ms) is far wider than the
   handler latency (~0.25 ms).
3. **SQLite lock contention is a confounder.** Under concurrency, `SELECT`
   failures surface as `404` (`Validate` maps any `row.Scan` error to "Invalid
   coupon code") and `INSERT` failures as `500 "database is locked"`. The
   oracle must count only explicit success statuses and treat `404`/`500` as
   inconclusive.
4. **Check violation and state impact can diverge.** P5 passed the check 16
   times but still allowed one more sequential success afterwards: some
   `UPDATE`s failed under the write lock (the error is ignored in
   `coupons.go`), so the counter did not exceed `max_uses` by 15. The
   response-count oracle proves the TOCTOU; the state oracle measures the
   business impact.
5. **Minimization to `N = 2` is unreliable** in a single trial (Q: 1 success,
   1 lock error); minimization needs repeated trials or a larger `N`.

### 3.4 Threats to validity

Loopback-only, single machine, a deliberately vulnerable training application,
and SQLite-specific lock behaviour. The sender-precision conclusion is the
transferable result; the exact success rates are not.

## 4. Platform change plan

**Status: NOT IMPLEMENTED — design proposal only; nothing in §4–§5 exists in `src/swarmy/` or `agents/` at HEAD.**

### 4.1 `ResourceLimits` (`src/swarmy/tools/limits.py`)

```python
burst_requests: int | None = None        # session burst pool; None = disabled
burst_max_concurrent: int | None = None  # simultaneous requests in one burst
```

- Opt-in: both fields set together; `burst_max_concurrent <= burst_requests`.
- Recommended defaults when enabled: `200 / 32`.

### 4.2 `ResourceLimiter.acquire_burst(host, method, n)`

- Consumes `n` from the burst pool and `n` from `total_request_budget`
  (atomic, fail-fast on exhaustion).
- Bypasses the per-host rate spacing and the normal semaphore; enforces the
  burst concurrency cap with a dedicated semaphore.
- Per-request guardrails, scope checks and DNS pinning stay in
  `SwarmyHttpClient.request()` — the burst lease only changes the timing
  permits.

### 4.3 `http_race` platform tool (`src/swarmy/tools/http/`)

Signature:

```python
async def http_race(
    method: str,
    url: str,
    body: str | None = None,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    count: int = 20,
    rounds: int = 1,
    warmup: bool = True,
    evidence: bool = True,
) -> str: ...
```

- **Last-byte sync over raw asyncio streams** (not httpx): open `count`
  connections, pre-send the request head and body without the final byte,
  wait (default 100–300 ms), flush the final byte on every connection, read
  the responses, parse the status lines.
- Still enforces the platform perimeter per request: scope allowlist, DNS
  pinning, body-size cap, outbound-secret masking, evidence recording.
- Returns a JSON summary: per-request `{status, elapsed_ms, start_offset_ms,
  evidence_id}`, `spread_ms`, status histogram, and the batch evidence id.
- Risk class `network-write` — **superseded by §10**: the class actually chosen
  is `destructive`, because `normal` does not gate `network-write` (§10.3);
  registered with the platform tools; one HITL gate per tool call (one
  approval per series).

### 4.4 Event

`RaceBatchCompleted` — payload `{tool, url, count, rounds, spread_ms,
status_histogram, evidence_ids}` plus a registry entry (new event type =
payload Pydantic class + registry entry, per the module contract).

### 4.5 Evidence

Per-response records (existing recorder) plus a `batch-summary` JSON artifact
containing the spread and status histogram; the summary is what the module's
analysis tool consumes.

## 5. Module specification (`agents/race-detector/`)

**Status: NOT IMPLEMENTED — design proposal only; the `agents/race-detector/` directory does not exist at HEAD.**

### 5.1 `AGENT.md`

```yaml
---
name: race-detector
description: Limit-overrun race condition detector. Primes counter limits to their boundary, fires synchronized bursts through the platform http_race tool, verifies invariant violations with explicit oracles and records justified findings.
events:
  - RaceBatchCompleted
interrupt_on:
  http_race: true
  http_post: true
---
```

Body: the BPLD phases, the oracle rules (success vs enforcement vs lock),
the safety model, the verification protocol (RD-5) and attack-tree
consolidation.

### 5.2 `tools/`

- `plan_race_batch` — from the invariant and the measured latency, compute
  `N`, `rounds` and the burst budget.
- `analyze_race_results` — from the batch summary and the oracle, compute
  the verdict (check violation, state impact), success count and spread.
- `classify_oracle` — map endpoint semantics to an oracle type (coupon,
  balance, stock, quota, one-time token, rate limit).

### 5.3 `skills/`

- `SKILL.md` — the BPLD methodology.
- `references/oracles.md` — oracle catalogue and status interpretation.
- `references/http1-fanout-limits.md` — measured sender limits and the
  last-byte-sync requirement.

### 5.4 `guardrails.yaml`

```yaml
rules:
  - id: no-destructive-endpoints
    applies_to: ["http_race", "http_post"]
    condition:
      url_matches: "(?i)/api/payments/process"
    action: block
    severity: high
    message: >-
      payments/process can crash the target process (goroutine panic on a
      non-integer amount); it is excluded from race testing.
```

### 5.5 Finding type

`type: "race_condition"` with honest severity, `endpoint_ref`, reproduction
steps (priming count, burst size, spread, success rate) and evidence ids.

## 6. Validation protocol (ShopVault)

1. Fresh server and database per run (loopback, `127.0.0.1`).
2. Sequential control: 101 validations → 100 successes, then `400`.
3. Prime 99 validations (all `200`).
4. Last-byte burst `N = 20` → count `200` responses; **violation if > 1**.
5. Spaced sham burst → exactly 1 success.
6. Repeat `R = 5` rounds; report the success rate.
7. Checkout impact: login, prime 99, last-byte burst `N = 3` checkouts;
   count discounted orders (delta > 1 = impact).
8. Never call `payments/process`; stop on unexpected 5xx spikes or an
   unresponsive target.

Success criteria: at least two reproduced violations, a clean sequential
control, a clean sham control, and the measured spread recorded in evidence.

## 7. Invariant catalogue

| Invariant | Priming | Burst shape | Oracle | Violation signature |
| --- | --- | --- | --- | --- |
| `used_count <= max_uses` (coupons, vouchers, gift cards) | consume to `max_uses − 1` | same request × N | success responses vs allowance | successes > remaining |
| `balance >= 0` (withdrawals, transfers) | set balance to one unit | same request × N | final balance | balance < 0 or total withdrawn > balance |
| `stock >= 0` | set stock to one unit | same request × N | final stock | stock < 0 |
| `quota <= N` | consume to `N − 1` | same request × N | quota counter | quota > N |
| one-time token | obtain one token | same token × N | token reuse count | token used > 1 |
| rate limit `N` per window | consume to `N − 1` | same request × N | accepted requests | accepted > N |
| one-per-user (reviews, votes) | — | same user × N | duplicate records | duplicates > 1 |

## 8. Open questions and future work

- **HTTP/2 single-packet sender** for sub-millisecond windows and 20–30
  requests in one packet; first-sequence sync for very large bursts.
- **Multi-endpoint and hidden-sub-state races** (single-endpoint value
  collisions, partial construction, deferred processing).
- **State-impact oracles under lock contention** — the check violation and
  the state violation must be reported separately.
- **Automated invariant discovery** (RACEDB-style static + dynamic analysis)
  to replace manual endpoint triage.
- **Minimization reliability** — `N = 2` failed in a single trial; the
  protocol needs repeated minimization trials.

## 9. Iteration 2 — feasibility without platform changes

**Question:** can `race-detector` keep its *full* capability (the
sub-millisecond last-byte burst of §2.3) with **zero changes to
`src/swarmy/**`**, using only module-local tools?

### 9.1 Fact base (verified in code)

| ID | Fact | Source |
| --- | --- | --- |
| K1 | `_HostRateBucket` holds one slot refilled every `1/rate_limit`; consecutive request starts on one host are at least `1/rate_limit` apart. Defaults: `rate_limit=5` (≥200 ms), `max_concurrent_requests=8` | `tools/limits.py`, `core/config.py` |
| K2 | Limits are "invariants, configurable, session-global"; per-agent limits are forbidden; any new outbound capability must integrate with the limiter | arch §6.4, SECURITY.md |
| K3 | Module tools are plain module-level functions; nothing is injected. A module receives only the platform toolset (`http_*`, `memory_*`, `update_finding_status`, `session_info`, and `emit_event` — the latter only when the manifest declares `events`) | `modules/loader.py`, `core/session.py` (`_module_platform_toolset`) |
| K4 | The loader statically forbids `socket`, `urllib`, `http.client`, `httpx`, `aiohttp`, `requests`, `subprocess`, `asyncio.open_connection`/`start_server` and the `os.system`/`os.popen` calls in every `tools/*.py` (the non-tool `event_models.py`/`result.py` included — they are imported in-process, only tool discovery skips them) and `skills/**/*.py`; a violating module fails at session start | `modules/loader.py` (`_FORBIDDEN_NETWORK_ROOTS`, `_FORBIDDEN_PROCESS_ROOTS`, `_ASYNCIO_STREAM_ATTRS`, `_SKIP_TOOL_FILES`, `_scan_non_tool_file`), SECURITY.md |
| K5 | The platform HTTP tools have no `count`/`repeat`/burst parameter — one tool call is one request | `tools/http/tools.py` |
| K6 | Requirement from §2.3: spread 0.056–0.080 ms against a ~0.25 ms window; plain fan-out and barrier bursts produced 0 violations | §2.3, §3 |

### 9.2 Experiment

Fresh ShopVault process and database per round; 99 sequential priming
requests through a platform client (setup, fast limiter); the measured burst
of `N = 20` goes through a **fresh** `SwarmyHttpClient` whose `ResourceLimiter`
carries the condition under test. Every request crosses the real
`ScopeRegistry` → `GuardrailPipeline` → `ResourceLimiter` → httpx path. Wire
start spread is stamped in a wrapping transport (`handle_async_request`).

| Condition | `rate_limit` / `max_concurrent` | Wire start spread (ms) | Successes per round | Violations |
| --- | --- | --- | --- | --- |
| Control — last-byte sync (raw asyncio) | — | 0.087–0.098 | 1, 10 | **1 / 2** |
| Platform — defaults | 5 / 8 | **3816–3819** | 1 | **0 / 5** |
| Platform — raised limits | 1000 / 32 | **20.9–21.1** | 1 | **0 / 5** |

The `asyncio.gather` launch spread (attempt spread) was 1.7–2.1 ms in every
platform round — already ~7× the race window before any limiter wait.

**Loader rejection (O3):** a throwaway module whose `tools/bad.py` imports
`httpx` is rejected at session start with
`ModuleLoadError: bad.py imports 'httpx': module tools must use the platform
HTTP client; socket/urllib/http.client and the httpx/aiohttp/requests families
are forbidden (arch §8.5)`.

**Threshold:** "spread > 1 ms and 0 violations in ≥3 of 5 rounds" — met by
both platform conditions (3.8 s and 21 ms; 0/5 and 0/5).

### 9.3 Conclusion

**Full functionality is impossible without platform changes.** Two
independent barriers, both confirmed:

1. **Mechanical (K4):** any module-local sender is rejected by the loader
   before the first LLM call. There is no legal module-only sender.
2. **Architectural (K1 + K2):** the best spread the platform HTTP path can
   reach is **21 ms** even at `rate_limit = 1000` — 84× the 0.25 ms window;
   at the defaults it is **3.8 s** (~15,000×). Raising `rate_limit` further
   cannot help: the per-call overhead and the gather launch spread
   (~1.8 ms) already exceed the window.

### 9.4 What this means for the minimal platform change

- **Injecting the client into module tools (O4) is not sufficient.**
  `client.request()` acquires the limiter *per request*, so the rate bucket
  still spaces the burst — the measured platform path is exactly that. O4
  solves "the module has no client", not "the burst is synchronized".
- The **minimal sufficient** change must add a burst lease to
  `ResourceLimiter` (or an equivalent synchronized-send path) **plus** a
  sender with last-byte control. That is the iteration-1 `http_race` plan,
  optionally narrowed to "burst lease + client injection".
- **Config-only is not a solution:** 21 ms at 1000 rps, and it defeats the
  purpose of invariant 7.

### 9.5 Threats to validity

Loopback, single machine, training target. The measurement omits the L0
tool-call dispatch, so the measured spread is a **lower bound** (the real
tool path is wider). `rate_limit = 1000` is a ceiling probe, not a legitimate
production config. Five rounds per condition; the control violated in 1 of 2
rounds, consistent with §3 (4/7).

### 9.6 Decision

If the zero-platform-change constraint holds, the module can implement BPLD
**phases 0–1** (invariant discovery, boundary priming, sequential enforcement
proof) and report *candidates*, but it cannot **confirm** a race. Confirmation
requires the platform change.

## 10. Iteration 3 — the minimal sufficient platform change (design + prototype)

**NOT IMPLEMENTED at HEAD — design + out-of-tree prototype only; invariant 7 is NOT relaxed in the shipped code; the §10.1 rows are pending changes.**

**Decisions taken:** full platform tool `http_race`; risk class `destructive`;
invariant 7 to be relaxed **deliberately** for the burst and to be recorded in the spec
decision log when `http_race` lands (a **new** D-number: D46–D50 are taken — D46/D47 by the M6
console redesign and the nudge path, D48 start screen, D49 existing-session dialog, D50 MCP
servers; the next free number is D51).

### 10.1 Change surface

| # | File / symbol | Change |
| --- | --- | --- |
| 1 | `tools/limits.py` — `ResourceLimits` | `burst_requests: int \| None = None`, `burst_max_concurrent: int \| None = None` (opt-in, set together, `burst_max_concurrent <= burst_requests`) |
| 2 | `tools/limits.py` — `ResourceLimiter.acquire_burst(host, method, n)` | Atomic budget consumption of `n`; bypasses the rate bucket and the normal semaphore; enforces a dedicated session-global burst semaphore and pool; fail-fast on exhaustion |
| 3 | `core/config.py` — `_DEFAULT_LIMITS` | Burst fields + arch §12.1/§12.2 config docs |
| 4 | `tools/http/client.py` | `race(spec, *, count, rounds, warmup)`; internal `_acquire_for_hop(..., lease)` so a held burst lease skips the per-hop `acquire`; per-burst `httpx.AsyncClient` with `RaceTransport` |
| 5 | `tools/http/race.py` (new) | `RaceTransport`: coordinator flush, warmup delay, pinned-IP connect with original-host SNI, response parsing |
| 6 | `tools/http/tools.py` | `http_race` tool, `swarmy_risk_class = destructive`, platform registration |
| 7 | `guardrails/invariants.py` | Add `http_race` to `PLATFORM_HTTP_TOOLS` and `_TOOL_METHODS` (method taken from the call arguments, not from the name) — **without this the pipeline denies the tool** (verified in the prototype: `invariant:platform-http` blocked `http_race` until it was renamed) |
| 8 | `events/models.py` (`_BUILTINS`) + `tools/http/client.py` (`HttpClientEvents`, the events Protocol) | `RaceBatchCompletedPayload` + `_BUILTINS` entry in `events/models.py`; `HttpClientEvents.race_batch_completed` in `tools/http/client.py` |
| 9 | evidence | Per-response records + a `batch-summary` JSON artifact (spread, status histogram) |
| 10 | `docs/development/spec.md` | a **new decision record** (D46–D50 are taken; the next free number is D51): the burst bypasses the rate bucket and the normal semaphore but consumes `n` from `total_request_budget` and is capped by a session-global burst pool |

### 10.2 Prototype (measured, outside `src/`)

`RaceTransport` wrapped in an `httpx.AsyncBaseTransport`, driven through the
real `client.request()` path (guardrails → scope → evidence → projection),
burst lease emulated by `rate_limit = 1e6`, `max_concurrent = 32`, `N = 20`.

| Variant | Wire start spread (ms) | Successes | Violations |
| --- | --- | --- | --- |
| Naive barrier (each task flushes itself) | 0.13–0.30 | 1 | 0 / 5 |
| Coordinator flush, no warmup | 0.041–0.051 | 1 | 0 / 5 |
| **Coordinator flush + 300 ms warmup** | **0.052–0.064** | 1, 1, 1, **15**, **14** | **2 / 5** |

The `asyncio.gather` attempt spread (2.8–3.0 ms) is fully absorbed by the
coordinator: all `N` requests park before the single tight flush.

**Two implementation requirements the prototype exposed:**
1. **Coordinator flush is mandatory.** A per-task barrier gives 0.13–0.30 ms
   (2–3× wider than the raw sender); one tight loop over all writers gives
   0.052–0.064 ms.
2. **Warmup delay is mandatory.** Without it the spread is even tighter
   (0.041–0.051 ms) but the server-side goroutines have not parked on the
   body read yet → 0 violations. 100–300 ms reproduces the collision.

### 10.3 Invariant impact

- **Invariant 1** (egress only via the client, post-pipeline): preserved —
  every request still runs the full pipeline; only the timing permit changes.
- **Invariant 7** (session-global pressure): **would be relaxed by the burst
  decision** (pending) — the rate bucket and the normal semaphore would be
  bypassed for the burst, but the budget is still consumed per request and the
  burst pool is session-global (one limiter instance, summed across all
  delegations). At HEAD the relaxation is not in effect: `ResourceLimiter.acquire`
  in `tools/limits.py` remains the single entry point and no burst fields exist.
- **Invariant 4** (projection): preserved per response.
- **Invariant 2** (journal before fan-out): `RaceBatchCompleted` rides the
  existing journal-first path.
- **HITL:** `destructive` gates the tool in every profile (`normal` does
  **not** gate `network-write`); one approval per tool call covers one
  series; `rounds` stay inside the call.

### 10.4 Threats to validity

Loopback, single machine, training target; the prototype emulates the burst
lease with a high `rate_limit` instead of the real `acquire_burst` (which adds
budget accounting); plain HTTP only — HTTPS needs SNI on the original
hostname while connecting to the pinned IP; five rounds per variant.

## 11. References

- PortSwigger Research — *Smashing the state machine: the true potential of
  web race conditions*: https://portswigger.net/research/smashing-the-state-machine
- Web Security Academy — *Race conditions*:
  https://portswigger.net/web-security/race-conditions
- Turbo Intruder — race-condition docs:
  https://github.com/PortSwigger/turbo-intruder/blob/master/docs/race-conditions.md
- Flatt Security — *First Sequence Sync*:
  https://flatt.tech/research/posts/beyond-the-limit-expanding-single-packet-race-condition-with-first-sequence-sync/
- RACEDB — *Detecting Request Race Vulnerabilities in Database-Backed Web
  Applications* (IEEE S&P 2025): https://ieeexplore.ieee.org/document/11023513/
- ShopVault — `demos/shop_vault/target/VULNERABILITIES.md` (A04-B3),
  `backend/internal/handlers/coupons.go`, `cart.go`, `payments.go`,
  `backend/internal/database/seed.go`.
