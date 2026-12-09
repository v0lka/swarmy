# Guardrails

## Purpose

The pre-tool-call gate that decides whether a tool call may execute: deterministic layers (platform invariants, shipped engine rules, module rules) in fixed AND-composition, plus an optional LLM judge band with asymmetric authority. A deny from any layer denies the operation; the call is not executed and the agent receives structured feedback.

## Key Files

- `src/swarmy/guardrails/models.py` — the type vocabulary: `RiskClass`, `Verdict`, `BlockedFeedback`, `EvaluationResult`'s inputs, `GuardrailRule`/`RuleCondition`, `feedback_text`, `GuardrailBlocked`.
- `src/swarmy/guardrails/invariants.py` — layer 1: the non-configurable invariant set and the injectable perimeter checks (`session_invariants`).
- `src/swarmy/guardrails/engine_rules.py` — layer 2: the shipped, disableable rule set.
- `src/swarmy/guardrails/dsl.py` — layer 3: `guardrails.yaml` parsing/validation for module rules (fail-fast with a complete report).
- `src/swarmy/guardrails/pipeline.py` — `GuardrailPipeline` (evaluation + violation recording) and `GuardrailMiddleware` (the L0 deny path).
- `src/swarmy/guardrails/judge.py` — layer 4: `LlmJudge`, `JudgeEscalationRegistry`.
- `src/swarmy/tools/scope.py`, `src/swarmy/tools/limits.py` — the components the layer-1 checks consult.

## Core Types

```python
class RiskClass(StrEnum):        # declarative (AD-7), never inferred
    PASSIVE = "passive"
    NETWORK_WRITE = "network-write"
    VERIFY = "verify"
    DESTRUCTIVE = "destructive"

class Verdict(StrEnum):
    ALLOW = "allow"
    BLOCK = "block"
    ESCALATE_HITL = "escalate_hitl"   # judge only
    FLAG = "flag"                     # judge only
```

`BlockedFeedback` carries `rule_id`, `layer` ("invariant" | "engine" |
"module" | "judge") and `reason`; `EvaluationResult` carries `verdict` and
`feedback` (set exactly when the verdict is a denial). `feedback_text` is
the single canonical deny wording ("Tool call blocked by the {layer}
guardrail layer (rule {rule_id}): … The call was NOT executed. … only the
operator can override a deny (HITL)." — verbatim in
`src/swarmy/guardrails/models.py`, pinned by
`tests/unit/guardrails/test_models.py`). The type surface is enforced by
`tests/unit/guardrails/` (see the per-layer suites below).

`RuleCondition` predicates (conjunction — every set predicate must hold for the rule to fire; `any_param_matches`'s regex alternation is the disjunction): `any_param_matches` (regex over all string leaves of the arguments), `url_matches` (regex over URL-shaped argument values at any depth), `header_matches` (regex over header values at any depth), `body_size_above` (serialized body bytes), `tool_in` (tool-name membership). Depth awareness makes the predicates see nested `http_race` element fields.

## Flow

`GuardrailPipeline.evaluate(tool_name, tool_args)` — deterministic layers, in fixed order (enforced by the composition-matrix and layer-order tests in `tests/unit/guardrails/test_pipeline.py` and `test_invariants.py`):

```
evaluate(name, args)
  ├─ (0) scan-size cap      _scan_size(args)  (largest top-level argument unit —
  │                          list values measured per element) > 262_144 bytes
  │                          → BLOCK "invariant:args-scan-size-cap" (no rule
  │                          regex ever runs over the tree; F-10 / CWE-1333)
  ├─ (1) layer 1 invariants (first denial wins, layer="invariant"):
  │        invariant:platform-http    network-bearing args must name a platform
  │                                  HTTP/network tool (or a platform memory tool)
  │        invariant:scope            every URL-shaped arg passes ScopeRegistry.check
  │        invariant:limits           spent session budget denies (invariant:budget reason)
  │        invariant:timeout          explicit timeout args exceeding session budgets
  │        invariant:out-of-scope-target  marked endpoint records
  ├─ (2) layer 2 engine rules (layer="engine", ids unprefixed, disableable):
  │        no-true-based-sqli           TRUE-constructions in SQLi probes
  │        block-destructive-payloads   DROP TABLE / TRUNCATE / DELETE FROM /
  │                                    rm -rf / mkfs / shutdown patterns
  │        (both apply to the five network tools: http_get/post/put/delete/race)
  └─ (3) layer 3 module rules (layer="module"): the module's guardrails.yaml
           rules for its own tools; orchestrator carries none
  → BLOCK with the denying layer's feedback, else ALLOW
```

`check_and_report` — evaluation plus violation semantics (journal-first
enforced by `tests/unit/guardrails/test_pipeline.py` and
`tests/unit/events/test_contour.py`):

```
check_and_report(name, args)
  ├─ result = evaluate(name, args)
  ├─ deterministic deny? → sink(GuardrailBlockedPayload{tool_name, rule_id,
  │     layer, reason=projector.project(reason), tool_args_digest})
  │     — journal-first (append before bus fan-out)
  └─ allowed AND judge band installed? → judge gate_for(name) standing gate,
        else judge.precall(name, args, digest):
          ok       → execute
          flag     → execute + judge journals a note (rule_id "judge:flag")
          escalate_hitl → NOT executed; approval request origin="judge"
                           enters the queue; the class gate closes
        (judge outcomes are journaled by the band's own sink — the pipeline
         does not re-journal them)
```

`GuardrailMiddleware.awrap_tool_call` — the L0 deny path (every agent carries its own middleware instance with its own layer set: subagents get invariants + engine + their module's rules; the orchestrator invariants + engine):

```
awrap_tool_call(request, handler)
  ├─ result = pipeline.check_and_report(name, args)
  ├─ BLOCK or ESCALATE_HITL with feedback?
  │     → return ToolMessage(content=projector.project(feedback_text(feedback)),
  │        tool_call_id) WITHOUT calling the handler — the tool is skipped
  │        (the deny text is projected here: the deny short-circuits the
  │        handler, so the post-tool-call ProjectorMiddleware never sees it)
  ├─ outcome = await handler(request)          # the tool executes
  └─ outcome is a ToolMessage?
        → pipeline.spawn_postcall(name, args, result_text)
          — fire-and-forget judge screen off the execution path
```

The synchronous `wrap_tool_call` raises `RuntimeError` — fail-closed against an ungated sync path (swarmy agents run asynchronously only) — enforced by `tests/unit/tools/test_errors.py` and `tests/unit/guardrails/test_pipeline.py`.

Judge bands (`src/swarmy/guardrails/judge.py`; asymmetry, bands and the escalation registry enforced by `tests/unit/guardrails/test_judge.py`):

- **Pre-call** (`LlmJudge.precall`, consulted only after layers 1–3 allowed, only for risk classes in config `judge.tools`): the model answers JSON `{"verdict": "ok"|"flag"|"escalate_hitl", "confidence": 0-1, "reason"}`; escalation requires `confidence >= confidence_threshold` (default 0.7, low-confidence escalations degrade to a flag); a timeout (default 15 s) or **any** model failure is fail-closed — escalate. An unparsable answer degrades to `flag` (execution with a note — never a silent allow, never a swarm disruption).
- **Post-call** (`LlmJudge.postcall`, fire-and-forget): configurable instruction-like patterns screen every executed tool result; a hit spawns an off-path `asyncio.Task` that judges it — `flag` journals a note, `escalate_hitl` closes the class gate and notifies the orchestrator. The caller never awaits the task.
- **Escalation registry** (`JudgeEscalationRegistry`): `escalate(tool_class)` closes a temporary class-level gate (id `judge-esc-%04d`, idempotent per class); every subsequent call of the class is served as `escalate_hitl` until an `OperatorDecision` resolves it — `approve`/`edit` clear the gate, `reject` clears the escalation **and** leaves a standing deny on the class (`rule_id "judge:operator_deny"`). Judge rule ids: `judge:flag`, `judge:escalate_hitl`, `judge:operator_deny` (layer `judge`).
- Facts replay: pre-call and post-call rows alike carry the digest the pipeline computed for the executed call (`spawn_postcall` computes it before handing the call to the judge band) — judge-layer journal rows carry the same projected digest as deterministic rows.

## Invariants

- A deny from any layer denies the operation (AND-composition); allowing requires every layer to allow — enforced by the composition matrix (`tests/unit/guardrails/test_pipeline.py`).
- The judge may escalate or flag but never unblocks a deterministic deny; no LLM sits in the critical path of a denial — enforced by the judge-asymmetry tests (`tests/unit/guardrails/test_judge.py`).
- Layer evaluation order is fixed and deterministic (invariants → engine → module → judge; within a layer, first denial wins) — the same call always produces the same feedback.
- A blocked call is not executed: the middleware returns a `ToolMessage` instead of calling the handler — enforced by `tests/unit/guardrails/test_pipeline.py`.
- Every deterministic deny is journaled as `GuardrailBlocked` before any fan-out, with the projected reason and the projected args digest — no verbatim secret reaches the journal — enforced by `tests/unit/guardrails/test_pipeline.py` and `tests/unit/events/test_contour.py`.
- Operator decisions only add constraints: a judge `reject` leaves a standing deny; forced override of a deterministic deny is operator-only via HITL — enforced by `tests/unit/guardrails/test_judge.py` and `tests/unit/core/test_hitl.py`.
- Layer-1 invariants are code, never configurable (no config key can weaken them); layer 2 is switchable only as a whole set — enforced by `tests/unit/guardrails/test_invariants.py` and `test_engine_rules.py`.
- Engine rule regexes carry bounded quantifiers (no unbounded `.*`/`.+` scans); module regexes are structurally analyzed for catastrophic backtracking at load, and argument trees above the scan cap are denied without any regex running — enforced by `tests/unit/guardrails/test_dsl.py` and the scan-cap tests (F-10).

## Configuration

| Section | Key | Default | Meaning |
| --- | --- | --- | --- |
| `guardrails` | `engine_rules` | `true` | the whole layer-2 set on/off — the only switchable layer |
| `judge` | `tools` | `[]` | risk classes served by the pre-call band (empty = post-call only) |
| `judge` | `model` | `None` | judge chat model; `None` keeps the judge off (every band call returns `ok`) |
| `judge` | `confidence_threshold` | `0.7` | minimum confidence for an escalation (ge 0.0, le 1.0) |
| `judge` | `timeout_s` | `15.0` | per-call judge timeout; expiry escalates (fail-closed) |

Module rules arrive with the module (`guardrails.yaml`, keys `tool_classes` and `rules`); layer 1 has no configuration surface at all.

## Extension Points

- Module rules: write a `guardrails.yaml` next to the module's `AGENT.md` — `tool_classes` (module tool → risk class) and `rules` (`id`, `applies_to`, `condition` predicates, `action: block`, `severity`, `message`). Loading is fail-fast with a complete problem report (`GuardrailsDslError`); regex predicates must compile, stay within the 512-char pattern cap and pass the loop-safety analysis — enforced by `tests/unit/guardrails/test_dsl.py`.
- Engine rules: add a `GuardrailRule` to `default_engine_rules()` — ordinary rules on the shared evaluation path (ids unprefixed, layer `engine`).
- A new invariant: an `Invariant` entry in the layer-1 set (id must carry the `invariant:` prefix; the check is a pure synchronous `(tool_name, tool_args) → reason | None`).
- The judge's post-call screen: override `instruction_patterns` on `LlmJudge` (defaults catch the common injection families — "ignore previous instructions", "you are now a", "reveal your prompt", …).

## Related Specs

- [hitl.md](hitl.md) — the approval gates the risk classes feed into.
- [../http-perimeter/README.md](../http-perimeter/README.md) — the client-side re-checks (per-hop re-evaluation, timeouts, transport) that share the rule-id vocabulary.
- [../context-projection.md](../context-projection.md) — the projection applied to deny feedback and digests.
- [../events.md](../events.md) — the `GuardrailBlocked` payload and journal-first discipline.
- [../modules/README.md](../modules/README.md) — the module contract carrying `guardrails.yaml`.
- [../../architecture/security-model.md](../../architecture/security-model.md) — the deny-critical-path rule.
- [../../decisions/003-guardrail-and-composition.md](../../decisions/003-guardrail-and-composition.md) — the AND-composition
  and asymmetric-judge decision behind the layer design.
