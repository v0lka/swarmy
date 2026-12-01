"""T6.x acceptance criteria: the thread reads of the runtime (arch §10.2).

* ``thread_messages`` returns the checkpointed Human/AI/Tool messages of the
  orchestrator thread — the very objects ``aget_state`` hands out — and of
  any delegation namespace;
* ``subagent_threads`` discovers delegation namespaces through the documented
  ``checkpointer.alist`` (metadata ``ls_agent_type``/``lc_subagent_tool_call_id``/
  ``lc_agent_name``), joins them with the delegation ledger, and recovers
  finished delegations from the ``task()`` ToolMessage ``artifact`` when the
  ledger has no record (the resume shape);
* ``subagent_messages`` resolves the namespace live through the ledger and
  after a restart through the artifact, fails loudly for unknown ids and
  returns ``[]`` for a delegation without a checkpoint yet;
* the correlation middleware stamps the ``correlation_id`` into the artifact;
* the session hands its ledger to the runtime (wiring).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import CheckpointTuple
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command, StateSnapshot
from tests.helpers.fake_models import one_shot_model
from tests.unit.core.test_runtime import RecordingEmit

from swarmy.core.config import ScopeEntries, SessionConfig, TargetConfig
from swarmy.core.hitl import ApprovalQueue
from swarmy.core.nudges import DelegationRegistry
from swarmy.core.runtime import (
    SUBAGENT_AGENT_TYPE,
    CorrelationMiddleware,
    OrchestratorRuntime,
    SubagentThread,
    _with_correlation_artifact,
    resolve_policies,
)
from swarmy.core.session import Session
from swarmy.tools.projector import ContextProjector

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.messages import BaseMessage

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# doubles (the documented LangGraph shapes, duck-typed by the runtime)
# ---------------------------------------------------------------------------


class FakeCheckpointer:
    """``BaseCheckpointSaver.alist`` over prepared checkpoint tuples (newest first)."""

    def __init__(self, checkpoints: list[CheckpointTuple]) -> None:
        self.checkpoints = checkpoints
        self.calls: list[Mapping[str, object]] = []
        self.filters: list[dict[str, object] | None] = []

    async def alist(
        self,
        config: Mapping[str, object],
        *,
        filter: dict[str, object] | None = None,
        before: Mapping[str, object] | None = None,
        limit: int | None = None,
    ) -> Any:
        self.calls.append(config)
        self.filters.append(filter)
        for checkpoint in self.checkpoints:
            yield checkpoint


def _checkpoint(ns: str, metadata: dict[str, object], checkpoint_id: str = "c1") -> CheckpointTuple:
    """One checkpoint tuple as the sqlite saver yields it (config + metadata)."""
    return CheckpointTuple(
        config={
            "configurable": {
                "thread_id": "orchestrator",
                "checkpoint_ns": ns,
                "checkpoint_id": checkpoint_id,
            }
        },
        checkpoint={},  # type: ignore[arg-type] - the runtime reads config/metadata only
        metadata=metadata,  # type: ignore[arg-type]
    )


def _subagent_checkpoint(
    ns: str, tool_call_id: str, subagent: str, checkpoint_id: str = "c1"
) -> CheckpointTuple:
    """A subagent checkpoint with the L0 stamps deepagents leaves on it."""
    return _checkpoint(
        ns,
        {
            "source": "loop",
            "ls_integration": "langchain_create_agent",
            "lc_agent_name": subagent,
            "lc_subagent_tool_call_id": tool_call_id,
            "ls_agent_type": SUBAGENT_AGENT_TYPE,
        },
        checkpoint_id,
    )


class ThreadGraph:
    """``aget_state`` keyed by ``(thread_id, checkpoint_ns)`` + a checkpointer."""

    def __init__(
        self,
        states: dict[tuple[str, str], dict[str, object]] | None = None,
        checkpointer: FakeCheckpointer | None = None,
    ) -> None:
        self.states = states or {}
        self.checkpointer = checkpointer
        self.reads: list[dict[str, object]] = []

    async def ainvoke(self, value: object, config: object, /, **kwargs: object) -> object:
        return {"messages": []}

    async def aget_state(self, config: Mapping[str, object], /) -> StateSnapshot:
        configurable = config.get("configurable", {})
        configurable = configurable if isinstance(configurable, Mapping) else {}
        key = (
            str(configurable.get("thread_id", "")),
            str(configurable.get("checkpoint_ns", "")),
        )
        self.reads.append(dict(configurable))
        return StateSnapshot(
            values=self.states.get(key, {}),
            next=(),
            config={},
            metadata=None,
            created_at=None,
            parent_config=None,
            tasks=(),
            interrupts=(),
        )


def _runtime(
    graph: ThreadGraph,
    delegations: DelegationRegistry | None = None,
) -> OrchestratorRuntime:
    return OrchestratorRuntime(
        graph=graph,  # type: ignore[arg-type] - duck-typed compiled graph
        emit=RecordingEmit(),
        policies=resolve_policies(None),
        projector=ContextProjector(),
        approvals=ApprovalQueue(),
        thread_id="orchestrator",
        delegations=delegations,
    )


ORCHESTRATOR_MESSAGES: list[BaseMessage] = [
    HumanMessage(content="crawl the target"),
    AIMessage(
        content="",
        tool_calls=[
            {
                "name": "task",
                "args": {"description": "crawl /", "subagent_type": "slowmod"},
                "id": "call-a",
                "type": "tool_call",
            }
        ],
    ),
    ToolMessage(
        content="slowmod done", tool_call_id="call-a", artifact={"checkpoint_ns": "tools:a"}
    ),
]
SUBAGENT_MESSAGES: list[BaseMessage] = [
    HumanMessage(content="crawl /"),
    AIMessage(
        content="",
        tool_calls=[{"name": "session_info", "args": {}, "id": "si1", "type": "tool_call"}],
    ),
    ToolMessage(content='{"target": {}}', tool_call_id="si1"),
]


def _two_delegations_graph() -> tuple[ThreadGraph, DelegationRegistry]:
    """Two delegations: ``call-a`` running (ledger), ``call-b`` failed (ledger)."""
    registry = DelegationRegistry()
    registry.start("call-a", "cid-a", "slowmod", "crawl /")
    registry.start("call-b", "cid-b", "generalist", "look around")
    registry.complete("cid-b", "failed")
    checkpointer = FakeCheckpointer(
        [
            # newest first, like the sqlite saver
            _subagent_checkpoint("tools:b", "call-b", "generalist", "c9"),
            _checkpoint("", {"source": "loop", "ls_integration": "deepagents"}, "c8"),
            _checkpoint("other", {"source": "loop", "ls_agent_type": "root"}, "c7"),
            _subagent_checkpoint("tools:a", "call-a", "slowmod", "c6"),
            _subagent_checkpoint("tools:a", "call-a", "slowmod", "c5"),
        ]
    )
    graph = ThreadGraph(
        {
            ("orchestrator", ""): {"messages": ORCHESTRATOR_MESSAGES},
            ("orchestrator", "tools:a"): {"messages": SUBAGENT_MESSAGES},
            ("orchestrator", "tools:b"): {"messages": []},
        },
        checkpointer,
    )
    return graph, registry


# ---------------------------------------------------------------------------
# thread_messages
# ---------------------------------------------------------------------------


class TestThreadMessages:
    """AC: the orchestrator thread is the model's checkpointed view, verbatim."""

    async def test_returns_the_checkpointed_human_ai_tool_messages(self) -> None:
        graph = ThreadGraph({("orchestrator", ""): {"messages": ORCHESTRATOR_MESSAGES}})
        runtime = _runtime(graph)
        messages = await runtime.thread_messages()
        assert messages == ORCHESTRATOR_MESSAGES
        assert all(a is b for a, b in zip(messages, ORCHESTRATOR_MESSAGES, strict=True))
        assert [m.type for m in messages] == ["human", "ai", "tool"]
        # the documented read: the thread's latest checkpoint, root namespace
        # (an absent ``checkpoint_ns`` is the root, like ``runtime.config``)
        assert graph.reads == [{"thread_id": "orchestrator"}]

    async def test_reads_a_delegation_namespace(self) -> None:
        graph = ThreadGraph({("orchestrator", "tools:a"): {"messages": SUBAGENT_MESSAGES}})
        runtime = _runtime(graph)
        assert await runtime.thread_messages("tools:a") == SUBAGENT_MESSAGES
        assert graph.reads[-1] == {"thread_id": "orchestrator", "checkpoint_ns": "tools:a"}

    async def test_empty_or_malformed_state_is_an_empty_list(self) -> None:
        graph = ThreadGraph(
            {
                ("orchestrator", "tools:str"): {"messages": "not a sequence"},
                ("orchestrator", ""): {},
            }
        )
        runtime = _runtime(graph)
        assert await runtime.thread_messages() == []
        assert await runtime.thread_messages("tools:str") == []
        assert await runtime.thread_messages("tools:missing") == []

    async def test_thread_id_is_the_read_scope(self) -> None:
        graph = ThreadGraph()
        runtime = OrchestratorRuntime(
            graph=graph,  # type: ignore[arg-type]
            emit=RecordingEmit(),
            policies=(),
            projector=ContextProjector(),
            approvals=ApprovalQueue(),
            thread_id="session-42",
        )
        assert runtime.thread_id == "session-42"
        await runtime.thread_messages("ns")
        assert graph.reads == [{"thread_id": "session-42", "checkpoint_ns": "ns"}]


# ---------------------------------------------------------------------------
# subagent_threads
# ---------------------------------------------------------------------------


class TestSubagentThreads:
    """AC: namespaces discovered via ``alist``, joined with the ledger/artifacts."""

    async def test_discovers_namespaces_and_joins_the_ledger(self) -> None:
        graph, registry = _two_delegations_graph()
        runtime = _runtime(graph, registry)
        threads = await runtime.subagent_threads()
        # oldest delegation first (alist is newest-first); the orchestrator
        # thread and non-subagent namespaces are skipped; a duplicated
        # namespace is listed once
        assert threads == (
            SubagentThread(
                "tools:a", "call-a", "slowmod", "cid-a", "running", "slowmod #1", "ledger"
            ),
            SubagentThread(
                "tools:b", "call-b", "generalist", "cid-b", "failed", "generalist #1", "ledger"
            ),
        )
        # the documented read: the thread id WITHOUT a namespace
        assert graph.checkpointer.calls == [{"configurable": {"thread_id": "orchestrator"}}]
        # the documented server-side metadata filter: subagent checkpoints only
        assert graph.checkpointer.filters == [{"ls_agent_type": "subagent"}]

    async def test_recovers_finished_delegations_from_artifacts(self) -> None:
        """The resume shape: an empty ledger, artifacts in the orchestrator thread."""
        messages = [
            HumanMessage(content="go"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {"description": "d", "subagent_type": "slowmod"},
                        "id": "call-x",
                        "type": "tool_call",
                    },
                    {
                        "name": "task",
                        "args": {"description": "e", "subagent_type": "generalist"},
                        "id": "call-y",
                        "type": "tool_call",
                    },
                ],
            ),
            ToolMessage(
                content="x done",
                tool_call_id="call-x",
                artifact={"checkpoint_ns": "tools:x", "correlation_id": "cid-x"},
            ),
            ToolMessage(
                content="y done",
                tool_call_id="call-y",
                artifact={"checkpoint_ns": "tools:y"},  # pre-stamp session
            ),
        ]
        checkpointer = FakeCheckpointer([_subagent_checkpoint("tools:x", "call-x", "slowmod")])
        graph = ThreadGraph({("orchestrator", ""): {"messages": messages}}, checkpointer)
        runtime = _runtime(graph, DelegationRegistry())
        threads = await runtime.subagent_threads()
        assert threads == (
            SubagentThread(
                "tools:x", "call-x", "slowmod", "cid-x", "completed", "slowmod", "artifact"
            ),
            # known only through the artifact + the task() call's subagent_type
            SubagentThread(
                "tools:y", "call-y", "generalist", "", "unknown", "generalist", "checkpointer"
            ),
        )

    async def test_namespace_without_ledger_or_artifact_is_unknown(self) -> None:
        checkpointer = FakeCheckpointer([_subagent_checkpoint("tools:z", "call-z", "crawler")])
        graph = ThreadGraph({}, checkpointer)
        runtime = _runtime(graph, DelegationRegistry())
        assert await runtime.subagent_threads() == (
            SubagentThread(
                "tools:z", "call-z", "crawler", "", "unknown", "crawler", "checkpointer"
            ),
        )

    async def test_graph_without_a_checkpointer_or_delegations_is_empty(self) -> None:
        assert await _runtime(ThreadGraph()).subagent_threads() == ()
        checkpointer = FakeCheckpointer([_subagent_checkpoint("tools:a", "call-a", "slowmod")])
        # no ledger at all (standalone runtime): the checkpointer fallback
        threads = await _runtime(ThreadGraph({}, checkpointer)).subagent_threads()
        assert threads == (
            SubagentThread(
                "tools:a", "call-a", "slowmod", "", "unknown", "slowmod", "checkpointer"
            ),
        )


# ---------------------------------------------------------------------------
# subagent_messages
# ---------------------------------------------------------------------------


class TestSubagentMessages:
    """AC: live through the ledger, after resume through the artifact."""

    async def test_live_delegation_resolves_through_the_ledger(self) -> None:
        graph, registry = _two_delegations_graph()
        runtime = _runtime(graph, registry)
        assert registry is not None
        cid = registry.get_by_tool_call("call-a").correlation_id  # type: ignore[union-attr]
        messages = await runtime.subagent_messages(cid)
        assert messages == SUBAGENT_MESSAGES
        assert [m.type for m in messages] == ["human", "ai", "tool"]
        assert messages[1].tool_calls[0]["name"] == "session_info"  # type: ignore[attr-defined]
        assert messages[2].tool_call_id == "si1"  # type: ignore[attr-defined]
        # the orchestrator thread was read once for the artifact fallback?
        # No: the ledger resolved the namespace on the first pass.
        assert graph.reads == [{"thread_id": "orchestrator", "checkpoint_ns": "tools:a"}]

    async def test_finished_delegation_resolves_through_the_artifact(self) -> None:
        """The resume shape: no ledger record, the artifact carries the id."""
        messages = [
            HumanMessage(content="go"),
            AIMessage(content="", tool_calls=[]),
            ToolMessage(
                content="done",
                tool_call_id="call-x",
                artifact={"checkpoint_ns": "tools:x", "correlation_id": "cid-x"},
            ),
        ]
        graph = ThreadGraph(
            {
                ("orchestrator", ""): {"messages": messages},
                ("orchestrator", "tools:x"): {"messages": SUBAGENT_MESSAGES},
            }
        )
        runtime = _runtime(graph, DelegationRegistry())
        assert await runtime.subagent_messages("cid-x") == SUBAGENT_MESSAGES
        assert graph.reads[-1] == {"thread_id": "orchestrator", "checkpoint_ns": "tools:x"}

    async def test_ledger_tool_call_id_matches_a_pre_stamp_artifact(self) -> None:
        """A ledger-known delegation whose artifact predates the id stamp."""
        messages = [
            ToolMessage(
                content="done", tool_call_id="call-x", artifact={"checkpoint_ns": "tools:x"}
            )
        ]
        graph = ThreadGraph(
            {
                ("orchestrator", ""): {"messages": messages},
                ("orchestrator", "tools:x"): {"messages": []},
            }
        )
        registry = DelegationRegistry()
        registry.start("call-x", "cid-x", "slowmod", "d")
        runtime = _runtime(graph, registry)
        assert await runtime.subagent_messages("cid-x") == []

    async def test_unknown_id_fails_loudly(self) -> None:
        runtime = _runtime(ThreadGraph({("orchestrator", ""): {"messages": ORCHESTRATOR_MESSAGES}}))
        with pytest.raises(KeyError, match="task-unknown"):
            await runtime.subagent_messages("task-unknown")

    async def test_known_delegation_without_a_checkpoint_is_empty(self) -> None:
        registry = DelegationRegistry()
        registry.start("call-new", "cid-new", "slowmod", "d")
        runtime = _runtime(ThreadGraph(), registry)
        assert await runtime.subagent_messages("cid-new") == []


# ---------------------------------------------------------------------------
# artifact stamp (the durable correlation id ↔ namespace pair)
# ---------------------------------------------------------------------------


class TestCorrelationArtifactStamp:
    """AC: the finished delegation's thread stays addressable after a restart."""

    def test_stamps_command_tool_messages_and_bare_tool_messages(self) -> None:
        artifact = {"checkpoint_ns": "tools:a"}
        command = Command(
            update={
                "messages": [ToolMessage(content="ok", tool_call_id="call-a", artifact=artifact)]
            }
        )
        stamped = _with_correlation_artifact(command, "cid-a")
        assert isinstance(stamped, Command)
        tool_message = stamped.update["messages"][0]
        assert isinstance(tool_message, ToolMessage)
        assert tool_message.artifact == {"checkpoint_ns": "tools:a", "correlation_id": "cid-a"}
        # the original is kept untouched
        assert artifact == {"checkpoint_ns": "tools:a"}
        assert command.update["messages"][0] is not tool_message
        bare = ToolMessage(content="ok", tool_call_id="call-a", artifact=dict(artifact))
        stamped_bare = _with_correlation_artifact(bare, "cid-a")
        assert isinstance(stamped_bare, ToolMessage)
        assert stamped_bare.artifact["correlation_id"] == "cid-a"

    def test_results_without_a_checkpoint_pointer_pass_through(self) -> None:
        refusal = "subagent refused"
        assert _with_correlation_artifact(refusal, "cid") is refusal
        plain = ToolMessage(content="ok", tool_call_id="call-a")
        assert _with_correlation_artifact(plain, "cid") is plain
        empty_ns = ToolMessage(content="ok", tool_call_id="call-a", artifact={"checkpoint_ns": ""})
        assert _with_correlation_artifact(empty_ns, "cid") is empty_ns
        without_messages = Command(update={"todos": []})
        assert _with_correlation_artifact(without_messages, "cid") is without_messages
        without_update = Command(resume={"a": 1})
        assert _with_correlation_artifact(without_update, "cid") is without_update

    async def test_middleware_stamps_the_real_task_result_shape(self) -> None:
        """The deepagents ``task()`` return: ``Command(update={"messages": [...]})``."""
        middleware = CorrelationMiddleware(RecordingEmit())
        request = ToolCallRequest(
            tool_call={
                "name": "task",
                "args": {"description": "crawl /", "subagent_type": "slowmod"},
                "id": "call-a",
            },
            tool=None,
            state=None,
            runtime=None,
        )

        async def handler(_request: ToolCallRequest) -> Any:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content="slowmod done",
                            tool_call_id="call-a",
                            artifact={"checkpoint_ns": "tools:a"},
                        )
                    ]
                }
            )

        result = await middleware.awrap_tool_call(request, handler)  # type: ignore[arg-type]
        assert isinstance(result, Command)
        tool_message = result.update["messages"][0]
        assert isinstance(tool_message, ToolMessage)
        correlation_id = tool_message.artifact["correlation_id"]
        assert correlation_id.startswith("task-")
        assert tool_message.artifact["checkpoint_ns"] == "tools:a"
        assert tool_message.content == "slowmod done"


# ---------------------------------------------------------------------------
# session wiring
# ---------------------------------------------------------------------------


class TestSessionWiring:
    """AC: the runtime reads the session ledger (the facade's thread reads)."""

    async def test_runtime_resolves_the_session_ledger(self, tmp_path: Path) -> None:
        session = await Session.open(
            config=SessionConfig(
                target=TargetConfig(base_url="http://127.0.0.1:9/"),
                scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], schemes=["http"]),
            ),
            session_dir=tmp_path / "s",
            model=one_shot_model(),
        )
        try:
            runtime = session.runtime
            registry = session.delegations
            assert runtime is not None
            assert registry is not None
            # a fresh session: the orchestrator thread is empty, no delegations
            assert await runtime.thread_messages() == []
            assert await runtime.subagent_threads() == ()
            assert session.uptime >= 0.0
            # a ledger-known delegation without a checkpoint reads as empty
            registry.start("call-z", "cid-z", "slowmod", "d")
            assert await runtime.subagent_messages("cid-z") == []
            with pytest.raises(KeyError):
                await runtime.subagent_messages("task-unknown")
        finally:
            await session.close()
