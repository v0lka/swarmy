# Race Burst Sender

## Role

`RaceBurstSender` executes one synchronized HTTP/1.1 last-byte burst group — N pre-established connections whose requests are each written minus their final byte and then released together — as the second sanctioned network contour (AD-15), wrapped by the `http_race` platform tool (risk class `verify`, opt-in per module).

## Key Files

- `src/swarmy/tools/http/race.py` — `RaceBurstSender`, the `http_race` tool, wire-serialization and raw-socket response parsing, `journal_refusal`.
- `src/swarmy/tools/limits.py` — `ResourceLimiter.acquire_burst` / `BurstAcquire.mark_released`, the burst constants and refusal rule ids.
- `src/swarmy/tools/http/models.py` — `RaceRequest`, `RaceOutcomeRecord`, `RaceBurstRecord`, `RaceTechnique`.
- `src/swarmy/modules/loader.py` — the `platform_tools` manifest contract (`OPT_IN_PLATFORM_TOOLS`, `_check_platform_tools`, `_check_manifest_gates`).
- `src/swarmy/tools/http/client.py` — shared perimeter pieces: `HostPin`, `HostResolver`, `masked_args_digest`, `EvidenceSink`, `SecretValues`.

## Behavior

`RaceBurstSender.execute(group, delays_ms=None, *, evidence=True)` phases, **in order**:

```
execute(group, delays_ms)
  ├─ (1) _validate            group bounds 2..30 and ≤ max_concurrent_requests;
  │                            every header wire-safe (CR/LF/NUL, RFC 9110
  │                            token names); single (scheme, host) discipline;
  │                            delays: one per element, 0..5000 ms
  ├─ (2) _preflight × n       per element, mirroring the ordinary client's
  │                            pre-connect order: pipeline.evaluate("http_race",
  │                            element args) → request-body cap
  │                            (invariant:limits); a deny journals + raises
  │                            GuardrailBlocked ("no byte of the group was sent")
  ├─ (3) _hygiene             scan every element's headers/body/query for
  │                            operator secrets → OutboundSecretWarn (warn only)
  ├─ (4) _resolve_for_burst   one resolution for the single host: every address
  │                            verified against scope ip_subnets, pin consulted
  │                            (invariant:host-pin fail-closed)
  ├─ (5) acquire_burst        size → budget → group cap → atomic admission →
  │                            count semaphore permits + ONE rate slot
  ├─ (6) _warm_up             open N raw sockets (asyncio.open_connection,
  │                            connect timeout from limits; TLS context from
  │                            httpx.create_ssl_context; server_hostname =
  │                            original host), then write every request
  │                            MINUS its last byte (write half bounded by the
  │                            connect deadline)
  ├─ (7) stabilization pause  asyncio.sleep(STABILIZATION_PAUSE_S = 0.3)
  ├─ (8) mark_released        the barrier entry spends the group: the budget
  │                            stays spent from here on and the host bucket's
  │                            next slot moves one interval past the barrier
  ├─ (9) _release             asyncio.gather of release_one: optional per-element
  │                            delay (0..5000 ms), then write the withheld
  │                            last byte; the actual write instants are recorded
  │                            (release_jitter_ms = max − min)
  ├─ (10) _read_all           concurrent read of every response (head bounded
  │                            by min(_MAX_HEAD_BYTES=65_536, max_body_bytes),
  │                            body capped at max_body_bytes; chunked and
  │                            close-delimited framing; 1xx heads skipped,
  │                            terminal 101 kept; short bodies flagged);
  │                            completed outcomes land in the sink as they
  │                            finish
  └─ (11) journal RaceBurstExecuted  (n, technique, host, release_jitter_ms,
        delays_ms, statuses, evidence_ids) — one entry per request in group
        order, then return the RaceBurstRecord
```

Wire serialization (`_wire_parts`): the head carries the request line, `Host`, the caller's headers minus the owned set (`host`, `content-length`, `connection`, `transfer-encoding`, `accept-encoding`, `expect`), synthesized `Content-Length` (body present or POST/PUT/PATCH), synthesized `Authorization: Basic` from URL userinfo when no Authorization header was supplied, and `Connection: close`. The withheld last byte is the body's final byte — or the final LF of the head's terminating blank line when there is no body. TCP_NODELAY is set on every socket (a delayed released byte breaks the sync).

`RaceRequest` model-level validators (wire-safe, fail-fast at argument validation):

- `_headers_wire_safe` — CR/LF/NUL in a header name or value, or a name outside the RFC 9110 token set, is a `ValidationError` (request smuggling on the raw-socket path — the raw path has no h11 to reject it).
- `_url_carries_no_reference` — a `<masked:secret-name>` reference (or its URL-percent-encoded form) in an element URL is rejected: URL parsing percent-encodes references before the substitution seam runs; secrets pass by name through `headers`/`query`/`body` only.

Result envelope: `RaceBurstRecord{technique: "last-byte", n, host, release_jitter_ms, completion_order, requests: list[RaceOutcomeRecord]}`; each `RaceOutcomeRecord` carries `request_id`, `status` (`None` only on transport failure after the release), `reason`, `headers` (collapsed), `body_preview` (projected with the `race_preview` budget class), `body_bytes` (bytes actually received — never a declared length the peer failed to deliver), `elapsed_ms` (release-barrier t0 → response complete), `release_delay_ms`, `evidence_id`, `error`, `body_truncated`. Redirects are **never** followed — a `Location` header is data returned to the agent.

The `http_race` tool (signature: `requests: list[RaceRequest]`, `technique: Literal["last-byte"] = "last-byte"` (reserved seam, v1 always last-byte), `per_request_delay_ms: list[int] | None = None`, `evidence: bool = True`) is registered with `owner="platform"` / `source="builtin"` and `swarmy_risk_class = RiskClass.VERIFY` (AD-7). Its outcomes:

- success → the JSON-serialized `RaceBurstRecord`;
- `GuardrailBlocked` → the agent feedback text (never raised into L0);
- `BurstRefused`/`BudgetExhausted` → **journal_refusal** (a `GuardrailBlocked` event with the refusing rule id and the masked digest of the refused call's arguments — the operator's audit trail records why the probing stopped) and rendered feedback;
- `RaceBurstError` → plain argument-error feedback (`Error: …; fix the arguments and retry`) — not a guardrail deny, no override exists.

Opt-in contract (AD-15, RC-4): a module receives the tool only by listing it in its `AGENT.md` frontmatter `platform_tools` key. The loader validates against `OPT_IN_PLATFORM_TOOLS = frozenset({"http_race"})` (`src/swarmy/modules/loader.py:151`): an unknown name — or a platform tool every module already receives (e.g. `http_get`) — is a `LoadProblem`, never a silent no-op; duplicate entries are problems too. A module opting into a profile-ungated verify/destructive tool must additionally declare its own `interrupt_on` gate for it (an opt-in verify/destructive tool is gated in every profile — e.g. the `race-detector` manifest's gate covering `yolo`).

## Error Handling

- Validation failures (`_validate`, the `RaceRequest` validators) raise `RaceBurstError` — typed argument errors the wrapper renders as feedback, not guardrail denies.
- Pre-connect denials (pipeline, body cap, DNS guard) journal `GuardrailBlocked` through `_publish_blocked` (carrying the masked digest and the *raw* reason — the session adapter projects exactly once) and raise `GuardrailBlocked` before any byte of the group is sent; the per-element reason names the element index.
- Warm-up failures (connect or write of one element) deny the whole group under `invariant:transport` and report how many earlier elements were partially delivered (their withheld final bytes were never released); every phase before the reads owns its socket cleanup.
- Interruption after the release barrier: the burst is still audited — `RaceBurstExecuted` is journaled with the outcomes collected so far (un-read elements report `None`), then the interruption propagates.
- Read failures produce per-element outcomes (`status=None`, `error="transport failure after the release (…)"`) — one failed element never fails the group.
- A short body (connection closed before the declared `Content-Length`) is recorded as such: `body_truncated=True`, an `error` note with kept/declared counts — a race symptom, not a healthy response.
- Malformed protocol input is refused, never guessed: non-`HTTP/x.y NNN` status lines, non-ASCII-decimal `Content-Length`, non-hex chunk sizes, oversized heads (> 65 536 B cap) and oversized chunk-size lines (> 1 024 B accumulator) all fail the element.

## Invariants

- A burst group holds 2..30 requests targeting one scheme and host (one DNS resolution, one rate slot); the group is one start event: budget consumed `count` times atomically, `count` semaphore permits held, one rate bucket entry.
- The burst group cap is session-global: at most `MAX_BURST_GROUPS_PER_SESSION = 10` groups per session.
- The pre-connect order mirrors the ordinary client: pipeline (scope allowlist included) → body cap → hygiene → limiter → connect; nothing is sent before all of them allow.
- Entering the release barrier spends the group: from `mark_released` on, the budget stays spent (bytes flew) and only the semaphore/in-flight bookkeeping unwinds; before it, a cancellation refunds everything.
- Post-burst spacing: the host bucket's next slot is at least one rate interval past the barrier — on the interrupted path too.
- Redirects are never followed; every element's raw traffic is recorded through the shared `EvidenceSink` (RC-14); the envelope carries projected previews only (the `race_preview` budget per element, `race_result` for the whole envelope).
- The wire path validates what h11 rejects on the ordinary path: header wire grammar, status-line grammar, ASCII-decimal and hex-token grammars, bounded head/chunk-line accumulators (peak allocation stays within the session budget).
- Every refusal — limiter caps included — is journaled (`journal_refusal`); a burst that entered the release barrier never leaves the journal silent.
- The per-element release delay is bounded (≤ 5 000 ms): the delay parks the group's permits, budget and rate slot while it sleeps.

## Related Specs

- [README.md](README.md) — the ordinary request contour whose pre-connect order the burst mirrors.
- [../guardrails/README.md](../guardrails/README.md) — the pipeline evaluated per element; the `verify` risk class.
- [../guardrails/hitl.md](../guardrails/hitl.md) — the verify-class gates every profile (paranoid/normal) applies, and the module-added gate that covers `yolo`.
- [../context-projection.md](../context-projection.md) — the `race_preview`/`race_result` budget classes sized together.
- [../events.md](../events.md) — the `RaceBurstExecuted` payload.
