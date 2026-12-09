# ADR-006: the data-only subagent module contract (no engine changes to add a module)

## Status

Accepted

## Context

The platform's stated primary extension mechanism is specialized subagent modules written by operators or third parties (recon, detectors, attack-tree builders). Design principle P2 makes it a hard requirement: **extensibility without engine changes** — the engine does not change when modules are added. The tension: modules must carry real behavior (custom tools, prompts, guardrail rules, skills, event types) without receiving any code-level hook into the engine, loader or graph — otherwise every module becomes a fork of the platform's security posture, and the single L0 seam ([ADR-001](001-deepagents-harness-pin.md)) becomes unauditable. Canon: spec.md §1.3 P2 and §8, architecture.md §8.2–§8.4.

## Decision

A module is **data, declaratively described** — a directory the loader turns into an L0 `SubAgent` dict:

- `AGENT.md` is the manifest: strict Pydantic frontmatter (`name`, `description`, optional `model`, `mode: isolated|fork`, add-only `interrupt_on`, `events`, `platform_tools`, `guardrails`, `result`), `extra="forbid"`; the body is the system prompt. Behavioral inputs are declarations, not code hooks.
- `tools/` carries fully typed Python functions (annotated signatures, LLM-facing docstrings, no `Any`); the loader imports them under generated `sys.modules` names, validates them, and resolves their risk class (`guardrails.yaml tool_classes` override → the `swarmy_risk_class` attribute → default `destructive`, D34).
- `skills/` and `guardrails.yaml` are declarative containers (agentskills.io layout; the rule DSL) — validated and mounted by the platform, never executed as configuration logic.
- New event types are a payload Pydantic class in the module's `tools/event_models.py` plus the type name in the manifest `events` list; registration is performed **by the loader**.
- The engine never sees modules: `ModuleLoader` assembles the SubAgent dicts and hands them to `Engine.build`; `swarmy.modules.*` must not import `swarmy.core.engine` (architecture-test-enforced).
- Everything cross-cutting — the platform toolset, the middleware stack, the interrupt matrix — is assembled by the platform from the declarations; a module changes its own behavior, never the platform's.

See [modules/README.md](../domains/modules/README.md) and [module-platform.md](../contracts/module-platform.md) for the contract this decision defines.

## Consequences

**Positive**

- Adding a module is dropping a folder: the loader discovers it by scan; no engine, loader or registry code changes (P2 satisfied and pinned by the import rule "modules must not import `core.engine`").
- The contract is auditable as data: manifests, typed tools and declarative rules are reviewable without executing them, and every declared input is validated fail-fast into one `ModuleLoadError` before the first LLM call (invariant 9).
- The security-relevant behavior (toolset, middleware, gates, risk classes) stays platform-owned: a module cannot weaken the baseline, only add constraints (add-only gates, own-tools-only rules, own-events-only emission).
- The built-ins and the virtual `generalist` flow through the same assembly path, so the contract is its own reference implementation.

**Negative**

- Expressiveness ceiling: a module cannot alter orchestration, add middleware, extend the platform toolset beyond the manifest `platform_tools` opt-in list, or react to platform lifecycle events — anything cross-cutting is by definition a platform change. Deliberate (it protects the guardrail/projector stack from module interference), but it also means a legitimate "I need a custom hook" request becomes a platform feature request.
- The loader carries a large, strict validation surface (manifest shape, typing checks, AST scans, event and gate cross-checks, description caps) — most of the contract's complexity is concentrated in one place.
- Module authors get no gradual typing: untyped or `Any`-bearing tools fail the load; the strictness is the price of the typed perimeter.

## Alternatives Considered

- **A plugin API with code hooks (entry points, lifecycle callbacks, per-module middleware registration).** Rejected: code hooks run module code inside the engine's trust boundary — every hook is a security-review surface and a permanent compatibility promise, and a module could then alter guardrails, middleware or the tool perimeter itself (the layer-1 invariants must stay unreachable from module code, [ADR-003](003-guardrail-and-composition.md)). It also inverts P2: with hooks, modules *do* change engine behavior, and "hidden orchestration logic outside the L0 graph" — a listed anti-pattern — becomes legal. The declarative perimeter keeps the engine's behavior a function of platform code alone.
- **Subclassing the engine (per-module engine variants, or a module-provided `Engine` subclass).** Rejected: the single `create_deep_agent` call site would multiply into per-module combinations — unauditable and untestable as a whole — and every upstream deepagents change would ripple through every subclass; the recompile-on-the-same-connection semantics (profile/mode switches preserving thread state and pending interrupts) would become per-variant behavior. Engine assembly stays platform-owned so the L0 seam stays one seam.
- **Configuration-only modules (manifest without `tools/`).** Rejected as the *only* mechanism: detectors need real custom logic (parsers, marker generation, response diffing) that no frontmatter vocabulary can express; typed tool functions are the minimal code surface that carries such logic while remaining data to the platform (validated, statically scanned, risk-classified). A configuration-only module remains a valid *subset* — a module may indeed ship no tools.
