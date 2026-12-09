# Context Projection

## Purpose

The `ContextProjector` is the single sanitization boundary for everything that enters any LLM context: HTTP previews, tool results, event digests, guardrail feedback, approval-card digests. Session files and memory stay **raw** (pentesters need raw data for verification); only model-bound text is projected (D21).

## Key Files

- `src/swarmy/tools/projector.py` — `ProjectorConfig`, `ContextProjector`, `ProjectorMiddleware`, the canonical markers and budget defaults (the whole domain in one module; it imports nothing from `swarmy`).
- `src/swarmy/core/config.py` — `ContextConfig`: the session `context.budgets` section.
- `src/swarmy/core/runtime.py` — the trusted operator stream (`mark_untrusted=False`, D25) and the non-marking projector for approval digests.
- `src/swarmy/tools/http/client.py`, `src/swarmy/tools/http/race.py` — consumers producing `body_preview` with the `http_preview`/`race_preview` tool classes.
- `src/swarmy/guardrails/pipeline.py` — `tool_args_digest`, the projected deny reason and the `GuardrailMiddleware` feedback projection.

## Core Types

```python
class ProjectorConfig(BaseModel):        # frozen, extra="forbid"
    budgets: dict[str, int] = dict(DEFAULT_BUDGETS)   # "<tool_class>_bytes" keys, >= 1
    default_budget_bytes: int = 4_000                 # ge=1; class without an entry

DEFAULT_BUDGETS = {
    "http_preview_bytes": 20_000,
    "memory_result_bytes": 8_000,
    "race_preview_bytes": 2_000,
    "race_result_bytes": 72_000,
}

UNTRUSTED_BEGIN = "[untrusted-target-content begin]"
UNTRUSTED_END   = "[untrusted-target-content end]"
```

`DEFAULT_BUDGETS` is pinned by `test_default_budgets_match_arch_12_1` and the marker strings by `test_marker_formats_are_verbatim` (`tests/unit/tools/test_projector.py`). `ContextProjector(config?|*, budgets?, secrets? (literal values, longest-first), secret_patterns? (regex sources, fail-fast), mark_untrusted=True)` exposes `project(text, *, tool_class?, mark_untrusted?, defuse_markers=True)` (full signatures in `src/swarmy/tools/projector.py`).

`ProjectorMiddleware(AgentMiddleware)` — the L0 application point: `awrap_tool_call`/`wrap_tool_call` rewrites every executed tool result's `ToolMessage` content (or the `ToolMessage`s carried in a state `Command`) through the projector before it reaches a model. `DEFAULT_TOOL_CLASSES = {"memory_search": "memory_result", "memory_get": "memory_result"}`; constructor `tool_classes` entries extend it; unknown tools fall to the default budget (`test_step1_unknown_tool_class_uses_conservative_default`).

## Flow

`project()` runs the four arch §6.8 steps in the **canonical order** —
enforced by `test_order_full_chain_composes_in_canonical_order` and
`test_order_masking_runs_before_budget` (`tests/unit/tools/test_projector.py`):

```
project(text, tool_class=...)
  ├─ (1) _mask_secrets        D23: masking BEFORE the budget
  │      injected literal secrets (longest-first) and patterns
  │      → "<masked:name>"; then the built-in detectors:
  │      (proxy-)authorization / cookie / set-cookie header lines
  │      (name-tied guard: a line is exempt from re-masking only when it
  │      already carries a masked reference this projector could produce),
  │      bearer tokens (8+ chars, scheme kept, token masked)
  ├─ (2) _apply_budget        truncate to budget_for(tool_class) UTF-8 bytes,
  │      never splitting a code point; append
  │      "\n[truncated N bytes]" — the full content stays in evidence
  ├─ (3) _mark_untrusted_target   wrap in UNTRUSTED_BEGIN … UNTRUSTED_END;
  │      in-content occurrences of either marker are first defused (D24):
  │      "[untrusted-target-content end]" → "[defused:untrusted-target-content
  │      end]" — the replacement never contains the original marker —
  │      and the platform note after the end marker counts them:
  │      "\n[note: N untrusted-marker spoof attempts defused]"
  └─ (4) _normalize           CRLF and lone CR → LF; hidden Unicode
         (zero-width, BOM, biDi controls) and control characters
         (C0 except \t\n, C1, DEL) escaped as visible "\uXXXX"
```

The two ordering rules that matter:

- **Masking before budget (D23)** — a secret straddling the truncation boundary can never keep an unmasked prefix in the model context; the budget counts masked-text bytes (`test_step2_no_secret_fragments_when_budget_cuts_mid_secret`).
- **Defusing inside the wrapper (D24)** — target text can neither close its own untrusted block nor fabricate a quoted one; the platform's own markers stay verbatim (`test_step3_in_content_end_marker_is_defused`, `test_step3_multiple_spoof_attempts_are_counted`).

The trusted operator stream (D25): operator-authored text (`deliver_operator_message`, orchestrator notifications, queued operator messages in the runtime) is projected with `mark_untrusted=False` — masking, budget and normalization still run, but the §6.8 wrapper stays off. The wrapper separates the platform's voice from target content; wrapping the operator's own instructions as "untrusted target content" would mislabel them and double the markers when the TUI re-projects the journal digest.

`ProjectorMiddleware` application points (enforced by
`tests/unit/tools/test_projector_middleware.py`):

- every executed tool result passes through it (post-tool-call hook on the orchestrator and every subagent);
- the deny path is **not** covered here — a deny short-circuits the handler, so `GuardrailMiddleware` projects the feedback text itself (see [guardrails/README.md](guardrails/README.md));
- a projection failure is fail-closed: the result is replaced by `[projection failed] The tool result could not be sanitized for the model context and was withheld. …`, the failure is logged (`LOG.exception` with the tool name and the exception) and the raw output is never shown to the model;
- non-text content blocks pass untouched; state updates other than `ToolMessage` content (artifacts, evidence ids) are left raw (D21).

## Invariants

- Everything entering any LLM context passes through `ContextProjector`; session files and memory stay raw (D21).
- The four steps run in the canonical order — masking before budget, marking before normalization — enforced by the `test_order_*` tests (`tests/unit/tools/test_projector.py`).
- A budget is always applied: a tool class without an entry falls back to `default_budget_bytes` (fail-safe against oversized tool output flooding the model context) — `test_step1_unknown_tool_class_uses_conservative_default` / `test_budget_for_resolves_keys_and_default`.
- In-content occurrences of the untrusted markers are always defused on model-bound streams (the display layer is the only consumer passing `defuse_markers=False` so genuine markers survive for rendering) — `test_step3_defusing_can_be_disabled_for_the_display_layer`.
- The middleware is fail-closed: a projector failure replaces the result with safe feedback, never the raw output — `tests/unit/tools/test_projector_middleware.py`.
- The projector module imports nothing from `swarmy` — secret rules are injected at construction (arch §2.5 boundary) — enforced by `test_projector_module_imports_nothing_from_swarmy` (`tests/unit/test_architecture.py`).
- Invalid `secret_patterns` regexes raise at construction — fail-fast at session start, never mid-session — `test_step2_invalid_secret_rules_fail_fast`.
- Digests journaled by guardrails (`tool_args_digest`) and the HTTP client (`masked_args_digest`) are §6.8 projections — no verbatim operator secret reaches the journal — enforced by `tests/unit/guardrails/` and `tests/unit/tools/http/test_client.py`.

## Configuration

The session `context` section (`ContextConfig` in `src/swarmy/core/config.py`):

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `budgets` | `dict[str, int]` | `DEFAULT_BUDGETS` (see Core Types) | `"<tool_class>_bytes"` → byte budget; every value must be ≥ 1 |

`default_budget_bytes` is a `ProjectorConfig` field (4 000 by default), not a `session.yaml` key. The two race classes are sized together: `race_result_bytes` (72 000) ≥ 30 × (preview + record overhead) so a worst-case n=30 group's aggregate result never has its JSON cut mid-structure, while both stay an order of magnitude below the sequential-baseline equivalent (n × `http_preview`).

## Extension Points

- A new tool class needs only a `budgets` entry (`"<class>_bytes"`); the projector resolves it via `budget_for`.
- A new budget mapping for middleware: pass `tool_classes={"tool_name": "class"}` to `ProjectorMiddleware` — entries extend `DEFAULT_TOOL_CLASSES`.
- Value shapes no literal can cover (rotating session cookies): declare `secret_patterns` (name → regex source); literal rules sort longest-first so overlapping values never leave a residual fragment.
- A stream that is not target-derived: pass `mark_untrusted=False` per call (the constructor switch stays on for everything else).

## Related Specs

- [http-perimeter/README.md](http-perimeter/README.md) — `body_preview` production at the end of the request pipeline.
- [guardrails/README.md](guardrails/README.md) — deny-feedback and digest projection (the deny path bypasses the post-tool-call hook).
- [guardrails/hitl.md](guardrails/hitl.md) — the operator-facing approval digest (masking/budget/normalization, no untrusted wrapper).
- [events.md](events.md) — journalled payloads carry projected digests and reasons.
- [session/runtime.md](session/runtime.md) — the trusted operator stream and the non-marking fallback projector.
- [../architecture/security-model.md](../architecture/security-model.md) — the raw-vs-sanitized data boundary.
- [../decisions/005-raw-storage-projected-llm-context.md](../decisions/005-raw-storage-projected-llm-context.md) — the raw-storage / projection-boundary decision this domain implements.
