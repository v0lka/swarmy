# Modules

## Purpose

The subagent module contract — the platform's primary extension mechanism. A module is a directory (`AGENT.md` + optional `tools/`, `skills/`, `guardrails.yaml`) that becomes one specialist subagent of the swarm; the `ModuleLoader` scans the shipped built-in directory and the operator's `agents_dirs`, validates everything fail-fast, and assembles the L0 `SubAgent` dicts. Adding a module requires no engine changes.

## Key Files

- `src/swarmy/modules/manifest.py` — `AgentModuleManifest` (the strict `AGENT.md` frontmatter model), `ResultSpec`, `parse_agent_module` (frontmatter split → manifest + system prompt).
- `src/swarmy/modules/loader.py` — `ModuleLoader` (scan → import → validate → assemble), the AST deny-list scans, the skills-route rules, `module_skills_route`, `OPT_IN_PLATFORM_TOOLS`.
- `src/swarmy/modules/registry.py` — `ModuleRegistry`, `LoadedModule`, `VirtualAgent`, `ModuleLoadError` (the aggregated fail-fast report).
- `src/swarmy/modules/generalist.py` — the platform virtual `generalist` (see [builtins.md](builtins.md)).
- `src/swarmy/guardrails/dsl.py` — `parse_module_guardrails` (`guardrails.yaml` → `ModuleGuardrails`).
- `src/swarmy/tools/registry.py` — `ToolRegistry`, `RESERVED_TOOL_PREFIXES`, `declared_risk_class` (the deferred flush target).
- `agents/` — the shipped reference modules (crawler, xss-detector, race-detector; see [builtins.md](builtins.md)).
- `src/swarmy/core/session.py` — `_module_platform_toolset`: the per-module platform toolset wiring (emit binding, HTTP tools, opt-in `http_race`).

## Core Types

```python
class AgentModuleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str
    model: str | None = None
    mode: Literal["isolated", "fork"] = "isolated"
    interrupt_on: dict[str, bool] = Field(default_factory=dict)
    events: list[str] = Field(default_factory=list)
    platform_tools: list[str] = Field(default_factory=list)
    guardrails: str = "./guardrails.yaml"
    result: str | None = None
```

The field semantics (enforced by `tests/unit/modules/test_manifest.py`):

- `description` normalization (`normalize_description`): control characters (including newlines) become spaces, whitespace runs collapse, embedded §6.8 untrusted markers are defused (`[defused:…]`); an over-length description (≤ 400 chars after normalization, `MAX_DESCRIPTION_CHARS`) is a **validation error**, never a silent truncation — the model-facing cap bounds a module author's reach into the orchestrator's trusted instruction block.
- `result` shape: `^(?P<module_name>[A-Za-z0-9][A-Za-z0-9_-]*)/tools/result\.py:(?P<class_name>[A-Za-z_][A-Za-z0-9_]*)$` — only the shape is validated in the manifest; the loader imports the pydantic class and passes it to L0 as `response_format`.
- `interrupt_on` is add-only (see step 17 below); `events` is checked against the `EventRegistry`; `platform_tools` is the opt-in set (AD-15).
- `tools/` and `skills/` are deliberately **not** frontmatter fields — the loader attaches those folders automatically.
- `LoadProblem(source, message)` renders as `"<source>: <message>"`; `ModuleLoadError(problems)` carries every problem of every module in one error: `module loading failed, N problem(s): …`.
- `LoadedModule` — manifest, system prompt, path, `source` (`"builtin"` or `"module:<dir>"`), own tool functions, `ModuleGuardrails | None`, the assembled `subagent` dict. `VirtualAgent` — the same minus path, `source`, tools and `guardrails` (platform-defined: manifest, system_prompt and the `subagent` dict only).
- `ModuleRegistry` — `modules()` is the on-disk roster (the skills composite is built from it); `names()`/`subagent_dicts()`/`__len__`/`__contains__` cover modules **and** virtual agents — one delegation surface for L0.

## Flow

`ModuleLoader.load()` — one run, in order (enforced by `tests/unit/modules/test_loader.py`):

```
load()
  ├─ EventRegistry.reset()          one load = one taxonomy: the process-global
  │                                 registry resets to the built-in types so a
  │                                 failed/repeated load cannot poison later loads
  ├─ scan roots                     built-ins: <pkg>/agents (wheel) or <repo>/agents
  │                                 (checkout); empty or missing = a LoadProblem
  │                                 ("builtins", broken installation). User dirs:
  │                                 every immediate subdir with an AGENT.md; a
  │                                 missing root is a LoadProblem
  ├─ for each module (built-ins first, then user dirs):  _load_module
  ├─ problems? → raise ModuleLoadError — the abort path registers nothing
  ├─ generalist assembled (after a clean pass, before the flush)
  ├─ _flush_tool_registrations(state)   deferred batches → ToolRegistry, only
  │                                 on the all-clean path (#44)
  └─ ModuleRegistry.register(...) + register_virtual(generalist)
```

`_load_module` per directory, in code order (the 18-step chain; the
platform-tool half of each step is owned by
`Session._module_platform_toolset`, see
[../session/README.md](../session/README.md)):

```
1  parse AGENT.md            frontmatter → manifest, body → system prompt
                             (ManifestError collected, never raised)
2  name collision            built-in name → AD-4 error (no override);
                             duplicate user name → error
3  platform_tools            every entry ∈ OPT_IN_PLATFORM_TOOLS ({"http_race"});
                             unknown or duplicate entries are problems
4  platform toolset          factory(name, declared events, declared platform
                             tools) — the session binds memory_*/update_finding_
                             status/http_get/post/put/delete/session_info,
                             an emit_event restricted to allowed_types=events
                             (present when the module declares at least one
                             event), and http_race only when opted in
5  import tools/*.py         spec_from_file_location under a unique
                             _swarmy_module_<name>_<serial> sys.modules entry —
                             never sys.path. __init__.py/event_models.py/
                             result.py are not tools but still AST-scanned
6  validate tools            non-empty docstring, every parameter + return
                             annotated (get_type_hints), no Any /
                             dict[str, Any] nested anywhere
7  AST deny-list scan        imports: socket, urllib, http.client, httpx,
                             aiohttp, requests, subprocess; from-imports
                             os.system/popen, asyncio.open_connection/
                             start_server. Call shapes: os.system(…),
                             os.popen(…), asyncio.open_connection(…),
                             asyncio.start_server(…)
8  reserved prefixes         module tool names may not start with memory_,
                             event_, session_ (checked at collect time)
9  event models              tools/event_models.py: public BaseModel subclasses
                             defined in the file register under their class name
10 declared events           each manifest event must be registered; the ten
                             platform-only types (TargetSet, ScopeChanged,
                             GuardrailBlocked, TaskRequested, TaskCompleted,
                             SubagentNudged, OperatorMessage, OperatorDecision,
                             OutboundSecretWarn, RaceBurstExecuted) are rejected
11 skill script scan         skills/**/*.py gets the same static scan (step 7)
12 skills route              a skills/ dir requires a segment-safe name
                             ([A-Za-z0-9][A-Za-z0-9_-]*); mode: fork cannot
                             carry skills/ at all
13 guardrails.yaml           parsed into ModuleGuardrails; applies_to must name
                             real session tools; tool_classes may classify only
                             the module's own tools
14 collect tools             deferred ToolSpec batch + risk_overrides (the
                             tool_classes map) for _build_subagent
15 resolve result            import tools/result.py; the class must be a
                             pydantic BaseModel subclass
16 resolve risk classes      tool_classes override → the tool's swarmy_risk_class
                             attribute → the ownership-aware default: platform
                             tool → passive, module tool → DESTRUCTIVE
                             (a forgotten declaration fails toward gating)
17 manifest gates            interrupt_on may only ADD gates (a False entry on a
                             profile-gated class fails the load); a gate naming a
                             tool outside the toolset fails; an opted-in
                             verify/destructive platform tool ungated by the
                             profile must declare its own interrupt_on gate
18 build SubAgent dict       keys: name, description, system_prompt, mode,
                             tools (platform + module), middleware
                             [GuardrailMiddleware, ProjectorMiddleware,
                             NudgeMiddleware, ToolErrorFeedbackMiddleware],
                             interrupt_on (profile gates, manifest additions),
                             skills (["/module-skills/<name>/"] when present),
                             response_format, model (only when set)
```

Registry lifecycle: `EventRegistry.reset()` at every `load()` start; tool registrations are **deferred** — collected per module and written once by `_flush_tool_registrations`, only after all modules loaded clean, so an aborted load leaves the session `ToolRegistry` untouched (a retry cannot hit stale duplicates). `ModuleRegistry.register`/`register_virtual` re-check the event contract and name collisions independently (defence in depth).

## Invariants

- Every problem of every module is collected into **one** `ModuleLoadError`; a problem in one module never stops collecting the problems of the others — enforced by `tests/unit/modules/test_loader.py`.
- The abort path registers nothing: no tools, no event models, no subagents survive a failed load — enforced by the deferred-flush tests (`tests/unit/modules/test_loader.py`).
- A user module cannot shadow a built-in module (AD-4) and cannot shadow the platform `generalist` — both are fail-fast collisions.
- Module tool code is imported in-process under generated `sys.modules` names; it is never placed on `sys.path`.
- Module tools reach the target only through the platform HTTP contour; the AST deny-list (imports + call shapes) is the deterministic enforcement point of that rule — enforced by the deny-list tests (`tests/unit/modules/test_loader.py`).
- A module tool without a declared risk class defaults to `destructive` — the most gated class — so a forgotten declaration fails toward operator approval, never toward silent execution.
- Reserved platform prefixes (`memory_`, `event_`, `session_`) are forbidden in module tool names; tool-name collisions across modules fail at flush time.
- Declared events must be registered in the `EventRegistry`; platform-only audit types can be neither declared nor emitted by a module — enforced by `tests/unit/events/test_emit.py` and the loader's event tests.
- `interrupt_on` is add-only: the manifest may gate a tool the strictness profile leaves passive, but never un-gate a profile-gated tool (operator primacy) — enforced by `tests/unit/modules/test_loader.py`.
- A `mode: fork` module carries no `skills/` (a fork inherits the orchestrator's skills; the directory would be a silent no-op) — enforced by the fork+skills tests.
- A module's `emit_event` is bound to exactly its declared event types (`allowed_types`) with `source_detail=<module name>` — the runtime cannot emit outside the declaration — enforced by `tests/unit/events/test_emit.py`.
- The description cap (400 chars after normalization) is a validation error, not a truncation — enforced by `tests/unit/modules/test_manifest.py`.

## Configuration

| Source | Key | Default | Meaning |
| --- | --- | --- | --- |
| `session.yaml` | `agents_dirs` | `[]` | user module roots; each immediate subdirectory with an `AGENT.md` is a module |
| `session.yaml` | `profile` | `normal` | the strictness profile seeding each `SubAgent`'s `interrupt_on` (manifest entries merge on top, add-only) |
| manifest | `platform_tools` | `[]` | opt-in platform tools beyond the default per-module set; v1 has exactly one (`http_race`) |
| loader | `include_builtins` | `true` | the shipped built-in directory is scanned; `false` is the AD-4 escape hatch — the virtual `generalist` loads either way |

## Extension Points

- A new module is a new directory: `AGENT.md` (required) + `tools/` + `skills/` + `guardrails.yaml` (all optional). No engine, loader or registry change is needed — the loader discovers it by scan.
- A new event type is a payload class in the module's `tools/event_models.py` plus the type name in the manifest `events` list — registered by the loader at load time.
- A new opt-in platform tool: add the name to `OPT_IN_PLATFORM_TOOLS` and its gate rules to `_check_manifest_gates` (an opt-in verify/destructive tool must be gated in every profile).
- The repository-local scaffold skill `.agents/skills/create-swarmy-agent/` generates a contract-compliant module from a plain-language description; its `.agents/skills/create-swarmy-agent/scripts/check_module.py` dry-runs the real `ModuleLoader` over the scaffold.

## Related Specs

- [builtins.md](builtins.md) — the three reference modules and the virtual generalist.
- [../skills.md](../skills.md) — the two skills containers and the `/module-skills/<name>/` route this loader names.
- [../guardrails/README.md](../guardrails/README.md) — the module-rule DSL layer and the risk-class vocabulary.
- [../guardrails/hitl.md](../guardrails/hitl.md) — how the resolved `interrupt_on` gates become approval interrupts.
- [../events.md](../events.md) — the `EventRegistry` contract behind the manifest `events` check.
- [../session/README.md](../session/README.md) — the composition root that wires the loader's factories.
- [../../decisions/006-data-only-module-contract.md](../../decisions/006-data-only-module-contract.md) — the data-only contract
  decision (a new module requires no engine changes).
- [../../decisions/004-in-process-isolation-perimeter.md](../../decisions/004-in-process-isolation-perimeter.md) — the tool-perimeter
  isolation decision behind the AST deny-list.
