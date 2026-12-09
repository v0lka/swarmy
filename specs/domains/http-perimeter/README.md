# HTTP Execution Perimeter

## Purpose

The execution perimeter is everything between an approved tool call and the target's network: the scope allowlist (`ScopeRegistry`), the session-global resource discipline (`ResourceLimiter`), the guarded HTTP client (`SwarmyHttpClient`) with its evidence recorder, and the four LLM-facing HTTP tools. Every byte that leaves or enters the swarm on the ordinary path crosses this contour — never `urllib`/`socket`/`requests`.

## Key Files

- `src/swarmy/tools/scope.py` — `ScopeRegistry`, `ScopeEntries`, `ScopeVerdict`, `OutOfScopeEndpoint`: the session target allowlist (domain/IP/port/scheme) plus the marked out-of-scope endpoints and the DNS-rebinding subnet check.
- `src/swarmy/tools/limits.py` — `ResourceLimiter`, `ResourceLimits`, `Acquire`, `BurstAcquire`: session-global budget/concurrency/rate discipline with the burst constants.
- `src/swarmy/tools/http/client.py` — `SwarmyHttpClient`: the canonical `request()` pipeline, manual redirect loop, DNS-rebinding guard (`HostPin`, `GetaddrinfoHostResolver`), capped response reader, outbound-secret hygiene, and the client-side invariant rule ids.
- `src/swarmy/tools/http/models.py` — `HttpMethod`, `EvidenceDepth`, `RequestSpec`, `ResponseRecord`, `HopRecord`: the argument/result shapes of the client boundary.
- `src/swarmy/tools/http/tools.py` — `http_get`/`http_post`/`http_put`/`http_delete` wrappers with their AD-7 risk classes.
- `src/swarmy/tools/http/evidence.py` — `EvidenceRecorder`: raw byte-for-byte traffic into `evidence/<request_id>/` plus `hop-<n>/` pairs, and the `Evidence` pointer row.
- `src/swarmy/tools/http/race.py` — `RaceBurstSender` + the `http_race` tool: the second sanctioned contour (see [race-burst.md](race-burst.md)).
- `src/swarmy/guardrails/invariants.py` — the layer-1 checks (`scope_invariant_check`, `limits_invariant_check`, …) that consult this domain's components before any tool executes.
- `src/swarmy/tools/projector.py` — the sanitizer producing `body_preview` (see [../context-projection.md](../context-projection.md)).

## Core Types

`ScopeVerdict` (frozen, `extra="forbid"`): `allowed`, `denial_kind`
(`PARSE | SCHEME | HOST | PORT`), `reason` (set exactly when not allowed).
`ScopeEntries` (the config `scope` section): `domains` (exact name or
`*.subdomain`, dot boundary), `ip_subnets` (IPv4/IPv6 networks, parsed by
`ipaddress`), `ports` (omitted → scheme defaults 80/443), `schemes`
(omitted → http+https) — the match matrices are pinned by
`test_domain_match_matrix` / `test_ip_subnet_match_matrix` /
`test_scheme_allowlist_matrix` / `test_default_port_matrix`
(`tests/unit/tools/test_scope.py`). `ResourceLimits` — all fields
required and strictly positive (see the `limits` rows of the field table
in [../configuration.md](../configuration.md); enforced by
`tests/unit/tools/test_limits.py`). Burst constants (in
`src/swarmy/tools/limits.py`): `MIN_BURST_REQUESTS = 2`,
`MAX_BURST_REQUESTS = 30`, `MAX_BURST_GROUPS_PER_SESSION = 10`.

`RequestSpec` (`extra="forbid""): `method` (the six `HttpMethod` values),
`url`, `headers`, `query`, `body?`, `evidence` (default `True`),
`evidence_depth` (`request` | `request_response`). `ResponseRecord` — what
the agent receives: `status`, `reason`, collapsed `headers`,
`body_preview` (sanitized §6.8 projection — never the raw body),
`body_bytes`, `elapsed_ms`, the followed `redirects` chain,
`evidence_id?`, `request_id` (uuid4 — the evidence folder name). Full
fields in `src/swarmy/tools/http/models.py` (wire-safe validators enforced
by `tests/unit/tools/http/test_models.py`).

Tool risk classes (`src/swarmy/tools/http/tools.py`, `_RISK_BY_TOOL`): `http_get` → `passive`; `http_post`, `http_put`, `http_delete` → `network-write`. Method→tool identity for direct client calls (`_TOOL_OF_METHOD` in `client.py`): GET/HEAD → `http_get`, POST/PATCH → `http_post`, PUT → `http_put`, DELETE → `http_delete` — every client self-evaluation name is a real platform tool.

Client-side rule ids (all `invariant:` prefixed, `src/swarmy/tools/http/client.py`): `SCOPE_RULE_ID` = `invariant:scope`, `OUT_OF_SCOPE_TARGET_RULE_ID` = `invariant:out-of-scope-target`, `LIMITS_RULE_ID` = `invariant:limits`, `TIMEOUT_RULE_ID` = `invariant:timeout`, `TRANSPORT_RULE_ID` = `invariant:transport`, `HOST_PIN_RULE_ID` = `invariant:host-pin`; the limiter contributes `BUDGET_RULE_ID` = `invariant:budget`, `BURST_SIZE_RULE_ID` = `invariant:burst-size`, `BURST_GROUP_RULE_ID` = `invariant:burst-groups`.

## Flow

`SwarmyHttpClient.request(spec, tool_name=None)` runs the arch §6.2 pipeline **in order** (enforced by `tests/unit/tools/http/test_client.py` — pipeline order, per-hop re-checks, timeouts/transport journaled, digests masked, body cap; the cross-layer trace is [../../architecture/data-flow.md](../../architecture/data-flow.md)):

```
request(spec)
  ├─ request_id = uuid4().hex; name = tool_name or _TOOL_OF_METHOD[method]
  ├─ digest = masked_args_digest(args, projector, secret_values)
  │
  ├─ (1) GuardrailPipeline pre-check  pipeline.evaluate(name, args)
  │        BLOCK → journal GuardrailBlocked (journal-first) → raise GuardrailBlocked
  ├─ (2) request-body cap             len(spec.body) > max_body_bytes
  │        → invariant:limits blocked event + raise (no byte was sent)
  ├─ (3) outbound hygiene             _detect_outbound(headers, body, query)
  │        secret hits → OutboundSecretWarn event (warn-not-block)
  │
  └─ (4) manual redirect loop (follow_redirects=False), per hop:
       ├─ depth > max_redirect_depth      → invariant:limits blocked + raise
       ├─ scope.check(url) denied         → invariant:scope blocked + raise
       ├─ scope.out_of_scope_reason(url)  → invariant:out-of-scope-target + raise
       ├─ _resolve_for_hop(url)           DNS-rebinding guard:
       │    every resolved address must pass scope.resolved_ip_denial_reason
       │    (invariant:host-pin blocked on out-of-subnet / hung resolver);
       │    HostPin.rebind_reason pins the first resolution per hostname
       ├─ pipeline re-evaluation (F-7)    hop's (method, url) under
       │    _TOOL_OF_METHOD[method] — engine/module rules hold on every hop
       ├─ limiter.acquire(host, method)   budget → semaphore → rate slot
       │    (held for the whole hop; BudgetExhausted → invariant:budget + raise)
       ├─ send via httpx (connect pinned to a verified IP; Host/SNI/cert
       │    stay the original name — sni_hostname extension)
       │    httpx.TimeoutException → invariant:timeout: journaled event +
       │    RETURNED feedback text (no exception escapes)
       │    httpx.HTTPError (non-timeout) → invariant:transport, same contour
       ├─ _read_capped(response)          body read up to max_body_bytes, stream closed
       └─ response.is_redirect?
            yes → hops.append(_hop_traffic(...)); method,body = _hop_method(...);
                  url = url.join(location); depth += 1; continue
            no  → hops.append(final pair); break
  ├─ (5) EvidenceRecorder.record (when spec.evidence)  raw bytes + hop pairs
  └─ (6) ResponseRecord with body_preview = projector.project(content,
         tool_class="http_preview")  — the only thing the model sees
```

Redirect method rewrite (`_hop_method`): `303` rewrites to GET (HEAD stays HEAD); `301`/`302` rewrite POST→GET; `307`/`308` preserve method and body — enforced by `test_redirect_hop_rules_follow_the_rewritten_method` and the redirect tests (`tests/unit/tools/http/test_client.py`). The caller's query applies only to the first hop; hops 1..n follow the target's `Location` URL verbatim.

`ScopeRegistry.check(url)` evaluation order (fixed): parse → scheme → port-default resolution (no explicit port and no default for the scheme denies `PORT`) → host (IP subnets first, then domains with the dot boundary — `evilexample.com` never matches `example.com`) → port. First failure becomes the verdict. Denials are returned, never raised — LLM-authored URLs are untrusted data (`test_denial_reason_is_agent_facing`, `test_verdict_is_frozen`).

`ResourceLimiter.acquire(host, method)` (the single ordinary entry point) returns an async context manager with the ordering **budget → semaphore → rate bucket** (enforced by the acquire-order tests in `tests/unit/tools/test_limits.py`):

- budget: atomic check-and-decrement (no `await` between); exhausted → `BudgetExhausted` (rule id `invariant:budget`); a cancellation while still waiting refunds the slot — the request never started;
- semaphore: one global `asyncio.Semaphore(max_concurrent_requests)`;
- rate bucket: per-host token bucket with strict spacing (capacity 1 slot refilled every `1/rate` s) — any two consecutive request starts on one host are at least `1/rate` apart.

`acquire_burst(host, method, count)` is the synchronized-group entry point (see [race-burst.md](race-burst.md)): size validation (`2 ≤ count ≤ 30` and `count ≤ max_concurrent_requests`, `invariant:burst-size`) → budget fit (`invariant:budget`) → group cap (`MAX_BURST_GROUPS_PER_SESSION`, `invariant:burst-groups`) → atomic admission (budget `+= count`, group counter `+= 1` with no `await`) → `count` semaphore permits → one rate slot. `mark_released()` moves the host bucket's next slot a full interval past the release barrier (post-burst spacing) and makes the budget non-refundable.

## Invariants

- Every network call to the target goes through `SwarmyHttpClient.request` (or `RaceBurstSender.execute`) **after** `GuardrailPipeline` approval — checked pre-connect, before any socket opens — enforced by `test_out_of_scope_call_never_opens_connection` (`tests/unit/tools/http/test_client.py`).
- Every deny is journaled as `GuardrailBlocked` (journal-first, through the injected `HttpClientEvents` sink) **before** `GuardrailBlocked` is raised; the masked args digest (secret values replaced with `<masked:name>`, then routed through the projector) rides on every event — no verbatim operator secret reaches the journal — enforced by `test_blocked_digest_masks_operator_secret`.
- The budget counts requests, redirect hops included; each hop acquires the limiter again — enforced by `test_redirect_chain_rechecks_scope_and_limits_per_hop` and the budget tests.
- Redirects are executed manually — every hop re-runs the deterministic guardrail pipeline (F-7), the scope check, the marked-endpoint check and the DNS-rebinding guard, and re-acquires the limiter — enforced by `test_redirect_hop_reevaluates_engine_rules`, `test_redirect_hop_module_rules_fire_per_hop`.
- The DNS-rebinding guard is fail-closed: a hung resolver (10 s) or an out-of-subnet resolution denies the hop; the first resolution per hostname is pinned for the session and a vanished pin denies (rotation that keeps the pinned record stays allowed); the connection targets a verified address while `Host`/SNI/cert verification stay the original name — enforced by `test_first_resolution_is_pinned_and_rebinding_denied`, `test_resolver_timeout_denies_the_hop`, `test_connection_targets_the_verified_address`.
- A timeout or transport failure never surfaces as a raw exception: it is journaled (`invariant:timeout` / `invariant:transport`) and returned as agent feedback text carrying only the exception type name — enforced by `test_timeout_returns_feedback_and_journals_invariant_timeout`, `test_transport_error_journals_invariant_transport`.
- Outbound hygiene is warn-not-block: an operator secret detected in headers/body/query publishes `OutboundSecretWarn` and masks the preview — the call proceeds — enforced by `test_outbound_secret_warns_but_proceeds_and_masks`.
- Evidence is raw and byte-for-byte (D21): `evidence/<request_id>/` holds `request.txt` (+ `response.txt` for `request_response` depth) plus one `hop-<n>/` pair per followed hop; bodies above `max_body_bytes` are cut with a `[truncated N bytes]` marker line — enforced by the evidence-layout tests (`test_evidence_head_carries_single_http_prefix`, `test_redirect_chain_records_every_hop_pair`).
- The agent sees only the sanitized `body_preview`; raw bodies stay in evidence.
- The scope allowlist may only grow through an operator decision: `extend(entries, origin)` requires `origin == "operator"` (`ScopeExtensionDenied` otherwise); `mark_out_of_scope` is a restriction and needs no gate — enforced by `test_extend_requires_operator_origin` and the marked-endpoint tests (`tests/unit/tools/test_scope.py`).
- The limiter is session-global and caller-agnostic: limits are the summed swarm pressure across all parallel delegations (one instance per session, D19) — enforced by `tests/unit/tools/test_limits.py`.

## Configuration

`scope` section (`session.yaml`, `ScopeEntries`): `domains`, `ip_subnets`, `ports`, `schemes` — all optional lists; empty/omitted entries mean the fail-closed default (empty allowlist denies every host; omitted `ports` → 80/443; omitted `schemes` → http+https). Malformed entries abort the session at start (fail-fast) — enforced by `test_scope_entries_validation_fails_fast` (`tests/unit/tools/test_scope.py`).

`limits` section (`ResourceLimits`): `rate_limit`, `max_concurrent_requests`, `max_body_bytes`, `max_redirect_depth`, `total_request_budget`, `connect_timeout_s`, `read_timeout_s` — all required and strictly positive (`max_redirect_depth ≥ 1`); a partially specified section is a session-start failure.

Burst constants are **code constants, not config**: group size 2–30, `MAX_BURST_GROUPS_PER_SESSION = 10`, stabilization pause 0.3 s.

## Extension Points

- HEAD and PATCH: the client supports all six `HttpMethod` values; only GET/POST/PUT/DELETE have named platform tools. A module tool builds a `RequestSpec` with `method="HEAD"`/`"PATCH"` and calls the injected client directly (the pipeline evaluates them under the `http_get`/`http_post` identity).
- Marking endpoints out of scope: feed memory `Endpoint` rows flagged `out_of_scope=True` (host = full `host:port`) into `ScopeRegistry.mark_out_of_scope`; there is no unmark — clearing the memory flag is an operator decision.
- Widening scope: `Session.extend_scope` (journals `ScopeChanged`, merges entries, `origin="operator"`).
- The synchronized burst contour: opt a module in via the manifest `platform_tools` key (see [race-burst.md](race-burst.md)).
- New client-enforced checks join the request pipeline as `BlockedFeedback(rule_id="invariant:<name>")` publications — one journal column, one spelling per semantic rule.

## Related Specs

- [race-burst.md](race-burst.md) — the second sanctioned network contour (`http_race`).
- [../context-projection.md](../context-projection.md) — the sanitizer that produces `body_preview`.
- [../guardrails/README.md](../guardrails/README.md) — the pipeline consulted at step (1) and re-consulted per hop.
- [../guardrails/hitl.md](../guardrails/hitl.md) — the `network-write` risk-class gates these tools fall under.
- [../events.md](../events.md) — the `GuardrailBlocked`/`OutboundSecretWarn` journal payloads.
- [../memory.md](../memory.md) — the `Evidence` pointer rows and `out_of_scope` endpoint records.
- [../../architecture/security-model.md](../../architecture/security-model.md) — trust boundaries and the raw-vs-projected split.
