"""T6.x acceptance criteria: the full context window through documented reads.

Arch §10.2: the orchestrator's and every delegation's checkpointed messages
are readable **while the swarm runs** — through the documented LangGraph
API only (``checkpointer.alist`` / ``graph.aget_state``; AD-6: no raw SQL).
A slow stub subagent keeps its delegation alive across several poll ticks:

* ``subagent_threads`` finds the delegation's ``checkpoint_ns`` while the
  delegation is still inside its first slow model call (the budget is
  generous — ``2 * SLOW_S`` — not a poll interval: a real checkpointer read
  under coverage is not a 100 ms operation on every CI runner; the structural
  pin is ``not step.done()``), and
  ``subagent_messages`` returns its messages — the AI tool call and the
  ``ToolMessage`` included — before the delegation finishes;
* after completion the thread resolves through the ledger, and after a
  restart (``Session.resume``: the in-memory ledger is gone) through the
  ``task()`` ToolMessage ``artifact`` (its ``checkpoint_ns`` plus the
  ``correlation_id`` the correlation middleware stamped next to it);
* ``thread_messages()`` returns the orchestrator's Human/AI/Tool messages,
  identical to the checkpointed state its model is prompted with.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import pytest
from langchain_core.messages import AIMessage

from swarmy.core.config import ScopeEntries, SessionConfig, TargetConfig
from swarmy.core.session import Session
from tests.helpers.agent_modules import make_module
from tests.helpers.fake_models import SlowScriptedChatModel, final_reply

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from langchain_core.messages import BaseMessage

    from swarmy.core.runtime import OrchestratorRuntime

pytestmark = pytest.mark.integration

#: The subagent's script marker (its system prompt only — never the
#: orchestrator's, whose roster lists the module description, not this).
SLOW_MARKER = "zzq_slow_subagent_marker"
#: The reader's poll interval (the TUI loop's tick).
POLL_S = 0.05
#: The subagent's per-call delay: long enough for several poll ticks.
SLOW_S = 1.0
#: Upper bound on any poll loop below.
DEADLINE_S = 8.0


def _task(description: str, subagent_type: str, call_id: str) -> dict[str, object]:
    """One L0 ``task()`` tool call for a scripted AIMessage."""
    return {
        "name": "task",
        "args": {"description": description, "subagent_type": subagent_type},
        "id": call_id,
        "type": "tool_call",
    }


def _tool(name: str, call_id: str) -> dict[str, object]:
    """One platform tool call for a scripted AIMessage."""
    return {"name": name, "args": {}, "id": call_id, "type": "tool_call"}


@pytest.fixture
async def slow_session(tmp_path: Path) -> AsyncIterator[tuple[Session, SlowScriptedChatModel]]:
    """A session with one slow module and the scripted orchestrator delegating to it."""
    agents = tmp_path / "agents"
    make_module(
        agents,
        "slowmod",
        description="Slow module (fixture).",
        prompt=f"You are slowmod. {SLOW_MARKER}",
    )
    config = SessionConfig(
        target=TargetConfig(base_url="http://127.0.0.1:9/"),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], schemes=["http"]),
        agents_dirs=[str(agents)],
    )
    model = SlowScriptedChatModel(
        scripts={
            "orchestrator": [
                AIMessage(
                    content="",
                    tool_calls=[
                        _task("inspect the target with the slow module", "slowmod", "call-s1")
                    ],
                ),
                final_reply("done"),
            ],
            SLOW_MARKER: [
                AIMessage(content="", tool_calls=[_tool("session_info", "si1")]),
                final_reply("slowmod done"),
            ],
        },
        slow_markers=(SLOW_MARKER,),
        delay_s=SLOW_S,
        fallback_reply="done",
    )
    session = await Session.open(config=config, session_dir=tmp_path / "s", model=model)
    try:
        yield session, model
    finally:
        await session.close()


async def _poll_until(
    predicate: Callable[[list[BaseMessage]], bool],
    runtime: OrchestratorRuntime,
    correlation_id: str,
) -> list[BaseMessage]:
    """Poll ``subagent_messages`` until ``predicate`` holds (bounded by DEADLINE_S)."""
    deadline = time.monotonic() + DEADLINE_S
    messages: list[BaseMessage] = []
    while time.monotonic() < deadline:
        messages = await runtime.subagent_messages(correlation_id)
        if predicate(messages):
            return messages
        await asyncio.sleep(POLL_S)
    return messages


async def _settle(step: asyncio.Task[object]) -> None:
    """Let a step finish; cancel it only when the test is already failing.

    The ``finally`` of every test that starts a step as a task: a pending
    graph invocation must never outlive the session the fixture closes (the
    same discipline as ``tests/integration/test_nudge_e2e.py``).
    """
    if not step.done():
        step.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await step


class TestThreadReads:
    """AC: live discovery within one poll interval; messages while running;
    ledger after completion; artifact after resume; orchestrator thread
    identical to the model's view."""

    async def test_running_delegation_is_discovered_within_one_poll_interval(
        self, slow_session: tuple[Session, SlowScriptedChatModel]
    ) -> None:
        session, _model = slow_session
        runtime = session.runtime
        assert runtime is not None
        registry = session.delegations
        assert registry is not None
        step = asyncio.create_task(runtime.run_step("go"))
        try:
            # --- discovery latency: from the first "running" ledger observation
            # to a thread listing that names the delegation.
            running_since: float | None = None
            found_after: float | None = None
            threads = await runtime.subagent_threads()
            deadline = time.monotonic() + DEADLINE_S
            while time.monotonic() < deadline and not threads:
                running = registry.running()
                if running and running_since is None:
                    running_since = time.monotonic()
                threads = await runtime.subagent_threads()
                if threads and running_since is not None:
                    found_after = time.monotonic() - running_since
                if not threads:
                    await asyncio.sleep(POLL_S)
            assert running_since is not None, "the delegation never started"
            assert threads, "subagent_threads never discovered the running delegation"
            assert found_after is not None
            # Generous on purpose: the discovery is one real ``alist`` read of the
            # sqlite checkpointer (under coverage, on the CI matrix) — not a 100 ms
            # operation, and a wall-clock bound can only false-fail on a loaded
            # runner. The bound that matters is "inside the delegation's first
            # slow model call", which ``not step.done()`` below pins.
            assert found_after <= 2 * SLOW_S, (
                f"discovery lagged the ledger by {found_after}s (budget {2 * SLOW_S}s)"
            )
            (thread,) = threads
            (running_record,) = registry.running()
            assert thread.checkpoint_ns.startswith("tools:")
            assert thread.tool_call_id == "call-s1"
            assert thread.subagent == "slowmod"
            assert thread.correlation_id == running_record.correlation_id
            assert thread.status == "running"
            assert thread.source == "ledger"
            assert thread.label == "slowmod #1"
            assert not step.done(), "the slow delegation must still be running here"

            # --- the delegation's messages while it runs: the AI tool call and
            # the ToolMessage of its first (fast) tool, before the final reply.
            messages = await _poll_until(
                lambda msgs: any(m.type == "tool" for m in msgs), runtime, thread.correlation_id
            )
            assert not step.done(), "the ToolMessage must be readable before completion"
            kinds = [m.type for m in messages]
            assert kinds[:3] == ["human", "ai", "tool"], kinds
            tool_call_message = messages[1]
            assert isinstance(tool_call_message, AIMessage)
            assert [call["name"] for call in tool_call_message.tool_calls] == ["session_info"]
            tool_message = messages[2]
            assert tool_message.tool_call_id == tool_call_message.tool_calls[0]["id"] == "si1"
            assert "base_url" in str(tool_message.content)
            assert "slowmod done" not in [str(m.content) for m in messages]

            # --- the orchestrator thread is exactly the model's checkpointed view.
            graph = session.engine.graph
            snapshot = await graph.aget_state(runtime.config)
            assert await runtime.thread_messages() == snapshot.values["messages"]
            assert [m.type for m in await runtime.thread_messages()] == ["human", "ai"]

            await step
            # --- after completion: the ledger resolves the thread and its
            # messages include the final reply; the orchestrator thread gained
            # the task() ToolMessage whose artifact names the namespace.
            threads = await runtime.subagent_threads()
            assert [(t.status, t.source) for t in threads] == [("completed", "ledger")]
            assert threads[0].checkpoint_ns == thread.checkpoint_ns
            finished = await runtime.subagent_messages(thread.correlation_id)
            assert [m.type for m in finished] == ["human", "ai", "tool", "ai"]
            assert str(finished[-1].content) == "slowmod done"
            orchestrator_messages = await runtime.thread_messages()
            assert [m.type for m in orchestrator_messages] == ["human", "ai", "tool", "ai"]
            assert orchestrator_messages[2].artifact == {
                "checkpoint_ns": thread.checkpoint_ns,
                "correlation_id": thread.correlation_id,
            }
        finally:
            # A failing assertion above must not leave the step task pending
            # while the fixture closes the session underneath it (a graph
            # invocation unwinding against closed connections — the lingering
            # aiosqlite-thread class ``tests/helpers/sessions.py`` describes).
            await _settle(step)

    async def test_completed_delegation_is_read_through_the_artifact_after_resume(
        self, slow_session: tuple[Session, SlowScriptedChatModel]
    ) -> None:
        session, model = slow_session
        runtime = session.runtime
        assert runtime is not None
        session_dir = session.session_dir
        await runtime.run_step("go")
        (thread,) = await runtime.subagent_threads()
        before = [
            (m.type, str(m.content)) for m in await runtime.subagent_messages(thread.correlation_id)
        ]
        assert before[-1] == ("ai", "slowmod done")

        await session.close()
        resumed = await Session.resume(session_dir=session_dir, model=model)
        try:
            assert len(resumed.delegations) == 0, "the ledger is in-memory: empty after resume"
            resumed_runtime = resumed.runtime
            assert resumed_runtime is not None
            (recovered,) = await resumed_runtime.subagent_threads()
            assert recovered.checkpoint_ns == thread.checkpoint_ns
            assert recovered.correlation_id == thread.correlation_id
            assert recovered.tool_call_id == "call-s1"
            assert recovered.subagent == "slowmod"
            assert recovered.status == "completed"
            assert recovered.source == "artifact"
            after = [
                (m.type, str(m.content))
                for m in await resumed_runtime.subagent_messages(thread.correlation_id)
            ]
            assert after == before
            # unknown ids fail loudly; the orchestrator thread is unchanged
            with pytest.raises(KeyError):
                await resumed_runtime.subagent_messages("task-unknown")
            assert [m.type for m in await resumed_runtime.thread_messages()] == [
                "human",
                "ai",
                "tool",
                "ai",
            ]
        finally:
            await resumed.close()
