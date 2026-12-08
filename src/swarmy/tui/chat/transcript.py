"""The chat transcript: the inspected agent's **full context window** (arch §10.1/§10.2).

The transcript is a projection of one checkpointed thread — the orchestrator's
(:meth:`SessionView.thread_messages`) or a delegation's
(:meth:`SessionView.subagent_messages`) — into :class:`ChatEntry` rows, rendered
as one widget per entry inside a :class:`Transcript` scroll container:

* ``operator`` / ``ai`` — markdown for the text, §6.8 untrusted spans shown
  verbatim on a red background (never parsed as markup: target content is
  data, arch §6.8);
* ``tool`` — one collapsed line ``▸ http_get url=… ✓ 200 113ms``; Enter/click
  expands to the arguments and the (budgeted) result, a second level shows
  everything; ``task`` calls read ``task → crawler #1: «…» ✓ 2m14s`` and Enter
  switches the agent chip to that subagent;
* ``reasoning`` — collapsed ``⚪ reasoning · 1.2k``;
* ``nudge`` — yellow: ``orchestrator ▸ nudge → crawler #1`` in the orchestrator
  thread, ``[operator nudge] …`` inside the subagent's;
* ``system`` — red (platform errors/notifications).

Operator messages are journaled the moment they are sent but enter the thread
only with the next step: the ones the feed carries and the thread does not
(yet) are appended as pending ``operator`` entries, so the operator's own
words are on screen immediately.

Rendering is **incremental** (:meth:`Transcript.render`): the mounted widgets
are reconciled against the new projection by the longest unchanged prefix —
new entries are appended, unchanged ones keep their widgets (and their
expansion state); only the tail window (:data:`TAIL_WINDOW`) lives in the DOM,
with an ``older messages omitted`` line standing for the rest. The container
is anchored to the bottom (Textual's sticky scroll): it follows new entries
until the operator scrolls up, and then shows a ``new messages ↓`` indicator.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, ClassVar, Final, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict
from rich.markdown import Markdown as RichMarkdown
from rich.text import Text
from textual import events, on
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.widgets import Collapsible, Static

from swarmy.events.models import OperatorMessagePayload, TaskCompletedPayload, TaskRequestedPayload
from swarmy.tui.theme import CRITICAL, GOOD

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from textual.app import ComposeResult
    from textual.widget import Widget

    from swarmy.events.models import EventEnvelope
    from swarmy.tui.state import MessageInfo, ThreadInfo

#: Entries kept in the DOM: the tail window of the projection (arch §10.1).
TAIL_WINDOW: Final[int] = 200

#: Characters of a tool result shown on the first expansion level.
RESULT_BUDGET: Final[int] = 2000

#: Longest ``key=value`` headline argument on a collapsed tool line.
KEY_ARG_MAX: Final[int] = 60

#: Bytes of an ``http_*`` JSON result scanned for the ``status`` field (the
#: platform tools emit it first; the body behind it is never parsed here).
_STATUS_SCAN_BYTES: Final[int] = 4096

#: Prefix of a nudge injected into a subagent's context (``core.nudges.
#: NUDGE_PREFIX``; the TUI may not import ``swarmy.core`` beyond the facade's
#: subject, arch §2.5 — pinned by a test against the platform constant).
NUDGE_PREFIX: Final[str] = "[operator nudge]"

#: The orchestrator-side nudge notice (``Session.nudge_subagent`` →
#: ``runtime.enqueue_notification``): ``Operator nudged crawler #1: <text>``.
_NUDGE_NOTICE: Final[re.Pattern[str]] = re.compile(
    r"^Operator nudged (?P<label>[^:\n]+): ?(?P<body>.*)", re.S
)

#: Every built-in policy notification template starts with this (arch §9.3);
#: such HumanMessages are platform notes, not operator text.
_PLATFORM_NOTICE_PREFIX: Final[str] = "Event: "

#: Argument names that make the best headline on a collapsed tool line, in
#: preference order; the first present wins, else the first key.
_KEY_ARG_PREFERENCE: Final[tuple[str, ...]] = (
    "url",
    "path",
    "query",
    "pattern",
    "subagent_type",
    "description",
    "tool",
    "name",
    "command",
    "correlation_id",
)

ChatRole: TypeAlias = Literal["operator", "ai", "tool", "reasoning", "nudge", "system"]
ToolStatus: TypeAlias = Literal["running", "ok", "error"]

_STATUS_GLYPH: Final[dict[str, str]] = {"running": "…", "ok": "✓", "error": "✕"}
_STATUS_STYLE: Final[dict[str, str]] = {
    "running": "dim",
    "ok": GOOD,
    "error": f"bold {CRITICAL}",
}

#: A §6.8 projection callable: masked text → ``(rendered, untrusted)`` segments.
DisplayParts: TypeAlias = "Callable[[str], list[tuple[Text, bool]]]"


# ---------------------------------------------------------------------------
# Projection models
# ---------------------------------------------------------------------------


class ToolCallView(BaseModel):
    """One tool call as the transcript shows it (the collapsed line + details)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    args: str = "{}"  # the full arguments as JSON text (masked at render)
    key_arg: str = ""  # ``url=https://…`` — the headline argument
    status: ToolStatus = "running"
    duration: str = ""  # ``113ms`` / ``2m14s``; ``""`` when unknown
    http_status: str = ""  # ``200`` parsed from the result, when obvious
    subagent: str = ""  # ``task`` calls: the delegated subagent name
    label: str = ""  # ``task`` calls: ``crawler #1`` when the ledger knows it

    @property
    def is_task(self) -> bool:
        """Whether this is the L0 ``task`` delegation call."""
        return self.name == "task"


class ChatEntry(BaseModel):
    """One transcript row (the display projection of one thread message part).

    ``seq`` is the entry's absolute position in the projection — the stable
    key the incremental renderer reconciles widgets by. ``call``/``result``
    belong to ``tool`` rows, ``target`` to ``nudge`` rows (the delegation
    label), ``usage`` to ``ai`` rows (the model call's token counts).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: ChatRole
    text: str = ""
    seq: int = 0
    call: ToolCallView | None = None
    result: str = ""
    target: str = ""
    usage: str = ""


# ---------------------------------------------------------------------------
# Projection helpers
# ---------------------------------------------------------------------------


def size_label(length: int) -> str:
    """``1.2k`` / ``840`` — a compact character count for collapsed titles."""
    if length < 1000:
        return str(length)
    return f"{length / 1000:.1f}k".replace(".0k", "k")


def format_duration(seconds: float) -> str:
    """``113ms`` / ``5.3s`` / ``2m14s`` of a non-negative duration."""
    if seconds < 1:
        return f"{max(0, round(seconds * 1000))}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m{rest:02d}s"


def key_arg(args: str, tool_name: str = "") -> str:
    """The headline ``key=value`` of one tool call's JSON arguments.

    The first preferred key present wins (``url`` for HTTP tools, the
    subagent/description for ``task``); otherwise the first key. Long values
    are cut to :data:`KEY_ARG_MAX` characters; unparsable arguments show
    nothing.

    A synchronized burst (``http_race``) gets its own headline (issue 33 of
    the race review): the group size, the target host, the methods and the
    configured delays — the facts an operator needs before approving a
    verify-class burst of up to 30 concurrent requests — instead of an
    arbitrary single argument (``evidence=True``) hiding the targets.
    """
    try:
        parsed = json.loads(args)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    if tool_name == "http_race" and isinstance(parsed.get("requests"), list):
        return _race_headline(parsed)
    name = next((key for key in _KEY_ARG_PREFERENCE if key in parsed), None)
    if name is None:
        name = min(parsed) if parsed else ""
    if not name:
        return ""
    value = parsed[name]
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if len(text) > KEY_ARG_MAX:
        text = text[: KEY_ARG_MAX - 1] + "…"
    return f"{name}={text}"


def _race_headline(parsed: dict[str, object]) -> str:
    """``n=6 · host · GET+POST · delays 0/200ms`` for one ``http_race`` call."""
    raw_requests = parsed.get("requests")
    requests: list[object] = raw_requests if isinstance(raw_requests, list) else []
    elements = [item for item in requests if isinstance(item, dict)]
    host = ""
    for item in elements:
        url = item.get("url")
        if isinstance(url, str):
            rest = url.split("://", 1)[-1]
            host = rest.split("/", 1)[0]
            break
    methods: list[str] = []
    for item in elements:
        method = item.get("method")
        if isinstance(method, str) and method not in methods:
            methods.append(method)
    parts = [f"n={len(requests)}"]
    if host:
        parts.append(host)
    if methods:
        parts.append("+".join(methods))
    delays = parsed.get("per_request_delay_ms")
    if isinstance(delays, list) and delays and any(
        isinstance(delay, int) and delay > 0 for delay in delays
    ):
        numeric = [delay if isinstance(delay, int) else 0 for delay in delays]
        parts.append(f"delays {min(numeric)}/{max(numeric)}ms")
    text = " · ".join(parts)
    if len(text) > KEY_ARG_MAX:
        text = text[: KEY_ARG_MAX - 1] + "…"
    return text


def http_status(result: str, tool_name: str) -> str:
    """The HTTP status code of an ``http_*`` result, when it is obvious.

    Only ``http_*`` tools are read: a ``200`` at the head of some other
    tool's prose is not a status. The platform HTTP tools return their
    outcome as a JSON object whose ``status`` is an integer (arch §6.3); its
    head is scanned with a pattern rather than parsed — the result is
    re-projected on every repaint and bodies reach hundreds of KB. A
    plain-text ``HTTP/1.1 200 OK`` or bare ``200`` head is read too.
    Anything else yields ``""`` — no guesswork on model prose.

    ``http_race`` is excluded (issue 33): its first ``status`` belongs to
    ``requests[0]`` of up to 30 elements, and one element's code presented
    as the burst outcome misleads exactly the approval the surface is
    supposed to evidence — the burst's headline carries the group summary
    instead.
    """
    if tool_name != "http_race" and tool_name.startswith("http_"):
        if result.startswith("{"):
            match = re.search(r'"status"\s*:\s*(\d{3})\b', result[:_STATUS_SCAN_BYTES])
            return match.group(1) if match else ""
        match = re.match(r"^\s*(?:HTTP/[\d.]+ )?(\d{3})\b", result)
        return match.group(1) if match else ""
    return ""


def delegation_views(
    threads: Sequence[ThreadInfo], feed: Sequence[EventEnvelope]
) -> tuple[dict[str, str], dict[str, str]]:
    """``(tool_call_id → label, tool_call_id → duration)`` of ``task`` calls.

    Labels come from the delegation ledger projection (``crawler #1``);
    durations from the journal's ``TaskRequested``/``TaskCompleted`` pairs,
    so a finished delegation shows its real running time even after a
    restart (when the UI never observed it live).
    """
    labels = {thread.tool_call_id: thread.label for thread in threads if thread.tool_call_id}
    requested: dict[str, datetime] = {}
    finished: dict[str, datetime] = {}
    for envelope in feed:
        payload = envelope.payload
        if isinstance(payload, TaskRequestedPayload):
            requested[payload.correlation_id] = envelope.ts
        elif isinstance(payload, TaskCompletedPayload):
            finished[payload.correlation_id] = envelope.ts
    durations: dict[str, str] = {}
    for thread in threads:
        call_id = thread.tool_call_id
        start, end = requested.get(thread.correlation_id), finished.get(thread.correlation_id)
        if not call_id or start is None or end is None:
            continue
        durations[call_id] = format_duration((end - start).total_seconds())
    return labels, durations


def operator_texts(feed: Sequence[EventEnvelope]) -> list[str]:
    """The operator chat texts of the feed (journaled ``OperatorMessage`` digests)."""
    return [
        payload.text_digest
        for envelope in feed
        if isinstance(envelope.payload, OperatorMessagePayload)
        for payload in (envelope.payload,)
    ]


# ---------------------------------------------------------------------------
# The projection
# ---------------------------------------------------------------------------


class ThreadProjector:
    """Projects one checkpointed thread into :class:`ChatEntry` rows.

    Stateless for the thread itself; the only memory is the live-observed
    start time of running tool calls (``running_since``), which gives a
    call its ``duration`` when its result arrives in a later projection
    (the checkpoint carries no timing of its own).
    """

    __slots__ = ("_running_since",)

    def __init__(self) -> None:
        """Start with no observed running calls."""
        self._running_since: dict[str, float] = {}

    def __call__(
        self,
        messages: Sequence[MessageInfo],
        *,
        operator_feed: Sequence[str] = (),
        system_errors: Sequence[str] = (),
        task_labels: Mapping[str, str] | None = None,
        task_durations: Mapping[str, str] | None = None,
        now: float = 0.0,
    ) -> list[ChatEntry]:
        """Project ``messages`` (model order) plus the pending/errors into entries.

        Args:
            messages: the thread's messages (``SessionView.thread_messages`` /
                ``subagent_messages``).
            operator_feed: every journaled operator text in order; those the
                thread does not carry yet are appended as pending entries.
            system_errors: UI/system error lines, appended as red rows.
            task_labels: ``tool_call_id → crawler #1`` of ``task`` calls.
            task_durations: ``tool_call_id → 2m14s`` from the journal.
            now: the monotonic clock the running-call timer reads.
        """
        labels = task_labels or {}
        durations = task_durations or {}
        entries: list[ChatEntry] = []
        tool_index: dict[str, int] = {}
        # Journaled operator texts in feed order, each consumed by the thread
        # message that carries it; the unconsumed ones stay pending.
        consumed = [False] * len(operator_feed)

        for message in messages:
            if message.type == "human":
                entry = self._human_entry(message, operator_feed, consumed)
                if entry is not None:
                    entries.append(entry)
            elif message.type == "ai":
                if message.reasoning.strip():
                    entries.append(ChatEntry(role="reasoning", text=message.reasoning))
                if message.content.strip():
                    entries.append(ChatEntry(role="ai", text=message.content, usage=message.usage))
                for call in message.tool_calls:
                    view = ToolCallView(
                        id=call.id,
                        name=call.name,
                        args=call.args,
                        key_arg=key_arg(call.args, call.name),
                        status="running",
                        duration=durations.get(call.id, ""),
                        label=labels.get(call.id, ""),
                        subagent=_task_subagent(call.args, call.name),
                    )
                    tool_index[call.id] = len(entries)
                    self._running_since.setdefault(call.id, now)
                    entries.append(ChatEntry(role="tool", call=view))
            elif message.type == "tool":
                self._attach_result(entries, tool_index, message, durations, now)

        for text in _remaining(operator_feed, consumed):
            entries.append(ChatEntry(role="operator", text=text))
        for error in system_errors:
            entries.append(ChatEntry(role="system", text=error))
        self._prune(entries)
        return [entry.model_copy(update={"seq": index}) for index, entry in enumerate(entries)]

    # ---- message kinds ----

    def _human_entry(
        self, message: MessageInfo, operator_feed: Sequence[str], consumed: list[bool]
    ) -> ChatEntry | None:
        """Classify one human message: nudge, operator text or platform note.

        An operator text is the first unconsumed journal row with the same
        text (duplicates count separately, in feed order).
        """
        text = message.content.strip()
        if not text:
            return None
        if text.startswith(NUDGE_PREFIX):
            # The renderer paints the platform prefix itself; the row keeps the text.
            return ChatEntry(role="nudge", text=text[len(NUDGE_PREFIX) :].strip())
        notice = _NUDGE_NOTICE.match(text)
        if notice is not None:
            return ChatEntry(
                role="nudge",
                text=notice.group("body").strip(),
                target=notice.group("label").strip(),
            )
        if _consume(operator_feed, consumed, text):
            return ChatEntry(role="operator", text=text)
        if text.startswith(_PLATFORM_NOTICE_PREFIX):
            return ChatEntry(role="system", text=text)
        # A journaled operator message whose envelope left the bounded feed
        # window is still operator text: everything not injected by the
        # platform is the operator's own stream (D25).
        return ChatEntry(role="operator", text=text)

    def _attach_result(
        self,
        entries: list[ChatEntry],
        tool_index: dict[str, int],
        message: MessageInfo,
        durations: Mapping[str, str],
        now: float,
    ) -> None:
        """Bind one tool result to its call (by call id) and resolve status/duration."""
        call_id = message.tool_call_id
        status: ToolStatus = "error" if message.status == "error" else "ok"
        duration = durations.get(call_id, "")
        started = self._running_since.pop(call_id, None)
        if not duration and started is not None:
            duration = format_duration(now - started)
        index = tool_index.get(call_id)
        if index is None:
            # An orphan result (its call scrolled out of the thread history):
            # still shown, as a completed call without arguments.
            view = ToolCallView(
                id=call_id,
                name=message.name,
                status=status,
                duration=duration,
                http_status=http_status(message.content, message.name),
            )
            entries.append(ChatEntry(role="tool", call=view, result=message.content))
            return
        entry = entries[index]
        assert entry.call is not None  # tool rows always carry a call
        entries[index] = entry.model_copy(
            update={
                "call": entry.call.model_copy(
                    update={
                        "status": status,
                        "duration": duration,
                        "http_status": http_status(message.content, entry.call.name),
                    }
                ),
                "result": message.content,
            }
        )

    def _prune(self, entries: list[ChatEntry]) -> None:
        """Forget observed start times of calls that left the projection."""
        live = {entry.call.id for entry in entries if entry.call is not None}
        for call_id in [call_id for call_id in self._running_since if call_id not in live]:
            del self._running_since[call_id]


def _consume(feed: Sequence[str], consumed: list[bool], text: str) -> bool:
    """Mark the first unconsumed feed row carrying ``text``; ``False`` when none does."""
    for index, candidate in enumerate(feed):
        if not consumed[index] and candidate.strip() == text:
            consumed[index] = True
            return True
    return False


def _remaining(feed: Sequence[str], consumed: list[bool]) -> list[str]:
    """The journaled operator texts the thread did not carry (pending), in feed order."""
    return [text for text, used in zip(feed, consumed, strict=True) if not used]


def _task_subagent(args: str, name: str) -> str:
    """The ``subagent_type`` of a ``task`` call (``""`` for other tools)."""
    if name != "task":
        return ""
    try:
        parsed = json.loads(args)
    except ValueError:
        return ""
    subagent = parsed.get("subagent_type") if isinstance(parsed, dict) else None
    return subagent if isinstance(subagent, str) else ""


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------


class InspectAgentRequested(Message):
    """The operator asked to inspect a subagent from its ``task`` entry (Enter)."""

    def __init__(self, agent: str, tool_call_id: str = "") -> None:
        """Name the subagent type and the ``task()`` call that ran the delegation.

        ``tool_call_id`` (``""`` when the row has none) lets the app resolve
        the exact delegation among several of that type (``crawler #2``).
        """
        self.agent = agent
        self.tool_call_id = tool_call_id
        super().__init__()


class ChatEntryView(Vertical):
    """One transcript entry: a role header plus body blocks (markdown / red spans)."""

    DEFAULT_CSS = """
    ChatEntryView {
        width: 1fr;
        height: auto;
        padding: 0 1;
    }
    ChatEntryView .chat-header {
        color: $title;
        text-style: bold;
    }
    ChatEntryView.-operator .chat-header {
        color: $accent;
    }
    ChatEntryView.-nudge {
        color: $warning;
    }
    ChatEntryView.-nudge .chat-header {
        color: $warning;
    }
    ChatEntryView.-system {
        color: $error;
    }
    ChatEntryView.-system .chat-header {
        color: $error;
    }
    ChatEntryView .chat-dim {
        color: $text-muted;
    }
    ChatEntryView .chat-usage {
        color: $text-muted;
    }
    ChatEntryView .chat-show-all {
        color: $accent;
        text-style: italic;
    }
    ChatEntryView.-current {
        background: $panel-lighten-1;
    }
    """

    def __init__(self, entry: ChatEntry, parts: DisplayParts, agent: str = "") -> None:
        """Build the entry's widgets from ``entry``; ``parts`` is the §6.8 projection.

        ``agent`` names the inspected agent on ``ai`` rows (``orchestrator ▸``).
        """
        super().__init__(classes=f"chat-entry -{entry.role}")
        self.entry = entry
        self._parts = parts
        self._agent = agent
        self._collapsible: Collapsible | None = None
        self._budgeted: Static | None = None
        self._full: Static | None = None
        self._toggle: Static | None = None
        self._stage = 0  # tool entries: 0 collapsed, 1 budgeted result, 2 full result

    def compose(self) -> ComposeResult:
        """The role-specific blocks of the entry."""
        entry = self.entry
        if entry.role == "tool" and entry.call is not None:
            # ``title`` is typed ``str`` by Textual but rendered through
            # ``Content.from_text``, which takes a Rich ``Text`` unparsed — the
            # only way a collapsible title stays literal (see ``_tool_title``).
            self._collapsible = Collapsible(
                *self._tool_blocks(entry.call, entry.result),
                title=_tool_title(entry.call, self._parts),  # ty: ignore[invalid-argument-type]
                collapsed=True,
                collapsed_symbol="▸",
                expanded_symbol="▾",
            )
            yield self._collapsible
            return
        if entry.role == "reasoning":
            self._collapsible = Collapsible(
                Static(_join(self._parts(entry.text)), classes="chat-dim", markup=False),
                title=f"⚪ reasoning · {size_label(len(entry.text))}",
                collapsed=True,
                collapsed_symbol="▸",
                expanded_symbol="▾",
            )
            yield self._collapsible
            return
        yield from self._text_blocks(entry)

    def _text_blocks(self, entry: ChatEntry) -> list[Widget]:
        """Header + body for operator/ai/nudge/system rows.

        The header is literal text (``markup=False``): it interpolates the
        inspected agent's name and the nudge target — both derived from the
        orchestrator's ``task(subagent_type=…)`` — and the row colours come
        from the entry's CSS classes, not from markup.
        """
        blocks: list[Widget] = [
            Static(_header(entry, self._agent), classes="chat-header", markup=False)
        ]
        if entry.role == "nudge" and not entry.target:
            # Inside the subagent: the platform prefix is the operator's cue.
            blocks.append(Static(_join(self._parts(NUDGE_PREFIX + " " + entry.text)), markup=False))
        else:
            blocks.extend(_markdown_blocks(entry.text, self._parts))
        if entry.usage:
            blocks.append(Static(f"tokens {entry.usage}", classes="chat-usage", markup=False))
        return blocks

    def _tool_blocks(self, call: ToolCallView, result: str) -> list[Widget]:
        """Arguments, the budgeted result and the ``show all`` second level."""
        blocks: list[Widget] = [
            Static("args", classes="chat-dim", markup=False),
            Static(_join(self._parts(call.args)), markup=False),
        ]
        if result:
            blocks.append(Static("result", classes="chat-dim", markup=False))
            self._budgeted = Static(
                _join(self._parts(result[:RESULT_BUDGET])), markup=False, classes="chat-budgeted"
            )
            blocks.append(self._budgeted)
            if len(result) > RESULT_BUDGET:
                self._full = Static(_join(self._parts(result)), markup=False, classes="chat-full")
                self._toggle = Static(
                    f"▸ show all ({size_label(len(result))} chars)",
                    classes="chat-show-all",
                    markup=True,
                )
                self._full.display = False
                blocks += [self._toggle, self._full]
        return blocks

    # ---- interaction ----

    @on(events.Click, ".chat-show-all")
    def _show_all_clicked(self, event: events.Click) -> None:
        """The ``show all`` / ``show less`` line toggles the second expansion level."""
        event.stop()
        self.set_stage(1 if self._stage >= 2 else 2)

    def activate(self) -> None:
        """Enter on the cursor: task rows switch the chip, collapsibles cycle."""
        entry = self.entry
        if entry.role == "tool" and entry.call is not None:
            if entry.call.is_task and entry.call.subagent:
                self.post_message(InspectAgentRequested(entry.call.subagent, entry.call.id))
                return
            if self._stage == 0:
                self.set_stage(1)
            elif self._toggle is not None:
                self.set_stage(2 if self._stage == 1 else 0)
            else:
                self.set_stage(0)
            return
        if entry.role == "reasoning" and self._collapsible is not None:
            self._collapsible.collapsed = not self._collapsible.collapsed

    def set_stage(self, stage: int) -> None:
        """Set a tool row's expansion stage (0 collapsed / 1 budgeted / 2 full)."""
        if self._collapsible is None:
            return
        self._stage = stage
        self._collapsible.collapsed = stage == 0
        if self._full is not None:
            self._full.display = stage == 2
        if self._budgeted is not None:
            self._budgeted.display = stage != 2
        if self._toggle is not None:
            self._toggle.display = stage != 0
            if stage != 0:
                self._toggle.update(
                    f"▾ {'show less' if stage == 2 else 'show all'} "
                    f"({size_label(len(self.entry.result))} chars)"
                )


def _header(entry: ChatEntry, agent: str = "") -> str:
    """The literal role header of a non-tool row (the agent's name on ``ai``; ``markup=False``)."""
    if entry.role == "nudge":
        return f"{agent or 'orchestrator'} ▸ nudge → {entry.target}" if entry.target else "nudge ▸"
    if entry.role == "ai":
        return f"{agent or 'ai'} ▸"
    return f"{entry.role} ▸"


def _tool_title(call: ToolCallView, parts: DisplayParts) -> Text:
    """The collapsed one-liner of a tool call, as a Rich ``Text`` — never markup.

    Every tool- or model-derived fragment (the tool name, the headline
    argument, the ``task`` description, the delegation label) goes through the
    §6.8 ``parts`` projection — masked, markers rendered — and is appended as
    **literal** text: Textual parses a ``str`` collapsible title as console
    markup, so a ``[/]`` inside a scraped regex or a ``[red]`` quoted from a
    page would either raise ``MarkupError`` (the console dies) or restyle the
    status glyph (arch §6.8: target content is data). Only the status glyph
    and the duration carry styles, and only the ones set here.
    """
    title = Text()
    if call.is_task:
        title.append("task → ")
        title.append_text(_join(parts(call.label or call.subagent or "?")))
        description = _task_description(call.args)
        if description:
            title.append(": «")
            title.append_text(_join(parts(description)))
            title.append("»")
    else:
        title.append_text(_join(parts(call.name)))
        if call.key_arg:
            title.append(" ")
            title.append_text(_join(parts(call.key_arg)))
    style = _STATUS_STYLE[call.status]
    title.append(" ")
    title.append(_STATUS_GLYPH[call.status], style=style)
    if call.http_status:
        title.append(" ")
        title.append(call.http_status, style=style)
    if call.duration:
        title.append(" ")
        title.append(call.duration, style="dim")
    return title


def _task_description(args: str) -> str:
    """The ``description`` argument of a ``task`` call, cut for the one-liner."""
    try:
        parsed = json.loads(args)
    except ValueError:
        return ""
    description = parsed.get("description") if isinstance(parsed, dict) else None
    if not isinstance(description, str):
        return ""
    return description if len(description) <= 80 else description[:79] + "…"


def _join(parts: list[tuple[Text, bool]]) -> Text:
    """One ``Text`` out of §6.8 segments (the untrusted ones keep their red background)."""
    joined = Text()
    for rendered, _untrusted in parts:
        joined.append_text(rendered)
    return joined


def _markdown_blocks(text: str, parts: DisplayParts) -> list[Widget]:
    """Body blocks of one text: markdown for trusted segments, red Statics for untrusted."""
    blocks: list[Widget] = []
    for rendered, untrusted in parts(text):
        if untrusted:
            # The red background rides on the Rich style (render.py), not CSS:
            # the class is the styling/testing hook for the §6.8 spans.
            blocks.append(Static(rendered, classes="chat-untrusted", markup=False))
        elif rendered.plain.strip():
            # ``<`` is escaped so a literal ``<masked:name>`` placeholder (or
            # any angle-bracketed text) survives the markdown parser, which
            # would otherwise read it as inline HTML and drop it.
            blocks.append(
                Static(RichMarkdown(rendered.plain.replace("<", "&lt;")), classes="chat-markdown")
            )
    return blocks


class Transcript(VerticalScroll):
    """The transcript column: a tail window of entry widgets, sticky at the bottom.

    Keys while focused: ``up``/``down`` move the entry cursor (the view follows),
    ``enter`` activates the current entry (expand a tool/reasoning row, switch
    the agent chip from a ``task`` row); ``pageup``/``pagedown``/``home``/``end``
    keep their scroll meaning. New entries follow the bottom while the
    operator has not scrolled up (Textual anchoring); otherwise a
    ``new messages ↓`` line appears until they return to the end.
    """

    BINDINGS: ClassVar[list] = [
        Binding("up", "cursor_up", "Previous entry", show=False),
        Binding("down", "cursor_down", "Next entry", show=False),
        Binding("enter", "activate", "Expand / inspect", show=False),
    ]

    DEFAULT_CSS = """
    Transcript {
        height: 1fr;
    }
    Transcript #chat-notice {
        height: auto;
        padding: 0 1;
        color: $text-muted;
    }
    Transcript #chat-notice.-hidden {
        display: none;
    }
    Transcript #chat-new {
        dock: bottom;
        height: 1;
        padding: 0 1;
        background: $panel-lighten-2;
        color: $warning;
        text-style: bold;
        display: none;
    }
    Transcript #chat-new.-show {
        display: block;
    }
    """

    def __init__(
        self, *, empty_hint: str = "", window: int = TAIL_WINDOW, id: str | None = None
    ) -> None:
        """Create an empty transcript; ``empty_hint`` shows while there are no entries."""
        super().__init__(id=id)
        self.empty_hint = empty_hint
        self.window = window
        self._shown: list[ChatEntryView] = []
        self._cursor_seq: int | None = None
        self._parts: DisplayParts = _plain_parts
        # Sticky bottom: ``_sticky`` says new entries are followed; while
        # ``_relayouting`` is set, scroll changes come from the layout (a mount
        # or a resize), not from the operator, and must not unpin.
        self._sticky = True
        self._relayouting = False
        self.agent = ""  # the inspected agent's name (``orchestrator``/subagent)

    def compose(self) -> ComposeResult:
        """The omitted/hint line (first in flow) and the docked new-messages indicator."""
        yield Static("", id="chat-notice", classes="-hidden", markup=False)
        yield Static("new messages ↓", id="chat-new", markup=False)

    def on_mount(self) -> None:
        """Open pinned to the bottom (sticky until the operator scrolls up), hint shown."""
        self._render_notice(0, ())
        self.call_after_refresh(self._after_render, True)

    def on_resize(self, event: events.Resize) -> None:
        """A resize re-lays the window out: keep following the end if we were."""
        del event
        self._relayouting = True
        self.call_after_refresh(self._after_render, self._sticky)

    def _after_render(self, pinned: bool) -> None:
        """After the layout settled: follow the end when pinned, then watch again."""
        self._relayouting = False
        if pinned:
            self._sticky = True
            self.scroll_end(animate=False, immediate=True)
            self._set_indicator(False)

    # ---- projection → widgets ----

    @property
    def entries(self) -> list[ChatEntry]:
        """The entries currently in the DOM (the tail window), oldest first."""
        return [view.entry for view in self._shown]

    @property
    def entry_widgets(self) -> list[ChatEntryView]:
        """The mounted entry widgets, oldest first."""
        return list(self._shown)

    def render_entries(
        self, entries: Sequence[ChatEntry], parts: DisplayParts | None = None
    ) -> None:
        """Reconcile the DOM with ``entries``: append the new, keep the unchanged.

        Widgets are keyed by ``seq``: entries that fell out of the tail
        window are dropped from the front, the longest run of unchanged
        entries (same ``seq``, same value) keeps its widgets, and only the
        suffix after it is re-mounted — a pure append mounts exactly the new
        entries, a status change re-mounts from that row on. Only the last
        :attr:`window` entries live in the DOM; the notice line stands for
        everything older.
        """
        if parts is not None:
            self._parts = parts
        total = len(entries)
        window = list(entries[-self.window :]) if total > self.window else list(entries)
        self._render_notice(total - len(window), window)
        pinned = self._sticky
        self._relayouting = True
        appended = bool(window) and (not self._shown or window[-1].seq > self._shown[-1].entry.seq)
        # A cursor parked on the newest row follows the newest row (the operator
        # has not navigated yet); one parked elsewhere stays where they put it.
        followed = self._cursor_seq == self._shown[-1].entry.seq if self._shown else True
        self._drop_before(window[0].seq if window else 0)
        keep = 0
        while (
            keep < len(self._shown)
            and keep < len(window)
            and self._shown[keep].entry == window[keep]
        ):
            keep += 1
        for view in self._shown[keep:]:
            view.remove()
        del self._shown[keep:]
        fresh = [ChatEntryView(entry, self._parts, self.agent) for entry in window[keep:]]
        if fresh:
            self.mount(*fresh)
        self._shown.extend(fresh)
        self._restore_cursor(follow_newest=followed and appended)
        if appended and not pinned:
            self._set_indicator(True)
        self.call_after_refresh(self._after_render, pinned)

    def _drop_before(self, first_seq: int) -> None:
        """Remove the mounted entries older than the window's first ``seq``."""
        drop = 0
        while drop < len(self._shown) and self._shown[drop].entry.seq < first_seq:
            drop += 1
        for view in self._shown[:drop]:
            view.remove()
        del self._shown[:drop]

    def clear(self) -> None:
        """Drop every entry (the inspected agent changed)."""
        for view in self._shown:
            view.remove()
        self._shown = []
        self._cursor_seq = None
        self._set_indicator(False)

    def _render_notice(self, omitted: int, window: Sequence[ChatEntry]) -> None:
        """The first-flow line: the omitted count, or the empty hint, or nothing."""
        notice = self.query_one("#chat-notice", Static)
        if omitted > 0:
            notice.update(f"… {omitted} older messages omitted")
            notice.remove_class("-hidden")
        elif not window and self.empty_hint:
            notice.update(self.empty_hint)
            notice.remove_class("-hidden")
        else:
            notice.add_class("-hidden")

    # ---- cursor / keys ----

    @property
    def cursor_seq(self) -> int | None:
        """The ``seq`` of the current entry (``None`` when the transcript is empty)."""
        return self._cursor_seq

    def set_cursor(self, seq: int | None) -> None:
        """Move the entry cursor onto ``seq`` (``None`` clears it); classes only."""
        self._cursor_seq = seq
        for view in self._shown:
            (view.add_class if view.entry.seq == seq else view.remove_class)("-current")

    def _restore_cursor(self, *, follow_newest: bool = False) -> None:
        """Keep the cursor valid after a reconcile: the last entry when it left the window."""
        seqs = [view.entry.seq for view in self._shown]
        if not seqs:
            self._cursor_seq = None
            return
        if self._cursor_seq not in seqs or follow_newest:
            self.set_cursor(seqs[-1])

    def action_cursor_up(self) -> None:
        """``up``: the previous entry (the view follows; the bottom anchor releases)."""
        self._move_cursor(-1)

    def action_cursor_down(self) -> None:
        """``down``: the next entry; the last one re-anchors the bottom."""
        self._move_cursor(1)

    def _move_cursor(self, step: int) -> None:
        if not self._shown:
            return
        seqs = [view.entry.seq for view in self._shown]
        current = seqs.index(self._cursor_seq) if self._cursor_seq in seqs else len(seqs) - 1
        index = max(0, min(len(seqs) - 1, current + step))
        self.set_cursor(seqs[index])
        if index == len(seqs) - 1:
            self._sticky = True
            self.scroll_end(animate=False, immediate=True)
        else:
            self._shown[index].scroll_visible(animate=False)

    def action_activate(self) -> None:
        """``enter``: activate the current entry."""
        for view in self._shown:
            if view.entry.seq == self._cursor_seq:
                view.activate()
                return

    @on(events.Click, ".chat-entry")
    def _entry_clicked(self, event: events.Click) -> None:
        """A click on an entry moves the cursor onto it (the click keeps bubbling)."""
        if event.widget is None:  # pragma: no cover - clicks always carry their widget
            return
        for node in event.widget.ancestors_with_self:
            if isinstance(node, ChatEntryView):
                self.set_cursor(node.entry.seq)
                return

    @on(events.Click, "#chat-new")
    def _new_messages_clicked(self, event: events.Click) -> None:
        """Click on ``new messages ↓``: back to the end, sticky again."""
        event.stop()
        self._sticky = True
        self.scroll_end(animate=False, immediate=True)
        self._set_indicator(False)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        """The operator's scroll position decides the stickiness (and the base bookkeeping).

        A scroll that lands at the end (``>=``: an under-filled window is at
        its end too) pins the view again; one that leaves it unpins — except
        while ``_relayouting``, when the position changed because content was
        mounted or the terminal resized, not because the operator moved.
        """
        super().watch_scroll_y(old_value, new_value)
        if self._relayouting:
            return
        at_end = self._at_end()
        self._sticky = at_end
        if at_end:
            self._set_indicator(False)

    def _at_end(self) -> bool:
        """Whether the view sits at (or below) the end of the content."""
        return self.scroll_y >= self.max_scroll_y

    def _set_indicator(self, shown: bool) -> None:
        """Show or hide ``new messages ↓`` (a no-op before the compose)."""
        try:
            indicator = self.query_one("#chat-new", Static)
        except NoMatches:  # pragma: no cover - the watcher before compose
            return
        (indicator.add_class if shown else indicator.remove_class)("-show")


def _plain_parts(text: str) -> list[tuple[Text, bool]]:
    """A §6.8 projection stand-in without a session: the text verbatim, trusted."""
    return [(Text(text), False)] if text else []


__all__ = [
    "RESULT_BUDGET",
    "TAIL_WINDOW",
    "ChatEntry",
    "ChatEntryView",
    "ChatRole",
    "DisplayParts",
    "InspectAgentRequested",
    "ThreadProjector",
    "ToolCallView",
    "Transcript",
    "delegation_views",
    "format_duration",
    "http_status",
    "key_arg",
    "operator_texts",
    "size_label",
]
