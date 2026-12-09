"""D50 acceptance: remote MCP servers from the session config (arch §9.1, AD-14).

* ``mcp_servers`` accepts remote ``http(s)`` URLs only (stdio is not a
  configurable transport — SECURITY.md ASI04);
* the adapter connection follows the URL path (streamable HTTP, ``/sse`` → SSE);
* every server is listed at composition, fail-fast, a failure naming its server;
* the listed tools join the orchestrator toolset as ``destructive``-class
  platform tools: registered with the server as source, gated by every
  profile, a name clash with a platform tool fails the start.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from tests.helpers.fake_models import one_shot_model

from swarmy.core.config import ConfigError, ScopeEntries, SessionConfig, TargetConfig
from swarmy.core.mcp import (
    MCPError,
    MCPTool,
    load_mcp_tools,
    mcp_connection,
    mcp_connections,
    mcp_server_name,
    prefixed_client_factory,
)
from swarmy.core.session import Session, SessionError
from swarmy.guardrails.models import RiskClass
from swarmy.tools.registry import ToolRegistryError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from langchain_mcp_adapters.sessions import Connection

pytestmark = pytest.mark.unit

_SERVER = "https://tools.example/mcp"


def _tool(name: str) -> BaseTool:
    """A structured tool standing in for one listed MCP tool."""
    return StructuredTool.from_function(
        func=lambda query: query, name=name, description=f"{name} tool"
    )


class _ScriptedClient:
    """Stands in for ``MultiServerMCPClient``: per-server tool lists or failures."""

    def __init__(self, servers: dict[str, Exception | list[BaseTool]]) -> None:
        self.servers = servers
        self.asked: list[str] = []

    async def get_tools(self, *, server_name: str | None = None) -> list[BaseTool]:
        assert server_name is not None, "the loader lists servers one by one"
        self.asked.append(server_name)
        result = self.servers[server_name]
        if isinstance(result, Exception):
            raise result
        return result


def _factory(
    client: _ScriptedClient,
) -> Callable[[dict[str, Connection]], MultiServerMCPClient]:
    def build(connections: dict[str, Connection]) -> MultiServerMCPClient:
        assert list(connections) == list(client.servers), "connections follow the config order"
        return client  # type: ignore[return-value]

    return build


def _config(tmp_path: Path, mcp_servers: Sequence[str], profile: str = "normal") -> SessionConfig:
    """A loopback config carrying the given MCP server list."""
    return SessionConfig(
        target=TargetConfig(base_url="http://127.0.0.1:9/"),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], schemes=["http"]),
        profile=profile,  # type: ignore[arg-type]
        mcp_servers=list(mcp_servers),
    )


# ---- connection translation ------------------------------------------------


def test_connection_transport_follows_the_url_path() -> None:
    assert mcp_connection("https://tools.example/mcp") == {
        "transport": "streamable_http",
        "url": "https://tools.example/mcp",
    }
    assert mcp_connection("https://tools.example/sse") == {
        "transport": "sse",
        "url": "https://tools.example/sse",
    }
    assert mcp_connection("https://tools.example/sse/")["transport"] == "sse"


def test_connections_are_named_by_position() -> None:
    assert mcp_server_name(1) == "mcp-1"
    assert list(mcp_connections(["https://a/mcp", "https://b/sse"])) == ["mcp-1", "mcp-2"]


def test_default_client_prefixes_tool_names_with_the_server_name() -> None:
    """The production factory switches the adapter's ``tool_name_prefix`` on.

    ``MultiServerMCPClient`` defaults to ``False`` (raw server names — two
    servers exposing the same name would collide); the positional
    ``mcp-<n>_`` prefix is the AD-14 contract, so the default
    :func:`load_mcp_tools` client must opt in. No connection is opened here.
    """
    client = prefixed_client_factory(mcp_connections([_SERVER, "https://two.example/sse"]))

    assert isinstance(client, MultiServerMCPClient)
    assert client.tool_name_prefix is True
    assert list(client.connections) == ["mcp-1", "mcp-2"]


def test_adapter_prefixes_a_listed_tool_with_the_server_name() -> None:
    """End to end through the adapter's own converter (no network): the flag
    the default client carries yields ``mcp-1_fetch`` for a server tool
    ``fetch`` — the name every strict profile gates and the docs promise."""
    from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
    from mcp.types import Tool

    prefix = prefixed_client_factory({}).tool_name_prefix
    listed = Tool(name="fetch", inputSchema={"type": "object", "properties": {}})
    connection = mcp_connection(_SERVER)

    tool = convert_mcp_tool_to_langchain_tool(
        None, listed, connection=connection, server_name="mcp-1", tool_name_prefix=prefix
    )
    raw = convert_mcp_tool_to_langchain_tool(
        None, listed, connection=connection, server_name="mcp-1", tool_name_prefix=False
    )

    assert raw.name == "fetch"
    assert tool.name == "mcp-1_fetch"


# ---- listing ----------------------------------------------------------------


async def test_no_servers_builds_no_client() -> None:
    def factory(connections: dict[str, Connection]) -> MultiServerMCPClient:
        pytest.fail("no server configured — the adapter must not be built")

    assert await load_mcp_tools([], client_factory=factory) == []


async def test_tools_are_listed_per_server_in_config_order() -> None:
    client = _ScriptedClient({"mcp-1": [_tool("fetch")], "mcp-2": [_tool("search"), _tool("get")]})
    listed = await load_mcp_tools(
        ["https://a/mcp", "https://b/sse"], client_factory=_factory(client)
    )
    assert [(server, tool.name) for server, tool in listed] == [
        ("mcp-1", "fetch"),
        ("mcp-2", "search"),
        ("mcp-2", "get"),
    ]
    assert client.asked == ["mcp-1", "mcp-2"]


async def test_every_failing_server_is_named_and_all_are_attempted() -> None:
    client = _ScriptedClient(
        {"mcp-1": [_tool("fetch")], "mcp-2": RuntimeError("connection refused")}
    )
    with pytest.raises(MCPError) as exc:
        await load_mcp_tools(["https://a/mcp", "https://b/sse"], client_factory=_factory(client))
    message = str(exc.value)
    assert "mcp-2 (https://b/sse): connection refused" in message
    assert "mcp-1" not in message
    assert client.asked == ["mcp-1", "mcp-2"]


# ---- config validation ------------------------------------------------------


def test_config_accepts_remote_urls_only(tmp_path: Path) -> None:
    path = tmp_path / "s.yaml"
    path.write_text(
        "target:\n  base_url: 'http://127.0.0.1:9/'\n"
        "mcp_servers:\n  - https://tools.example/mcp\n  - https://tools.example/sse\n",
        encoding="utf-8",
    )
    assert SessionConfig.load(config_path=path).mcp_servers == [
        "https://tools.example/mcp",
        "https://tools.example/sse",
    ]
    path.write_text(
        "target:\n  base_url: 'http://127.0.0.1:9/'\n"
        "mcp_servers:\n  - 'python server.py'\n  - 'ftp://tools.example/mcp'\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        SessionConfig.load(config_path=path)
    problems = exc.value.problems
    assert any(
        "mcp_servers[1]" in problem and "python server.py" in problem for problem in problems
    )
    assert any("mcp_servers[2]" in problem for problem in problems)


# ---- session composition ----------------------------------------------------


def _patch_listing(monkeypatch: pytest.MonkeyPatch, listed: list[MCPTool]) -> list[list[str]]:
    """Replace the adapter listing; record the URL lists the session asked for."""
    asked: list[list[str]] = []

    async def fake_load(urls: Sequence[str]) -> list[MCPTool]:
        asked.append(list(urls))
        return listed

    monkeypatch.setattr("swarmy.core.session.load_mcp_tools", fake_load)
    return asked


@pytest.mark.parametrize("profile", ["paranoid", "normal", "yolo"])
async def test_session_registers_mcp_tools_as_gated_destructive_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Every profile gates MCP tools (arch §7.2): the operator approves external code."""
    asked = _patch_listing(monkeypatch, [MCPTool(server="mcp-1", tool=_tool("mcp-1_fetch"))])
    session = await Session.open(
        config=_config(tmp_path, [_SERVER], profile=profile),
        session_dir=tmp_path / "s",
        model=one_shot_model(),
    )
    try:
        assert asked == [[_SERVER]]
        entry = session.tool_registry.entry("mcp-1_fetch")
        assert entry.risk_class is RiskClass.DESTRUCTIVE
        assert entry.source == "mcp:mcp-1"
        # The graph binds the server's BaseTool (schema intact); the registry
        # entry carries the callable ainvoke view.
        bound = [
            tool
            for tool in session._orchestrator_tool_list()
            if getattr(tool, "name", "") == "mcp-1_fetch"
        ]
        assert len(bound) == 1
        assert await entry.fn(query="x") == "x"
        with pytest.raises(TypeError):
            await entry.fn("x")
        gate = session.engine.interrupt_config["mcp-1_fetch"]
        assert gate, "an MCP tool must be gated under every profile"
        assert gate["allowed_decisions"] == ["approve", "edit", "reject"]
        assert "risk class destructive" in gate["description"]
    finally:
        await session.close()


async def test_set_mode_keeps_the_mcp_tools_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode switch recompiles with the platform toolset rebuilt — MCP tools ride along (arch §9.5)."""
    _patch_listing(monkeypatch, [MCPTool(server="mcp-1", tool=_tool("mcp-1_fetch"))])
    session = await Session.open(
        config=_config(tmp_path, [_SERVER]), session_dir=tmp_path / "s", model=one_shot_model()
    )
    try:
        await session.set_mode("mission")
        names = [_bound_name(tool) for tool in session._orchestrator_tool_list()]
        assert "mcp-1_fetch" in names
        assert "session_info" in names
        assert session.engine.interrupt_config["mcp-1_fetch"]
    finally:
        await session.close()


async def test_resume_lists_the_snapshotted_servers_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The snapshot carries ``mcp_servers``; resume composes the same toolset."""
    asked = _patch_listing(monkeypatch, [MCPTool(server="mcp-1", tool=_tool("mcp-1_fetch"))])
    session_dir = tmp_path / "s"
    session = await Session.open(
        config=_config(tmp_path, [_SERVER]), session_dir=session_dir, model=one_shot_model()
    )
    await session.close()
    resumed = await Session.resume(session_dir=session_dir, model=one_shot_model())
    try:
        assert asked == [[_SERVER], [_SERVER]]
        assert resumed.tool_registry.entry("mcp-1_fetch").risk_class is RiskClass.DESTRUCTIVE
    finally:
        await resumed.close()


async def test_unreachable_server_is_a_typed_start_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_load(urls: Sequence[str]) -> list[MCPTool]:
        raise MCPError(f"mcp servers could not be listed: mcp-1 ({_SERVER}): connection refused")

    monkeypatch.setattr("swarmy.core.session.load_mcp_tools", failing_load)
    with pytest.raises(SessionError) as exc:
        await Session.open(
            config=_config(tmp_path, [_SERVER]), session_dir=tmp_path / "s", model=one_shot_model()
        )
    assert "mcp-1" in str(exc.value)
    assert "connection refused" in str(exc.value)


async def test_mcp_tool_name_clash_with_a_platform_tool_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server tool named like a platform tool is a duplicate — never a silent override."""
    _patch_listing(monkeypatch, [MCPTool(server="mcp-1", tool=_tool("session_info"))])
    with pytest.raises(ToolRegistryError) as exc:
        await Session.open(
            config=_config(tmp_path, [_SERVER]), session_dir=tmp_path / "s", model=one_shot_model()
        )
    assert "duplicate tool name 'session_info'" in str(exc.value)


async def test_no_configured_server_adds_nothing_to_the_toolset(tmp_path: Path) -> None:
    session = await Session.open(
        config=_config(tmp_path, []), session_dir=tmp_path / "s", model=one_shot_model()
    )
    try:
        names = [_bound_name(tool) for tool in session._orchestrator_tool_list()]
        assert not [name for name in names if name.startswith("mcp-")]
    finally:
        await session.close()


def _bound_name(tool: object) -> str:
    """The name of a graph-bound tool: a ``BaseTool.name`` or a callable's ``__name__``."""
    return str(getattr(tool, "name", None) or getattr(tool, "__name__", ""))


async def test_mcp_tools_never_enter_a_subagent_toolset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """specs/domains/mcp.md invariant: MCP tools are orchestrator-only.

    The orchestrator graph binds the server's ``BaseTool`` objects; every
    subagent toolset is assembled by ``Session._module_platform_toolset``
    from the fixed platform list — an MCP tool name must never leak into
    one (subagents delegate nothing outward; the orchestrator is the only
    L0 graph the MCP tools bind to).
    """
    _patch_listing(monkeypatch, [MCPTool(server="mcp-1", tool=_tool("mcp-1_fetch"))])
    session = await Session.open(
        config=_config(tmp_path, [_SERVER]), session_dir=tmp_path / "s", model=one_shot_model()
    )
    try:
        # Precondition: the orchestrator really binds the listed MCP tool.
        assert "mcp-1_fetch" in [_bound_name(tool) for tool in session._orchestrator_tool_list()]
        subagents = session.modules.subagent_dicts() if session.modules is not None else []
        assert subagents, "the roster must carry subagents for the pin to mean anything"
        for subagent in subagents:
            names = {_bound_name(fn) for fn in subagent["tools"]}
            leaked = [name for name in names if name.startswith("mcp-")]
            assert not leaked, (
                f"subagent {subagent['name']} carries MCP tools {leaked}: "
                "MCP tools are orchestrator-only (mcp.md invariant)"
            )
    finally:
        await session.close()
