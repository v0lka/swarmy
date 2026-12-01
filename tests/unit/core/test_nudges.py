"""Operator nudge path (roadmap T6.1.1, arch §9.4).

Acceptance criteria under test:

* ``NudgeMiddleware.abefore_model`` with a fake runtime/state injects exactly
  one ``HumanMessage`` per nudge and empties the inbox; without nudges (or
  outside a delegation) it returns ``None``.
* ``Session.nudge_subagent`` journals ``SubagentNudged`` **before** putting the
  text into the inbox; a second call for a completed/unknown delegation raises
  ``ValueError`` without any inbox write (and no journal row).
* The nudge text is masked (secret → ``<masked:name>``) and the journal carries
  the projected digest.
* Every assembled ``_build_subagent`` (module and generalist) carries a
  ``NudgeMiddleware`` bound to the session-global inbox.
* ``CorrelationMiddleware`` registers the delegation in the ledger and, when a
  delegation finishes with undelivered nudges, places the notice at the head
  of the ``ToolMessage`` and of the ``TaskCompleted`` digest (the budgets cut
  the tail).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from tests.helpers.fake_models import one_shot_model

from swarmy.core.config import ScopeEntries, SecretsConfig, SessionConfig, TargetConfig
from swarmy.core.hitl import ApprovalQueue
from swarmy.core.nudges import (
    NUDGE_PREFIX,
    UNDELIVERED_NUDGE_PREFIX,
    DelegationRecord,
    DelegationRegistry,
    NudgeInbox,
    NudgeMiddleware,
    format_undelivered_nudges,
)
from swarmy.core.runtime import CorrelationMiddleware, OrchestratorRuntime, _correlation_id
from swarmy.core.session import Session
from swarmy.events.models import SubagentNudgedPayload
from swarmy.tools.projector import UNTRUSTED_BEGIN, ContextProjector

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

    from swarmy.events.models import EventEnvelope

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class RecordingEmit:
    """Captures platform events published by the runtime/middleware."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Mapping[str, object]]] = []

    async def __call__(self, event_type: str, payload: Mapping[str, object]) -> str:
        self.events.append((event_type, payload))
        return f"journalled {event_type}"


@contextmanager
def _delegation(correlation_id: str) -> Iterator[None]:
    """Pretend to run inside one delegation (the runtime's contextvar)."""
    token = _correlation_id.set(correlation_id)
    try:
        yield
    finally:
        _correlation_id.reset(token)


def _task_request(
    *, call_id: str = "call-1", description: str = "crawl /admin", subagent: str = "crawler"
) -> ToolCallRequest:
    """One L0 ``task()`` tool-call request double."""
    return ToolCallRequest(
        tool_call={
            "name": "task",
            "args": {"description": description, "subagent_type": subagent},
            "id": call_id,
        },
        tool=None,
        state=None,
        runtime=None,
    )


async def _run_task(
    middleware: CorrelationMiddleware,
    handler: Callable[[ToolCallRequest], Awaitable[object]],
    **request_kwargs: str,
) -> object:
    """Drive one ``task()`` call through the correlation middleware."""
    request = _task_request(**request_kwargs)
    return await middleware.awrap_tool_call(request, handler)  # type: ignore[arg-type]


class MockGraph:
    """Minimal graph double for the runtime's queue-only contours."""

    async def ainvoke(self, value: object, config: object, /, **kwargs: object) -> object:
        return {"messages": []}


def _runtime(emit: RecordingEmit, projector: ContextProjector | None = None) -> OrchestratorRuntime:
    """A runtime over the mock graph (notifications contour only)."""
    return OrchestratorRuntime(
        graph=MockGraph(),  # type: ignore[arg-type]
        emit=emit,
        policies=(),
        projector=projector if projector is not None else ContextProjector(),
        approvals=ApprovalQueue(),
        thread_id="orchestrator",
    )


# ---------------------------------------------------------------------------
# NudgeInbox
# ---------------------------------------------------------------------------


class TestNudgeInbox:
    """put/drain/pending keyed by correlation id; drain is atomic per key."""

    def test_put_drain_pending(self) -> None:
        inbox = NudgeInbox()
        assert inbox.drain("task-a") == []
        inbox.put("task-a", "first")
        inbox.put("task-a", "second")
        inbox.put("task-b", "other")
        assert inbox.pending("task-a") == ("first", "second")  # snapshot, no drain
        assert len(inbox) == 3
        assert inbox.drain("task-a") == ["first", "second"]  # put order
        assert inbox.pending("task-a") == ()
        assert inbox.drain("task-a") == []  # drained: nothing left
        assert inbox.pending("task-b") == ("other",)  # other keys untouched
        assert len(inbox) == 1


# ---------------------------------------------------------------------------
# DelegationRegistry
# ---------------------------------------------------------------------------


class TestDelegationRegistry:
    """The ledger the operator nudges by: tool-call key, correlation key, status."""

    def test_start_get_complete_and_labels(self) -> None:
        registry = DelegationRegistry()
        first = registry.start("call-1", "task-a", "crawler", "crawl /")
        second = registry.start("call-2", "task-b", "crawler", "crawl /admin")
        xss = registry.start("call-3", "task-c", "xss-detector", "probe")
        assert isinstance(first, DelegationRecord)
        assert first.status == "running"
        assert first.is_running
        assert first.label == "crawler #1"  # per-subagent ordinal
        assert second.label == "crawler #2"
        assert xss.label == "xss-detector #1"
        assert registry.get("task-a") is first
        assert registry.get_by_tool_call("call-1") is first
        assert registry.get("nope") is None
        assert registry.get_by_tool_call("nope") is None
        assert [record.correlation_id for record in registry.running()] == [
            "task-a",
            "task-b",
            "task-c",
        ]
        assert len(registry) == 3

        resolved = registry.complete("task-a", "completed")
        assert resolved is not None
        assert resolved.status == "completed"
        assert not resolved.is_running
        assert resolved.finished_at is not None
        assert registry.get("task-a") is resolved  # both indexes see the update
        assert registry.get_by_tool_call("call-1") is resolved
        assert [record.correlation_id for record in registry.running()] == ["task-b", "task-c"]

        failed = registry.complete("task-b", "failed")
        assert failed is not None
        assert failed.status == "failed"
        assert registry.complete("unknown", "completed") is None  # never an error


# ---------------------------------------------------------------------------
# NudgeMiddleware
# ---------------------------------------------------------------------------


class TestNudgeMiddleware:
    """AC: one HumanMessage per nudge, inbox emptied; None without nudges."""

    async def test_injects_one_human_message_per_nudge_and_drains(self) -> None:
        inbox = NudgeInbox()
        inbox.put("task-a", "focus on /admin")
        inbox.put("task-a", "skip the login form")
        middleware = NudgeMiddleware(inbox)
        with _delegation("task-a"):
            update = await middleware.abefore_model({"messages": []}, None)  # type: ignore[arg-type]
        assert update is not None
        messages = update["messages"]
        assert isinstance(messages, list)
        assert len(messages) == 2
        assert all(isinstance(message, HumanMessage) for message in messages)
        assert [message.content for message in messages] == [
            f"{NUDGE_PREFIX} focus on /admin",
            f"{NUDGE_PREFIX} skip the login form",
        ]
        assert inbox.pending("task-a") == ()  # emptied
        assert len(inbox) == 0

    async def test_returns_none_without_nudges(self) -> None:
        middleware = NudgeMiddleware(NudgeInbox())
        with _delegation("task-a"):
            assert await middleware.abefore_model({}, None) is None  # type: ignore[arg-type]

    async def test_returns_none_outside_a_delegation(self) -> None:
        """The orchestrator (empty correlation id) never drains anything."""
        inbox = NudgeInbox()
        inbox.put("", "must not be read")
        middleware = NudgeMiddleware(inbox)
        assert await middleware.abefore_model({}, None) is None  # type: ignore[arg-type]
        assert len(inbox) == 1

    async def test_drains_only_the_current_delegation(self) -> None:
        inbox = NudgeInbox()
        inbox.put("task-a", "for a")
        inbox.put("task-b", "for b")
        with _delegation("task-a"):
            update = await NudgeMiddleware(inbox).abefore_model({}, None)  # type: ignore[arg-type]
        assert update is not None
        assert len(update["messages"]) == 1
        assert inbox.pending("task-b") == ("for b",)


# ---------------------------------------------------------------------------
# CorrelationMiddleware: ledger + undelivered nudges
# ---------------------------------------------------------------------------


class TestCorrelationMiddlewareLedger:
    """The middleware registers/resolves delegations in the shared ledger."""

    async def test_registers_the_delegation_and_resolves_it(self) -> None:
        emit = RecordingEmit()
        registry, inbox = DelegationRegistry(), NudgeInbox()
        middleware = CorrelationMiddleware(emit, registry=registry, inbox=inbox)
        seen: dict[str, object] = {}

        async def handler(request: ToolCallRequest) -> object:
            seen["record"] = registry.get_by_tool_call("call-7")
            seen["running"] = [record.label for record in registry.running()]
            return ToolMessage(content="done", tool_call_id="call-7")

        await _run_task(middleware, handler, call_id="call-7", description="crawl /admin")
        record = seen["record"]
        assert isinstance(record, DelegationRecord)
        assert record.status == "running"  # registered before the graph runs
        assert record.tool_call_id == "call-7"
        assert record.subagent == "crawler"
        assert record.description == "crawl /admin"
        assert record.correlation_id.startswith("task-")
        assert record.correlation_id == emit.events[0][1]["correlation_id"]
        assert seen["running"] == ["crawler #1"]
        assert registry.get(record.correlation_id) is not None
        assert registry.get(record.correlation_id).status == "completed"  # type: ignore[union-attr]
        assert inbox.pending(record.correlation_id) == ()  # nothing was queued

    async def test_failed_delegation_resolves_to_failed(self) -> None:
        emit = RecordingEmit()
        registry = DelegationRegistry()
        middleware = CorrelationMiddleware(emit, registry=registry)

        async def handler(request: ToolCallRequest) -> object:
            raise RuntimeError("subagent graph exploded")

        with pytest.raises(RuntimeError, match="exploded"):
            await _run_task(middleware, handler)
        correlation_id = str(emit.events[0][1]["correlation_id"])
        record = registry.get(correlation_id)
        assert record is not None
        assert record.status == "failed"

    async def test_paused_delegation_stays_running(self) -> None:
        """GraphInterrupt = HITL pause: still nudgeable on the resume."""
        emit = RecordingEmit()
        registry = DelegationRegistry()
        middleware = CorrelationMiddleware(emit, registry=registry)

        async def handler(request: ToolCallRequest) -> object:
            raise GraphInterrupt()

        with pytest.raises(GraphInterrupt):
            await _run_task(middleware, handler)
        correlation_id = str(emit.events[0][1]["correlation_id"])
        record = registry.get(correlation_id)
        assert record is not None
        assert record.is_running
        assert [kind for kind, _ in emit.events] == ["TaskRequested"]  # dangling until resume

    async def test_resume_replay_is_the_same_delegation(self) -> None:
        """The L0 replays the interrupted task node under the same tool call id.

        One delegation, one id: the replay reuses the paused record's
        correlation id (no ghost ``running`` record, no second ordinal) and
        the nudge the operator queued during the pause is still addressed to
        the id the resumed subagent drains (arch §9.4 — steering is never
        silently dropped).
        """
        emit = RecordingEmit()
        registry, inbox = DelegationRegistry(), NudgeInbox()
        middleware = CorrelationMiddleware(emit, registry=registry, inbox=inbox)
        paused: dict[str, object] = {}
        resumed: dict[str, object] = {}

        async def first_call(request: ToolCallRequest) -> object:
            paused["cid"] = _correlation_id.get()
            raise GraphInterrupt()

        with pytest.raises(GraphInterrupt):
            await _run_task(middleware, first_call, call_id="call-7")
        paused_cid = str(paused["cid"])
        # The operator nudges the paused delegation while the gate is pending.
        inbox.put(paused_cid, "also check /backup")

        async def replay(request: ToolCallRequest) -> object:
            resumed["cid"] = _correlation_id.get()
            resumed["label"] = registry.get_by_tool_call("call-7").label  # type: ignore[union-attr]
            resumed["running"] = [record.label for record in registry.running()]
            # What the resumed subagent's NudgeMiddleware does before its
            # next model call: drain the inbox for the current delegation.
            resumed["drained"] = inbox.drain(_correlation_id.get())
            return ToolMessage(content="done after the gate", tool_call_id="call-7")

        result = await _run_task(middleware, replay, call_id="call-7")
        assert isinstance(result, ToolMessage)
        assert resumed["cid"] == paused_cid
        assert resumed["label"] == "crawler #1"  # the ordinal did not advance
        assert resumed["running"] == ["crawler #1"]  # one record, not a ghost + a replay
        assert resumed["drained"] == ["also check /backup"]
        assert len(registry) == 1
        record = registry.get(paused_cid)
        assert record is not None
        assert record.status == "completed"
        assert [kind for kind, _ in emit.events] == [
            "TaskRequested",  # the first entry (paused)
            "TaskRequested",  # the replay re-enters the same delegation
            "TaskCompleted",
        ]
        assert {payload["correlation_id"] for _, payload in emit.events} == {paused_cid}


class TestCorrelationMiddlewareUndeliveredNudges:
    """AC: undelivered nudges lead the ToolMessage and the digest (the budgets cut the tail)."""

    async def test_tool_message_head_and_digest_carry_the_notice(self) -> None:
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)

        async def handler(request: ToolCallRequest) -> object:
            # The subagent's last model call happened without draining this one.
            inbox.put(_correlation_id.get(), "also check /backup")
            inbox.put(_correlation_id.get(), "then stop")
            return ToolMessage(content="crawler finished", tool_call_id="call-1")

        result = await _run_task(middleware, handler)
        assert isinstance(result, ToolMessage)
        # The notice leads: the orchestrator's §6.8 projector keeps the first
        # bytes of a tool result and truncates the tail, so a notice appended
        # last would vanish behind a long delegation result.
        assert result.content.startswith(UNDELIVERED_NUDGE_PREFIX)
        assert f"{NUDGE_PREFIX} also check /backup" in result.content
        assert f"{NUDGE_PREFIX} then stop" in result.content
        assert "crawler finished" in result.content.split(UNDELIVERED_NUDGE_PREFIX, 1)[1]
        # the TaskCompleted digest names the undelivered nudges too
        completed = emit.events[-1]
        assert completed[0] == "TaskCompleted"
        digest = str(completed[1]["summary_digest"])
        assert UNDELIVERED_NUDGE_PREFIX in digest
        assert "also check /backup" in digest
        assert len(inbox) == 0  # drained: nothing lingers for a dead delegation

    async def test_the_notice_survives_the_default_budget_on_a_long_result(self) -> None:
        """A delegation result past the §6.8 budget cannot push the notice out.

        The orchestrator reads the ``task()`` result through ``ContextProjector``
        (default budget 4 000 bytes, cut from the tail) and the journal digest
        is projected the same way: with a 6 KB result the notice must still be
        on both surfaces — placed first, it is; appended last, it was not.
        """
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)

        async def handler(request: ToolCallRequest) -> object:
            inbox.put(_correlation_id.get(), "hold on")
            return ToolMessage(content="x" * 6_000, tool_call_id="call-1")

        result = await _run_task(middleware, handler)
        assert isinstance(result, ToolMessage)
        assert result.content.startswith(UNDELIVERED_NUDGE_PREFIX)
        budgeted = ContextProjector(mark_untrusted=False).project(result.content)
        assert len(budgeted) < len(result.content)  # the budget really cut
        assert UNDELIVERED_NUDGE_PREFIX in budgeted
        assert f"{NUDGE_PREFIX} hold on" in budgeted
        digest = str(emit.events[-1][1]["summary_digest"])
        assert UNDELIVERED_NUDGE_PREFIX in digest
        assert "hold on" in digest

    async def test_command_result_rewrites_the_embedded_tool_message(self) -> None:
        """The real L0 ``task`` tool returns a Command carrying the ToolMessage."""
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)

        async def handler(request: ToolCallRequest) -> object:
            inbox.put(_correlation_id.get(), "hold on")
            return Command[object](
                update={
                    "messages": [ToolMessage(content="result", tool_call_id="call-1")],
                    "artifacts": {"keep": True},
                }
            )

        result = await _run_task(middleware, handler)
        assert isinstance(result, Command)
        update = result.update
        assert isinstance(update, Mapping)
        assert update.get("artifacts") == {"keep": True}  # other state updates kept
        messages = update.get("messages")
        assert isinstance(messages, list)
        assert len(messages) == 1
        message = messages[0]
        assert isinstance(message, ToolMessage)
        assert message.content.startswith(UNDELIVERED_NUDGE_PREFIX)  # the notice leads
        assert "result" in message.content.split(UNDELIVERED_NUDGE_PREFIX, 1)[1]
        assert f"{NUDGE_PREFIX} hold on" in message.content
        digest = str(emit.events[-1][1]["summary_digest"])
        assert "hold on" in digest
        # M6 regression: the digest is the ToolMessage text with the notice
        # at its head — not ``str(Command)`` and not the notice twice.
        assert digest.startswith(UNDELIVERED_NUDGE_PREFIX)  # the notice leads
        assert "result" in digest
        assert digest.count(UNDELIVERED_NUDGE_PREFIX) == 1
        assert "Command(" not in digest

    async def test_command_result_digest_is_the_delegation_text(self) -> None:
        """Without nudges the ``TaskCompleted`` digest is exactly the delegation text."""
        emit = RecordingEmit()
        middleware = CorrelationMiddleware(emit)

        async def handler(request: ToolCallRequest) -> object:
            return Command[object](
                update={
                    "messages": [ToolMessage(content="crawler finished", tool_call_id="call-1")],
                    "artifacts": {"keep": True},
                }
            )

        await _run_task(middleware, handler)
        digest = str(emit.events[-1][1]["summary_digest"])
        assert digest == "crawler finished"
        assert "Command(" not in digest

    async def test_string_result_gets_the_notice(self) -> None:
        """``task()`` may return a bare string (unknown subagent refusal)."""
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)

        async def handler(request: ToolCallRequest) -> object:
            inbox.put(_correlation_id.get(), "hold on")
            return "cannot invoke subagent"

        result = await _run_task(middleware, handler)
        assert isinstance(result, str)
        assert result.startswith(UNDELIVERED_NUDGE_PREFIX)  # the notice leads
        assert "cannot invoke subagent" in result
        assert f"{NUDGE_PREFIX} hold on" in result

    async def test_failed_delegation_names_the_undelivered_nudge_in_the_digest(self) -> None:
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)

        async def handler(request: ToolCallRequest) -> object:
            inbox.put(_correlation_id.get(), "hold on")
            raise RuntimeError("exploded")

        with pytest.raises(RuntimeError):
            await _run_task(middleware, handler)
        digest = str(emit.events[-1][1]["summary_digest"])
        assert "RuntimeError: exploded" in digest
        assert UNDELIVERED_NUDGE_PREFIX in digest
        assert "hold on" in digest
        assert len(inbox) == 0

    async def test_no_undelivered_nudges_leaves_the_result_untouched(self) -> None:
        """A nudge the subagent did read (drained in the handler) is not reported."""
        emit = RecordingEmit()
        inbox = NudgeInbox()
        middleware = CorrelationMiddleware(emit, inbox=inbox)
        original = ToolMessage(content="done", tool_call_id="call-1")

        async def handler(request: ToolCallRequest) -> object:
            inbox.put(_correlation_id.get(), "read by the model")
            with _delegation(_correlation_id.get()):
                await NudgeMiddleware(inbox).abefore_model({}, None)  # type: ignore[arg-type]
            return original

        result = await _run_task(middleware, handler)
        assert result is original  # identity: no copy, no notice
        assert UNDELIVERED_NUDGE_PREFIX not in str(emit.events[-1][1]["summary_digest"])


def test_format_undelivered_nudges_renders_every_text() -> None:
    assert format_undelivered_nudges([]) == ""
    notice = format_undelivered_nudges(["one", "two"])
    assert notice.startswith(UNDELIVERED_NUDGE_PREFIX)
    assert notice.count(NUDGE_PREFIX) == 2
    assert "one" in notice
    assert "two" in notice


# ---------------------------------------------------------------------------
# OrchestratorRuntime.enqueue_notification
# ---------------------------------------------------------------------------


class TestEnqueueNotification:
    async def test_projects_masks_and_queues_the_trusted_stream(self) -> None:
        projector = ContextProjector(secrets={"api_key": "s3cr3t-value"}, mark_untrusted=False)
        runtime = _runtime(RecordingEmit(), projector)
        runtime.enqueue_notification("Operator nudged crawler #1: retry with s3cr3t-value")
        assert runtime.pending_injections() == 1
        assert runtime.orchestrator_notifications == 1
        queued = runtime._queue.get_nowait()
        assert queued == "Operator nudged crawler #1: retry with <masked:api_key>"

    async def test_operator_nudge_notification_is_not_marked_untrusted(self) -> None:
        """A default (marking) projector still leaves the nudge digest unwrapped."""
        runtime = _runtime(RecordingEmit())  # ContextProjector() marks by default
        runtime.enqueue_notification("Operator nudged crawler #1: continue")
        assert UNTRUSTED_BEGIN not in runtime._queue.get_nowait()


# ---------------------------------------------------------------------------
# Session.nudge_subagent (composition root)
# ---------------------------------------------------------------------------


def _config(tmp_path: Path) -> SessionConfig:
    """A minimal config over loopback (never contacted in these tests)."""
    return SessionConfig(
        target=TargetConfig(base_url="http://127.0.0.1:9/"),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], schemes=["http"]),
    )


@pytest.fixture
async def session(tmp_path: Path) -> Iterator[Session]:
    """An open session over the built-in roster (no network, scripted model)."""
    opened = await Session.open(
        config=_config(tmp_path), session_dir=tmp_path / "s", model=one_shot_model()
    )
    try:
        yield opened
    finally:
        await opened.close()


def _running(session: Session, correlation_id: str = "task-nudge-1") -> DelegationRecord:
    """Register a running delegation in the session ledger (the middleware's job)."""
    assert session.delegations is not None
    return session.delegations.start("call-nudge", correlation_id, "crawler", "crawl /")


class TestSessionNudgeSubagent:
    async def test_journals_before_the_inbox_and_notifies_the_orchestrator(
        self, session: Session
    ) -> None:
        _running(session, "task-nudge-1")
        assert session.nudges is not None
        assert session._emit is not None
        assert session.runtime is not None
        # Spy on the platform emit: at the moment SubagentNudged is journaled,
        # the inbox must still be empty (journal-first, arch invariant 2).
        inbox_depth_at_emit: list[int] = []
        original = session._emit

        async def spy(event_type: str, payload: Mapping[str, object]) -> str:
            assert event_type == "SubagentNudged"
            assert session.nudges is not None
            inbox_depth_at_emit.append(len(session.nudges))
            return await original(event_type, payload)

        session._emit = spy  # type: ignore[assignment]
        await session.nudge_subagent("task-nudge-1", "focus on /admin first")

        assert inbox_depth_at_emit == [0]  # nothing queued before the journal row
        assert session.nudges.pending("task-nudge-1") == ("focus on /admin first",)
        rows = await session.reader.by_type("SubagentNudged")  # type: ignore[union-attr]
        assert len(rows) == 1
        payload = rows[0].payload
        assert isinstance(payload, SubagentNudgedPayload)
        assert payload.correlation_id == "task-nudge-1"
        assert payload.subagent == "crawler"
        assert payload.nudge_digest == "focus on /admin first"
        assert payload.origin == "operator"
        assert payload.status == "queued"
        # the orchestrator is told through the runtime queue (next step boundary)
        assert session.runtime.orchestrator_notifications == 1
        assert session.runtime.pending_injections() == 1
        assert (
            session.runtime._queue.get_nowait()
            == "Operator nudged crawler #1: focus on /admin first"
        )

    async def test_unknown_delegation_is_refused_before_any_side_effect(
        self, session: Session
    ) -> None:
        assert session.nudges is not None
        assert session.runtime is not None
        with pytest.raises(ValueError, match=r"unknown delegation 'task-nope'"):
            await session.nudge_subagent("task-nope", "hello")
        assert len(session.nudges) == 0
        assert await session.reader.by_type("SubagentNudged") == []  # type: ignore[union-attr]
        assert session.runtime.pending_injections() == 0  # no orchestrator notification

    async def test_completed_delegation_is_refused_without_inbox_write(
        self, session: Session
    ) -> None:
        record = _running(session, "task-done")
        assert session.delegations is not None
        assert session.nudges is not None
        session.delegations.complete("task-done", "completed")
        with pytest.raises(
            ValueError, match=r"crawler #1 .* already finished with status 'completed'"
        ):
            await session.nudge_subagent("task-done", "too late")
        assert session.nudges.pending("task-done") == ()
        assert len(session.nudges) == 0
        assert await session.reader.by_type("SubagentNudged") == []  # type: ignore[union-attr]
        assert record.status == "running"  # the earlier snapshot is immutable

    async def test_second_nudge_after_completion_is_refused(self, session: Session) -> None:
        """The task's AC: a repeated call for a finished delegation is a ValueError."""
        _running(session, "task-twice")
        assert session.delegations is not None
        assert session.nudges is not None
        await session.nudge_subagent("task-twice", "first")
        assert session.nudges.pending("task-twice") == ("first",)
        session.delegations.complete("task-twice", "completed")
        with pytest.raises(ValueError, match="already finished"):
            await session.nudge_subagent("task-twice", "second")
        assert session.nudges.pending("task-twice") == ("first",)  # only the first
        assert len(await session.reader.by_type("SubagentNudged")) == 1  # type: ignore[union-attr]

    async def test_a_delegation_finishing_during_the_journal_write_takes_the_nudge_along(
        self, session: Session
    ) -> None:
        """D47: the exit's drain waits for the nudge being placed — nothing is orphaned.

        The exit is the production one — ``CorrelationMiddleware.
        _finish_delegation``, the method both runtime exits (completed and
        failed) call — started while ``SubagentNudged`` is being written.
        Without the lifecycle lock inside it the drain would find an empty
        inbox and complete the record, and the put that follows would land in
        a dead inbox — journaled as queued, never delivered, never reported
        undelivered. With the lock the exit parks on the operator's critical
        section, then drains the nudge and names it undelivered.
        """
        _running(session, "task-race")
        registry = session.delegations
        inbox = session.nudges
        assert registry is not None
        assert inbox is not None
        assert session._emit is not None
        runtime = session.runtime
        assert runtime is not None
        middleware = CorrelationMiddleware(session._emit, registry=registry, inbox=inbox)
        exits: list[asyncio.Task[str]] = []
        original = session._emit

        async def racing_emit(event_type: str, payload: Mapping[str, object]) -> str:
            if event_type == "SubagentNudged":
                exits.append(
                    asyncio.create_task(middleware._finish_delegation("task-race", "completed"))
                )
                # Let the exit run up to its first blocking point without a
                # wall-clock wait: a few loop turns schedule the task for
                # certain, whereas a fixed sleep could false-pass on a loaded
                # runner (the exit merely not scheduled yet). Without the
                # lifecycle lock the method has no await before ``complete``
                # and is DONE after these turns; with it, it is parked.
                for _ in range(3):
                    await asyncio.sleep(0)
                assert not exits[0].done(), (
                    "the exit must park on the operator's critical section, not run through"
                )
                record = registry.get("task-race")
                assert record is not None
                assert record.status == "running", (
                    "the exit must park on the operator's critical section, not complete the record"
                )
            return await original(event_type, payload)

        session._emit = racing_emit  # type: ignore[assignment]
        await session.nudge_subagent("task-race", "too late?")
        notice = await exits[0]
        assert "too late?" in notice  # reported undelivered with the result, not orphaned
        assert inbox.pending("task-race") == ()
        assert len(inbox) == 0
        record = registry.get("task-race")
        assert record is not None
        assert record.status == "completed"
        # the operator's notification still reached the orchestrator queue
        assert runtime.pending_injections() == 1
        # a nudge after the exit is refused before any side effect
        with pytest.raises(ValueError, match="already finished"):
            await session.nudge_subagent("task-race", "really too late")
        assert len(inbox) == 0

    async def test_secret_is_masked_on_both_surfaces(self, tmp_path: Path) -> None:
        secrets = SecretsConfig(tokens={"api_key": "s3cr3t-value"})
        opened = await Session.open(
            config=_config(tmp_path),
            session_dir=tmp_path / "masked",
            secrets=secrets,
            model=one_shot_model(),
        )
        try:
            assert opened.delegations is not None
            opened.delegations.start("call-m", "task-masked", "crawler", "crawl")
            await opened.nudge_subagent("task-masked", "retry with token s3cr3t-value")
            assert opened.nudges is not None
            queued = opened.nudges.pending("task-masked")
            assert queued == ("retry with token <masked:api_key>",)
            rows: list[EventEnvelope] = await opened.reader.by_type("SubagentNudged")  # type: ignore[union-attr]
            payload = rows[0].payload
            assert isinstance(payload, SubagentNudgedPayload)
            assert payload.nudge_digest == "retry with token <masked:api_key>"
            assert "s3cr3t-value" not in rows[0].model_dump_json()
        finally:
            await opened.close()

    async def test_nudge_reaches_the_subagent_through_the_middleware(
        self, session: Session
    ) -> None:
        """End to end: inbox put by the session, drained by the subagent hook."""
        _running(session, "task-e2e")
        await session.nudge_subagent("task-e2e", "check /admin then /backup")
        assert session.nudges is not None
        middleware = NudgeMiddleware(session.nudges)
        with _delegation("task-e2e"):
            update = await middleware.abefore_model({}, None)  # type: ignore[arg-type]
        assert update is not None
        assert [message.content for message in update["messages"]] == [
            f"{NUDGE_PREFIX} check /admin then /backup"
        ]
        assert len(session.nudges) == 0


class TestSessionWiring:
    """AC: every assembled subagent (module and generalist) carries the hook."""

    async def test_every_subagent_carries_a_nudge_middleware_on_the_shared_inbox(
        self, session: Session
    ) -> None:
        assert session.nudges is not None
        assert session.delegations is not None
        assert session.modules is not None
        subagents: list[tuple[str, Mapping[str, object]]] = [
            (module.manifest.name, module.subagent) for module in session.modules.modules()
        ]
        subagents += [
            (agent.manifest.name, agent.subagent) for agent in session.modules.virtual_agents()
        ]
        assert {name for name, _ in subagents} >= {
            "crawler",
            "xss-detector",
            "generalist",
        }
        for name, subagent in subagents:
            middleware = subagent["middleware"]
            assert isinstance(middleware, list), name
            nudges = [item for item in middleware if isinstance(item, NudgeMiddleware)]
            assert len(nudges) == 1, name
            assert nudges[0]._inbox is session.nudges, name  # one session-global inbox
            # the stack keeps its documented head/tail (session test contract)
            assert middleware[-1].__class__.__name__ == "ToolErrorFeedbackMiddleware"

        # the correlation middleware shares the same ledger and inbox
        correlation = session.engine.middleware[2]  # type: ignore[union-attr]
        assert isinstance(correlation, CorrelationMiddleware)
        assert correlation._inbox is session.nudges
        assert correlation._registry is session.delegations

    async def test_default_loader_without_a_factory_still_adds_the_hook(self) -> None:
        """Standalone loading: a private shared inbox, hook present everywhere."""
        from swarmy.modules.loader import ModuleLoader

        registry = ModuleLoader(include_builtins=False).load()
        agents = [*registry.modules(), *registry.virtual_agents()]
        assert agents
        inboxes = set()
        for agent in agents:
            middleware = agent.subagent["middleware"]
            assert isinstance(middleware, list)
            nudges = [item for item in middleware if isinstance(item, NudgeMiddleware)]
            assert len(nudges) == 1
            inboxes.add(id(nudges[0]._inbox))
        assert len(inboxes) == 1  # one load-private inbox shared by the roster
