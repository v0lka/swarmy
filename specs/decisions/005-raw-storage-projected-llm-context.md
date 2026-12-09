# ADR-005: raw storage, projection at the LLM boundary

## Status

Accepted

## Context

Two hard requirements collide. (1) A penetration test's findings must be **verifiable**: the operator needs byte-exact raw traffic (headers, bodies, redirect chains) to confirm a vulnerability, re-analyze it and cite it in the report — sanitizing or truncating data at rest destroys the evidence. (2) Everything entering an **LLM context** must be sanitized: the model is the prompt-injection surface (the target is an adversarial content source, P3), operator secrets must not leak to the LLM provider, and unbounded tool output would flood the context window. A single global policy cannot satisfy both; the question is where the sanitization boundary sits. Canon: spec.md §13 D21/D23/D24/D25, architecture.md §6.8.

## Decision

Storage stays **raw**; projection happens exactly at the LLM boundary (D21):

- Session files and memory store raw data: every HTTP hop's traffic is kept byte-for-byte in `evidence/<request_id>/`; memory rows and journal fields are unsanitized at rest. The only projected values stored are the `*_digest` fields of event payloads, projected at emit, and the deny `reason` of `GuardrailBlocked` rows (the pipeline projects it before journaling so a scope denial quoting a URL never leaks a secret).
- Everything entering any LLM context passes through `ContextProjector` (`src/swarmy/tools/projector.py`) in the canonical order: **mask** (injected operator secrets — literals longest-first, patterns, built-in Authorization/Cookie/bearer detectors) → **budget** (per-tool-class UTF-8 byte caps, never splitting a code point) → **untrusted wrapper** (`[untrusted-target-content begin/end]`, with in-content marker occurrences defused and counted, D24) → **normalize** (CRLF, hidden Unicode, control characters). Masking runs **before** the budget (D23): a secret straddling the truncation boundary never keeps an unmasked prefix.
- The projector is a pure `str → str` component importing nothing from swarmy, applied by `ProjectorMiddleware` (the post-tool-call hook on the orchestrator and every subagent), by the HTTP client on `body_preview`, and by the guardrail middleware on deny feedback. A projection failure is fail-closed: the result is withheld and replaced with safe feedback; the failure (tool name and exception) is logged and the raw output is never shown to the model.
- Trusted operator streams (chat, nudges, approval digests) are projected with masking/budget/normalization but without the untrusted wrapper (D25) — the operator is not the adversary.

See [context-projection.md](../domains/context-projection.md) for the pipeline this decision fixes.

## Consequences

**Positive**

- Verifiable findings: the exact bytes that produced a finding remain on disk; report evidence and operator review cite raw data; re-analysis after the fact is always possible.
- One sanitization boundary, one component: every producer routes through the same projector (middleware-enforced), so new tool code gets projection for free instead of each producer hand-rolling it.
- Masking-before-budget and marker defusing close the specific leak and spoof windows the review waves found (D23/D24: truncated secret prefixes, forged untrusted markers, decoy masked references).
- Fail-closed projection means a bug in sanitization withholds data instead of leaking it.

**Negative**

- Raw artifacts on disk are sensitive by nature: a session folder containing secrets discovered on the target must be protected by the operator (a discovered secret is a finding — stored raw in evidence, masked only in model context); the platform's file-level protection covers `secrets.yaml` (mode 600) alone.
- The invariant depends on every new model-bound path actually routing through the projector — the middleware covers tool results, but hand-written LLM calls in future code must respect the boundary (an architecture-review discipline, not a type-system guarantee).
- Projected context is lossy: byte budgets mean the model may see a truncated preview and must fetch more through tools; maintaining raw and projected copies of the same content costs memory and I/O per request.

## Alternatives Considered

- **Sanitized storage (store the projected form — one pipeline everywhere).** Rejected (D21): truncation and masking at rest would make findings unverifiable — the pentester could not confirm what the agent actually saw, re-run analysis on the full content, or cite exact bytes in the report; a secret discovered on the target (itself a finding) would be destroyed by masking before it could be documented.
- **No sanitization (raw context, trust the model).** Rejected: operator secrets would leak to the LLM provider verbatim — size truncation alone does not stop a credential-sized string from surviving intact (the explicit D21 rejection); unmarked target content is a direct prompt-injection channel against P3's "the target is an untrusted content source"; and oversized tool outputs would consume the context window, degrading the swarm's coordination to whatever the largest response is.
