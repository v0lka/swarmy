# MCP Servers

## Purpose

Remote MCP servers configured in `session.yaml` join the **orchestrator** toolset: their tools are listed fail-fast at session composition, registered as `destructive`-class platform tools (gated by every strictness profile) and bound to the L0 graph — external code the operator explicitly trusts per server, reaching the network on its own.

## Key Files

- `src/swarmy/core/mcp.py` — the adapter wiring: `load_mcp_tools`, connection translation, positional server names, `tool_callable`.
- `src/swarmy/core/config.py` — the `mcp_servers` validator (`http(s)` URLs with a host only).
- `src/swarmy/core/session.py` — composition step 7b: listing, registration and graph binding; `_load_mcp_tools` wraps `MCPError` into `SessionError`.
- `src/swarmy/core/engine.py` — the orchestrator middleware stack every MCP tool call passes through.

## Core Types

`MCP_SERVER_NAME_PREFIX = "mcp-"`; `MCPError` (configured servers could
not be listed — fail-fast at composition); `MCPTool(server, tool)`, the
listed `BaseTool` plus its positional server name (`"mcp-1"`,
`"mcp-2"`, …); `tool_callable(tool)` — the registry's callable view:
keyword arguments only (positional args raise `TypeError`), `ainvoke`
over the tool, the tool's result out. The graph binds the `BaseTool`
itself, so name, description and the argument schema stay the server's —
enforced by `tests/unit/core/test_mcp.py`.

## Flow

```
session.yaml mcp_servers: ["https://mcp.example.com/mcp", …]
  ├─ config validation       each entry must parse as http(s) with a netloc;
  │                           anything else (stdio is not a configurable
  │                           transport — a local command is a code-execution
  │                           decision the list[str] key cannot express) is
  │                           one problem per entry, fail-fast
  ├─ composition step 7b (after the loader, before the engine):
  │     load_mcp_tools(urls)
  │       ├─ mcp_connections: positional names mcp-1…mcp-n → connections;
  │       │   a path ending in "/sse" selects the legacy SSE transport,
  │       │   anything else streamable HTTP
  │       ├─ MultiServerMCPClient(connections, tool_name_prefix=True)
  │       │   — the prefix is the whole point of the positional names:
  │       │   tool names become mcp-<n>_<tool> and two servers exposing
  │       │   the same tool stay distinct
  │       ├─ every server is listed (a failure names its server + URL and
  │       │   collection continues — one aggregated report)
  │       └─ any failure → MCPError ("mcp servers could not be listed: …")
  │             → SessionError (the one fail-fast report before the first
  │               LLM call; an unreachable server is a start failure)
  ├─ registration              ToolSpec(name=tool.name, fn=tool_callable(tool),
  │                           owner="platform", source=f"mcp:{server}",
  │                           risk_class=DESTRUCTIVE) — the registry's
  │                           duplicate check covers a clash with a platform
  │                           or module tool name
  └─ graph binding             the BaseTool objects ride along in the
                              orchestrator tool list (set_mode recompilation
                              keeps them, exactly like the initial assembly)
```

Enforced end-to-end by `tests/unit/core/test_mcp.py` (transport/naming,
fail-fast listing, clash, gating, resume/set_mode keeping the tools bound).
At call time an MCP tool passes the orchestrator's middleware stack like every other tool: the guardrail pipeline evaluates its arguments (the 262 144-byte args scan cap and the layer rules apply; `destructive` risk class means every strictness profile gates the call with a HITL approval), and the projector sanitizes the result into the model context. langchain-mcp-adapters opens a fresh MCP session per tool call — the session owns no persistent connection, nothing to close at `Session.close` (adapter-internal behavior, kept as intent — not machine-checked).

## Invariants

- Only remote `http(s)` MCP server URLs are configurable; stdio is not a transport this config can express (the operator's per-server trust decision is deliberate and explicit).
- An unreachable or failing server is a fail-fast session start: every server is still attempted, and all failures land in one `MCPError`/`SessionError` report naming each server and URL — enforced by `tests/unit/core/test_mcp.py`.
- Every MCP tool is registered `risk_class=DESTRUCTIVE` — gated by every strictness profile (`paranoid`, `normal`, `yolo`): the operator approves every use of external code.
- MCP tools are orchestrator-only: they never enter a subagent's toolset (subagents delegate nothing outward; the orchestrator is the only L0 graph they bind to) — enforced by `test_mcp_tools_never_enter_a_subagent_toolset` (`tests/unit/core/test_mcp.py`).
- MCP tools pass the guardrail pipeline and the projector like any other orchestrator tool — including the 256 KiB argument scan cap before any rule regex runs.
- An MCP server reaches the network on its own: its calls bypass the platform HTTP client, the scope registry and the `ResourceLimiter` — by design, the operator's per-server trust decision, recorded in the snapshotted `session.yaml`.
- Tool names are distinct by construction (`mcp-<n>_<tool>` positional prefix); a clash with a platform or module tool name fails the registry's duplicate check at start.
- The callable view accepts keyword arguments only; name, description and argument schema stay the server's (`BaseTool` is what the graph binds).

## Configuration

| Section | Key | Default | Meaning |
| --- | --- | --- | --- |
| `session.yaml` | `mcp_servers` | `[]` | remote MCP server URLs; streamable HTTP by default, SSE when the path ends in `/sse` |

## Extension Points

There is no code extension point: the feature is entirely config-driven (the `client_factory` parameter of `load_mcp_tools` is the test seam for scripted clients). A new server is a new URL in `mcp_servers`; its tools appear in the orchestrator toolset at the next session start.

## Related Specs

- [session/README.md](session/README.md) — the composition step that lists and registers the tools.
- [guardrails/README.md](guardrails/README.md) — the pipeline every MCP tool call passes (scan cap, layers).
- [guardrails/hitl.md](guardrails/hitl.md) — the `destructive` gate every profile applies to MCP calls.
- [http-perimeter/README.md](http-perimeter/README.md) — the perimeter MCP traffic deliberately does not traverse.
- [../architecture/security-model.md](../architecture/security-model.md) — the per-server trust boundary (AD-14).
- [../decisions/008-remote-mcp-trust-boundary.md](../decisions/008-remote-mcp-trust-boundary.md) — the entry, gating and trust decisions behind this domain.
