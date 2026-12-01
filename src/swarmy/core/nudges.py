"""Operator nudges: delegation registry, session inbox and the L0 injection
hook (arch §9.4, roadmap T6.1.1 — the platform nudge path).

The operator steers a **running** delegation without waiting for the next
orchestrator step. Three in-memory pieces carry a nudge from the operator to
the subagent's model context:

* :class:`DelegationRegistry` — the live ``task()`` ledger
  (``tool_call_id → correlation_id / subagent / description / status /
  time``). It is maintained by :class:`~swarmy.core.runtime.
  CorrelationMiddleware` at delegation entry/exit and answers the one
  question :meth:`Session.nudge_subagent` must ask fail-closed: *is this
  correlation id a running delegation?* A completed or unknown delegation is
  refused with ``ValueError`` — a nudge may never land in a dead inbox.
* :class:`NudgeInbox` — the session-global, in-memory mailbox keyed by
  ``correlation_id``. ``put`` from the operator contour, ``drain`` from the
  subagent's :class:`NudgeMiddleware`. It is **not a storage engine** (arch
  §2.2: one journal, one memory): the journal ``SubagentNudged`` event is
  the audit trail, the inbox only carries the text between the operator
  action and the next model call of that delegation.
* :class:`NudgeMiddleware` — the documented L0 ``AgentMiddleware.
  abefore_model`` hook on every subagent (module and generalist). Before
  each model call it drains the inbox for the delegation named by
  :func:`~swarmy.core.runtime.current_correlation_id` and injects one
  ``HumanMessage`` per nudge (``[operator nudge] …``). Nudges still in the
  inbox when the delegation completes are reported back to the orchestrator
  by the correlation middleware (appended to the ``task()`` ToolMessage and
  the ``TaskCompleted`` digest).

Nudge text is a **trusted operator stream** (like chat, D25): it is
projected with masking/budget/normalization but *without* the §6.8 untrusted
wrapper, and the journal digest carries that projection.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, TypeAlias

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Prefix of every injected nudge message — the model must be able to tell an
#: operator nudge apart from the delegation description and from tool output.
NUDGE_PREFIX: Final[str] = "[operator nudge]"

#: Marker of the undelivered-nudge notice the correlation middleware appends
#: to a finished delegation's ``ToolMessage`` when the inbox outlived the
#: delegation (the orchestrator learns its steering never reached the model).
UNDELIVERED_NUDGE_PREFIX: Final[str] = "[undelivered operator nudge]"

#: Lifecycle of a delegation as the correlation middleware records it.
DelegationStatus: TypeAlias = Literal["running", "completed", "failed"]

#: The terminal statuses a delegation resolves to at ``task()`` exit.
DelegationOutcome: TypeAlias = Literal["completed", "failed"]


class DelegationRecord(BaseModel):
    """One live or finished ``task()`` delegation (arch §9.4).

    The record is the registry's value: ``tool_call_id`` is the key the
    correlation middleware registers under, ``correlation_id`` the key the
    operator nudges by. ``seq`` is the per-subagent ordinal (``crawler #1``,
    ``crawler #2`` …) the orchestrator notification and the TUI address a
    delegation by.
    """

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str
    correlation_id: str
    subagent: str
    description: str  # projected delegation description (journal-safe)
    seq: int  # 1-based ordinal within the subagent name
    status: DelegationStatus
    started_at: datetime  # UTC
    finished_at: datetime | None = None

    @property
    def label(self) -> str:
        """The operator-facing delegation label: ``<subagent> #<seq>``."""
        return f"{self.subagent} #{self.seq}"

    @property
    def is_running(self) -> bool:
        """Whether the delegation may still receive a nudge."""
        return self.status == "running"


class DelegationRegistry:
    """The in-memory ledger of ``task()`` delegations of this session.

    Maintained by :class:`~swarmy.core.runtime.CorrelationMiddleware`: a
    delegation is registered at entry (:meth:`start`) and resolved at exit
    (:meth:`complete`), whatever the outcome. Lookups are by correlation id
    (the operator contour) and by tool-call id (the middleware's own key);
    both return ``None`` for an unknown id — the caller decides whether that
    is an error. The registry also owns the :attr:`lifecycle_lock` that keeps
    a nudge's placement and a delegation's exit from interleaving.
    """

    def __init__(self) -> None:
        """Start with an empty ledger."""
        self._by_tool_call: dict[str, DelegationRecord] = {}
        self._by_correlation: dict[str, DelegationRecord] = {}
        self._seq: dict[str, int] = {}
        self._lifecycle = asyncio.Lock()

    @property
    def lifecycle_lock(self) -> asyncio.Lock:
        """Serializes a nudge's ``check → journal → put`` against the delegation's exit.

        ``Session.nudge_subagent`` holds it from the liveness check until the
        inbox ``put`` (the journal append is awaited inside), and
        ``CorrelationMiddleware`` takes it around the exit ``drain`` +
        ``complete``. A delegation can therefore never finish between an
        operator's check and the put: a journaled ``queued`` nudge is always
        either drained by the subagent's next model call or drained at the
        exit and reported undelivered with the delegation result — never left
        in a dead inbox (arch §9.4, D47).
        """
        return self._lifecycle

    def start(
        self,
        tool_call_id: str,
        correlation_id: str,
        subagent: str,
        description: str,
    ) -> DelegationRecord:
        """Register a delegation at ``task()`` entry and return its record.

        Idempotent for a running ``tool_call_id``: a delegation paused at a HITL
        gate is replayed by the L0 through the same tool call (documented
        LangGraph interrupt resume — the task node re-enters with the same
        ``tool_call_id``), and that replay is the **same** delegation. The
        running record is returned unchanged (same correlation id, same
        ordinal), so the ledger never holds a ghost ``running`` record next to
        the resumed one and nudges queued during the pause stay addressed to
        the id the resumed subagent drains (arch §9.4). Callers that mint the
        id pass the record's own ``correlation_id`` back in this case.

        Args:
            tool_call_id: the L0 ``task`` tool call id (the registry key).
            correlation_id: the delegation id (arch §9.4) — the running
                record's id on a resume replay, fresh otherwise.
            subagent: the delegated subagent name (``subagent_type``).
            description: the projected delegation description.

        Returns:
            The registered (or re-entered) record (status ``running``).
        """
        running = self._by_tool_call.get(tool_call_id)
        if running is not None and running.is_running:
            return running
        seq = self._seq.get(subagent, 0) + 1
        self._seq[subagent] = seq
        record = DelegationRecord(
            tool_call_id=tool_call_id,
            correlation_id=correlation_id,
            subagent=subagent,
            description=description,
            seq=seq,
            status="running",
            started_at=datetime.now(UTC),
        )
        self._by_tool_call[tool_call_id] = record
        self._by_correlation[correlation_id] = record
        return record

    def get(self, correlation_id: str) -> DelegationRecord | None:
        """The record of ``correlation_id``, or ``None`` when unknown."""
        return self._by_correlation.get(correlation_id)

    def get_by_tool_call(self, tool_call_id: str) -> DelegationRecord | None:
        """The record registered under ``tool_call_id``, or ``None``."""
        return self._by_tool_call.get(tool_call_id)

    def complete(self, correlation_id: str, outcome: DelegationOutcome) -> DelegationRecord | None:
        """Resolve a delegation at exit (``completed`` or ``failed``).

        Returns:
            The updated record, or ``None`` for an unknown id (never an
            error: the ``task()`` contour may outlive a cleared registry).
        """
        record = self._by_correlation.get(correlation_id)
        if record is None:
            return None
        resolved = record.model_copy(update={"status": outcome, "finished_at": datetime.now(UTC)})
        self._by_correlation[correlation_id] = resolved
        self._by_tool_call[record.tool_call_id] = resolved
        return resolved

    def running(self) -> tuple[DelegationRecord, ...]:
        """The delegations that may still receive a nudge, in start order."""
        return tuple(
            record for record in self._by_correlation.values() if record.status == "running"
        )

    def __len__(self) -> int:
        """Number of delegations recorded in this session."""
        return len(self._by_correlation)


class NudgeInbox:
    """Session-global, in-memory nudge mailbox keyed by ``correlation_id``.

    Not a storage engine (arch §2.2) and not thread-aware beyond the single
    event loop: ``drain`` pops the whole queue of one delegation atomically
    so a concurrent model call can never see a half-drained inbox.
    """

    def __init__(self) -> None:
        """Start empty."""
        self._pending: dict[str, list[str]] = {}

    def put(self, correlation_id: str, text: str) -> None:
        """Queue one projected nudge text for ``correlation_id``.

        Args:
            correlation_id: the target delegation.
            text: the **already projected** nudge text (masking/budget).
        """
        self._pending.setdefault(correlation_id, []).append(text)

    def drain(self, correlation_id: str) -> list[str]:
        """Remove and return every pending nudge of ``correlation_id``.

        Returns:
            The queued texts in put order; empty when nothing is pending.
        """
        return self._pending.pop(correlation_id, [])

    def pending(self, correlation_id: str) -> tuple[str, ...]:
        """Snapshot of the pending nudge texts of ``correlation_id`` (no drain)."""
        return tuple(self._pending.get(correlation_id, ()))

    def __len__(self) -> int:
        """Number of pending nudge texts across every delegation."""
        return sum(len(texts) for texts in self._pending.values())


def format_undelivered_nudges(texts: Sequence[str]) -> str:
    """Render the undelivered-nudge notice for a finished delegation.

    Args:
        texts: the nudge texts drained from the inbox after the delegation
            finished (already projected).

    Returns:
        The notice text, or ``""`` when nothing was undelivered.
    """
    if not texts:
        return ""
    lines = "\n".join(f"{NUDGE_PREFIX} {text}" for text in texts)
    return (
        f"{UNDELIVERED_NUDGE_PREFIX} The operator nudged this delegation "
        "after it had finished; the nudge never reached its context. Relay it "
        "in a follow-up delegation or act on it directly:\n" + lines
    )


class NudgeMiddleware(AgentMiddleware):
    """L0 ``abefore_model`` hook injecting operator nudges (arch §9.4).

    Installed on every subagent by the module loader. Before each model call
    it reads the delegation context (:func:`~swarmy.core.runtime.
    current_correlation_id` — set by the correlation middleware around the
    awaited ``task()`` call and inherited by the subagent graph), drains the
    session inbox for that delegation and returns one ``HumanMessage`` per
    nudge as a state update. Without a delegation context (the orchestrator,
    a standalone agent) or without pending nudges it returns ``None`` — no
    state update, no message.

    The synchronous ``before_model`` is deliberately not overridden: swarmy
    agents run asynchronously (the L0 loop then calls ``abefore_model``),
    exactly like the other swarmy middlewares' async-only contour.
    """

    __slots__ = ("_inbox",)

    def __init__(self, inbox: NudgeInbox) -> None:
        """Bind the session inbox the hook drains from.

        Args:
            inbox: the session-global :class:`NudgeInbox` (shared by every
                subagent and the operator contour).
        """
        self._inbox = inbox

    async def abefore_model(self, state: object, runtime: object) -> dict[str, object] | None:
        """Drain this delegation's nudges into the next model call.

        Args:
            state: the agent state (unused — the hook adds messages only).
            runtime: the L0 runtime context (unused).

        Returns:
            ``{"messages": [HumanMessage, ...]}`` — exactly one message per
            drained nudge, each prefixed :data:`NUDGE_PREFIX` — or ``None``
            when the inbox had nothing for the current delegation.
        """
        # Local import: ``core.runtime`` imports this module for the registry
        # and inbox types, so a module-level import would close a cycle.
        from swarmy.core.runtime import current_correlation_id

        correlation_id = current_correlation_id()
        if not correlation_id:
            return None
        nudges = self._inbox.drain(correlation_id)
        if not nudges:
            return None
        return {"messages": [HumanMessage(content=f"{NUDGE_PREFIX} {text}") for text in nudges]}


__all__ = [
    "NUDGE_PREFIX",
    "UNDELIVERED_NUDGE_PREFIX",
    "DelegationOutcome",
    "DelegationRecord",
    "DelegationRegistry",
    "DelegationStatus",
    "NudgeInbox",
    "NudgeMiddleware",
    "format_undelivered_nudges",
]
