"""OrchestratorRuntime: single-writer graph execution, event policies and
delegation correlation (arch §9.2-§9.4, roadmap T3.2.1-T3.2.4).

Three concerns of the execution layer live here:

* **Event policies** (T3.2.2, arch §9.3): the declarative
  ``event → reaction`` pipeline. :func:`resolve_policies` activates the
  built-in defaults when the config section is absent; :meth:`OrchestratorRuntime.
  _handle_envelope` matches an envelope against the policies and renders the
  notification via :func:`render_notification`. A policy **only injects a
  notification** — it never calls tools or ``task()`` itself (arch §9.3/§17;
  enforced by the architecture test).
* **Correlation** (T3.2.3, arch §9.4): :class:`CorrelationMiddleware` wraps
  the L0 ``task()`` tool calls on the orchestrator graph; at delegation
  entry it assigns a fresh ``correlation_id``, sets the module contextvar
  (read by ``emit_event`` and the HTTP client through
  :func:`current_correlation_id`), and journals ``TaskRequested`` /
  ``TaskCompleted`` around the delegation. Parallel ``task()`` calls run as
  separate asyncio tasks, so each contextvar assignment is isolated (D19).
  The middleware also keeps the delegation ledger
  (:class:`~swarmy.core.nudges.DelegationRegistry` — the operator's nudge
  targets) and, when a delegation finishes with undelivered nudges in the
  session :class:`~swarmy.core.nudges.NudgeInbox`, appends the notice to the
  ``task()`` ToolMessage and the ``TaskCompleted`` digest (arch §9.4).
* **Thread reads** (arch §10.2, the full context window): the documented
  LangGraph checkpointer API — ``aget_state`` for one thread's checkpointed
  ``messages`` and ``BaseCheckpointSaver.alist`` to enumerate the session's
  checkpoints — behind :meth:`OrchestratorRuntime.thread_messages`,
  :meth:`OrchestratorRuntime.subagent_threads` and
  :meth:`OrchestratorRuntime.subagent_messages`. No raw SQL (AD-6). Which
  checkpoints are subagent threads is **L0-internal data, not a documented
  L0 API** (AD-13): deepagents stamps every ``task()`` subagent's run config
  (``ls_agent_type`` / ``lc_subagent_tool_call_id`` / ``lc_agent_name``) and
  LangGraph copies those stamps into the checkpoint metadata; the discovery
  reads them by name (``_AGENT_TYPE_KEY`` …) and joins them with the
  delegation ledger. An L0 upgrade that renames the stamps would fail as a
  silent empty transcript, so
  ``tests/unit/core/test_runtime.py::test_l0_checkpoint_stamps_are_pinned``
  reads the installed deepagents source and fails loudly instead. Delegations
  finished before a restart are found again through the ``task()`` ToolMessage
  ``artifact`` (its ``checkpoint_ns`` plus the ``correlation_id`` the
  correlation middleware stamps next to it).
* **Runtime** (T3.2.1, AD-8): owns graph execution under the single-writer
  discipline — at most one ``ainvoke``/``astream`` against the orchestrator
  graph at any moment (``asyncio.Lock``); parallelism comes from subagents
  inside one graph step. The reactive contour (bus → policy → notification →
  queue → injection at the step boundary) and the interactive contour
  (operator message → queue → injection) meet in :meth:`run_step`; the
  proactive contour is the orchestrator's own todos (L0). Resume restores
  the checkpointed state, re-reads the journal tail and re-enqueues
  interrupted approvals (T3.2.4, arch §13.1).

Injected notification texts pass through the session ``ContextProjector``
(§6.8: secret masking, byte budget, verbatim untrusted markers) before they
enter the graph — target-derived quotes inside a digest are marked as
untrusted data (arch §9.2).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, TypeAlias, cast

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphInterrupt
from langgraph.types import Command

from swarmy.core.nudges import (
    DelegationRegistry,
    NudgeInbox,
    format_undelivered_nudges,
)
from swarmy.core.prompts import GENERIC_NOTIFICATION_TEMPLATE, render_notification
from swarmy.events.models import EventEnvelope, JsonValue, OperatorMessagePayload
from swarmy.tools.projector import ContextProjector

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.prebuilt.tool_node import ToolCallRequest
    from langgraph.types import StateSnapshot

    from swarmy.core.config import PolicySpec
    from swarmy.core.hitl import ApprovalQueue

#: Module logger (resume-failure diagnostics, Issue #26).
LOG = logging.getLogger(__name__)

#: The delegation context (arch §9.4): the correlation id of the innermost
#: running delegation, or ``""`` outside any delegation chain (T1.3.4).
_correlation_id: ContextVar[str] = ContextVar("swarmy_correlation_id", default="")


def current_correlation_id() -> str:
    """Read the delegation correlation context (arch §9.4, T3.2.3).

    The provider injected into ``make_emit_tool``/``SwarmyHttpClient``: every
    event, evidence record and HTTP request issued inside a delegation
    carries its ``correlation_id``; outside a chain the value is ``""``.
    """
    return _correlation_id.get()


#: Fallback projector for the correlation digests: built-in masking
#: detectors + the conservative §6.8 default budget, **without** untrusted
#: wrapping — these digests are journal-bound (arch §5.5: masking/budget),
#: never injected into a model context, and the TUI display layer adds its
#: own markers when rendering them; a marker-carrying digest would be
#: double-wrapped and defused there. The session wiring passes the session
#: projector's secret rules via a non-marking instance for the same reason.
_FALLBACK_PROJECTOR: Final[ContextProjector] = ContextProjector(mark_untrusted=False)


#: Platform callable publishing one envelope (journal-first, then bus):
#: the ``make_emit_tool`` API (arch §5.2). The runtime publishes
#: ``OperatorMessage`` and the correlation contour's ``Task*`` events
#: through it — the source is platform-side, never agent-forged.
PlatformEmit: TypeAlias = Callable[[str, Mapping[str, JsonValue]], Awaitable[str]]


def _delivered_operator_texts(snapshot: object) -> frozenset[str]:
    """Projected operator texts present in the checkpointed state (Issue #46).

    The runtime injects operator messages and notifications as
    ``HumanMessage``s; once the step that carried them commits, the L0
    checkpointer stores them in the thread state. A text found here was
    therefore **delivered**; a journal ``OperatorMessage`` missing from the
    set was queued but never drained — the resume re-queues it. This is the
    delivery record: journal-side ack events or a metadata table would need
    a new registered type or a schema migration (both out of v0.1 scope).

    Known limitation (documented honestly): matching is content-based, so two
    identical operator texts cannot be told apart, and a history-compaction
    middleware could let an old delivered message re-enter the queue — v0.1
    runs no such middleware.
    """
    values = getattr(snapshot, "values", None)
    if not isinstance(values, Mapping):
        return frozenset()
    messages = values.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return frozenset()
    texts: set[str] = set()
    for message in messages:
        if isinstance(message, HumanMessage) and isinstance(message.content, str):
            texts.add(message.content)
    return frozenset(texts)


def _notice_head(content: object, notice: str) -> str:
    """The text with the notice placed at its head.

    Head, not tail: every surface that carries the notice is budgeted from
    its start (the orchestrator's §6.8 projector keeps the first
    ``DEFAULT_BUDGET_BYTES`` of a tool result and truncates the rest; the
    ``TaskCompleted`` digest likewise), so a notice appended behind a long
    delegation result would be cut away and the operator's steering would
    read as delivered. Leading, it always survives; the result follows it.
    """
    text = content if isinstance(content, str) else str(content)
    return f"{notice}\n\n{text}"


def _with_undelivered_notice(result: object, notice: str) -> object:
    """Append the undelivered-nudge notice to a finished ``task()`` result.

    The L0 ``task`` tool returns a ``str`` (refusal/unknown subagent) or a
    ``Command`` whose ``update["messages"]`` carries the delegation's
    ``ToolMessage`` (deepagents ``_return_command_with_state_update``); unit
    doubles may hand back a bare ``ToolMessage``. Every shape gets the notice
    placed at the **head** of the text the orchestrator model reads (the
    budgets cut the tail — see :func:`_notice_head`); any
    other result type passes through untouched.

    Args:
        result: the handler's result.
        notice: the rendered notice (non-empty — callers check first).

    Returns:
        The result with the notice appended (a copy; the original is kept).
    """
    if isinstance(result, ToolMessage):
        return result.model_copy(update={"content": _notice_head(result.content, notice)})
    if isinstance(result, Command):
        update = result.update
        if isinstance(update, Mapping):
            messages = update.get("messages")
            if isinstance(messages, list):
                rewritten: list[object] = []
                for message in messages:
                    if isinstance(message, ToolMessage):
                        rewritten.append(
                            message.model_copy(
                                update={"content": _notice_head(message.content, notice)}
                            )
                        )
                    else:
                        rewritten.append(message)
                return Command[object](update={**update, "messages": rewritten})
        return result
    if isinstance(result, str):
        return _notice_head(result, notice)
    return result


def _result_text(result: object) -> str:
    """The text the orchestrator model reads from a finished ``task()`` result.

    The real L0 ``task`` tool returns a ``Command`` whose ``update["messages"]``
    carries the delegation's ``ToolMessage``; unit doubles and refusals hand
    back a bare ``ToolMessage`` or ``str``. The ``TaskCompleted`` digest is
    taken from that text — never from ``str(Command)``, which stringified the
    whole graph update into the journal and the Activity panel (M6 regression
    found by the nudge e2e test). Anything else is stringified so the digest
    is never empty.
    """
    if isinstance(result, str):
        return result
    messages: list[object] = []
    if isinstance(result, ToolMessage):
        messages = [result]
    elif isinstance(result, Command):
        update = result.update
        if isinstance(update, Mapping):
            update_messages = update.get("messages")
            if isinstance(update_messages, list):
                messages = update_messages
    for message in messages:
        if isinstance(message, ToolMessage):
            content = message.content
            return content if isinstance(content, str) else str(content)
    return str(result)


def _with_correlation_artifact(result: object, correlation_id: str) -> object:
    """Stamp the delegation ``correlation_id`` into the ``task()`` artifact.

    The L0 ``task()`` result carries ``artifact={"checkpoint_ns": ...}`` on
    its ``ToolMessage`` — deepagents' documented pointer to the subagent's
    thread ("a client can load its history from it"); the model never sees
    the artifact. The ledger that maps ``tool_call_id → correlation_id`` is
    in-memory and gone after a restart (arch §13.1), so the id is made
    durable next to the namespace it names: the resume path of
    :meth:`OrchestratorRuntime.subagent_threads` / :meth:`OrchestratorRuntime.
    subagent_messages` reads the pair back (arch §10.2). A result without a
    checkpoint pointer (a refusal ``str``, an artifact-less message) passes
    through untouched; the original objects are kept, copies are returned.

    Args:
        result: the ``task()`` handler's result (``ToolMessage``/``Command``).
        correlation_id: the delegation id to record.

    Returns:
        The result with every artifact-carrying ``ToolMessage`` stamped.
    """

    def stamp(message: ToolMessage) -> ToolMessage:
        artifact = message.artifact
        if not isinstance(artifact, Mapping) or not artifact.get("checkpoint_ns"):
            return message
        return message.model_copy(
            update={"artifact": {**artifact, "correlation_id": correlation_id}}
        )

    if isinstance(result, ToolMessage):
        return stamp(result)
    if isinstance(result, Command):
        update = result.update
        if isinstance(update, Mapping):
            messages = update.get("messages")
            if isinstance(messages, list):
                rewritten = [
                    stamp(message) if isinstance(message, ToolMessage) else message
                    for message in messages
                ]
                return Command[object](update={**update, "messages": rewritten})
    return result


# ---------------------------------------------------------------------------
# Thread reads (arch §10.2: the full context window; AD-13 for the stamps).
# ---------------------------------------------------------------------------

#: Checkpoint-metadata keys the L0 (deepagents) stamps on every subagent
#: checkpoint: ``deepagents/middleware/subagents.py`` runs each ``task()``
#: subagent with the run config ``configurable.ls_agent_type="subagent"``,
#: ``metadata.lc_subagent_tool_call_id=<the task() tool call id>`` and (on the
#: subagent's bound config) ``metadata.lc_agent_name=<name>``; LangGraph's
#: ``get_checkpoint_metadata`` copies them into the stored checkpoint
#: metadata. L0-internal data read by name — not a documented L0 API, not a
#: private import (AD-13): ``tests/unit/core/test_runtime.py::
#: test_l0_checkpoint_stamps_are_pinned`` fails loudly if an L0 upgrade
#: renames them (the failure would otherwise be a silent empty transcript).
SUBAGENT_AGENT_TYPE: Final[str] = "subagent"
_AGENT_TYPE_KEY: Final[str] = "ls_agent_type"
_TOOL_CALL_KEY: Final[str] = "lc_subagent_tool_call_id"
_AGENT_NAME_KEY: Final[str] = "lc_agent_name"

#: Where a thread's identity was resolved from (arch §10.2).
ThreadSource: TypeAlias = Literal["ledger", "artifact", "checkpointer"]


class SubagentThread(NamedTuple):
    """One delegation thread discovered in the L0 checkpointer (arch §10.2).

    ``checkpoint_ns`` is the LangGraph namespace the subagent checkpointed
    under (same ``thread_id`` as the orchestrator); ``tool_call_id`` the L0
    ``task()`` call that ran it; ``correlation_id``/``status``/``label`` the
    ledger's view when it has one — after a restart the ledger is empty and
    the finished delegation is recovered through its ``task()`` ToolMessage
    artifact (``source == "artifact"``, status ``completed``); a namespace
    with neither record is reported as ``unknown`` (``correlation_id == ""``).
    """

    checkpoint_ns: str
    tool_call_id: str
    subagent: str
    correlation_id: str
    status: str
    label: str
    source: ThreadSource


def _snapshot_messages(snapshot: object) -> list[BaseMessage]:
    """The checkpointed ``messages`` of one state snapshot (``[]`` when absent).

    Duck-typed against the L0 ``StateSnapshot`` (``values["messages"]``) so a
    checkpointer-less or empty thread degrades to an empty list, never a
    crash in a reader.
    """
    values = getattr(snapshot, "values", None)
    if not isinstance(values, Mapping):
        return []
    messages = values.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return []
    return [cast("BaseMessage", message) for message in messages]


def _artifact_namespaces(messages: Sequence[BaseMessage]) -> dict[str, tuple[str, str]]:
    """``checkpoint_ns → (tool_call_id, correlation_id)`` from ``task()`` artifacts.

    Every finished ``task()`` call leaves a ``ToolMessage`` in the orchestrator
    thread whose ``artifact`` names the subagent namespace; the correlation
    middleware stamps the ``correlation_id`` next to it (arch §10.2). The
    newest mapping wins (a later message for the same namespace is the
    authoritative one).
    """
    found: dict[str, tuple[str, str]] = {}
    for message in messages:
        if getattr(message, "type", None) != "tool":
            continue
        artifact = getattr(message, "artifact", None)
        if not isinstance(artifact, Mapping):
            continue
        namespace = artifact.get("checkpoint_ns")
        if not isinstance(namespace, str) or not namespace:
            continue
        correlation_id = artifact.get("correlation_id")
        found[namespace] = (
            str(getattr(message, "tool_call_id", "")),
            correlation_id if isinstance(correlation_id, str) else "",
        )
    return found


def _task_call_subagents(messages: Sequence[BaseMessage]) -> dict[str, str]:
    """``tool_call_id → subagent_type`` of every ``task()`` call in the thread."""
    subagents: dict[str, str] = {}
    for message in messages:
        for call in getattr(message, "tool_calls", None) or ():
            if not isinstance(call, Mapping) or call.get("name") != "task":
                continue
            args = call.get("args")
            subagent = args.get("subagent_type") if isinstance(args, Mapping) else None
            if subagent is not None:
                subagents[str(call.get("id", ""))] = str(subagent)
    return subagents


class CorrelationMiddleware(AgentMiddleware):
    """Delegation correlation around L0 ``task()`` calls (arch §9.4, T3.2.3).

    Installed on the orchestrator graph by the session wiring. For every
    ``task`` tool call it assigns a fresh ``correlation_id``, registers the
    delegation in the :class:`~swarmy.core.nudges.DelegationRegistry` (the
    operator's nudge target ledger), sets the module contextvar for the
    duration of the call (the awaited subagent graph inherits it — every
    emitted event of that delegation carries the id), and journals
    ``TaskRequested`` before / ``TaskCompleted`` after, with the subagent's
    result digest. Non-``task`` calls pass through untouched; the
    token-scoped contextvar reset keeps sequential calls clean. Parallel
    ``task()`` calls execute in separate asyncio tasks, so their contexts
    cannot cross (D19).

    Nudges (arch §9.4): when the delegation finishes with nudge texts still
    in the :class:`~swarmy.core.nudges.NudgeInbox` (the subagent's last model
    call already happened), the middleware drains them, appends the
    ``[undelivered operator nudge]`` notice to the tail of the ``ToolMessage``
    the orchestrator reads and to the ``TaskCompleted`` digest — the steering
    is never silently dropped. The drain and the ledger's ``complete`` run
    under the registry's lifecycle lock, the one ``Session.nudge_subagent``
    holds from its liveness check to its inbox put: a nudge being placed
    either lands before the drain (named here) or is refused — never
    orphaned in a finished delegation's inbox (D47). A paused delegation
    (``GraphInterrupt``) keeps its ``running`` status and its queued nudges
    for the resume.

    Thread reads (arch §10.2): the ``correlation_id`` is stamped into the
    ``checkpoint_ns`` artifact of the ``task()`` ToolMessage
    (:func:`_with_correlation_artifact`) so the finished delegation's thread
    stays addressable after a restart, when this process's ledger is gone.
    """

    __slots__ = ("_emit", "_inbox", "_projector", "_registry")

    def __init__(
        self,
        emit: PlatformEmit,
        projector: ContextProjector | None = None,
        *,
        registry: DelegationRegistry | None = None,
        inbox: NudgeInbox | None = None,
    ) -> None:
        """Bind the platform event publisher, the digest projector and the nudge path.

        Args:
            emit: the platform event publisher (journal+bus wiring).
            projector: the session projector (§6.8) routed through the
                ``summary_digest`` fields before they are journaled (arch
                §5.5: ``*_digest`` always via ``ContextProjector``, Issue
                #55). ``None`` uses the conservative fallback (built-in
                detectors, default budget).
            registry: the session delegation ledger the operator nudges by
                (``Session.nudge_subagent`` reads it); ``None`` creates a
                private one (standalone middleware use).
            inbox: the session nudge inbox shared with every subagent's
                ``NudgeMiddleware``; ``None`` creates a private one.
        """
        self._emit = emit
        self._projector = projector if projector is not None else _FALLBACK_PROJECTOR
        self._registry = registry if registry is not None else DelegationRegistry()
        self._inbox = inbox if inbox is not None else NudgeInbox()

    async def _finish_delegation(
        self, correlation_id: str, status: Literal["completed", "failed"]
    ) -> str:
        """The delegation exit both paths run (D47, arch §9.4): drain the undelivered nudges and complete the ledger record.

        One critical section under the lifecycle lock: an operator nudge being
        placed (``nudge_subagent``: check → journal → put, under the same lock)
        either lands before this drain and is named undelivered, or finds the
        record finished and is refused — never orphaned in a dead inbox. The
        race test drives this method, so a lock dropped here fails it.
        """
        async with self._registry.lifecycle_lock:
            notice = format_undelivered_nudges(self._inbox.drain(correlation_id))
            self._registry.complete(correlation_id, status)
        return notice

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[object]]],
    ) -> ToolMessage | Command[object]:
        """Wrap ``task()`` calls with the correlation context and events."""
        tool_call = request.tool_call
        if str(tool_call.get("name", "")) != "task":
            return await handler(request)
        raw_args = tool_call.get("args", {})
        args: Mapping[str, object] = raw_args if isinstance(raw_args, Mapping) else {}
        subagent = str(args.get("subagent_type", "unknown"))
        description_digest = self._projector.project(str(args.get("description", "")))
        tool_call_id = str(tool_call.get("id", ""))
        # One delegation, one id: a delegation paused at a HITL gate is
        # replayed through the same tool call when the operator's decision
        # resumes it (documented LangGraph interrupt resume), so the replay
        # keeps the running record's id — its queued nudges stay addressed to
        # the inbox the resumed subagent drains, the ledger never holds a
        # ghost ``running`` record and the ordinal does not advance (arch
        # §9.4). Anything else (first entry; a finished record) is new.
        running = self._registry.get_by_tool_call(tool_call_id) if tool_call_id else None
        correlation_id = (
            running.correlation_id
            if running is not None and running.is_running
            else f"task-{uuid.uuid4().hex[:12]}"
        )
        # The contextvar is set BEFORE the TaskRequested emit: the request
        # and completion envelopes themselves carry the correlation id (the
        # journal-first ``emit`` reads it through the provider), and the
        # awaited subagent graph inherits it for everything it emits.
        token = _correlation_id.set(correlation_id)
        try:
            # The nudge-target ledger: registered before the subagent graph
            # runs, so an operator can nudge the delegation from the moment
            # ``TaskRequested`` is journaled (arch §9.4). On a resume replay
            # this returns the existing running record (idempotent).
            self._registry.start(tool_call_id, correlation_id, subagent, description_digest)
            await self._emit(
                "TaskRequested",
                {
                    "correlation_id": correlation_id,
                    "subagent": subagent,
                    "status": "requested",
                    "summary_digest": description_digest,
                },
            )
            result: ToolMessage | Command[object]
            try:
                result = await handler(request)
            except GraphInterrupt:
                # A paused delegation is not a failure: the interrupt rides
                # the checkpoint (HITL resume, arch §7.1) and the journal
                # keeps the honest dangling TaskRequested until the resume.
                # The ledger stays ``running`` under the SAME id (the replay
                # re-enters through this tool call id) and queued nudges
                # stay in the inbox for the resumed model call.
                raise
            except Exception as error:
                # Issue #32: a failed delegation must not leave a dangling
                # TaskRequested — the journal keeps the honest pair and the
                # Activity panel resolves the row. Cancellation (BaseException
                # outside Exception) stays unjournaled: the delegation was
                # interrupted, not failed. Nudges the subagent never read
                # are drained and named in the failed digest — under the
                # lifecycle lock (``_finish_delegation``), so an operator
                # nudge being placed (check → journal → put) either lands
                # before this drain and is named, or finds the record
                # finished and is refused (D47).
                notice = await self._finish_delegation(correlation_id, "failed")
                summary = f"{type(error).__name__}: {error}"
                await self._emit(
                    "TaskCompleted",
                    {
                        "correlation_id": correlation_id,
                        "subagent": subagent,
                        "status": "failed",
                        "summary_digest": self._projector.project(
                            _notice_head(summary, notice) if notice else summary
                        ),
                    },
                )
                raise
            # The subagent's checkpoint namespace (the L0 artifact) is made
            # durable together with the delegation id: the ledger is in-memory
            # and gone after a restart, the thread pointer must survive it
            # (arch §10.2 thread reads, §13.1 resume).
            result = cast(
                "ToolMessage | Command[object]",
                _with_correlation_artifact(result, correlation_id),
            )
            # Nudges the subagent never consumed (its last model call is
            # over) go back to the orchestrator instead of vanishing: the
            # notice lands on the tail of the ToolMessage it reads and in
            # the TaskCompleted digest. The exit is ``_finish_delegation``:
            # drain + complete under the lifecycle lock, so an operator
            # nudge being placed either lands before the drain (and is named
            # here) or is refused afterwards — never orphaned in the inbox
            # of a finished delegation.
            notice = await self._finish_delegation(correlation_id, "completed")
            if notice:
                result = cast(
                    "ToolMessage | Command[object]", _with_undelivered_notice(result, notice)
                )
            # The digest is the delegation text itself (the ToolMessage inside
            # the Command), with the notice already at its head when present.
            summary = _result_text(result)
            if notice and notice not in summary:
                summary = _notice_head(summary, notice)
            await self._emit(
                "TaskCompleted",
                {
                    "correlation_id": correlation_id,
                    "subagent": subagent,
                    "status": "completed",
                    "summary_digest": self._projector.project(summary),
                },
            )
        finally:
            _correlation_id.reset(token)
        return result

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[object]],
    ) -> ToolMessage | Command[object]:
        """Fail closed: the synchronous path would bypass the async contour."""
        raise RuntimeError(
            "CorrelationMiddleware enforces awrap_tool_call only; swarmy agents run asynchronously"
        )


# ---------------------------------------------------------------------------
# Event policies (arch §9.3, T3.2.2).
# ---------------------------------------------------------------------------

#: Reaction classes of a policy (arch §9.3). ``notify_tui`` is matched but
#: its delivery target (the TUI feed) lands with milestone M4; the M3
#: headless runtime counts it in :attr:`OrchestratorRuntime.tui_notifications`.
PolicyAction: TypeAlias = Literal["notify_orchestrator", "notify_tui", "ignore"]


class ResolvedPolicy(NamedTuple):
    """One resolved ``event → reaction`` declaration (arch §9.3)."""

    on: frozenset[str]
    action: PolicyAction
    template: str


def default_policies() -> tuple[ResolvedPolicy, ...]:
    """The built-in defaults (arch §9.3), active without a ``policies`` section."""
    return _DEFAULT_POLICIES


_DEFAULT_POLICIES: Final[tuple[ResolvedPolicy, ...]] = (
    ResolvedPolicy(frozenset({"FindingCandidate"}), "notify_orchestrator", "verify_finding"),
    ResolvedPolicy(
        frozenset({"FindingVerified", "FindingRejected"}), "notify_orchestrator", "tree_proposal"
    ),
    ResolvedPolicy(frozenset({"GuardrailBlocked"}), "notify_orchestrator", "generic"),
    ResolvedPolicy(frozenset({"ScopeChanged"}), "notify_orchestrator", "generic"),
    ResolvedPolicy(
        frozenset({"AttackTreeUpdated", "TaskRequested", "TaskCompleted"}),
        "notify_tui",
        "generic",
    ),
)


def resolve_policies(
    configured: Sequence[PolicySpec] | None,
) -> tuple[ResolvedPolicy, ...]:
    """Resolve the config ``policies`` section (arch §9.3).

    An absent or empty section activates the built-in defaults; a non-empty
    section replaces them wholesale (the operator chose an explicit policy
    set). ``on`` accepts one type name or a list.

    Args:
        configured: the resolved config section (``None`` = absent).

    Returns:
        The effective policy list.
    """
    if not configured:
        return default_policies()
    return tuple(
        ResolvedPolicy(
            on=frozenset([spec.on] if isinstance(spec.on, str) else list(spec.on)),
            action=spec.action,
            template=spec.template if spec.template is not None else "generic",
        )
        for spec in configured
    )


def match_policy(policies: Sequence[ResolvedPolicy], event_type: str) -> ResolvedPolicy | None:
    """The first policy whose ``on`` covers ``event_type`` (arch §9.3)."""
    for policy in policies:
        if event_type in policy.on:
            return policy
    return None


def render_policy_notification(policy: ResolvedPolicy, envelope: EventEnvelope) -> str:
    """Render the notification text for one envelope (arch §9.3).

    The template receives the envelope fields (``id``, ``event_type``) plus
    every payload field; a template referencing an unknown field falls back
    to the generic digest form — a config typo degrades the notification,
    it never drops the event. Target-derived payload content is *not*
    trusted: the runtime projects the rendered text through the
    ``ContextProjector`` before injection (the untrusted markers are added
    there, arch §9.2).
    """
    payload: dict[str, object] = envelope.payload.model_dump(mode="json")
    fields: dict[str, object] = {
        "id": envelope.id,
        "event_type": envelope.type,
        "digest": json.dumps(payload, sort_keys=True, default=str)[:512],
        **payload,
    }
    try:
        return render_notification(policy.template, fields)
    except (KeyError, IndexError):
        return GENERIC_NOTIFICATION_TEMPLATE.format(
            **{
                "id": envelope.id,
                "event_type": envelope.type,
                "digest": fields["digest"],
            }
        )


# ---------------------------------------------------------------------------
# OrchestratorRuntime (arch §9.2, AD-8).
# ---------------------------------------------------------------------------


class OrchestratorRuntime:
    """Single-writer execution of the orchestrator graph (arch §9.2, AD-8).

    * **Single writer**: :attr:`_graph_lock` serializes every
      ``ainvoke``/``astream`` — at most one active call against the thread's
      checkpointed state at any moment (AD-8; the ≤1 invariant is observable
      via :attr:`active_calls` and asserted by the T3.2.1 monitor test).
    * **Reactive contour**: a bus subscription routes envelopes through the
      resolved policies; ``notify_orchestrator`` reactions are rendered,
      projected (§6.8) and queued for injection at the next step boundary.
    * **Interactive contour**: :meth:`deliver_operator_message` journals the
      ``OperatorMessage`` event and queues the human message.
    * **Proactive contour**: the orchestrator's own todos/tools (L0) — the
      runtime only guarantees the single-writer envelope around each step.
    * **HITL**: after every step the runtime polls ``snapshot.interrupts``
      into the :class:`ApprovalQueue`; :meth:`submit_decision` journals the
      decision and resumes exactly the addressed interrupt (arch §7.3).
    * **Resume** (T3.2.4): :meth:`restore` re-reads the checkpointed state,
      re-enqueues pending interrupts and scans the journal through
      :meth:`_replay_envelope`: the notification watermark is seeded by the
      scan (no stale-notification flood after a restart, Issue #27) and
      undelivered operator messages are re-queued (Issue #46).

    Queue entries wait for the *next* step boundary — the runtime never
    re-enters the graph from a bus handler (arch §9.2, single-writer).
    """

    def __init__(
        self,
        *,
        graph: CompiledStateGraph,
        emit: PlatformEmit,
        policies: Sequence[ResolvedPolicy],
        projector: ContextProjector,
        approvals: ApprovalQueue,
        thread_id: str = "orchestrator",
        notify_tui_sink: Callable[[EventEnvelope, ResolvedPolicy], None] | None = None,
        reload_skills: bool = False,
        delegations: DelegationRegistry | None = None,
    ) -> None:
        """Assemble the runtime over its collaborators.

        Args:
            graph: the compiled orchestrator graph (engine-provided; mock in
                unit tests).
            emit: the platform event publisher (``OperatorMessage``).
            policies: the effective policy set (:func:`resolve_policies`).
            projector: the §6.8 projector applied to injected notifications.
            approvals: the HITL FIFO (shared with the session).
            thread_id: the LangGraph thread of this session's orchestrator.
            notify_tui_sink: delivery hook for ``notify_tui`` reactions (M4
                wiring); ``None`` counts them without delivery.
            reload_skills: merge the documented L0 reload trigger
                (``skills_metadata: None``) into the **first** step's input.
                The L0 ``SkillsMiddleware`` loads the skill index once and
                keeps it checkpointed, so a resumed thread would otherwise
                never see skills added to the container between runs (arch
                §8.6); the session sets this whenever skills are wired.
            delegations: the session delegation ledger shared with the
                correlation middleware — the thread reads resolve a
                checkpoint namespace's ``correlation_id``/``status`` through
                it (arch §10.2); ``None`` (standalone runtime) leaves every
                discovered thread to the artifact/checkpointer fallbacks.
        """
        self._graph = graph
        self._emit = emit
        self._policies = tuple(policies)
        self._projector = projector
        self._approvals = approvals
        self._thread_id = thread_id
        self._notify_tui_sink = notify_tui_sink
        self._reload_skills = reload_skills
        self._delegations = delegations
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._graph_lock = asyncio.Lock()
        self._active_calls = 0
        self._max_observed_calls = 0
        self._last_event_id = 0
        self.orchestrator_notifications = 0
        self.tui_notifications = 0
        self.ignored_notifications = 0

    # ---- contours ----

    def subscribe(self, bus_subscribe: Callable[..., object]) -> object:
        """Subscribe the reactive contour to the bus (arch §9.2).

        Args:
            bus_subscribe: ``EventBus.subscribe``; the runtime requests all
                event types — policy matching decides the reaction.

        Returns:
            The bus subscription handle (kept by the session).
        """
        return bus_subscribe(self._on_envelope, None)

    async def deliver_operator_message(self, text: str) -> None:
        """Interactive contour: journal and queue an operator chat message.

        The text passes through the session ``ContextProjector`` before both
        surfaces (arch §5.5 + §16.4, Issue #36 ↔ F-22): the journal row
        carries the projected ``text_digest`` (masking, budget,
        normalization — a pasted credential becomes ``<masked:name>``), and
        the same projection is queued for injection as the ``HumanMessage``.

        Operator text is a **trusted** stream — it is typed by the operator,
        not derived from the target — so it is projected *without* the §6.8
        untrusted wrapper (``mark_untrusted=False``). The wrapper exists to
        separate the platform's voice from target content; wrapping the
        operator's own instructions as "untrusted target content" both
        mislabels them and doubles the markers when the TUI re-projects the
        journal digest. Secret masking, byte budget and normalization still
        apply (D25).
        """
        projected = self._projector.project(text, mark_untrusted=False)
        await self._emit(
            "OperatorMessage",
            OperatorMessagePayload(text_digest=projected).model_dump(mode="json"),
        )
        self._queue.put_nowait(projected)

    def enqueue_notification(self, text: str) -> None:
        """Queue one platform-rendered notification for the next step boundary.

        The direct seam of platform contours that must reach the orchestrator
        without a policy round-trip (the operator nudge path, arch §9.4:
        "Operator nudged crawler #1: …"). The text is platform-rendered over
        a **trusted operator stream** (the nudge digest was already projected
        by the session), so it is projected with masking/budget/normalization
        and without the §6.8 untrusted wrapper — exactly like
        :meth:`deliver_operator_message`. Journaling is the caller's job: the
        ``SubagentNudged`` event is the audit record, this queue is delivery.

        Args:
            text: the notification text to inject at the next step boundary.
        """
        self._queue.put_nowait(self._projector.project(text, mark_untrusted=False))
        self.orchestrator_notifications += 1

    async def _on_envelope(self, envelope: EventEnvelope) -> None:
        """Reactive contour: policy match → reaction (arch §9.3)."""
        self._handle_envelope(envelope)

    def _handle_envelope(self, envelope: EventEnvelope) -> None:
        """Apply the policy pipeline to one envelope (shared by bus and resume).

        Idempotent on the journal watermark: envelopes at or before
        :attr:`_last_event_id` are skipped, so a resume tail-replay cannot
        double-inject a notification the live bus already delivered. The
        watermark itself is seeded by the resume scan (see
        :meth:`_replay_envelope`) — it no longer starts at 0 after a process
        restart (Issue #27).
        """
        if envelope.id <= self._last_event_id:
            return
        self._last_event_id = envelope.id
        policy = match_policy(self._policies, envelope.type)
        if policy is None or policy.action == "ignore":
            self.ignored_notifications += 1
            return
        if policy.action == "notify_tui":
            self.tui_notifications += 1
            if self._notify_tui_sink is not None:
                self._notify_tui_sink(envelope, policy)
            return
        rendered = render_policy_notification(policy, envelope)
        injected = self._projector.project(rendered)
        self._queue.put_nowait(injected)
        self.orchestrator_notifications += 1

    def _replay_envelope(self, envelope: EventEnvelope, delivered: frozenset[str]) -> None:
        """Resume-scan replay of one journal envelope (Issues #27/#46).

        Advances the watermark **without** re-injecting notifications: a
        restart must not flood the orchestrator with stale events the
        pre-restart process already reacted to (the TUI history is served
        from the journal directly, and the live bus carries everything from
        now on — arch §13.1). ``OperatorMessage`` envelopes are re-queued
        only when the checkpointed message history proves they were never
        delivered (see :func:`_delivered_operator_texts`) — an operator
        message the process died before draining is steering input that must
        not be silently lost across the restart.
        """
        if envelope.id <= self._last_event_id:
            return
        self._last_event_id = envelope.id
        if envelope.type != "OperatorMessage":
            return
        payload = envelope.payload
        text = payload.text_digest if isinstance(payload, OperatorMessagePayload) else None
        if text is not None and text not in delivered:
            self._queue.put_nowait(text)

    # ---- graph execution (single-writer, AD-8) ----

    @property
    def config(self) -> RunnableConfig:
        """The LangGraph invocation config of this session's thread."""
        return RunnableConfig(configurable={"thread_id": self._thread_id})

    @property
    def thread_id(self) -> str:
        """The LangGraph thread id every thread read is scoped to."""
        return self._thread_id

    @property
    def active_calls(self) -> int:
        """Currently active graph invocations (the AD-8 invariant: ≤ 1)."""
        return self._active_calls

    @property
    def max_observed_calls(self) -> int:
        """High-water mark of concurrent graph calls (monitor-test probe)."""
        return self._max_observed_calls

    def pending_injections(self) -> int:
        """Number of queued notifications/messages awaiting the next step."""
        return self._queue.qsize()

    async def run_step(self, user_text: str | None = None) -> object:
        """One orchestrator step: drain injections, then invoke the graph.

        The queued notifications and the optional direct operator message
        are injected together as human messages on the step boundary (arch
        §9.2). The invocation happens under the single-writer lock; after
        the step the runtime polls the checkpointed interrupts into the
        approval queue (arch §7.1-§7.3).

        Args:
            user_text: direct operator input for this step (the chat path);
                ``None`` when the step only serves queued injections. The
                text passes through the session projector (§16.4) exactly
                like :meth:`deliver_operator_message` — production callers
                go through the chat contour; this direct seam must not
                bypass the §6.8 pipeline either. Unlike queued injections,
                a failed step does not re-queue the direct text (the caller
                owns it).

        Returns:
            Whatever the graph returns (final state / message).
        """
        injections: list[str] = []
        while not self._queue.empty():
            injections.append(self._queue.get_nowait())
        messages: list[BaseMessage] = [HumanMessage(content=text) for text in injections]
        if user_text is not None:
            # Direct operator input: the same trusted-stream rule as
            # deliver_operator_message — masking/budget/normalization, no
            # §6.8 untrusted wrapper (D25).
            messages.append(
                HumanMessage(content=self._projector.project(user_text, mark_untrusted=False))
            )
        if not messages:
            return None
        state: dict[str, object] = {"messages": messages}
        if self._reload_skills:
            # The documented L0 reload trigger (arch §8.6): the middleware
            # re-lists the skills sources instead of reusing the checkpointed
            # index of a previous run.
            state["skills_metadata"] = None
        try:
            result = await self._invoke_locked(state)
        except BaseException:
            # A failure *after* the input superstep committed (AsyncSqliteSaver
            # persists the injected HumanMessages before the failing node
            # runs) must not re-queue them: the checkpointed history already
            # carries that steering, and a blind re-queue would duplicate it.
            # Snapshot the post-failure state and re-queue only the texts the
            # checkpoint does not prove delivered — a failure before any
            # commit keeps every drained injection (operator messages and
            # policy notifications share this content-matched contour).
            try:
                delivered = _delivered_operator_texts(await self._graph.aget_state(self.config))
            except Exception:
                # The snapshot itself failed (checkpointer I/O): fall back to
                # the never-drop behaviour, at the cost of a possible
                # duplicate — silently losing steering input is the worse
                # failure mode (Issue #46 semantics preserved).
                LOG.exception(
                    "post-failure state snapshot failed; re-queueing every "
                    "drained injection (a committed text may re-inject)"
                )
                delivered = frozenset()
            for text in injections:
                if text not in delivered:
                    self._queue.put_nowait(text)
            raise
        # A committed step served the reload; a failed step keeps the flag
        # so the next one retries it (a repeated trigger is idempotent).
        self._reload_skills = False
        return result

    async def _invoke_locked(self, value: object) -> object:
        """Invoke the graph under the lock; keep the monitor counters honest."""
        async with self._graph_lock:
            self._active_calls += 1
            self._max_observed_calls = max(self._max_observed_calls, self._active_calls)
            try:
                result = await self._graph.ainvoke(value, self.config)
            finally:
                self._active_calls -= 1
        await self._refresh_approvals()
        return result

    async def _refresh_approvals(self) -> StateSnapshot:
        """Pull the checkpointed interrupts into the approval FIFO (arch §7.3).

        Returns:
            The fetched state snapshot (the resume path reads the delivered
            operator texts out of its checkpointed message history).
        """
        snapshot = await self._graph.aget_state(self.config)
        self._approvals.refresh(snapshot)
        return snapshot

    # ---- thread reads (arch §10.2: the full context window) ----

    def _thread_config(self, checkpoint_ns: str = "") -> RunnableConfig:
        """The state-read config of one thread (root or delegation namespace)."""
        configurable: dict[str, str] = {"thread_id": self._thread_id}
        if checkpoint_ns:
            configurable["checkpoint_ns"] = checkpoint_ns
        return RunnableConfig(configurable=configurable)

    async def thread_messages(self, checkpoint_ns: str = "") -> list[BaseMessage]:
        """The checkpointed messages of one thread — what its model sees.

        The documented LangGraph read (``aget_state`` over the thread's
        latest checkpoint, arch §10.2): the orchestrator thread
        (``checkpoint_ns=""``) holds the Human/AI/Tool messages the
        orchestrator model is prompted with; a delegation namespace holds its
        subagent's. Messages come back raw — session files and memory stay
        raw, display projection is the reader's job (arch §6.8); an empty or
        missing thread yields ``[]``.

        Args:
            checkpoint_ns: the LangGraph namespace (``""`` = orchestrator).

        Returns:
            The thread's messages in model order (duck-typed L0 messages).
        """
        snapshot = await self._graph.aget_state(self._thread_config(checkpoint_ns))
        return _snapshot_messages(snapshot)

    async def subagent_threads(self) -> tuple[SubagentThread, ...]:
        """Every delegation thread the checkpointer holds for this session.

        Discovery is the documented ``checkpointer.alist`` over the thread id
        **without** a namespace: the L0 stores each subagent's checkpoints
        under the same ``thread_id`` in its own ``checkpoint_ns``, stamped
        with ``ls_agent_type == "subagent"`` and the ``task()`` tool call id
        (``lc_subagent_tool_call_id``) — the join key into the delegation
        ledger (``correlation_id``/``status``/label). The orchestrator
        thread's own ``task()`` ToolMessages are the second source: their
        ``artifact.checkpoint_ns`` (plus the stamped ``correlation_id``)
        names a finished delegation's thread even after a restart, when the
        in-memory ledger is empty (arch §13.1). Threads come oldest first; a
        graph without a checkpointer yields ``()``.
        """
        namespaces = await self._discover_subagent_namespaces()
        messages = await self.thread_messages()
        artifacts = _artifact_namespaces(messages)
        task_calls = _task_call_subagents(messages)
        # ``alist`` is newest-first: reversing puts the oldest delegation first.
        ordered = [*reversed(namespaces), *(ns for ns in artifacts if ns not in namespaces)]
        threads: list[SubagentThread] = []
        for namespace in ordered:
            discovered = namespaces.get(namespace)
            tool_call_id, subagent = discovered if discovered is not None else ("", "")
            artifact_call_id, artifact_correlation = artifacts.get(namespace, ("", ""))
            tool_call_id = tool_call_id or artifact_call_id
            record = (
                self._delegations.get_by_tool_call(tool_call_id)
                if self._delegations is not None and tool_call_id
                else None
            )
            if record is not None:
                threads.append(
                    SubagentThread(
                        namespace,
                        tool_call_id,
                        record.subagent,
                        record.correlation_id,
                        record.status,
                        record.label,
                        "ledger",
                    )
                )
                continue
            subagent = subagent or task_calls.get(tool_call_id, "unknown")
            if artifact_correlation:
                threads.append(
                    SubagentThread(
                        namespace,
                        tool_call_id,
                        subagent,
                        artifact_correlation,
                        "completed",
                        subagent,
                        "artifact",
                    )
                )
            else:
                threads.append(
                    SubagentThread(
                        namespace,
                        tool_call_id,
                        subagent,
                        "",
                        "unknown",
                        subagent,
                        "checkpointer",
                    )
                )
        return tuple(threads)

    async def subagent_messages(self, correlation_id: str) -> list[BaseMessage]:
        """The checkpointed messages of one delegation, by ``correlation_id``.

        The namespace is resolved live through the ledger (``tool_call_id`` →
        the checkpoint stamped ``lc_subagent_tool_call_id``) — a delegation is
        readable from its first checkpoint on, while it runs — and, when the
        ledger has no record (a finished delegation after a restart), through
        the ``task()`` ToolMessage artifact carrying the same
        ``correlation_id`` (arch §10.2).

        Args:
            correlation_id: the delegation id (arch §9.4).

        Returns:
            The subagent's messages in model order; ``[]`` for a known
            delegation whose thread has no checkpoint yet.

        Raises:
            KeyError: the id is neither in the ledger nor in a ``task()``
                artifact — no thread of this session answers to it.
        """
        namespace = await self._subagent_namespace(correlation_id)
        if namespace is None:
            raise KeyError(correlation_id)
        if not namespace:
            return []
        return await self.thread_messages(namespace)

    async def _discover_subagent_namespaces(self) -> dict[str, tuple[str, str]]:
        """``checkpoint_ns → (tool_call_id, subagent)`` of the L0 subagent checkpoints.

        Duck-typed against the documented ``BaseCheckpointSaver.alist`` (an
        async iterator of checkpoint tuples whose ``config`` names the
        namespace and whose ``metadata`` carries the L0 stamps — L0-internal
        data read by name, AD-13). A graph without a checkpointer, or one
        whose saver does not implement ``alist``, yields ``{}``.
        """
        checkpointer = getattr(self._graph, "checkpointer", None)
        alist = getattr(checkpointer, "alist", None)
        if alist is None:
            return {}
        namespaces: dict[str, tuple[str, str]] = {}
        # The documented metadata filter (``json_extract`` in the sqlite
        # saver): only the subagent checkpoints are deserialized, never every
        # orchestrator step of a long thread. The Python-side tag check below
        # stays — a saver may ignore the filter.
        config = RunnableConfig(configurable={"thread_id": self._thread_id})
        async for checkpoint in alist(config, filter={_AGENT_TYPE_KEY: SUBAGENT_AGENT_TYPE}):
            checkpoint_config = getattr(checkpoint, "config", None)
            configurable = (
                checkpoint_config.get("configurable")
                if isinstance(checkpoint_config, Mapping)
                else None
            )
            namespace = (
                configurable.get("checkpoint_ns") if isinstance(configurable, Mapping) else None
            )
            if not isinstance(namespace, str) or not namespace or namespace in namespaces:
                continue  # the orchestrator thread (""), or already seen (newest first)
            metadata = getattr(checkpoint, "metadata", None)
            if (
                not isinstance(metadata, Mapping)
                or metadata.get(_AGENT_TYPE_KEY) != SUBAGENT_AGENT_TYPE
            ):
                continue
            tool_call_id = metadata.get(_TOOL_CALL_KEY)
            agent_name = metadata.get(_AGENT_NAME_KEY)
            namespaces[namespace] = (
                tool_call_id if isinstance(tool_call_id, str) else "",
                agent_name if isinstance(agent_name, str) else "",
            )
        return namespaces

    async def _subagent_namespace(self, correlation_id: str) -> str | None:
        """Resolve a delegation id to its checkpoint namespace (``None``: unknown).

        ``""`` means a ledger-known delegation whose thread has no checkpoint
        yet (nothing to read); the caller decides how to report that.
        """
        record = self._delegations.get(correlation_id) if self._delegations is not None else None
        tool_call_id = record.tool_call_id if record is not None else ""
        namespaces = await self._discover_subagent_namespaces()
        if tool_call_id:
            for namespace, (call_id, _subagent) in namespaces.items():
                if call_id == tool_call_id:
                    return namespace
        for namespace, (call_id, artifact_correlation) in _artifact_namespaces(
            await self.thread_messages()
        ).items():
            if (correlation_id and artifact_correlation == correlation_id) or (
                tool_call_id and call_id == tool_call_id
            ):
                return namespace
        return "" if record is not None else None

    # ---- HITL decisions (arch §7.3) ----

    async def submit_decision(
        self,
        request_id: str,
        decision: Literal["approve", "edit", "reject"],
        edited_args: Mapping[str, object] | None = None,
    ) -> object:
        """Serve one approval decision and resume its interrupt (arch §7.3-§7.4).

        The queue journals the ``OperatorDecision`` first; when the decision
        completes a real graph interrupt's decision group, the returned
        ``Command(resume=...)`` is invoked under the single-writer lock.
        Judge-escalation requests carry an empty resume mapping — nothing to
        invoke, the registry resolution happened in the queue. A failed
        resume invocation re-enqueues the retired requests
        (:meth:`ApprovalQueue.reinstate`, Issue #26) before re-raising: the
        interrupt stays answerable instead of silently orphaning the queue.

        Returns:
            The graph result (``None`` when no resume was needed).
        """
        command = await self._approvals.submit_decision(request_id, decision, edited_args)
        resume = getattr(command, "resume", None)
        if not resume:
            return None
        try:
            result = await self._invoke_locked(command)
        except Exception:
            LOG.exception(
                "resume invocation of request %s failed; the approval request "
                "is reinstated for a retry",
                request_id,
            )
            self._approvals.reinstate(request_id)
            raise
        self._approvals.acknowledge_resume(request_id)
        return result

    # ---- resume (T3.2.4, arch §13.1) ----

    def swap_graph(self, graph: CompiledStateGraph) -> None:
        """Install a recompiled graph (engine ``recompile``, arch §7.2/§9.5).

        Mode/profile switches rebuild the orchestrator graph on the same
        checkpointer; the runtime continues on the new graph object with the
        same thread id, so checkpointed state and pending interrupts carry
        over.
        """
        self._graph = graph

    async def restore(
        self,
        journal_tail: Callable[[int], Awaitable[Sequence[EventEnvelope]]],
    ) -> int:
        """Restore the contours after a process restart (arch §9.2, §13.1).

        Re-reads the checkpointed state (the graph itself restores from the
        SQLite checkpointer on the next invocation), re-enqueues the pending
        interrupts into the approval FIFO, then scans the journal **from the
        beginning** through :meth:`_replay_envelope` (Issues #27/#46): the
        dispatch watermark is seeded by the scan itself — notifications are
        not re-injected (the pre-restart process already reacted to them and
        the TUI reads history from the journal), while operator messages the
        checkpoint proves undelivered are re-queued, so operator steering
        survives the restart.

        Args:
            journal_tail: ``JournalReader.range``-shaped reader
                (``range(0)`` returns the full journal).

        Returns:
            The number of replayed journal events.
        """
        snapshot = await self._refresh_approvals()
        delivered = _delivered_operator_texts(snapshot)
        replayed = await journal_tail(0)
        for envelope in replayed:
            self._replay_envelope(envelope, delivered)
        return len(replayed)


__all__ = [
    "SUBAGENT_AGENT_TYPE",
    "CorrelationMiddleware",
    "OrchestratorRuntime",
    "ResolvedPolicy",
    "SubagentThread",
    "ThreadSource",
    "current_correlation_id",
    "default_policies",
    "match_policy",
    "render_policy_notification",
    "resolve_policies",
]
