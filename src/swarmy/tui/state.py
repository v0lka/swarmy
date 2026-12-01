"""SessionView facade and TuiState (arch §10.2, roadmap T4.1.1).

``SessionView`` is the ONLY window the operator console has into the core:
read-only queries (memory, statuses, the approvals queue, the journal tail,
the checkpointed orchestrator/delegation threads — arch §10.2) plus the
operator actions that must go through the platform (chat messages, HITL
decisions, session close). Panels never touch ``MemoryStore``,
``EventBus`` or ``OrchestratorRuntime`` — arch §2.5: ``swarmy.tui`` imports
``swarmy.core.session`` (the facade's subject), ``swarmy.events.models`` and
the ``swarmy.memory.models`` leaf only.

``TuiState`` is the single owner of UI state: one ``EventBus`` subscription
with a **coalescing** queue (arch §5.3 — updates merge, no event is ever
dropped, only redundant redraws are) and a snapshot cache the panels pull
from. The coalescing contract: every appended envelope lands in the pending
batch (nothing lost); one consumer wake serves the whole batch at once.

The graph-result readers (:func:`orchestrator_reply`,
:func:`orchestrator_todos`, :func:`delegation_transcripts`) are duck-typed
on purpose: the result object comes from the L0 graph, and the TUI must not
import the L0 stack (arch §2.5) — plain structural checks only.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, TypeAlias, TypeVar, cast

from pydantic import BaseModel, ConfigDict
from rich.text import Text

from swarmy.events.models import TaskCompletedPayload, TaskRequestedPayload
from swarmy.memory.models import EntityType, Evidence
from swarmy.tui.render import UNTRUSTED_STYLE, render_untrusted, split_untrusted

if TYPE_CHECKING:
    from pathlib import Path

    from swarmy.core.session import Session
    from swarmy.events.bus import EventBus
    from swarmy.events.models import EventEnvelope
    from swarmy.memory.models import (
        AttackEdge,
        AttackNode,
        Endpoint,
        Finding,
    )

_T = TypeVar("_T")

#: Operator decisions served to the HITL queue (arch §7.2-§7.3 shape).
ApprovalChoice: TypeAlias = Literal["approve", "edit", "reject"]

#: Types whose arrival invalidates the memory snapshots (§5.5 taxonomy).
_SNAPSHOT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "EndpointsDiscovered",
        "EndpointUpdated",
        "FindingCandidate",
        "FindingVerified",
        "FindingRejected",
        "AttackTreeUpdated",
        "ScopeChanged",
    }
)

#: Default size of the bounded feed window (Issue #33: ``feed`` used to grow
#: without bound over a long session).
FEED_MAX: Final[int] = 1000

#: Bounded buffer of worker/decision error lines surfaced in the chat feed
#: (Issue #28 degradation path).
SYSTEM_ERRORS_MAX: Final[int] = 20

#: Bounded history of orchestrator replies rendered by the chat panel
#: (Issue #47: only the latest reply used to survive; the transcript must
#: keep the whole dialog, bounded like the feed window).
REPLIES_MAX: Final[int] = 200

#: Bounded history of the operator's sent chat messages, walked with ``↑`` /
#: ``↓`` on the composer's first/last line (``tui/chat/input.py``).
INPUT_HISTORY_MAX: Final[int] = 100

#: The console's single tab strip (arch §10.1), in the approved order: Chat
#: (stacked layout only), then Activity · Findings · Endpoints · Attack Trees
#: · Plan · Approvals · Session. Every id is the DOM id of the panel the tab
#: shows. ``panel-chat`` is the Chat tab: it exists only in the stacked
#: layout, where the chat column is drawn under the tab strip as the content
#: of that tab — the wide layout shows the chat column beside the strip,
#: which then carries the right-hand tabs only.
CHAT_TAB: Final[str] = "panel-chat"
TAB_IDS: Final[tuple[str, ...]] = (
    "panel-chat",
    "panel-activity",
    "panel-findings",
    "panel-endpoints",
    "panel-trees",
    "panel-plans",
    "panel-approvals",
    "panel-session",
)
RIGHT_TAB_IDS: Final[tuple[str, ...]] = TAB_IDS[1:]

#: Layout regimes of the console (arch §10.1). ``wide`` is the two-column
#: layout (chat column beside the tabbed block); ``narrow`` (fewer than
#: ``WIDE_MIN_WIDTH`` columns) and ``short`` (fewer than ``WIDE_MIN_HEIGHT``
#: rows, wide enough otherwise) stack everything under the single tab strip.
LayoutMode: TypeAlias = Literal["wide", "narrow", "short"]

#: The thresholds of ``SwarmyTui.HORIZONTAL_BREAKPOINTS`` /
#: ``VERTICAL_BREAKPOINTS``: the stylesheet classes and the Python layout
#: mode are two views of one rule (a unit test pins them together).
WIDE_MIN_WIDTH: Final[int] = 100
WIDE_MIN_HEIGHT: Final[int] = 24

#: Pseudo event type marking the inspected thread dirty (an agent switch):
#: not a journal type, but it rides the dirty set so the worker's next pass
#: re-reads the thread exactly like a snapshot-invalidating event.
THREAD_REFRESH: Final[str] = "__thread__"


def layout_mode_for(size: tuple[int, int]) -> LayoutMode:
    """The layout regime of a terminal ``(width, height)`` (arch §10.1).

    Width is the stronger constraint: a narrow terminal stacks even when it
    is tall, so ``narrow`` wins over ``short`` when both apply.
    """
    width, height = size
    if width >= WIDE_MIN_WIDTH and height >= WIDE_MIN_HEIGHT:
        return "wide"
    if width < WIDE_MIN_WIDTH:
        return "narrow"
    return "short"


class ApprovalItem(BaseModel):
    """One operator-facing approval row (the facade projection of §7.3).

    Built by :meth:`SessionView.pending_approvals` so panels never see the
    internal queue types — only this Pydantic model (D9 boundary).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    interrupt_id: str
    tool: str
    args_digest: str
    rule_or_profile: str
    origin: str


class TodoItem(BaseModel):
    """One orchestrator todo (the L0 state projection for Progress & Plans)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str
    status: str


class DelegationItem(BaseModel):
    """One delegation row of the Progress & Plans panel (journal projection).

    Built from the ``TaskRequested``/``TaskCompleted`` pairs of the feed: the
    live plan of the swarm even when the orchestrator has not written todos
    yet (the panel must never look idle while delegations run).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    correlation_id: str
    subagent: str
    status: str


#: Lifecycle of a delegation as the agent strip shows it (the journal's
#: ``TaskCompleted`` status; ``running`` while no completion is known).
AgentStatus: TypeAlias = Literal["running", "completed", "failed"]

#: The orchestrator chip's key (``TuiState.selected_agent`` at session start).
ORCHESTRATOR: Final[str] = "orchestrator"

#: Longest description kept in a chip tooltip (the full text is in the
#: transcript's ``task`` row and the Activity panel).
TOOLTIP_DESCRIPTION_MAX: Final[int] = 60


def agent_status(value: str) -> AgentStatus:
    """Normalize a journal/ledger status to the strip's three-state vocabulary."""
    return value if value in ("completed", "failed") else "running"


def chip_tooltip(key: str, status: AgentStatus, description: str) -> str:
    """A delegation chip's tooltip: the short id, the status, the description.

    The label is on the chip itself; the tooltip carries what the strip
    cannot fit — the correlation id the journal/nudges address the
    delegation by and the projected ``task()`` description (budgeted).
    """
    text = f"{key[:8]} · {status}"
    if description:
        clipped = description[:TOOLTIP_DESCRIPTION_MAX]
        ellipsis = "…" if len(description) > TOOLTIP_DESCRIPTION_MAX else ""
        text += f" · {clipped}{ellipsis}"
    return text


class AgentChip(BaseModel):
    """One chip of the agent strip above the chat (arch §10.1).

    The orchestrator chip has ``key == ORCHESTRATOR``; a delegation chip is
    keyed by its ``correlation_id`` — the id the facade reads the thread by
    and the one the journal and the ``task()`` artifact both carry across a
    resume — and labelled ``<subagent> #<n>``, ``n`` being the ordinal of
    that subagent type among the session's delegations in ``TaskRequested``
    order (the TUI numbers them itself: the ledger's ``seq`` is in-memory
    and lost on resume). ``status`` drives the dot (live ``●`` / finished
    ``○ … ✓``/``✗``), ``pending`` the ⏸ badge (best effort: approval requests
    carry no delegation id, so every running delegation wears it while the
    HITL queue is non-empty), ``tooltip`` the short id/description.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str  # ORCHESTRATOR | correlation id | bare subagent name
    subagent: str  # ORCHESTRATOR on the orchestrator chip
    label: str  # "orchestrator" | "crawler #1" | "probe_mod"
    status: AgentStatus
    pending: bool = False
    tooltip: str = ""


class ToolCallInfo(BaseModel):
    """One tool call of an AI message (the L0 ``tool_calls`` entry, projected).

    ``args`` is rendered as JSON text: the display layer never needs the
    typed argument structure, and a string keeps the projection free of
    L0 and ``Any`` types (arch §2.5).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    args: str = "{}"


class MessageInfo(BaseModel):
    """One message of a thread, projected for display (arch §10.2).

    Built by :meth:`SessionView.thread_messages` /
    :meth:`SessionView.subagent_messages` from the duck-typed L0 message
    (``type``/``content``/``tool_calls``/``tool_call_id``/``name``): panels
    read this model and never the L0 objects. ``content`` is the raw text
    (text-part lists are joined); a display projection through
    :meth:`SessionView.display` is still the renderer's job.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str  # "human" | "ai" | "tool" | "system" (the L0 message type)
    content: str
    tool_call_id: str = ""
    name: str = ""
    tool_calls: tuple[ToolCallInfo, ...] = ()
    status: str = ""  # the L0 message status ("success" | "error" | "")
    reasoning: str = ""  # the AI content-blocks' reasoning text, joined
    usage: str = ""  # "in <n> · out <n>" tokens of the AI call ("" when absent)

    @classmethod
    def of(cls, message: object) -> MessageInfo:
        """Project one duck-typed L0 message (structural reads only)."""
        tool_calls: list[ToolCallInfo] = []
        for call in getattr(message, "tool_calls", None) or ():
            if not isinstance(call, Mapping):
                continue
            args = call.get("args", {})
            tool_calls.append(
                ToolCallInfo(
                    id=str(call.get("id", "")),
                    name=str(call.get("name", "")),
                    args=json.dumps(args, sort_keys=True, default=str),
                )
            )
        content = getattr(message, "content", "")
        return cls(
            type=str(getattr(message, "type", "")),
            content=_message_texts(content),
            tool_call_id=str(getattr(message, "tool_call_id", "") or ""),
            name=str(getattr(message, "name", "") or ""),
            tool_calls=tuple(tool_calls),
            status=str(getattr(message, "status", "") or ""),
            reasoning=_message_reasoning(content),
            usage=_usage_label(getattr(message, "usage_metadata", None)),
        )


class ThreadInfo(BaseModel):
    """One delegation thread of the session (the facade projection of arch §10.2).

    ``checkpoint_ns`` is the LangGraph namespace the subagent checkpointed
    under; ``correlation_id`` the delegation id the operator's journal rows
    and nudges use (``""`` when neither the ledger nor a ``task()`` artifact
    names the thread — e.g. a delegation interrupted by a restart before it
    returned); ``status`` is ``running``/``completed``/``failed`` from the
    ledger, ``completed`` for an artifact-recovered thread, else ``unknown``;
    ``source`` tells which one answered.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_ns: str
    tool_call_id: str
    subagent: str
    correlation_id: str
    status: str
    label: str
    source: str


class SessionSummary(BaseModel):
    """The header/statistics projection of the open session (arch §10.2).

    Everything the status panel shows that is not an event: target, scope
    labels, strictness profile and autonomy mode, the configured model id,
    the loaded module roster (``modules``: the names; ``module_descriptions``:
    the same names → their manifest descriptions — module-author text, data
    to render, never instructions), the session folder, the uptime of this
    process's handle and the session-global limiter counters (arch §6.4).
    No secret ever enters the summary: ``secrets.yaml`` is not projected.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: str
    scope: tuple[str, ...]
    profile: str
    mode: str
    model: str
    modules: tuple[str, ...]
    module_descriptions: dict[str, str]
    session_dir: str
    uptime_s: float
    budget_used: int
    budget_total: int
    requests_in_flight: int


class UiSubscription:
    """Stop-handle for a facade subscription (bus types stay internal)."""

    __slots__ = ("_stop",)

    def __init__(self, stop: Callable[[], None]) -> None:
        """Bind the unsubscribe callable captured from the bus handle."""
        self._stop = stop

    def unsubscribe(self) -> None:
        """Cancel this subscription; no further events are delivered."""
        self._stop()


def _require(component: _T | None) -> _T:
    """Non-null view of a composed component (types flow from ``Session``).

    The concrete classes stay unimported here on purpose (arch §2.5 allow-
    list): the annotations of :class:`~swarmy.core.session.Session` carry
    them, so inference types every call site without a single import.
    """
    if component is None:  # pragma: no cover - composed sessions have all
        raise RuntimeError("session component accessed before composition")
    return component


def _scope_labels(scope: object) -> list[str]:
    """Render the config scope allowlist (duck-typed over the scope section).

    Mirrors the report summary's rendering (``Session._scope_labels``) without
    importing the config types — the facade reads the four lists structurally
    (arch §2.5).
    """
    labels = [f"domain={item}" for item in (getattr(scope, "domains", None) or ())]
    labels += [f"ip_subnet={item}" for item in (getattr(scope, "ip_subnets", None) or ())]
    labels += [f"port={item}" for item in (getattr(scope, "ports", None) or ())]
    labels += [f"scheme={item}" for item in (getattr(scope, "schemes", None) or ())]
    return labels


def hms_label(seconds: float) -> str:
    """``HH:MM:SS`` of a non-negative duration — the console's one clock format.

    The header's session clock, the Plan statistics and the Session panel all
    show an uptime or an elapsed time; one formatter keeps them from drifting
    apart in format (a negative or ``NaN``-free input is clamped to zero).
    """
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class TabState(BaseModel):
    """One console tab's render bookkeeping (the dirty-tab model, arch §10.1).

    Only the panels the current regime shows are repainted; a hidden panel
    is never re-rendered — the data changes that arrive meanwhile only set
    ``stale`` — and the moment its tab is shown it is rendered exactly once
    and the flag clears. A never-rendered tab is stale, so its first
    activation paints it.
    """

    model_config = ConfigDict(extra="forbid")

    tab_id: str
    stale: bool = True


class SessionView:
    """Read-only facade over one open :class:`~swarmy.core.session.Session`.

    The console reads memory/statuses through this object only; the operator
    actions (chat message, HITL decision, close) route through the platform
    so every write is journaled exactly like a headless step (arch §10.3).
    """

    def __init__(self, session: Session) -> None:
        """Bind the open session (composition stays with open/resume)."""
        self._session = session

    @property
    def session(self) -> Session:
        """The underlying session (lifecycle ownership for the CLI/tests)."""
        return self._session

    @property
    def uptime(self) -> float:
        """Seconds since the session opened (the header clock and the Plan statistics)."""
        return self._session.uptime

    @property
    def target_url(self) -> str:
        """The target's base URL (the header's identity row)."""
        return str(self._session.config.target.base_url)

    @property
    def profile(self) -> str:
        """The strictness profile name (the header, the help modal's about block)."""
        return self._session.config.profile

    @property
    def mode(self) -> str:
        """The orchestrator autonomy mode name (the header, the help modal's about block)."""
        return self._session.config.mode

    # ---- subscriptions / masking ----

    def subscribe(
        self,
        handler: Callable[[EventEnvelope], Awaitable[None]],
        types: set[str] | None = None,
    ) -> UiSubscription:
        """Subscribe a UI handler to the session bus (arch §5.3 fan-out)."""
        bus: EventBus | None = _require(self._session.bus)
        subscription = bus.subscribe(handler, types)
        return UiSubscription(subscription.unsubscribe)

    def mask(self, text: str) -> str:
        """Project one display text through the §6.8 sanitizer (masked feeds).

        Display projection is **non-marking and non-defusing**: the TUI
        renders any §6.8 markers itself (red background, ``tui/render.py``),
        so the facade must neither add a wrapper around the already-projected
        journal text nor deactivate the genuine markers it carries. Secret
        masking, byte budget and normalization still apply — no secret ever
        reaches the screen.
        """
        return _require(self._session.projector).project(
            text, mark_untrusted=False, defuse_markers=False
        )

    def display(self, text: str) -> Text:
        """Project one display text and render §6.8 markers as a red background.

        The single display entry point of every panel: masking stays, the
        marker strings never reach the screen, and the enclosed content is
        visibly marked as target-derived (``tui/render.py``).
        """
        projector = _require(self._session.projector)
        return render_untrusted(self.mask(text), projector.untrusted_begin, projector.untrusted_end)

    def display_parts(self, text: str) -> list[tuple[Text, bool]]:
        """Project one display text into ``(rendered, untrusted)`` segments.

        The markdown-aware form of :meth:`display`: trusted segments are
        plain (masked) text the renderer may parse as markdown, untrusted
        segments carry the §6.8 red background and are shown verbatim —
        target content is never interpreted as markup. Markers never reach
        the screen; an empty text yields no segments.
        """
        projector = _require(self._session.projector)
        return [
            (Text(piece, style=UNTRUSTED_STYLE if untrusted else ""), untrusted)
            for piece, untrusted in split_untrusted(
                self.mask(text), projector.untrusted_begin, projector.untrusted_end
            )
        ]

    # ---- read-only memory queries (raw values — finding cards, §6.8) ----

    async def endpoints(self) -> list[Endpoint]:
        """All endpoints (raw), ascending by id."""
        return await _require(self._session.memory).list_endpoints()

    async def findings(self) -> list[Finding]:
        """All findings (raw), ascending by id."""
        return await _require(self._session.memory).list_findings()

    async def finding(self, finding_id: int) -> Finding:
        """One finding (raw) by id; ``KeyError`` when missing."""
        found = await _require(self._session.memory).get(EntityType.FINDING, finding_id)
        return cast("Finding", found)

    async def evidence(self, evidence_refs: Sequence[int]) -> list[Evidence]:
        """Evidence rows (raw pointers) for the given refs, in ref order."""
        memory = _require(self._session.memory)
        rows: list[Evidence] = []
        for ref in evidence_refs:
            rows.append(cast("Evidence", await memory.get(EntityType.EVIDENCE, ref)))
        return rows

    async def evidence_paths(self, evidence_refs: Sequence[int]) -> list[str]:
        """Absolute paths of the raw evidence files (cards open them)."""
        session_dir: Path = self._session.session_dir
        return [
            str(session_dir / relative)
            for row in await self.evidence(evidence_refs)
            for relative in row.session_paths
        ]

    async def attack_nodes(self) -> list[AttackNode]:
        """All attack-tree nodes (raw), ascending by id."""
        return await _require(self._session.memory).list_attack_nodes()

    async def attack_edges(self) -> list[AttackEdge]:
        """All attack-tree edges (raw), ascending by id."""
        return await _require(self._session.memory).list_attack_edges()

    async def journal_tail(self, n: int = 200) -> list[EventEnvelope]:
        """The last ``n`` journal envelopes, ascending (session open)."""
        return await _require(self._session.reader).tail(n)

    async def journal_count(self, up_to: int | None = None) -> int:
        """The session's journal size, optionally bounded by ``id <= up_to``.

        The resumed console's statistics must show the session total, not
        the preloaded window: ``up_to`` is the tail's last id, so events the
        bus delivers meanwhile are counted once — when they are served.
        """
        return await _require(self._session.reader).count(up_to)

    # ---- thread reads (arch §10.2: the full context window) ----

    async def thread_messages(self) -> tuple[MessageInfo, ...]:
        """The orchestrator thread's messages — exactly what its model sees.

        Reads the checkpointed state through the runtime's documented
        LangGraph read; the L0 messages are projected into
        :class:`MessageInfo` so panels never touch the L0 stack (arch §2.5).
        Raw content (session data stays raw, §6.8): render through
        :meth:`display`.
        """
        messages = await _require(self._session.runtime).thread_messages()
        return tuple(MessageInfo.of(message) for message in messages)

    async def subagent_threads(self) -> tuple[ThreadInfo, ...]:
        """Every delegation thread (live or finished) with its namespace."""
        threads = await _require(self._session.runtime).subagent_threads()
        return tuple(
            ThreadInfo(
                checkpoint_ns=thread.checkpoint_ns,
                tool_call_id=thread.tool_call_id,
                subagent=thread.subagent,
                correlation_id=thread.correlation_id,
                status=thread.status,
                label=thread.label,
                source=thread.source,
            )
            for thread in threads
        )

    async def subagent_messages(self, correlation_id: str) -> tuple[MessageInfo, ...]:
        """One delegation's messages (``[]`` while its thread has no checkpoint).

        Raises:
            KeyError: no thread of this session answers to ``correlation_id``.
        """
        messages = await _require(self._session.runtime).subagent_messages(correlation_id)
        return tuple(MessageInfo.of(message) for message in messages)

    def session_summary(self) -> SessionSummary:
        """The header/statistics projection of the open session."""
        config = self._session.config
        limiter = _require(self._session.limiter)
        modules = _require(self._session.modules)
        names = modules.names()
        descriptions = modules.descriptions()
        return SessionSummary(
            target=str(config.target.base_url),
            scope=tuple(_scope_labels(config.scope)),
            profile=config.profile,
            mode=config.mode,
            model=config.model if config.model is not None else "default",
            modules=names,
            module_descriptions={name: descriptions.get(name, "") for name in names},
            session_dir=str(self._session.session_dir),
            uptime_s=self._session.uptime,
            budget_used=limiter.budget_used,
            budget_total=limiter.limits.total_request_budget,
            requests_in_flight=limiter.requests_in_flight,
        )

    # ---- HITL (§10.3) ----

    def pending_approvals(self) -> tuple[ApprovalItem, ...]:
        """The visible FIFO of approval requests awaiting a decision."""
        queue = _require(self._session.approvals)
        return tuple(
            ApprovalItem(
                request_id=request.request_id,
                interrupt_id=request.interrupt_id,
                tool=request.tool,
                args_digest=request.args_digest,
                rule_or_profile=request.rule_or_profile,
                origin=str(request.origin),
            )
            for request in queue.pending()
        )

    async def submit_decision(
        self,
        request_id: str,
        decision: ApprovalChoice,
        edited_args: Mapping[str, object] | None = None,
    ) -> object:
        """Serve one operator decision through the queue/runtime (§7.3-§7.4).

        The queue journals the ``OperatorDecision``; interrupt-backed
        requests resume their graph interrupt (the swarm's other work is not
        blocked — the single-writer lock merely serializes graph calls).
        """
        return await _require(self._session.runtime).submit_decision(
            request_id, decision, edited_args
        )

    # ---- operator actions / session loop (arch §9.2, §10.3) ----

    async def send_operator_message(self, text: str) -> None:
        """Journal an ``OperatorMessage`` and queue it for the next step."""
        await _require(self._session.runtime).deliver_operator_message(text)

    async def nudge_subagent(self, correlation_id: str, text: str) -> None:
        """Steer a running delegation mid-flight (arch §9.4): journal, then queue the nudge.

        The composer in nudge mode (``tui/chat/input.py``) routes here. A
        ``ValueError`` — no such delegation, or it already finished while the
        operator typed — propagates to the caller, which reports it on the
        system line like every other facade failure (Issue #28); nothing is
        journaled or queued for a dead target (fail-closed).
        """
        await self._session.nudge_subagent(correlation_id, text)

    async def run_step(self) -> object:
        """One orchestrator step (drains queued injections first)."""
        return await _require(self._session.runtime).run_step()

    def pending_injections(self) -> int:
        """Queued notifications/messages awaiting the next step."""
        return _require(self._session.runtime).pending_injections()

    async def close(self) -> None:
        """Checkpoint the WAL and release the session (idempotent)."""
        await self._session.close()

    def profile_label(self) -> str:
        """The strictness profile + autonomy mode label for the header."""
        config = self._session.config
        return f"profile={config.profile} mode={config.mode}"


class InputHistory:
    """The composer's ``↑`` / ``↓`` history: the messages sent to the orchestrator.

    A bounded deque of the sent texts (oldest dropped) with a cursor that sits
    *after* the newest entry while the operator types a fresh draft. ``↑``
    (:meth:`older`) recalls the previous entry and keeps the draft so ``↓``
    brings it back; ``↓`` (:meth:`newer`) walks towards the present and, past
    the newest entry, restores the draft. Sending (:meth:`add`) appends the
    text and resets the cursor. Lives on :class:`TuiState` (arch §10.2: the
    single owner of UI state) so it survives relayouts with the rest.
    """

    def __init__(self, maxlen: int = INPUT_HISTORY_MAX) -> None:
        """Create an empty history bounded to ``maxlen`` sent messages."""
        self._entries: deque[str] = deque(maxlen=maxlen)
        self._index = 0  # 0 = the fresh draft; n = the n-th newest entry
        self._draft = ""

    def __len__(self) -> int:
        """The number of recorded messages."""
        return len(self._entries)

    @property
    def entries(self) -> tuple[str, ...]:
        """The recorded messages, oldest first."""
        return tuple(self._entries)

    def add(self, text: str) -> None:
        """Record one sent message and park the cursor on the fresh draft."""
        self._entries.append(text)
        self._index = 0
        self._draft = ""

    def older(self, draft: str) -> str:
        """``↑``: the next older entry, or ``draft`` when there is no history.

        At the oldest entry the cursor stays (``↑`` again repeats it). The
        draft being replaced is remembered the first time so ``↓`` can
        bring it back.
        """
        if not self._entries:
            return draft
        if self._index == 0:
            self._draft = draft
        self._index = min(self._index + 1, len(self._entries))
        return self._entries[-self._index]

    def newer(self, draft: str) -> str:
        """``↓``: the next newer entry; past the newest, the draft comes back."""
        if self._index == 0:
            return draft
        self._index -= 1
        if self._index == 0:
            draft, self._draft = self._draft, ""
            return draft
        return self._entries[-self._index]


class TuiState:
    """Single owner of the UI state (arch §10.2).

    One bus subscription feeds a coalescing queue: the producer (the bus
    dispatcher) appends envelopes and sets a wake event; the single consumer
    (:meth:`wait_batch`) swaps out the whole pending list at once. Events are
    never dropped — only the extra redraws collapse into one refresh.
    """

    def __init__(self, view: SessionView, tail_size: int = 200, feed_max: int = FEED_MAX) -> None:
        """Create empty state over the facade; ``tail_size`` bounds preload.

        ``feed_max`` bounds the live feed window: oldest envelopes are
        dropped beyond it, while :attr:`event_count` keeps the session total
        for the statistics panel (Issue #33).
        """
        self.view = view
        self.tail_size = tail_size
        self.feed: deque[EventEnvelope] = deque(maxlen=feed_max)
        self.event_count: int = 0
        self.system_errors: deque[str] = deque(maxlen=SYSTEM_ERRORS_MAX)
        self.approvals: tuple[ApprovalItem, ...] = ()
        self.endpoints: list[Endpoint] = []
        self.findings: list[Finding] = []
        self.attack_nodes: list[AttackNode] = []
        self.attack_edges: list[AttackEdge] = []
        self.todos: list[TodoItem] = []
        self.last_reply: str = ""
        self.replies: deque[str] = deque(maxlen=REPLIES_MAX)
        # The composer's ↑/↓ history of sent messages (tui/chat/input.py).
        self.input_history = InputHistory()
        self.subagent_transcripts: dict[str, list[str]] = {}
        # The inspected agent's checkpointed thread (arch §10.2: the full
        # context window) and the delegation ledger projection. Pulled by
        # :meth:`refresh`; ``thread_agent`` names the agent the cache belongs
        # to, so a switched target never renders the previous agent's thread.
        self.threads: tuple[ThreadInfo, ...] = ()
        self.thread: tuple[MessageInfo, ...] = ()
        self.thread_agent: str = ""
        # Liveness/completion state of the console status bar (the operator
        # must see the app is alive while the model thinks, and when a turn
        # is over). ``time.monotonic`` is immune to wall-clock changes.
        self.step_active: bool = False
        self.step_started_at: float | None = None
        self.turns_completed: int = 0
        self.last_event_at: float | None = None
        # Operator selections and the layout regime (arch §10.1). They live
        # here — not on the widgets — so a terminal resize that re-arranges
        # the containers restores the active tab and the inspected agent.
        # ``selected_agent`` names the inspected agent (the orchestrator or a
        # subagent type); ``selected_delegation`` pins the exact delegation
        # chip of that type (its correlation id; ``""`` = the newest one) —
        # ``crawler #1`` and ``crawler #2`` are two transcripts of one type.
        self.layout_mode: LayoutMode = "wide"
        self.active_tab: str = CHAT_TAB
        self.selected_agent: str = ORCHESTRATOR
        self.selected_delegation: str = ""
        self._last_right_tab: str = RIGHT_TAB_IDS[0]
        # The dirty-tab model (arch §10.1): one bookkeeping record per tab,
        # keyed by the panel's DOM id. The app repaints the shown tabs only
        # and marks the hidden ones stale; a tab's activation renders it once.
        self.tabs: dict[str, TabState] = {tab_id: TabState(tab_id=tab_id) for tab_id in TAB_IDS}
        self._pending: list[EventEnvelope] = []
        self._dirty: set[str] = set()
        self._wake = asyncio.Event()
        self._subscription: UiSubscription | None = None

    # ---- subscription lifecycle ----

    def start(self) -> None:
        """Subscribe the coalescing handler to the session bus."""
        if self._subscription is None:
            self._subscription = self.view.subscribe(self._on_event)

    def stop(self) -> None:
        """Unsubscribe (no further deliveries; state stays readable)."""
        if self._subscription is not None:
            self._subscription.unsubscribe()
            self._subscription = None

    async def _on_event(self, envelope: EventEnvelope) -> None:
        """Bus handler: buffer the envelope, request one coalesced wake."""
        self._pending.append(envelope)
        self._dirty.add(envelope.type)
        self._wake.set()

    # ---- coalesced consumption ----

    async def wait_batch(self, poll_after: float | None = None) -> list[EventEnvelope]:
        """Wait for pending events and return them as ONE batch.

        Coalescing: every buffered envelope is returned exactly once, no
        matter how many arrived during the wait; ``poll_after`` (seconds)
        returns an empty batch on expiry — the poll tick for the app loop
        (``None`` waits unboundedly).

        Raises:
            asyncio.CancelledError: propagated on app shutdown.
        """
        if not self._pending:
            try:
                async with asyncio.timeout(poll_after):
                    await self._wake.wait()
            except TimeoutError:
                return []
            self._wake.clear()
            if not self._pending:
                # A ``kick()`` with nothing buffered — the poll tick of an
                # operator action that produced no envelope (pinned by test).
                return []
        batch = self._pending[:]
        self._pending.clear()
        return batch

    def kick(self) -> None:
        """Wake the consumer immediately (operator action side effects)."""
        self._wake.set()

    def drain_pending(self) -> list[EventEnvelope]:
        """Non-blocking drain: every envelope buffered so far, as one batch.

        Used while an orchestrator step runs (arch §10.1): the loop must keep
        folding the events the bus dispatcher delivers mid-step into the feed
        without waiting — ``wait_batch`` would block for the step's duration
        and the panels would freeze behind it.
        """
        batch = self._pending[:]
        self._pending.clear()
        self._wake.clear()
        return batch

    # ---- operator selections / layout regime (arch §10.1) ----

    def set_layout_mode(self, mode: LayoutMode) -> bool:
        """Record the layout regime; ``True`` when it changed (the app relayouts then)."""
        if self.layout_mode != mode:
            self.layout_mode = mode
            return True
        return False

    def select_tab(self, tab_id: str) -> None:
        """Record the operator's tab choice (``ValueError`` on an unknown tab).

        ``panel-chat`` is a legitimate choice in every regime — the wide
        layout simply has no Chat tab to show for it (see :attr:`right_tab`).
        """
        if tab_id not in TAB_IDS:
            raise ValueError(f"unknown tab {tab_id!r}")
        self.active_tab = tab_id
        if tab_id != CHAT_TAB:
            self._last_right_tab = tab_id

    @property
    def right_tab(self) -> str:
        """The tab the right block shows.

        The active tab, or — while the active tab is Chat, which exists only
        in the stacked layout — the last right-hand tab the operator opened,
        so switching wide and back does not lose either choice.
        """
        return self.active_tab if self.active_tab != CHAT_TAB else self._last_right_tab

    def shown_tabs(self) -> frozenset[str]:
        """The tabs whose panels are on screen in the current regime (arch §10.1).

        Wide: the chat column beside the right block, which shows
        :attr:`right_tab`. Stacked (``narrow``/``short``): the single
        :attr:`active_tab` — Chat or one right-hand panel. The complement is
        what the dirty-tab model keeps stale instead of repainting.
        """
        if self.layout_mode == "wide":
            return frozenset({CHAT_TAB, self.right_tab})
        return frozenset({self.active_tab})

    def known_agents(self) -> tuple[str, ...]:
        """The orchestrator plus every subagent type seen in the session (sorted).

        The name-level view of :meth:`agent_chips` (the transcript's legacy
        addressing: a bare subagent name is its newest delegation). Delegation
        transcripts folded from step results and the checkpointed delegation
        threads both feed it (live ones appear from their first checkpoint
        on, before the step completes).
        """
        names = {chip.subagent for chip in self.agent_chips()}
        names.discard(ORCHESTRATOR)
        return (ORCHESTRATOR, *sorted(names))

    def agent_chips(self) -> tuple[AgentChip, ...]:
        """The strip's chips: the orchestrator, then one per delegation.

        Delegations come in ``TaskRequested`` order (the journal,
        :meth:`delegations`) and are merged with the checkpointed threads
        (:attr:`threads`) by correlation id: a thread confirms a terminal
        status the journal has not seen yet and adds a delegation the feed
        window no longer reaches (a resume with a long journal). Repeated
        delegations of one subagent type are numbered ``#1``, ``#2`` … in
        that order. A thread without a correlation id cannot be read back
        (the facade addresses threads by it) and is skipped; a type known
        only from folded step transcripts (:attr:`subagent_transcripts`) gets
        a bare, unnumbered chip when no delegation chip covers it.
        """
        chips = [
            AgentChip(
                key=ORCHESTRATOR,
                subagent=ORCHESTRATOR,
                label=ORCHESTRATOR,
                status="running",
                tooltip="orchestrator — the deep-agent's own context window",
            )
        ]
        waiting = bool(self.approvals)
        ordinals: dict[str, int] = {}
        seen: set[str] = set()
        descriptions = {
            payload.correlation_id: payload.summary_digest
            for envelope in self.feed
            if isinstance(payload := envelope.payload, TaskRequestedPayload)
        }

        def add(key: str, subagent: str, status: str, description: str) -> None:
            ordinals[subagent] = ordinals.get(subagent, 0) + 1
            resolved = agent_status(status)
            chips.append(
                AgentChip(
                    key=key,
                    subagent=subagent,
                    label=f"{subagent} #{ordinals[subagent]}",
                    status=resolved,
                    pending=waiting and resolved == "running",
                    tooltip=chip_tooltip(key, resolved, description),
                )
            )

        for item in self.delegations():
            thread = next(
                (t for t in self.threads if t.correlation_id == item.correlation_id), None
            )
            # A finished thread is authoritative over a request the journal
            # has not completed yet; the journal in turn over a ``running``
            # request of a process that died (a resume: no completion event).
            status = item.status
            if thread is not None and thread.status in ("completed", "failed"):
                status = thread.status
            seen.add(item.correlation_id)
            add(
                item.correlation_id,
                item.subagent,
                status,
                descriptions.get(item.correlation_id, ""),
            )
        for thread in self.threads:
            if not thread.correlation_id or thread.correlation_id in seen:
                continue
            add(thread.correlation_id, thread.subagent, thread.status, "")
        covered = {chip.subagent for chip in chips}
        for name in sorted(self.subagent_transcripts):
            if name and name != ORCHESTRATOR and name not in covered:
                chips.append(
                    AgentChip(
                        key=name,
                        subagent=name,
                        label=name,
                        status="completed",
                        tooltip=f"{name} — delegation transcript (step result)",
                    )
                )
        return tuple(chips)

    def selected_chip(self) -> AgentChip | None:
        """The chip the chat inspects (``None`` when the selection vanished).

        A pinned delegation (``selected_delegation``) addresses its chip by
        correlation id; otherwise the orchestrator chip, or the newest chip
        of the selected subagent type.
        """
        chips = self.agent_chips()
        if self.selected_delegation:
            # The pin counts only while it still names a chip of the selected
            # type: a vanished delegation (resume) or a stale pin left by a
            # name-only change makes the selection unknown (→ the fallback).
            chip = next((chip for chip in chips if chip.key == self.selected_delegation), None)
            if chip is not None and chip.subagent == self.selected_agent:
                return chip
            return None
        if self.selected_agent == ORCHESTRATOR:
            return chips[0]
        matching = [chip for chip in chips if chip.subagent == self.selected_agent]
        return matching[-1] if matching else None

    def is_selected(self, chip: AgentChip) -> bool:
        """Whether ``chip`` is the one the chat inspects."""
        selected = self.selected_chip()
        return selected is not None and selected.key == chip.key

    def thread_for(self, agent: str, delegation: str | None = None) -> ThreadInfo | None:
        """The delegation thread of subagent ``agent`` (``None`` when unknown).

        ``delegation`` (a correlation id; ``None`` = the pinned
        ``selected_delegation``) picks that delegation's thread exactly;
        without one, a subagent name addresses its **newest** delegation
        (``crawler #1``, ``crawler #2`` …) — the thread the operator most
        likely wants to inspect.
        """
        matching = [thread for thread in self.threads if thread.subagent == agent]
        wanted = self.selected_delegation if delegation is None else delegation
        if wanted:
            return next((thread for thread in matching if thread.correlation_id == wanted), None)
        return matching[-1] if matching else None

    def delegation_for_tool_call(self, tool_call_id: str) -> str:
        """The correlation id of the delegation a ``task()`` call ran (``""`` when unknown)."""
        for thread in self.threads:
            if tool_call_id and thread.tool_call_id == tool_call_id and thread.correlation_id:
                return thread.correlation_id
        return ""

    def select_agent(self, agent: str, delegation: str = "") -> None:
        """Record the agent whose transcript the chat inspects.

        ``delegation`` pins one delegation of that type (its correlation id);
        empty means the orchestrator, or the newest delegation of the
        subagent type (the transcript's ``task`` row only knows the type).
        Switching invalidates the thread cache and marks the thread dirty so
        the worker's next pass re-reads the new target's thread (the idle
        poll would otherwise never refresh it).
        """
        if agent == ORCHESTRATOR:
            delegation = ""
        elif not delegation:
            chip = next(
                (chip for chip in reversed(self.agent_chips()) if chip.subagent == agent), None
            )
            delegation = chip.key if chip is not None else ""
        if (
            agent == self.selected_agent
            and delegation == self.selected_delegation
            and self.thread_agent == agent
        ):
            return
        self.selected_agent = agent
        self.selected_delegation = delegation
        self.thread_agent = ""
        self.thread = ()
        self._dirty.add(THREAD_REFRESH)
        self._wake.set()

    def cycle_agent(self, step: int = 1) -> str:
        """Move the inspected agent by ``step`` chips (wrap-around); return its name.

        The cycle walks the strip's chips — the orchestrator, then every
        delegation in order — so ``crawler #1`` and ``crawler #2`` are two
        stops. A selection that no longer names a chip falls back to the
        first (the orchestrator) and the step is applied from there.
        """
        chips = self.agent_chips()
        current = self.selected_chip()
        index = chips.index(current) if current is not None else 0
        target = chips[(index + step) % len(chips)]
        self.select_agent(target.subagent, target.key)
        return self.selected_agent

    def reconcile_selection(self) -> AgentChip | None:
        """Drop a selection whose delegation vanished; pin a bare name to its chip.

        The resume path: the feed window and the checkpointer are re-read
        (:meth:`refresh`) and a pinned delegation may be gone — the journal
        tail no longer reaches it and the ledger is empty — so the
        inspection falls back to the orchestrator instead of a thread that
        cannot be read. The thread cache is invalidated the same way a
        switch is (dirty ``THREAD_REFRESH``), so the worker re-reads the
        orchestrator's thread and the chat panel follows the new target.
        """
        chip = self.selected_chip()
        if chip is None:
            self.selected_agent = ORCHESTRATOR
            self.selected_delegation = ""
            chip = self.selected_chip()
        elif chip.key != ORCHESTRATOR and not self.selected_delegation:
            self.selected_delegation = chip.key
        if self.thread_agent != self.selected_agent:
            self.thread_agent = ""
            self.thread = ()
            self._dirty.add(THREAD_REFRESH)
            self._wake.set()
        return chip

    # ---- bounded feed window (Issue #33) ----

    def extend_feed(self, batch: Sequence[EventEnvelope]) -> None:
        """Append one coalesced batch, dropping the oldest beyond the window.

        ``event_count`` keeps the session total (the statistics panel shows
        it), so bounding the window never changes reported numbers.
        """
        self.feed.extend(batch)
        self.event_count += len(batch)
        self.last_event_at = time.monotonic()  # liveness signal for the status bar

    def recent_feed(self, limit: int) -> list[EventEnvelope]:
        """The newest ``limit`` envelopes of the bounded window, in order."""
        if len(self.feed) <= limit:
            return list(self.feed)
        return list(self.feed)[-limit:]

    def delegations(self) -> list[DelegationItem]:
        """The journal's ``TaskRequested``/``TaskCompleted`` pairs, in request order.

        A request without a completion is ``running``; a completion carries
        the subagent's own status (``completed``/``failed``). The Progress &
        Plans panel uses this as the live-plan fallback when the orchestrator
        has not written todos.
        """
        requested: dict[str, str] = {}
        for envelope in self.feed:
            payload = envelope.payload
            if isinstance(payload, TaskRequestedPayload):
                requested[payload.correlation_id] = payload.subagent
        completed: dict[str, str] = {}
        for envelope in self.feed:
            payload = envelope.payload
            if isinstance(payload, TaskCompletedPayload):
                completed[payload.correlation_id] = payload.status
        return [
            DelegationItem(
                correlation_id=correlation_id,
                subagent=subagent,
                status=completed.get(correlation_id, "running"),
            )
            for correlation_id, subagent in requested.items()
        ]

    def report_error(self, message: str) -> None:
        """Record one UI/system error line (bounded; rendered by the chat).

        The Issue #28 degradation path: a failed worker iteration or decision
        surfaces here and in the operator log instead of exiting the app.
        """
        self.system_errors.append(message)

    # ---- step lifecycle / liveness (status bar, arch §10.1) ----

    def step_started(self) -> None:
        """Mark the orchestrator step as running (starts the elapsed clock)."""
        self.step_active = True
        self.step_started_at = time.monotonic()

    def step_finished(self, *, completed: bool = True) -> None:
        """Mark the step done; ``completed`` counts it as a finished turn.

        A cancelled or failed step does not count as a completed turn — the
        operator must not be told "turn complete" when the graph never
        finished its work.
        """
        if self.step_active and completed:
            self.turns_completed += 1
        self.step_active = False
        self.step_started_at = None

    def step_elapsed(self) -> float:
        """Seconds since the running step started (``0.0`` when idle)."""
        if self.step_started_at is None:
            return 0.0
        return max(0.0, time.monotonic() - self.step_started_at)

    def last_event_age(self) -> float | None:
        """Seconds since the last folded event (``None`` before the first one)."""
        if self.last_event_at is None:
            return None
        return max(0.0, time.monotonic() - self.last_event_at)

    def take_dirty(self) -> set[str]:
        """Consume the dirty-type set accumulated since the last call."""
        dirty, self._dirty = self._dirty, set()
        return dirty

    def needs_snapshot(self, dirty: set[str]) -> bool:
        """Whether any dirty type invalidates the memory snapshots or the thread."""
        return THREAD_REFRESH in dirty or bool(dirty & _SNAPSHOT_TYPES)

    # ---- snapshots ----

    async def preload(self) -> None:
        """Initial fill: journal tail + one snapshot pull (session open or resume).

        ``event_count`` starts at the **session total**, not at the window:
        a resumed session's statistics used to restart at ``tail_size`` and
        under-report every event older than the preloaded tail. The count is
        bounded by the tail's last id so events the bus buffers meanwhile
        are counted exactly once (when the worker serves them).
        """
        tail = await self.view.journal_tail(self.tail_size)
        total = await self.view.journal_count(up_to=tail[-1].id if tail else None)
        self.event_count = total - len(tail)
        self.extend_feed(tail)
        if tail:
            # The liveness signal is the age of the newest journaled event,
            # not the resume instant: a session reopened hours later must not
            # read "last event 0s ago" until the swarm's next event lands.
            age = max(0.0, (datetime.now(UTC) - tail[-1].ts).total_seconds())
            self.last_event_at = time.monotonic() - age
        await self.refresh()

    async def refresh(self) -> None:
        """Re-pull every snapshot cache through the facade (memory + threads)."""
        self.approvals = self.view.pending_approvals()
        self.endpoints = await self.view.endpoints()
        self.findings = await self.view.findings()
        self.attack_nodes = await self.view.attack_nodes()
        self.attack_edges = await self.view.attack_edges()
        self.threads = await self.view.subagent_threads()
        # A delegation the re-read no longer knows (a resume) drops the
        # inspection back to the orchestrator before the thread is read.
        self.reconcile_selection()
        await self.load_thread()

    async def load_thread(self) -> None:
        """Read the inspected agent's checkpointed thread into the cache.

        The orchestrator reads its root thread; a subagent reads its pinned
        (or newest) delegation thread (``[]`` while it has no checkpoint
        yet; ``KeyError`` — a delegation that vanished — degrades to empty).
        """
        agent = self.selected_agent
        if agent == ORCHESTRATOR:
            self.thread = await self.view.thread_messages()
        else:
            record = self.thread_for(agent)
            if record is None:
                self.thread = ()
            else:
                try:
                    self.thread = await self.view.subagent_messages(record.correlation_id)
                except KeyError:
                    self.thread = ()
        self.thread_agent = agent

    def absorb(self, result: object) -> None:
        """Fold one graph-step result into the state (todos/reply/transcripts).

        Duck-typed on purpose: the result is an L0 state mapping and the TUI
        must not import the L0 stack (arch §2.5).
        """
        reply = orchestrator_reply(result)
        self.last_reply = reply or self.last_reply
        if reply and (not self.replies or reply != self.replies[-1]):
            # Issue #47: keep the whole reply history (bounded), not just
            # the latest line — the chat panel renders the full dialog.
            # A step without fresh prose (delegation turns, HITL pauses)
            # still returns the last non-empty AI text of the WHOLE
            # accumulated history, so an unchanged reply means "no new
            # prose this step": appending it would re-append the previous
            # turn — the same per-step-delta flaw the #14 snapshot
            # semantics solved for delegation transcripts.
            self.replies.append(reply)
        todos = orchestrator_todos(result)
        if todos:
            self.todos = todos
        transcripts = delegation_transcripts(result)
        if transcripts:
            # Snapshot semantics (Issue #14): the step result carries the
            # FULL message history (langgraph accumulates ``messages``), so
            # the re-paired transcripts are the complete set — replace, do
            # not extend (extending re-added every historical delegation on
            # each delegation-bearing step).
            self.subagent_transcripts = transcripts


# ---------------------------------------------------------------------------
# Duck-typed graph-result readers (L0-free, arch §2.5).
# ---------------------------------------------------------------------------


def _message_texts(content: object) -> str:
    """Render one duck-typed message ``content`` (str or text-part list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping):
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return str(content)


def _message_reasoning(content: object) -> str:
    """The reasoning text of one duck-typed AI ``content`` (content blocks).

    LangChain content blocks carry reasoning as ``{"type": "reasoning",
    "reasoning": "..."}`` (Anthropic ``thinking`` blocks normalize to it;
    some providers spell the text ``"text"``). Only reasoning-typed blocks
    are read — text blocks belong to :func:`_message_texts`. A string
    content has no reasoning.
    """
    if isinstance(content, str) or not isinstance(content, Sequence):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, Mapping) or part.get("type") != "reasoning":
            continue
        text = part.get("reasoning", part.get("text", ""))
        if text:
            parts.append(str(text))
    return "\n".join(parts)


def _usage_label(usage: object) -> str:
    """``in <n> · out <n>`` of one duck-typed ``usage_metadata`` (``""`` when absent)."""
    if not isinstance(usage, Mapping):
        return ""
    try:
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
    except (TypeError, ValueError):
        return ""
    if not input_tokens and not output_tokens:
        return ""
    return f"in {input_tokens} · out {output_tokens}"


def orchestrator_reply(result: object) -> str:
    """The last assistant text of one graph step (``""`` when absent).

    Structural contract: ``result`` is a mapping with a ``messages``
    sequence whose entries expose ``type`` and ``content`` attributes.
    """
    if not isinstance(result, Mapping):
        return ""
    messages = result.get("messages")
    if not isinstance(messages, Sequence):
        return ""
    reply = ""
    for message in messages:
        if getattr(message, "type", None) != "ai":
            continue
        text = _message_texts(getattr(message, "content", "")).strip()
        if text:
            reply = text
    return reply


def orchestrator_todos(result: object) -> list[TodoItem]:
    """The orchestrator todos of one graph step (``[]`` when absent)."""
    if not isinstance(result, Mapping):
        return []
    raw = result.get("todos")
    if not isinstance(raw, Sequence):
        return []
    todos: list[TodoItem] = []
    for item in raw:
        if isinstance(item, Mapping):
            todos.append(
                TodoItem(
                    content=str(item.get("content", "")),
                    status=str(item.get("status", "pending")),
                )
            )
    return todos


def delegation_transcripts(result: object) -> dict[str, list[str]]:
    """Per-subagent transcript entries of one step (sanitization at render).

    Pairs ``task()`` tool calls (``args.subagent_type`` + description) with
    their result messages by call id — the checkpointed parent-thread view
    of each delegation (arch §10.1, v0.1 simplification: per-subagent thread
    namespaces are an L0 internal, so the snapshot rides the parent state).
    """
    if not isinstance(result, Mapping):
        return {}
    messages = result.get("messages")
    if not isinstance(messages, Sequence):
        return {}
    task_calls: dict[str, tuple[str, str]] = {}
    for message in messages:
        for call in getattr(message, "tool_calls", None) or ():
            if not isinstance(call, Mapping) or call.get("name") != "task":
                continue
            args = call.get("args")
            if not isinstance(args, Mapping):
                continue
            call_id = str(call.get("id", ""))
            subagent = str(args.get("subagent_type", "unknown"))
            description = str(args.get("description", ""))
            task_calls[call_id] = (subagent, description)
    transcripts: dict[str, list[str]] = {}
    for message in messages:
        if getattr(message, "type", None) != "tool":
            continue
        call_id = str(getattr(message, "tool_call_id", ""))
        matched = task_calls.get(call_id)
        if matched is None:
            continue
        subagent, description = matched
        entries = transcripts.setdefault(subagent, [])
        if description:
            entries.append(f"task: {description}")
        entries.append(_message_texts(getattr(message, "content", "")))
    return transcripts


__all__ = [
    "CHAT_TAB",
    "FEED_MAX",
    "INPUT_HISTORY_MAX",
    "ORCHESTRATOR",
    "REPLIES_MAX",
    "RIGHT_TAB_IDS",
    "TAB_IDS",
    "THREAD_REFRESH",
    "TOOLTIP_DESCRIPTION_MAX",
    "WIDE_MIN_HEIGHT",
    "WIDE_MIN_WIDTH",
    "AgentChip",
    "AgentStatus",
    "ApprovalChoice",
    "ApprovalItem",
    "DelegationItem",
    "InputHistory",
    "LayoutMode",
    "MessageInfo",
    "SessionSummary",
    "SessionView",
    "TabState",
    "ThreadInfo",
    "TodoItem",
    "ToolCallInfo",
    "TuiState",
    "UiSubscription",
    "agent_status",
    "chip_tooltip",
    "delegation_transcripts",
    "layout_mode_for",
    "orchestrator_reply",
    "orchestrator_todos",
]
