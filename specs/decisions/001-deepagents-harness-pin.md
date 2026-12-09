# ADR-001: deepagents as the L0 agent harness, strictly pinned, never forked

## Status

Accepted

## Context

swarmy is a swarm of functional subagents under an orchestrator deep-agent. The L0 layer — the agent harness owning the orchestration loop, subagent delegation, interruptible state and middleware hooks — is foundational: everything in the L1 domain core (guardrails, projection, memory, nudges, HITL) hangs off the hooks and abstractions L0 provides. The choice had to satisfy the design principles P1 (a tool for hackers, not an enterprise auto-pentester) and P4 (as simple as possible, minimal dependencies): the project's value is the pentest domain layer, not agent plumbing. The harness also had to support middleware on model and tool boundaries (the only way guardrails and projection can intercept agent traffic), persistent HITL interrupts via a checkpointer, declarative subagents, skills, and typed task results (`response_format`). Canon: spec.md §13 D16/D18, architecture.md §2.1.

## Decision

Adopt **deepagents** (`>=0.7.41,<0.8` — the 0.7 minor line, pinned in `pyproject.toml` and `uv.lock`) on top of LangChain/LangGraph as L0. The harness is a dependency, never a fork, a vendored copy or a monkey-patch: swarmy uses only the documented extension points of `create_deep_agent` (`model`, `system_prompt`, `tools`, `backend`, `skills`, `subagents`, `middleware`, `interrupt_on`, `checkpointer`, `response_format`). The rule is enforced structurally:

- `create_deep_agent` is called from exactly one place in the codebase: `Engine._compile` (`src/swarmy/core/engine.py`).
- Direct L0 imports exist only in the nine designated wrapper files; `tests/unit/test_architecture.py` checks every `*.py` under `src/swarmy` against `L0_ROOTS`, and that set is itself pinned to `uv.lock` (a harness upgrade adding a new distribution root must update the set).
- The untyped L0 seam is confined to `src/swarmy/core/engine.py` — the single documented `ANN401` exception in domain code.
- Upgrades happen only through `make upgrade-deepagents`: changelog review → full `make check` gate run → `uv.lock` bump; security fixes go out of band. No floating lock, no time-based patch cycle.

See [l0-deepagents.md](../contracts/l0-deepagents.md) for the full interface inventory this decision authorizes.

## Consequences

**Positive**

- The domain core inherits a maintained deep-agent loop (delegation via `task()`, interrupt/resume via the checkpointer, todo planning, skills backends) without owning a state machine — L1 stays focused on security and pentest semantics.
- The L0 surface stays auditable: nine wrapper files, one call site, an import gate keyed to the lockfile. The undocumented coupling that remains (checkpoint stamps `ls_agent_type`/`lc_subagent_tool_call_id`/`lc_agent_name`, AD-13) is pinned by a canary test that fails loudly.
- Upstream fixes and features flow in through a deliberate, gated procedure instead of emergencies.

**Negative**

- The seam is untyped (`Any` at the `subagents=`/`middleware=` arguments); every swarmy-side value must be validated before it crosses, and the wrappers carry targeted `ty: ignore` markers.
- Hook-name and behavior coupling is spread across the middleware wrapper files; a deepagents release can break swarmy in ways only the full gate run catches — hence the pinned minor line, which also means 0.8+ features are unavailable until a deliberate upgrade.
- deepagents 0.7.41 has no MCP facility of its own — remote MCP tools ride the `tools=` parameter through `langchain-mcp-adapters` ([ADR-008](008-remote-mcp-trust-boundary.md)).

## Alternatives Considered

- **Raw LangGraph (build the orchestrator directly on the graph library).** Rejected: the deep-agent loop — subagent delegation, interruptible HITL with a persistent checkpointer, todos, skills backends, typed task results — is exactly the non-domain engineering P4 forbids duplicating; every LangGraph evolution would force swarmy to re-derive the same orchestration decisions (D16: an own harness is "against P1/P4"). The project would effectively become a harness project.
- **A custom in-house orchestrator.** Rejected for the same P1/P4 reason, with an added cost: the HITL persistence guarantee (interruptions survive a process restart) would have to be reimplemented over a custom state store instead of the battle-tested LangGraph checkpointer.
- **Forking or vendoring deepagents.** Rejected: a fork permanently opts out of upstream fixes — every upstream change becomes a manual merge ("a fork — expensive merges", D16), and the fork's private-API patches would undermine the documented-extension-points-only rule the architecture tests enforce; vendoring additionally freezes the LangChain/LangGraph transitive surface.
