# Contract: L1 Domain Core <-> L0 deepagents Harness

## Boundary Rule

swarmy depends strictly downward on the pinned L0 stack (`deepagents >=0.7.41,<0.8` plus the LangChain/LangGraph distributions it resolves) and touches it only through the documented extension points of `create_deep_agent` — never a fork, a patch, or a private API — and only from the designated seam modules: the nine module-level importers `core/engine.py`, `core/skills.py`, `core/hitl.py` (`langgraph.types.Command`), `guardrails/pipeline.py`, `tools/projector.py`, `tools/errors.py`, `core/runtime.py`, `core/nudges.py`, `core/mcp.py`, plus the lazy function-local `init_chat_model` import of `core/session.py::_chat_model` (the judge model seam); `modules/loader.py` composes the SubAgent dicts without importing an L0 root itself. Every other swarmy package imports no L0 root at all. This contract is the enforcement surface of [ADR-001](../decisions/001-deepagents-harness-pin.md) (the pin and no-fork rule) and [ADR-008](../decisions/008-remote-mcp-trust-boundary.md) (the MCP entry through `tools=`).

## Interfaces

| Interface | Package | Consumed By | Purpose |
| --------- | ------- | ----------- | ------- |
| `create_deep_agent(model, system_prompt, tools, backend, skills, subagents, middleware, interrupt_on, checkpointer)` | deepagents | `src/swarmy/core/engine.py` (`Engine._compile` — the single call site of the whole codebase, G3) | compile the orchestrator deep-agent graph |
| `subagents=` (SubAgent dicts) | deepagents | produced by `src/swarmy/modules/loader.py` (`_build_subagent`), passed through `core/engine.py` (`Engine._normalize_subagent_gates` rewrites plain `True` gates into `InterruptOnConfig`s and strips the `respond` decision) | the module roster: `name`, `description`, `system_prompt`, `mode`, `tools`, `middleware`, `interrupt_on`, `skills`, `response_format`, `model` (only when the manifest sets one — an absent key inherits the orchestrator model, a present `None` would break that inheritance) |
| `middleware=` (`AgentMiddleware` list) | langchain (deepagents 0.7.41 stack) | `core/engine.py` (orchestrator stack), `modules/loader.py` (every subagent stack) | the hooks swarmy implements: `awrap_tool_call` (`GuardrailMiddleware` in `guardrails/pipeline.py`, `ProjectorMiddleware` in `tools/projector.py`, `ToolErrorFeedbackMiddleware` in `tools/errors.py`, `CorrelationMiddleware` in `core/runtime.py`) and `abefore_model` (`NudgeMiddleware` in `core/nudges.py`); `TodoListMiddleware` itself comes from `langchain.agents.middleware` |
| `interrupt_on=` (`dict[str, bool \| InterruptOnConfig]`) | deepagents / langchain | `core/hitl.py` (`build_interrupt_config`, `ALLOWED_DECISIONS = ["approve", "edit", "reject"]`) renders the matrix consumed by `core/engine.py`; module manifests add subagent-level gates via `modules/loader.py` | HITL approval gates; the operator decision vocabulary never offers `respond` (arch §7.2) |
| `checkpointer=` (`AsyncSqliteSaver`) | langgraph-checkpoint-sqlite | `core/engine.py` (`Engine.build` and `Engine.recompile` — both compile on the same connection) | LangGraph checkpoints live in the session's `memory.sqlite` (AD-6, arch §7.1) |
| `response_format=` | deepagents | `modules/loader.py` (`_resolve_response_format` resolves the manifest `result` key `<module>/tools/result.py:ClassName` into the dict entry) | a subagent's structured result schema |
| `skills=` + `backend=` | deepagents | `core/skills.py` (`build_skills_backend` builds the `CompositeBackend`; `skills.sources = ["/skills/"]`), passed by `core/engine.py` | orchestrator container and `/module-skills/<name>/` module routes over one read-only composite; `None` keeps the pre-skills default `StateBackend` assembly |
| `model=` | deepagents | `core/engine.py` (str model id, `BaseChatModel` test seam, or `None` to defer to the L0 default selection; `langchain.chat_models.init_chat_model` resolves judge model ids only — `core/session.py::_chat_model`) | the orchestrator model |
| `tools=` | deepagents | `core/engine.py` (orchestrator platform tool callables) and `core/mcp.py` (remote MCP tools joined as `langchain_core.tools.BaseTool` objects, D50) | the orchestrator toolset; MCP tools ride along as `BaseTool`s (a `BaseTool` is not callable itself — the registry holds the callable view, `core/mcp.py::tool_callable`) |
| `task()` (subagent delegation tool) | deepagents | the orchestrator graph only — `CorrelationMiddleware` (`core/runtime.py`) wraps it to stamp correlation ids; subagents are its target, never its caller | delegation; undelivered nudges head its result (arch §9.4) |
| checkpoint stamps `ls_agent_type`, `lc_subagent_tool_call_id`, `lc_agent_name` | deepagents internals (run-config data, NOT a documented API) | `core/runtime.py` subagent-thread discovery (AD-13) | the join keys between checkpoints and delegations — pinned by the canary `test_l0_checkpoint_stamps_are_pinned` |

The import side of this table is enforced: `tests/unit/test_architecture.py` gates every `*.py` under `src/swarmy` against `L0_ROOTS` (deepagents, langchain + every provider distribution, langgraph family, langsmith — kept in sync with `uv.lock` by `test_l0_roots_cover_every_locked_l0_distribution`). Only `swarmy.core`, `swarmy.modules`, and the three documented middleware wrappers (`tools/projector.py`, `tools/errors.py`, `guardrails/pipeline.py`) may import an L0 root.

## Initialization

`Session.open`/`resume` resolves the config, loads modules, skills and MCP tools, then calls `Engine.build` once (the graph and the checkpointer connection live for the whole session):

1. `Engine._interrupt_matrix` — `build_interrupt_config(profile, tool_registry.risk_classes(), mode, significant_tools, module_overrides)` from `core/hitl.py`.
2. `build_skills_backend(skills, module_skills_routes(modules))` — the composite, or `None` when neither container nor any module carries skills.
3. `Engine._middleware_stack(pipeline, projector, correlation_middleware)` — the orchestrator stack in order: `GuardrailMiddleware(pipeline, projector=projector)` → `ProjectorMiddleware(projector, tool_classes=PLATFORM_TOOL_BUDGET_CLASSES)` → `CorrelationMiddleware` → `TodoListMiddleware` → `ToolErrorFeedbackMiddleware` (innermost, so recoverable tool-body failures still reach the model).
4. `Engine._compile` — the single `create_deep_agent` call; the subagent dicts pass through `Engine._normalize_subagent_gates` first (Issue #60: a `True` gate would enable langchain's default decision set including `respond`).

Every subagent carries its own stack, assembled by `ModuleLoader._build_subagent` (see [module-platform.md](module-platform.md)): `GuardrailMiddleware` over a per-subagent pipeline (module rules included) → `ProjectorMiddleware(PLATFORM_TOOL_BUDGET_CLASSES)` → `NudgeMiddleware` → `ToolErrorFeedbackMiddleware`.

`Engine.recompile(profile, mode, ...)` rebuilds the graph **on the same checkpointer connection**, so the thread state and every pending interrupt survive the recompilation; the skills assembly and the module roster are kept (`self._skills`, `self.modules`). The MCP `BaseTool` objects keep riding the orchestrator tool list through recompilations and mode switches.

## Data Flow Across Boundary

Inbound (swarmy → L0), all validated swarmy-side before the call:

- model id / `BaseChatModel`, the assembled system prompt;
- the orchestrator tool callables and MCP `BaseTool` objects;
- the SubAgent dicts (loader output, gate-normalized);
- the middleware instances;
- the `interrupt_on` matrix;
- `AsyncSqliteSaver` over the session database's dedicated checkpointer connection (checkpoints written into `memory.sqlite`);
- skills sources (`/skills/`) and the composite backend.

Outbound (L0 → swarmy):

- the compiled `CompiledStateGraph` — the runtime invokes it one orchestrator step at a time (`OrchestratorRuntime.run_step`, `core/runtime.py`, single-writer AD-8);
- message threads: `BaseMessage`/`ToolMessage` state read back through the checkpointer (`core/runtime.py::thread_messages` / `subagent_threads` / `subagent_messages`) — the L0 messages are projected into `MessageInfo` before any panel sees them (arch §10.2);
- interrupts: `GraphInterrupt` raised by the HITL middleware surfaces as the approval queue; operator decisions resume the graph via `Command` (`core/hitl.py`);
- nudges: `NudgeMiddleware.abefore_model` drains the inbox before a subagent's next model call and injects one `HumanMessage` per nudge; undelivered nudges head the `task()` result (§6.8 budgets cut the tail);
- checkpoint metadata: the stamp keys above join subagent checkpoints to delegations (correlation ids `task-<uuid hex[:12]>`).

## Error Propagation

- Tool-body exceptions: `ToolErrorFeedbackMiddleware` converts them into an error `ToolMessage` (`"Error: {error}\nFix the tool call arguments and retry."`, `status="error"`) so the model can correct and retry; `GraphBubbleUp` (HITL interrupts, graph control) passes through unchanged and `asyncio.CancelledError` is never converted. The sync `wrap_tool_call` hooks raise `RuntimeError` (fail-closed — a synchronous path would bypass the async pipeline).
- Guardrail denies: `GuardrailMiddleware.awrap_tool_call` returns the (projector-sanitized) feedback `ToolMessage` in place of executing the handler — the deny never becomes an exception the graph would treat as a crash (see [module-platform.md](module-platform.md)).
- L0 renames of the checkpoint stamps: the canary `test_l0_checkpoint_stamps_are_pinned` (`tests/unit/core/test_runtime.py`) reads the installed `deepagents/middleware/subagents.py` source (formatting-agnostic — only a renamed key trips it) and fails with the missing key names; without it a rename would surface only as a silently empty transcript.
- L0 upgrades: surfaced through `make upgrade-deepagents` (changelog review → pin bump → full `make check`); an unreachable pin is a lock/CI failure, never a runtime guess.

## Breaking Change Checklist

- Bumping the `deepagents` pin (`>=0.7.41,<0.8`): ONLY via `make upgrade-deepagents` — review the changelog first, then bump `pyproject.toml`, refresh `uv.lock`, extend `L0_ROOTS` in `tests/unit/test_architecture.py` if a new L0 distribution root appears, and run the stamp canary before anything else (a missing stamp breaks thread discovery silently).
- Changing a `create_deep_agent` parameter or a SubAgent dict key: update `core/engine.py::_compile` AND `modules/loader.py::_build_subagent` (the dict producer) in the same change.
- Renaming a middleware hook (`awrap_tool_call` / `abefore_model`): five files — `guardrails/pipeline.py`, `tools/projector.py`, `tools/errors.py`, `core/runtime.py` (CorrelationMiddleware), `core/nudges.py`.
- Changing `interrupt_on` semantics or the decision vocabulary: `core/hitl.py` (`ALLOWED_DECISIONS`, `build_interrupt_config`) and `core/engine.py::_normalize_subagent_gates` (the `respond` exclusion must survive).
- Replacing the checkpointer: `core/engine.py` plus the memory migration story — checkpoints stay in the single `memory.sqlite` (no second storage engine, AD-6).
- Changing the skills backend protocol (`deepagents.backends.protocol`): `core/skills.py` (the `ReadOnlySkillsBackend` wraps `FilesystemBackend(virtual_mode=True)`).
- Widening typing relaxations: the `ANN401`/`Any` exception exists ONLY for the untyped seam `core/engine.py` (per-file ignore in `pyproject.toml`); extending it anywhere else is a design defect.

Related domain detail: [../domains/session/engine.md](../domains/session/engine.md) (the Engine), [../domains/session/runtime.md](../domains/session/runtime.md) (graph execution, stamps), [../domains/skills.md](../domains/skills.md), [../domains/mcp.md](../domains/mcp.md), [../architecture/layers.md](../architecture/layers.md).
