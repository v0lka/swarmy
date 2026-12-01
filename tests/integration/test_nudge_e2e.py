"""Operator nudges end to end: journal → inbox → the running delegation (arch §9.4).

The platform nudge path (roadmap T6.1.1) is unit-tested piece by piece; this
module drives it through the real contour — a ``Session`` composed over the
echo app, the L0 ``task()`` tool, the correlation middleware and the
checkpointer — with a slow stub subagent keeping its delegation alive across
the operator's action:

* **delivered** — the operator nudges a running delegation through the TUI
  ``SessionView`` facade. The ``SubagentNudged`` event is journaled with the
  projected digest, the text is queued in the inbox and the orchestrator is
  told through the runtime queue. At the delegation's next model call the
  ``NudgeMiddleware`` drains it: the ``[operator nudge]`` ``HumanMessage`` is
  checkpointed and readable through ``subagent_messages(cid)`` **while the
  delegation still runs**, and it is the last message of that model call's
  prompt. The ``task()`` result carries no undelivered notice, and the next
  orchestrator step serves the "Operator nudged …" notification.
* **undelivered** — the delegation's last model call is already in flight when
  the operator nudges (the ledger still says ``running``, so the fail-closed
  check accepts it). No later ``before_model`` exists, so the correlation
  middleware reports the nudge back: the notice lands on the tail of the
  ``task()`` ``ToolMessage`` the orchestrator reads and in the
  ``TaskCompleted`` digest; the subagent thread never saw it.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from swarmy.core.config import ScopeEntries, SessionConfig, TargetConfig
from swarmy.core.nudges import NUDGE_PREFIX, UNDELIVERED_NUDGE_PREFIX
from swarmy.core.session import Session
from swarmy.events.models import (
    EventSource,
    SubagentNudgedPayload,
    TaskCompletedPayload,
)
from swarmy.tools.projector import UNTRUSTED_BEGIN, UNTRUSTED_END
from swarmy.tui.state import SessionView
from tests.helpers.agent_modules import make_module
from tests.helpers.fake_models import SlowScriptedChatModel, final_reply, task_call

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from langchain_core.messages import BaseMessage

    from swarmy.core.nudges import DelegationRecord
    from swarmy.core.runtime import OrchestratorRuntime

    # Type-only: the fixture module is loaded by ``tests/integration/conftest.py``
    # through importlib (the ``tests/fixtures/`` tree is data, not a package).
    from tests.fixtures.echo_app.app import EchoServer

pytestmark = pytest.mark.integration

#: The subagent's script marker (its system prompt only — never the
#: orchestrator's, whose roster lists the module description, not this).
SLOW_MARKER = "zzq_nudge_slow_subagent_marker"
#: The orchestrator's script marker (its system prompt names the role).
ORCHESTRATOR = "orchestrator"
#: The fixture module (and subagent) name.
MODULE = "nudge_slow"
#: The delegation's final answer.
DONE = "nudge_slow done"
#: The reader's poll interval (the TUI loop's tick).
POLL_S = 0.05
#: The subagent's per-call delay: long enough for several poll ticks and for
#: the operator's journal-first nudge to land while the call is in flight.
SLOW_S = 1.0
#: Upper bound on any poll loop below.
DEADLINE_S = 8.0
#: The operator's nudge (delivered scenario).
NUDGE_TEXT = "fetch /robots.txt before anything else"
#: The orchestrator-side notice of that nudge (next step boundary).
NOTICE = f"Operator nudged {MODULE} #1: {NUDGE_TEXT}"
#: A nudge the operator sends once the delegation's last model call started.
LATE_NUDGE = "one more thing: check /private too"
LATE_NOTICE = f"Operator nudged {MODULE} #1: {LATE_NUDGE}"


def _tool_call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    """One tool call for a scripted AIMessage."""
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _ai(*tool_calls: dict[str, object]) -> AIMessage:
    """An AIMessage issuing the given tool calls."""
    return AIMessage(content="", tool_calls=list(tool_calls))  # type: ignore[arg-type]


def _is_nudge(message: BaseMessage) -> bool:
    """Whether ``message`` is an injected operator nudge."""
    return message.type == "human" and str(message.content).startswith(NUDGE_PREFIX)


def _humans(request: list[BaseMessage]) -> list[str]:
    """The human texts of one recorded model request."""
    return [str(message.content) for message in request if message.type == "human"]


@pytest.fixture
async def nudge_session(
    tmp_path: Path, echo_server: EchoServer
) -> AsyncIterator[tuple[Session, SlowScriptedChatModel, EchoServer]]:
    """A session over the echo app with one slow module the orchestrator delegates to.

    The module's script makes two real ``http_get`` probes of the echo server
    (``/landing``, then ``/robots.txt``) and answers; every one of its model
    calls sleeps ``SLOW_S`` **before** the answer, so the delegation stays
    alive across the operator's action.
    """
    agents = tmp_path / "agents"
    make_module(
        agents,
        MODULE,
        description="Slow nudged module (fixture).",
        prompt=f"You are {MODULE}: you probe the authorized target. {SLOW_MARKER}",
    )
    config = SessionConfig(
        target=TargetConfig(base_url=f"{echo_server.base_url}/"),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], ports=[echo_server.port], schemes=["http"]),
        agents_dirs=[str(agents)],
    )
    model = SlowScriptedChatModel(
        scripts={
            ORCHESTRATOR: [
                task_call("probe the target with the slow module", MODULE, "call-n1"),
                final_reply("delegation done; awaiting notifications"),
                # the "Operator nudged …" notification is served at the next step
                final_reply("nudge notification served"),
            ],
            SLOW_MARKER: [
                _ai(_tool_call("http_get", {"url": echo_server.url("/landing")}, "h1")),
                _ai(_tool_call("http_get", {"url": echo_server.url("/robots.txt")}, "h2")),
                final_reply(DONE),
            ],
        },
        slow_markers=(SLOW_MARKER,),
        delay_s=SLOW_S,
        fallback_reply="done",
    )
    session = await Session.open(config=config, session_dir=tmp_path / "s", model=model)
    try:
        yield session, model, echo_server
    finally:
        await session.close()


async def _wait_until(predicate: Callable[[], bool], what: str) -> None:
    """Poll ``predicate`` every ``POLL_S`` until it holds (bounded by DEADLINE_S)."""
    deadline = time.monotonic() + DEADLINE_S
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(POLL_S)
    pytest.fail(f"timed out waiting for {what}")


async def _running_delegation(session: Session) -> DelegationRecord:
    """The ledger's single running delegation (waited for)."""
    registry = session.delegations
    assert registry is not None
    await _wait_until(lambda: len(registry.running()) == 1, "the delegation to start")
    (record,) = registry.running()
    return record


async def _nudge_visible(runtime: OrchestratorRuntime, correlation_id: str) -> list[BaseMessage]:
    """Poll the delegation thread until the injected nudge is checkpointed."""
    deadline = time.monotonic() + DEADLINE_S
    messages: list[BaseMessage] = []
    while time.monotonic() < deadline:
        messages = await runtime.subagent_messages(correlation_id)
        if any(_is_nudge(message) for message in messages):
            return messages
        await asyncio.sleep(POLL_S)
    pytest.fail("the nudge never became visible in the delegation thread")


async def _settle(step: asyncio.Task[object]) -> None:
    """Let a step finish; cancel it only when the test is already failing."""
    if not step.done():
        step.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await step


class TestNudgeDelivered:
    """AC: a nudge to a running delegation is journaled, reaches the subagent's
    next model call and is readable through ``subagent_messages`` before the
    delegation completes; the orchestrator is told at the next step boundary."""

    async def test_nudge_is_journaled_delivered_at_the_next_model_call_and_visible_while_running(
        self, nudge_session: tuple[Session, SlowScriptedChatModel, EchoServer]
    ) -> None:
        session, model, echo = nudge_session
        runtime = session.runtime
        assert runtime is not None
        registry = session.delegations
        inbox = session.nudges
        assert registry is not None
        assert inbox is not None
        step = asyncio.create_task(runtime.run_step("go"))
        try:
            record = await _running_delegation(session)
            cid = record.correlation_id
            assert record.label == f"{MODULE} #1"
            # The first model call is in flight (its before_model hook already
            # ran and drained nothing): a nudge queued now is picked up by the
            # hook of the *next* call, never by this one.
            await _wait_until(lambda: model.slow_calls_started >= 1, "the first slow call")
            assert not step.done()

            # --- the operator nudges through the TUI facade (nudge-mode composer).
            await SessionView(session).nudge_subagent(cid, NUDGE_TEXT)

            # Journal-first: the audit event carries the projected digest, and
            # the text is queued — nothing has reached the subagent yet.
            rows = await session.reader.by_type("SubagentNudged")
            assert len(rows) == 1
            assert rows[0].source == EventSource.PLATFORM
            payload = rows[0].payload
            assert isinstance(payload, SubagentNudgedPayload)
            assert payload.correlation_id == cid
            assert payload.subagent == MODULE
            assert payload.nudge_digest == NUDGE_TEXT
            assert payload.origin == "operator"
            assert payload.status == "queued"
            assert inbox.pending(cid) == (NUDGE_TEXT,)
            assert runtime.pending_injections() == 1

            # --- delivery at the next model call: the injected HumanMessage is
            # checkpointed and readable through the documented read while the
            # delegation still runs.
            messages = await _nudge_visible(runtime, cid)
            assert not step.done(), "the nudge must be readable before completion"
            current = registry.get(cid)
            assert current is not None
            assert current.status == "running"
            assert [m.type for m in messages][:4] == ["human", "ai", "tool", "human"], [
                m.type for m in messages
            ]
            first_call = messages[1]
            assert isinstance(first_call, AIMessage)
            assert first_call.tool_calls[0]["name"] == "http_get"
            assert first_call.tool_calls[0]["args"] == {"url": echo.url("/landing")}
            assert messages[2].tool_call_id == "h1"
            assert "landing page" in str(messages[2].content)
            nudge_message = messages[3]
            assert isinstance(nudge_message, HumanMessage)
            assert nudge_message.content == f"{NUDGE_PREFIX} {NUDGE_TEXT}"
            assert DONE not in [str(m.content) for m in messages]
            assert inbox.pending(cid) == ()  # drained by the hook

            await step
            current = registry.get(cid)
            assert current is not None
            assert current.status == "completed"
            # --- the finished thread: the nudge sits between the two probes.
            finished = await runtime.subagent_messages(cid)
            assert [m.type for m in finished] == [
                "human",
                "ai",
                "tool",
                "human",
                "ai",
                "tool",
                "ai",
            ]
            assert finished[3].content == f"{NUDGE_PREFIX} {NUDGE_TEXT}"
            assert "User-agent" in str(finished[5].content)
            assert str(finished[-1].content) == DONE
            # The echo app really served both scripted probes of the delegation.
            assert [entry.target for entry in echo.log.entries] == ["/landing", "/robots.txt"]
            # Prompt probes: the second model call was shown the nudge as its
            # last message; the first call never saw it.
            subagent_requests = model.requests_for(SLOW_MARKER)
            assert len(subagent_requests) == 3
            assert not any(_is_nudge(m) for m in subagent_requests[0])
            assert subagent_requests[1][-1].content == f"{NUDGE_PREFIX} {NUDGE_TEXT}"
            assert f"{NUDGE_PREFIX} {NUDGE_TEXT}" in _humans(subagent_requests[2])

            # --- a consumed nudge leaves no undelivered notice anywhere. (The
            # tool result enters the orchestrator's context through the §6.8
            # projector, hence the untrusted-target-content markers.)
            orchestrator_thread = await runtime.thread_messages()
            assert [m.type for m in orchestrator_thread] == ["human", "ai", "tool", "ai"]
            assert orchestrator_thread[2].tool_call_id == "call-n1"
            assert (
                str(orchestrator_thread[2].content) == f"{UNTRUSTED_BEGIN} {DONE} {UNTRUSTED_END}"
            )
            assert UNDELIVERED_NUDGE_PREFIX not in str(orchestrator_thread[2].content)
            (completed,) = await session.reader.by_type("TaskCompleted")
            completed_payload = completed.payload
            assert isinstance(completed_payload, TaskCompletedPayload)
            assert completed_payload.status == "completed"
            assert completed_payload.correlation_id == cid
            assert UNDELIVERED_NUDGE_PREFIX not in completed_payload.summary_digest
            assert len(await session.reader.by_type("SubagentNudged")) == 1

            # --- the orchestrator learns about the steering at the next step
            # boundary: the queued notice is injected as a HumanMessage and is
            # the last message of that step's model call.
            assert runtime.pending_injections() == 1
            await runtime.run_step()
            orchestrator_thread = await runtime.thread_messages()
            assert [m.type for m in orchestrator_thread] == [
                "human",
                "ai",
                "tool",
                "ai",
                "human",
                "ai",
            ]
            assert orchestrator_thread[4].content == NOTICE
            assert str(orchestrator_thread[-1].content) == "nudge notification served"
            orchestrator_requests = model.requests_for(ORCHESTRATOR)
            assert len(orchestrator_requests) == 3
            assert orchestrator_requests[2][-1].content == NOTICE
            assert runtime.pending_injections() == 0
        finally:
            await _settle(step)


class TestNudgeUndelivered:
    """AC: a nudge queued after the delegation's last model call started is
    reported back — on the ``task()`` ToolMessage tail and in the
    ``TaskCompleted`` digest — and never reaches the subagent thread."""

    async def test_nudge_after_the_last_model_call_is_reported_back_to_the_orchestrator(
        self, nudge_session: tuple[Session, SlowScriptedChatModel, EchoServer]
    ) -> None:
        session, model, echo = nudge_session
        runtime = session.runtime
        assert runtime is not None
        registry = session.delegations
        inbox = session.nudges
        assert registry is not None
        assert inbox is not None
        step = asyncio.create_task(runtime.run_step("go"))
        try:
            record = await _running_delegation(session)
            cid = record.correlation_id
            # The subagent's LAST model call is in flight: the before_model
            # hook of this call — the delegation's last drain point — has
            # already run, so a nudge queued now can never reach the model.
            # The ledger still says ``running``: the fail-closed check passes.
            await _wait_until(lambda: model.slow_calls_started >= 3, "the final slow call")
            before = await runtime.subagent_messages(cid)
            assert [m.type for m in before] == ["human", "ai", "tool", "ai", "tool"]
            assert not step.done()

            await session.nudge_subagent(cid, LATE_NUDGE)
            rows = await session.reader.by_type("SubagentNudged")
            assert len(rows) == 1
            payload = rows[0].payload
            assert isinstance(payload, SubagentNudgedPayload)
            assert payload.correlation_id == cid
            assert payload.nudge_digest == LATE_NUDGE
            assert inbox.pending(cid) == (LATE_NUDGE,)
            assert runtime.pending_injections() == 1

            await step
            current = registry.get(cid)
            assert current is not None
            assert current.status == "completed"
            # --- the subagent thread never saw it; the inbox is empty.
            finished = await runtime.subagent_messages(cid)
            assert [m.type for m in finished] == [
                "human",
                "ai",
                "tool",
                "ai",
                "tool",
                "ai",
            ]
            assert not any(_is_nudge(m) for m in finished)
            assert str(finished[-1].content) == DONE
            assert len(inbox) == 0
            subagent_requests = model.requests_for(SLOW_MARKER)
            assert len(subagent_requests) == 3
            assert not any(_is_nudge(m) for request in subagent_requests for m in request)

            # --- the notice rides the HEAD of the task() ToolMessage the
            # orchestrator reads (the §6.8 budget cuts the tail: a notice
            # appended last would vanish behind a long delegation result).
            orchestrator_thread = await runtime.thread_messages()
            assert [m.type for m in orchestrator_thread] == ["human", "ai", "tool", "ai"]
            tool_message = orchestrator_thread[2]
            assert tool_message.tool_call_id == "call-n1"
            content = str(tool_message.content)
            head, separator, tail = content.partition(UNDELIVERED_NUDGE_PREFIX)
            assert separator, content
            assert content.startswith(UNTRUSTED_BEGIN)
            assert content.endswith(UNTRUSTED_END)
            # The notice comes first, right after the §6.8 begin marker …
            assert head.strip() == UNTRUSTED_BEGIN, content
            assert tail.startswith(" The operator nudged this delegation")
            assert "never reached its context" in tail
            assert f"{NUDGE_PREFIX} {LATE_NUDGE}" in tail
            # … and the delegation's own result follows it, intact.
            assert tail.rstrip().endswith(f"{DONE} {UNTRUSTED_END}"), content
            # --- … and the TaskCompleted digest keeps the honest pair.
            (completed,) = await session.reader.by_type("TaskCompleted")
            completed_payload = completed.payload
            assert isinstance(completed_payload, TaskCompletedPayload)
            assert completed_payload.correlation_id == cid
            assert completed_payload.subagent == MODULE
            assert completed_payload.status == "completed"
            # The real L0 ``task`` tool returns a ``Command`` carrying the
            # ToolMessage, so the digest is its projected rendering — the
            # notice and the nudge line must both be named in it.
            digest = completed_payload.summary_digest
            assert DONE in digest
            assert UNDELIVERED_NUDGE_PREFIX in digest
            assert "never reached its context" in digest
            assert f"{NUDGE_PREFIX} {LATE_NUDGE}" in digest
            # The orchestrator model read the notice with the task result.
            orchestrator_requests = model.requests_for(ORCHESTRATOR)
            assert len(orchestrator_requests) == 2
            assert UNDELIVERED_NUDGE_PREFIX in str(orchestrator_requests[1][-1].content)

            # --- the orchestrator is still told about the steering at the
            # next step boundary (it may relay it in a follow-up delegation).
            assert runtime.pending_injections() == 1
            await runtime.run_step()
            orchestrator_thread = await runtime.thread_messages()
            assert orchestrator_thread[4].content == LATE_NOTICE
            assert len(model.requests_for(ORCHESTRATOR)) == 3
            assert runtime.pending_injections() == 0
            # The echo app served exactly the two scripted probes: the late
            # nudge changed nothing on the target.
            assert [entry.target for entry in echo.log.entries] == ["/landing", "/robots.txt"]
        finally:
            await _settle(step)
