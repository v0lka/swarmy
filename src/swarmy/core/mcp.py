"""Remote MCP servers from the session config (D50, arch §9.1, AD-14).

``SessionConfig.mcp_servers`` lists remote MCP server URLs — streamable HTTP
by default, SSE when the path ends in ``/sse``. A stdio server is not a
configurable transport: a local command is a code-execution decision the
``list[str]`` key cannot express deliberately, so the config validator
accepts ``http(s)`` URLs only (SECURITY.md ASI04). Session composition lists
every server's tools **once**, fail-fast: an unreachable server is a start
failure before the first LLM call (arch §16 invariant 10).

The tools join the orchestrator toolset as ``destructive``-class platform
tools: every strictness profile gates each call (arch §7.2 — the operator
approves every use of external code), and the arguments and results pass the
guardrail pipeline and the projector like any other tool's. An MCP server
reaches the network on its own: its calls do not go through the platform
HTTP client, scope registry or ``ResourceLimiter`` — that is the operator's
explicit trust decision per server (SECURITY.md ASI04), recorded in the
snapshotted ``session.yaml``.

Tool names carry the positional server name as a prefix (``mcp-1_fetch``):
two servers exposing the same tool stay distinct, and a clash with a platform
or module tool name fails the registry's duplicate check at start.
langchain-mcp-adapters opens a fresh MCP session per tool call, so the
session owns no persistent connection — nothing to close at ``Session.close``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, NamedTuple
from urllib.parse import urlparse

from langchain_mcp_adapters.client import MultiServerMCPClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain_core.tools import BaseTool
    from langchain_mcp_adapters.sessions import Connection

__all__ = [
    "MCP_SERVER_NAME_PREFIX",
    "MCPError",
    "MCPTool",
    "load_mcp_tools",
    "mcp_connection",
    "mcp_connections",
    "mcp_server_name",
    "prefixed_client_factory",
    "tool_callable",
]

#: Positional server name prefix — also the tool-name prefix (``mcp-1_fetch``).
MCP_SERVER_NAME_PREFIX: Final[str] = "mcp-"


class MCPError(Exception):
    """Configured MCP servers could not be listed (fail-fast at composition)."""


class MCPTool(NamedTuple):
    """One listed MCP tool with the positional name of the server exposing it."""

    server: str
    tool: BaseTool


def mcp_server_name(index: int) -> str:
    """The positional name of the ``index``-th configured server (1-based)."""
    return f"{MCP_SERVER_NAME_PREFIX}{index}"


def mcp_connection(url: str) -> Connection:
    """Translate one configured server URL into the adapter's connection (D50).

    Streamable HTTP is the MCP streamable transport of the current spec; a
    path ending in ``/sse`` selects the legacy SSE transport.
    """
    if urlparse(url).path.rstrip("/").endswith("/sse"):
        return {"transport": "sse", "url": url}
    return {"transport": "streamable_http", "url": url}


def mcp_connections(urls: Sequence[str]) -> dict[str, Connection]:
    """Every configured server as ``positional name → connection``."""
    return {mcp_server_name(index): mcp_connection(url) for index, url in enumerate(urls, start=1)}


def prefixed_client_factory(connections: dict[str, Connection]) -> MultiServerMCPClient:
    """The production adapter client: tool names prefixed with the server name.

    ``MultiServerMCPClient`` defaults to ``tool_name_prefix=False`` (the tools
    keep the server's raw names, and two servers exposing the same name would
    collide); the prefix is the whole point of the positional server names
    (``mcp-1_fetch``, AD-14), so the default :func:`load_mcp_tools` client
    switches it on. No connection is opened here — the adapter connects per
    ``get_tools``/tool call.
    """
    return MultiServerMCPClient(connections, tool_name_prefix=True)


async def load_mcp_tools(
    urls: Sequence[str],
    *,
    client_factory: Callable[[dict[str, Connection]], MultiServerMCPClient] = prefixed_client_factory,
) -> list[MCPTool]:
    """List the tools of every configured server, fail-fast over all of them.

    Servers are listed one after another so that a failure names its server
    and every server is still attempted (one aggregated report). The default
    client (:func:`prefixed_client_factory`) makes the adapter prefix each
    tool name with the server name it was listed under (``mcp-1_fetch``);
    ``client_factory`` is the test seam: a scripted client standing in for
    the adapter.

    Raises:
        MCPError: at least one server could not be listed; the message carries
            every failing server with its URL and the adapter's cause.
    """
    if not urls:
        return []
    client = client_factory(mcp_connections(urls))
    listed: list[MCPTool] = []
    problems: list[str] = []
    for index, url in enumerate(urls, start=1):
        name = mcp_server_name(index)
        try:
            tools = await client.get_tools(server_name=name)
        except Exception as exc:  # the adapter raises transport-specific types
            problems.append(f"{name} ({url}): {exc}")
            continue
        listed.extend(MCPTool(server=name, tool=tool) for tool in tools)
    if problems:
        raise MCPError("mcp servers could not be listed: " + "; ".join(problems))
    return listed


def tool_callable(tool: BaseTool) -> Callable[..., Awaitable[object]]:
    """The registry's callable view of a listed MCP tool (D50).

    A ``BaseTool`` is not callable itself while the registry's ``fn`` contract
    is ``Callable`` — the entry carries this async view: keyword arguments in,
    ``ainvoke`` over the tool, the tool's result out. The graph binds the
    ``BaseTool`` object itself, so name, description and argument schema stay
    the server's.
    """

    async def run(*args: object, **kwargs: object) -> object:
        if args:
            msg = f"mcp tool {tool.name!r} takes keyword arguments only"
            raise TypeError(msg)
        return await tool.ainvoke(kwargs)

    return run
