# ADR-003: guardrail AND-composition across three deterministic layers, with an asymmetric LLM judge

## Status

Accepted

## Context

A swarm of LLM agents probes an adversarial target, and every tool call is a potential policy decision: is this URL in scope, is this payload destructive, is this the module's business? Principle P3 states the hard rule: deterministic guardrails — a prompt is not a security measure. The requirements pull in two directions. The platform must guarantee a baseline nobody can weaken (scope, limits, the platform HTTP contour), while module authors must add their own rules (payload policies, crawl limits) without engine changes ([ADR-006](006-data-only-module-contract.md)). And the platform wants a probabilistic "second look" (an LLM judge) — without putting an LLM in the deny critical path, and without letting one unblock a deny. Canon: spec.md §13 D11/D12, architecture.md §6.5–§6.7.

## Decision

`GuardrailPipeline.evaluate(tool_name, tool_args)` runs three deterministic layers in a fixed order, AND-composed (D11):

1. **Layer 1 — platform invariants**: code, never configurable — the five rules of `src/swarmy/guardrails/invariants.py` (`invariant:platform-http` (network-bearing arguments must name a platform network tool), `invariant:scope`, `invariant:limits`, `invariant:timeout`, out-of-scope-target marks) plus the args scan-size cap (`invariant:args-scan-size-cap`, enforced in `GuardrailPipeline.evaluate` — `src/swarmy/guardrails/pipeline.py` — before any rule regex runs). No config key can weaken this layer.
2. **Layer 2 — engine rules** (`src/swarmy/guardrails/engine_rules.py`): the shipped rule set (SQLi TRUE-blocks, destructive payload patterns), disableable only as a whole.
3. **Layer 3 — module rules** (`src/swarmy/guardrails/dsl.py`, `guardrails.yaml`): declarative predicates (`any_param_matches`, `url_matches`, `header_matches`, `body_size_above`, `tool_in`) over the module's own tools.

A deny from any layer denies the operation — the call is not executed; allowing requires every layer to allow; first denial wins, and the feedback names the layer and rule. A violation is block + `GuardrailBlocked` event (journal-first) + projected feedback text to the agent; a forced override of a deterministic deny is an `OperatorDecision` (HITL) only (D12).

The **LLM judge** is an optional band layered after the deterministic layers, and it is asymmetric: it may `flag` (execute + journal a note) or `escalate_hitl` (block pending operator approval, closing a temporary class-level gate), but it **never unblocks or allows**. Pre-call it runs only for risk classes configured in `judge.tools`, only after layers 1–3 allowed; post-call it is fire-and-forget off the execution path. Any model failure or timeout is fail-closed — escalate (a low-confidence escalation degrades to a flag); an unparsable or unknown-verdict answer degrades to `flag` (execute + journal a note): never a silent allow, and never an outright swarm disruption. See [guardrails/README.md](../domains/guardrails/README.md).

## Consequences

**Positive**

- Deterministic, replayable verdicts: the same call always produces the same feedback, and every deny is auditable (layer + rule id + projected reason and args digest in the journal).
- Module flexibility without baseline erosion: modules add layer-3 rules but cannot touch layer 1; operator decisions only add constraints (a judge `reject` leaves a standing deny on the class).
- The judge adds LLM suspicion with no LLM in the deny critical path — model latency and failures can neither stall nor weaken a deterministic decision.
- The deny path itself is cheap and synchronous: bounded regex work only (bounded quantifiers, load-time backtracking analysis, the scan cap before any regex runs).

**Negative**

- More moving parts than a single check: three layers plus two judge bands plus an escalation registry with persistent replay — every new tool must be risk-classified and its argument shape must fit the predicates.
- AND-composition means a false positive in any layer (typically a module regex) blocks a legitimate probe; no layer can veto another layer's deny.
- Judge escalations cost operator attention: the class gate stays closed until an `OperatorDecision`, replayed from the facts ledger on resume.
- The fail-closed judge makes a broken or absent judge model escalate configured classes rather than allow silently — availability friction, chosen deliberately.

## Alternatives Considered

- **A single rule layer (module-only or platform-only).** Rejected (D11: "module-only/global-only — we lose either flexibility or baseline protection"): module-only loses the baseline — a missing, sloppy or malicious module would run with no scope/limit/HTTP-contour protections left; platform-only loses the flexibility — every module-specific payload policy would have to be hardcoded into platform code, contradicting the new-module-requires-no-engine-change contract ([ADR-006](006-data-only-module-contract.md)). Both halves are needed simultaneously, which is exactly what layering provides.
- **The LLM judge in the critical path (synchronous, deciding allow/block).** Rejected: an LLM between every tool call and its execution adds latency to every call, and any model failure forces an unsafe choice — fail-open (a probabilistic component gating the deterministic rules) or arbitrary deny (blocking legitimate work on a whim); it also contradicts P3's "a prompt is not a security measure" by making the security decision depend on model output. The judge instead runs only after the deterministic layers have already decided (pre-call band) or entirely off the path (post-call, fire-and-forget).
- **A judge able to unblock a deterministic deny.** Rejected: override authority would then belong to an LLM — precisely the component the target is trying to manipulate (prompt injection). Unblocking a deny is the operator's decision alone (hard invariant 5); the judge's asymmetry (can escalate, can flag, cannot allow) keeps every authority it has on the "add friction" side of that line.
