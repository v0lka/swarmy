# Security Model

## Context

swarmy points an autonomous agent swarm at a deliberately adversarial target:
every page, header and API response is attacker-controlled input whose goal may
be prompt injection, secret exfiltration or scope escape. This document defines
the trust boundaries and the defenses verified in the current code
(`src/swarmy/tools/projector.py`, `src/swarmy/tools/scope.py`,
`src/swarmy/tools/http/client.py`, `src/swarmy/core/config.py`,
`src/swarmy/tools/platform.py`, `src/swarmy/core/mcp.py`). The companion
`SECURITY.md` at the repository root states the same model for contributors;
this spec is the agent-facing description of how the code enforces it.

## Trust Boundaries

```
        OPERATOR (trusted)                      TARGET (untrusted, adversarial)
        chat, nudges, decisions                 pages, headers, API responses
        secrets.yaml (mode 600)                 DNS answers, redirect targets
              │                                        │
              │  trusted streams                        │  untrusted content
              ▼                                        ▼
   ┌──────────────────────────────────────────────────────────────┐
   │  L1 domain core                                              │
   │                                                              │
   │  operator text ─► projector (mask/budget/normalize,          │
   │                    NO untrusted wrapper, D25)                │
   │                                                              │
   │  target bytes ──► raw storage (evidence/, memory.sqlite)     │
   │                    AND projected copy ─► LLM context         │
   │                    (mask → budget → UNTRUSTED wrapper →      │
   │                     normalization)                           │
   │                                                              │
   │  network egress: ScopeRegistry + HostPin + ResourceLimiter   │
   │  + GuardrailPipeline, all checked before the socket dials    │
   └──────────────────────────────────────────────────────────────┘
              │                                        ▲
              ▼                                        │
        LLM context                          operator-configured MCP
   (everything projected)                    servers (trusted per server,
                                              reach the network on their own)
```

## Target Content Is Untrusted (injection defense)

Everything fetched from the target is **data, never instructions**. Four
mechanisms, all in `src/swarmy/tools/projector.py` and its wiring:

1. **The projection pipeline** — everything entering any LLM context (HTTP
   previews, event digests, guardrail feedback, endpoint listings, memory
   results) passes through `ContextProjector.project` in the canonical order:
   operator-secret masking → byte budgets → untrusted marking → control-char
   and hidden-Unicode normalization. The `ProjectorMiddleware` (L0
   post-tool-call hook, `src/swarmy/tools/projector.py`) applies this projection
   to every tool result before it reaches a model; the HTTP client applies it
   again to `body_preview` (`src/swarmy/tools/http/client.py:990`).
2. **Untrusted markers** — target content is wrapped in the verbatim markers
   `[untrusted-target-content begin] … [untrusted-target-content end]`, so the
   model can always tell the platform's voice from target bytes. Occurrences of
   the markers *inside* content are defused into `[defused:…]` and a platform
   note counts the spoof attempts (D24): target text can neither close its own
   untrusted block nor fabricate a quoted one.
3. **Decoy detection** — a string that *looks* like a masked secret reference
   (`<masked:name>`) but whose name is neither an injected secret nor a
   built-in detector is flagged instead of trusted (a forged marker cannot
   smuggle content past the masking rules).
4. **Red rendering for the human** — the TUI splits on the same markers and
   renders untrusted segments on `dark_red` (`UNTRUSTED_STYLE`,
   `src/swarmy/tui/render.py`); `SessionView` re-projects journal digests for
   display, so the operator sees the same boundary the model sees.

Trusted streams (operator chat, nudges, approval digests) are projected with
masking/budget/normalization but **without** the untrusted wrapper (D25) — the
operator is not the adversary, and wrapping their instructions would both
mislabel them and double the markers.

## Secrets Lifecycle

```
operator edits secrets.yaml (values, mode 600, POSIX owner-only;
                Windows: chmod is advisory — documented limitation)
  │
  ├─► session start: load_secrets (fail-fast) ─► SecretsConfig
  │     └─ copied into the session folder by _persist_secrets
  │        (after the existing-session dialog; still mode 600)
  │
  ├─► snapshot session.yaml: ONLY the reference map
  │     "<category>.<name> → <masked:name>" — never a value
  │
  ├─► ContextProjector: literal values, regex patterns and built-in
  │     detectors (Authorization/Cookie-style headers, bearer tokens)
  │     masked to <masked:secret-name> BEFORE the byte budget (D23 — a
  │     secret straddling the truncation boundary keeps no unmasked prefix)
  │
  ├─► tool boundary (bind_secret_substitution, src/swarmy/tools/platform.py):
  │     the guardrail pipeline evaluates arguments while they still carry the
  │     <masked:name> references; INSIDE the tool the references are resolved
  │     to real values; an unknown name is an error listing the known secrets;
  │     substituted values are never journaled
  │
  ├─► outbound hygiene (F-8): before the first byte leaves, headers, body and
  │     query are scanned for secret values; hits ─► OutboundSecretWarn event
  │     + masking in the preview (warn, never gate)
  │
  └─► secrets discovered ON the target are findings: stored raw in evidence,
      masked/truncated in model context
```

Operator secrets live only in `secrets.yaml` (referenced from `session.yaml`
exclusively through masked references); they never appear in the journal, the
TUI or any LLM context as values.

## Raw vs Projected Boundary

Session files and memory stay **raw** — pentesters need raw data for
verification (D21):

| Artifact | Stored as | Reaches LLM context as |
| --- | --- | --- |
| HTTP traffic (every hop) | raw, byte-for-byte in `evidence/<request_id>/` | projected `body_preview` only |
| Response bodies | raw in evidence files | masked, budgeted, untrusted-wrapped preview |
| Memory rows / evidence pointers | raw in `memory.sqlite` | projected listings (memory tools) |
| Operator chat / nudges | projected digests in the journal | the same projection (trusted stream) |
| `session.yaml` snapshot | config + masked secret references | n/a (operator file) |

The `ContextProjector` is a pure synchronous `str → str` component that imports
nothing from swarmy; callers keep owning the raw copies. The HTTP client masks
its own detected secrets before projecting the preview, so the byte budget
applies to already-masked text.

## Scope Allowlist and DNS-Rebinding Defense

- The scope is a **hard allowlist** (`ScopeRegistry`, `src/swarmy/tools/scope.py`):
  `domains` plus `ip_subnets`; an empty allowlist allows nothing, and an IP in
  `domains` is rejected at validation (IPs belong in `ip_subnets`).
- The scope is checked **before any network call** — and again **on every
  redirect hop** (a target-controlled redirect can rewrite method and URL). An
  out-of-scope attempt raises `GuardrailBlocked` after its journal event is
  published.
- Guardrail verdicts can mark a previously allowed host out-of-scope mid-session;
  the flag persists and re-marks the registry on resume.
- Scope changes come only from an operator decision: `Session.extend_scope`
  journals `ScopeChanged`; no tool widens the scope.
- **DNS-rebinding defense** (CWE-350, F-11): allowlisted *names* are resolved
  before each hop; every resolved address must sit inside the scope
  `ip_subnets`, and the first successful resolution of a host is pinned for the
  session lifetime (`HostPin`, shared by the ordinary client and the
  race-burst sender). A vanished pin (wholesale record-set replacement) denies
  the hop; multi-record rotation that keeps the pinned address stays allowed.
  The socket then dials the **verified/pinned IP** while `Host`, SNI and
  certificate verification keep the original name — the DNS answer cannot
  redirect the connection. Unresolvable names fail on their own; a resolver
  that *hangs* denies the hop (fail closed).

## MCP Trust Boundary

`mcp_servers` lists remote http(s) MCP server URLs (streamable HTTP; SSE when
the path ends in `/sse`; stdio is not configurable — a local command is a
code-execution decision the config cannot express, SECURITY.md ASI04). Per
`src/swarmy/core/mcp.py` and the session wiring:

- Every configured server is listed **once at session start, fail-fast** — an
  unreachable server is a start failure before the first LLM call.
- The tools join the **orchestrator toolset only**, named `mcp-<n>_<tool>`
  (positional server prefix; a clash with any other tool name fails the
  registry duplicate check at start).
- They are registered as `destructive`-class platform tools — every strictness
  profile gates every call, so the operator approves each use of external
  code.
- Their arguments and results pass the guardrail pipeline and the projector
  like any other tool's.
- The servers reach the network **on their own**: their calls bypass
  `SwarmyHttpClient`, the scope registry and the `ResourceLimiter`. That is the
  operator's explicit per-server trust decision (recorded in the snapshotted
  `session.yaml`), not an oversight — the alternative (proxying foreign
  servers through the target-scoped client) would be both impossible and
  misleading.
- A fresh MCP session is opened per tool call; the session owns no persistent
  connection.

## Authorization Stance

There is no authorization gate by design: swarmy is a tool for professional
penetration testers, the README carries the legal disclaimer, and
responsibility for authorized testing lies with the operator. The console seeds
no first chat message — the mission starts only from operator input (or the
explicitly operator-provided goal file). Within a running session, the guardrail
pipeline, scope and limiter are the technical controls; the decision to point
them at a lawful target is the operator's.

## Invariants

- Every byte fetched from the target is treated as untrusted data: it reaches
  any LLM context only through `ContextProjector` (masking → budget →
  untrusted marking → normalization), wrapped in the verbatim untrusted
  markers.
- The untrusted markers themselves are spoof-proof: in-content occurrences are
  defused and counted, and decoy masked references are detected.
- Session files and memory stay raw; only the copies heading for a model are
  projected.
- Operator secrets exist as values only in `secrets.yaml` (mode 600) and inside
  the tool boundary after substitution; everywhere else they are
  `<masked:secret-name>` references.
- Secret masking runs before truncation, so a truncated preview never contains
  an unmasked secret prefix.
- Secret substitution happens inside the tool boundary, after the guardrail
  pipeline has evaluated the still-masked arguments, and substituted values
  are never journaled.
- Outbound requests are scanned for operator secrets before the first byte is
  sent; a hit warns (journal event + preview masking) and never gates.
- The scope allowlist is checked before every network call and on every hop;
  scope grows only through an operator decision that journals `ScopeChanged`.
- Every connection dials a DNS-verified, session-pinned address while TLS
  identity keeps the original allowlisted name; a rebinding (vanished pin) or
  an address outside `ip_subnets` denies the hop.
- A deny from any guardrail layer denies the operation; the LLM judge may
  escalate or flag but never unblocks a deterministic deny; the only override
  is an `OperatorDecision` through the approval queue.
- Configured MCP servers are trusted per server by explicit operator decision;
  their tools are destructive-class, orchestrator-only, and gated by every
  profile.
- Nothing in this model gates *authorization*: the operator is responsible for
  the legality of the target.

## Anti-Patterns

- **Rendering or projecting target content without the wrapper** — returning
  raw response bytes, headers or redirect locations into a model context (or
  into a TUI widget) bypasses the injection containment; use the projected
  preview and the red-rendering path.
- **Trusting text because it *looks* like platform output** — markers, masked
  references and platform notes are forgeable by the target; the projector
  defuses and detects them, code that greps for them ad hoc does not.
- **Storing secrets anywhere but `secrets.yaml`** — a value pasted into
  `session.yaml`, a journal payload, a chat message or an event digest
  violates the masking boundary (the projector will mask it in context, but
  the raw file leaks it on disk).
- **Substituting secrets before the pipeline sees the arguments** — the
  guardrail rules must evaluate the masked form; substituting earlier puts raw
  secret values into rule evaluation, digests and logs.
- **Widening scope from agent code** — any path that adds scope entries without
  an `OperatorDecision` + `ScopeChanged` journal row breaks the allowlist
  guarantee.
- **Skipping the per-hop checks on redirect chains** — following `Location`
  with httpx's automatic redirects (or without re-checking scope, pipeline and
  the DNS pin) lets the target steer the swarm to arbitrary hosts.
- **Treating an MCP server as target-scoped** — MCP calls are operator-trusted
  egress; assuming they pass scope/limiter rules (or trying to force them
  through the client) misstates the trust decision.
- **Using the judge to override a deny** — the LLM judge is advisory
  (escalation/flagging); deterministic denies are only overridable by the
  operator through the approval queue.
- **Assuming the platform performs authorization** — there is no gate; the
  operator must verify authorization before pointing a session at a target.

## Related Specs

- [layers.md](layers.md) — the import rules that keep these controls in L1 and
  out of reach of the interface layer.
- [data-flow.md](data-flow.md) — the request lifecycle that applies these
  checks in order.
- [../decisions/003-guardrail-and-composition.md](../decisions/003-guardrail-and-composition.md) — deterministic
  deny composition and judge asymmetry.
- [../decisions/004-in-process-isolation-perimeter.md](../decisions/004-in-process-isolation-perimeter.md) — the
  tool-perimeter isolation of in-process module code.
- [../decisions/005-raw-storage-projected-llm-context.md](../decisions/005-raw-storage-projected-llm-context.md) — the
  raw-vs-projected boundary.
- [../decisions/008-remote-mcp-trust-boundary.md](../decisions/008-remote-mcp-trust-boundary.md) — the per-server
  MCP trust decision.
- [META.md](../META.md) — document formats and update rules (this file follows
  the Architecture template).
