# ADR-008: remote MCP servers join through `tools=` as destructive-gated, operator-trusted egress

## Status

Accepted

## Context

Operators want to extend the orchestrator with external tool servers speaking MCP — capabilities (internal tooling, data lookups, external scanners) swarmy will never implement itself. The constraints: deepagents 0.7.41 has **no MCP facility of its own** (AD-14) — any integration must ride a documented extension point of the harness ([ADR-001](001-deepagents-harness-pin.md)); MCP servers are external code the operator points swarmy at, so their trust model is fundamentally different from both the target (adversarial) and the platform (trusted); and the platform's network controls (scope allowlist, limiter, evidence, the HTTP contour) exist to protect **the target**, not to police the operator's own tool infrastructure. The decisions needed: which transport is configurable, how the tools enter the graph, and what gating applies. Canon: spec.md §13 D50, architecture.md §9.1/AD-14.

## Decision

Remote MCP servers are configured as `mcp_servers` — a list of **http(s) URLs only** (streamable HTTP by default; the legacy SSE transport when a path ends in `/sse`; **stdio is not configurable** — launching a local command is a code-execution decision a URL list cannot express) — and their tools enter the platform as follows (D50):

- **Fail-fast listing at composition**: `langchain-mcp-adapters` (through `src/swarmy/core/mcp.py`) lists every server's tools before the first LLM call; a failure names its server and URL, every server is still attempted, and all failures land in one `MCPError` → the start fails.
- **Orchestrator-only, through `tools=`**: the `BaseTool` objects ride the orchestrator tool list of `create_deep_agent` — never a subagent's. Positional server prefixes make tool names distinct by construction (`mcp-<n>_<tool>`); a clash with any platform or module tool name fails the registry's duplicate check at start.
- **Destructive-gated**: every MCP tool is registered `risk_class=DESTRUCTIVE` — every strictness profile (`paranoid`, `normal`, `yolo`) gates every call with a HITL approval; the operator approves each use of external code.
- **Inside the model-context perimeter, outside the target contour**: their arguments pass the guardrail pipeline (the 256 KiB scan cap and the layer-1 invariants; the engine rules are scoped to the platform HTTP tools and never evaluate `mcp-*` calls) and their results pass the projector like any other tool's; but the servers reach the network **on their own** — their calls bypass `SwarmyHttpClient`, the scope registry and the `ResourceLimiter` **by design**: the operator's explicit per-server trust decision, recorded in the snapshotted `session.yaml`.

See [mcp.md](../domains/mcp.md) for the wiring this decision produced.

## Consequences

**Positive**

- The integration rides the documented `tools=` parameter — no harness fork and no private API: the deepagents lack of an MCP facility is worked around at the seam, not patched around.
- Per-call approval in every profile makes executing external code an explicit operator decision every time; the scan cap and the projection bound what MCP arguments and results can do to the model context.
- Fail-fast listing turns a mistyped URL or a dead server into a start error, not a mid-mission surprise; positional prefixes keep multi-server setups collision-free.
- The trust model is honest and recorded: the snapshot's `mcp_servers` list is the exact set of servers the operator vouched for.

**Negative**

- MCP egress is invisible to the platform's target controls: no scope check, no limiter budget, no evidence rows for what an MCP tool did — the per-server trust is coarse (per server at config time, not per tool or per call signature), with per-call HITL as the only gate.
- Server-authored tool metadata (name, description, argument schema) stays the server's — it enters the orchestrator's tool surface trusted by the per-server decision; only the *results* are projected. A malicious server can still address the model through its own descriptions; the operator's vetting is the control for that channel.
- An added runtime dependency (`langchain-mcp-adapters`) and a fresh MCP session per tool call (no connection reuse, nothing persistent to close at session end).
- Every MCP call needs approval even for read-only-looking tools — friction chosen over trusting a server's self-description.

## Alternatives Considered

- **Proxying MCP traffic through `SwarmyHttpClient` (scope/limiter/evidence enforced on it).** Rejected: the scope allowlist lists **the target under test** — applying it to operator tool servers would deny legitimate egress to hosts unrelated to the target, and forcing server traffic through the target-scoped request/response contour would be "both impossible and misleading" (the security model): the MCP transports (streaming HTTP and SSE sessions, adapter-managed auth and protocol flow) do not fit a contour designed for single request/response hops against a target, and the resulting evidence rows would misrecord non-target traffic as target activity.
- **stdio servers (local commands).** Rejected: a `mcp_servers` entry that launches a local process turns a URL list into a code-execution surface — every entry would need a command allowlist, sandboxing and OS-specific process handling (against P4; SECURITY.md ASI04 records the code-execution trust angle); it also binds sessions to binaries on the operator's machine, breaking the "point at a remote service" model. Remote http(s) makes the trust decision explicit and network-visible.
- **Ungated tools, or risk classes taken from the server's own declarations.** Rejected: the platform cannot verify a server's claims about its own tools (a server can mis-declare a mutating tool as read-only), and ungated external code would execute without an approval pause in every profile — inverting the fail-toward-gating default every other tool surface follows (an undeclared risk class already defaults to `destructive`, D34, [ADR-003](003-guardrail-and-composition.md)). Destructive-by-construction keeps the operator in the loop uniformly.
