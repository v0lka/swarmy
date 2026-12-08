"""t631 — the chat transcript: the inspected agent's full context window.

Projection tests pin the duck-typed L0 mapping (human → operator, AI tool
calls → tool rows bound to their results by call id, reasoning blocks,
nudges, pending operator messages); harness tests pin the rendered widget
contract (collapsed by default, Enter/click expansion, incremental render of
a 1000-message thread, sticky scroll with the new-messages indicator, the
cursor, ``task`` rows switching the agent chip, §6.8 masking).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from tests.helpers.fake_models import final_reply, task_call, tool_reply
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import (
    make_session,
    static_text,
    transcript_widget_text,
)
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Collapsible, Static

from swarmy.core.config import SecretsConfig
from swarmy.events.models import (
    EventEnvelope,
    EventSource,
    TaskCompletedPayload,
    TaskRequestedPayload,
)
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import (
    RESULT_BUDGET,
    TAIL_WINDOW,
    ChatEntry,
    ChatInput,
    InspectAgentRequested,
    ThreadProjector,
    ToolCallView,
    Transcript,
    delegation_views,
    format_duration,
    http_status,
    key_arg,
    size_label,
)
from swarmy.tui.chat.transcript import NUDGE_PREFIX, _plain_parts
from swarmy.tui.state import MessageInfo, SessionView, ThreadInfo, TuiState
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

pytestmark = pytest.mark.unit

SECRET_VALUE = "op-secret-123"


# ---------------------------------------------------------------------------
# Fixtures: a tiny harness app over one Transcript, and entry builders
# ---------------------------------------------------------------------------


class _Harness(App[None]):
    """The transcript alone, with the swarmy theme and an inspection recorder."""

    def __init__(self, *, hint: str = "") -> None:
        super().__init__()
        register_swarmy_theme(self)
        self.hint = hint
        self.inspected: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Transcript(id="chat-log", empty_hint=self.hint)

    def on_inspect_agent_requested(self, event: InspectAgentRequested) -> None:
        self.inspected.append(event.agent)


def _http_call(call_id: str = "c1", url: str = "http://127.0.0.1:9/") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": "http_get", "args": {"url": url}, "id": call_id, "type": "tool_call"}],
    )


def _tool_entry(
    call_id: str = "c1", *, result: str = '{"status": 200}', status: str = "ok"
) -> ChatEntry:
    return ChatEntry(
        role="tool",
        call=ToolCallView(
            id=call_id,
            name="http_get",
            args='{"url": "http://127.0.0.1:9/"}',
            key_arg="url=http://127.0.0.1:9/",
            status=status,  # type: ignore[arg-type]
            duration="113ms",
            http_status="200",
        ),
        result=result,
    )


def _collapsibles(transcript: Transcript) -> list[Collapsible]:
    return list(transcript.query(Collapsible))


async def _render(pilot: Pilot, transcript: Transcript, entries: list[ChatEntry]) -> None:
    transcript.render_entries(entries, parts=_plain_parts)
    await pilot.pause()


# ---------------------------------------------------------------------------
# Projection (duck-typed L0 messages → ChatEntry rows)
# ---------------------------------------------------------------------------


def test_projection_operator_tool_call_and_bound_result() -> None:
    """human → operator; AI tool_calls → tool rows; tool → bound by call id with status/duration."""
    projector = ThreadProjector()
    messages = [
        MessageInfo.of(HumanMessage(content="map the target")),
        MessageInfo.of(_http_call()),
    ]
    first = projector(messages, now=100.0)
    assert [(entry.role, entry.text) for entry in first] == [
        ("operator", "map the target"),
        ("tool", ""),
    ]
    call = first[1].call
    assert call is not None
    assert (call.name, call.key_arg, call.status) == (
        "http_get",
        "url=http://127.0.0.1:9/",
        "running",
    )
    assert first[1].result == ""

    # the result lands in a later projection: bound to the call, timed by the observer
    resolved = projector(
        [*messages, MessageInfo.of(ToolMessage(content='{"status": 200}', tool_call_id="c1"))],
        now=100.113,
    )
    assert [entry.role for entry in resolved] == ["operator", "tool"]
    call = resolved[1].call
    assert call is not None
    assert (call.status, call.http_status, call.duration) == ("ok", "200", "113ms")
    assert resolved[1].result == '{"status": 200}'
    assert [entry.seq for entry in resolved] == [0, 1]


def test_projection_reasoning_blocks_usage_and_ai_text() -> None:
    """AI content blocks: reasoning → its own row, text → the ai row with the token label."""
    message = AIMessage(
        content=[
            {"type": "reasoning", "reasoning": "consider the scope first"},
            {"type": "text", "text": "Starting recon."},
        ],
        usage_metadata={"input_tokens": 1234, "output_tokens": 56, "total_tokens": 1290},
    )
    info = MessageInfo.of(message)
    assert info.reasoning == "consider the scope first"
    assert info.content == "Starting recon."
    assert info.usage == "in 1234 · out 56"
    entries = ThreadProjector()([info])
    assert [(entry.role, entry.text) for entry in entries] == [
        ("reasoning", "consider the scope first"),
        ("ai", "Starting recon."),
    ]
    assert entries[1].usage == "in 1234 · out 56"


def test_projection_ai_without_text_emits_no_ai_row() -> None:
    """An AI message that only calls tools contributes its tool rows alone."""
    entries = ThreadProjector()([MessageInfo.of(_http_call())])
    assert [entry.role for entry in entries] == ["tool"]


def test_projection_tool_error_status_and_orphan_result() -> None:
    """ToolMessage status ``error`` → ``error``; a result without its call still shows."""
    failed = MessageInfo.of(
        ToolMessage(content="blocked by scope", tool_call_id="c1", name="http_get", status="error")
    )
    projector = ThreadProjector()
    entries = projector([MessageInfo.of(_http_call()), failed])
    call = entries[0].call
    assert call is not None
    assert call.status == "error"
    assert entries[0].result == "blocked by scope"
    orphan = projector(
        [MessageInfo.of(ToolMessage(content="late", tool_call_id="zzz", name="memory_search"))]
    )
    assert [(entry.role, entry.call.name if entry.call else "") for entry in orphan] == [
        ("tool", "memory_search")
    ]
    assert orphan[0].result == "late"


def test_projection_task_call_carries_subagent_and_label() -> None:
    """``task`` rows know their subagent (args) and their ledger label (``crawler #1``)."""
    entries = ThreadProjector()(
        [MessageInfo.of(task_call("crawl the root", "crawler", "c9"))],
        task_labels={"c9": "crawler #1"},
    )
    (entry,) = entries
    assert entry.role == "tool"
    assert entry.call is not None
    assert entry.call.is_task
    assert (entry.call.subagent, entry.call.label) == ("crawler", "crawler #1")
    assert entry.call.key_arg == "subagent_type=crawler"


def test_projection_nudges_both_sides() -> None:
    """Subagent-side ``[operator nudge]`` and orchestrator-side ``Operator nudged x #1:`` rows."""
    entries = ThreadProjector()(
        [
            MessageInfo.of(HumanMessage(content=f"{NUDGE_PREFIX} focus on the login form")),
            MessageInfo.of(HumanMessage(content="Operator nudged crawler #1: skip the API docs")),
        ]
    )
    assert [(entry.role, entry.text, entry.target) for entry in entries] == [
        ("nudge", "focus on the login form", ""),
        ("nudge", "skip the API docs", "crawler #1"),
    ]


def test_nudge_prefix_matches_the_platform_constant() -> None:
    """The projection's prefix is pinned to ``core.nudges.NUDGE_PREFIX`` (arch §2.5: no core import)."""
    from swarmy.core.nudges import NUDGE_PREFIX as PLATFORM_PREFIX

    assert NUDGE_PREFIX == PLATFORM_PREFIX


def test_projection_platform_notice_and_operator_text_outside_the_feed() -> None:
    """Policy notifications are system rows; operator text is operator even when its envelope left the feed."""
    entries = ThreadProjector()(
        [
            MessageInfo.of(
                HumanMessage(content="Event: FindingCandidate (journal id 7).\nDigest: x")
            ),
            MessageInfo.of(HumanMessage(content="an old question")),
        ],
        operator_feed=[],
    )
    assert [(entry.role, entry.text) for entry in entries] == [
        ("system", "Event: FindingCandidate (journal id 7).\nDigest: x"),
        ("operator", "an old question"),
    ]


def test_projection_pending_operator_messages_and_system_errors() -> None:
    """Operator texts the thread does not carry yet are appended (feed order), then the error lines."""
    entries = ThreadProjector()(
        [MessageInfo.of(HumanMessage(content="first"))],
        operator_feed=["first", "second", "first", "third"],
        system_errors=["RuntimeError: boom"],
    )
    assert [(entry.role, entry.text) for entry in entries] == [
        ("operator", "first"),
        ("operator", "second"),
        ("operator", "first"),
        ("operator", "third"),
        ("system", "RuntimeError: boom"),
    ]
    assert [entry.seq for entry in entries] == [0, 1, 2, 3, 4]


def test_projection_running_timer_is_pruned() -> None:
    """A call that left the projection is forgotten (no leak), a journal duration wins over the timer."""
    projector = ThreadProjector()
    projector([MessageInfo.of(_http_call("gone"))], now=10.0)
    assert "gone" in projector._running_since
    projector([MessageInfo.of(_http_call("c1"))], now=20.0)
    assert "gone" not in projector._running_since
    entries = projector(
        [
            MessageInfo.of(_http_call("c1")),
            MessageInfo.of(ToolMessage(content="ok", tool_call_id="c1")),
        ],
        task_durations={"c1": "2m14s"},
        now=25.0,
    )
    call = entries[0].call
    assert call is not None
    assert call.duration == "2m14s"


def test_delegation_views_labels_and_durations() -> None:
    """Labels from the ledger projection; durations from the TaskRequested/TaskCompleted pair."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    feed = [
        EventEnvelope(
            id=1,
            ts=start,
            type="TaskRequested",
            source=EventSource.PLATFORM,
            source_detail="test",
            correlation_id="task-1",
            payload=TaskRequestedPayload(
                correlation_id="task-1", subagent="crawler", status="running", summary_digest="d"
            ),
        ),
        EventEnvelope(
            id=2,
            ts=start + timedelta(seconds=134),
            type="TaskCompleted",
            source=EventSource.PLATFORM,
            source_detail="test",
            correlation_id="task-1",
            payload=TaskCompletedPayload(
                correlation_id="task-1", subagent="crawler", status="completed", summary_digest="d"
            ),
        ),
    ]
    threads = (
        ThreadInfo(
            checkpoint_ns="tools:c9",
            tool_call_id="c9",
            subagent="crawler",
            correlation_id="task-1",
            status="completed",
            label="crawler #1",
            source="ledger",
        ),
    )
    assert delegation_views(threads, feed) == ({"c9": "crawler #1"}, {"c9": "2m14s"})
    # a running delegation (no completion yet) has a label but no duration
    assert delegation_views(threads, feed[:1]) == ({"c9": "crawler #1"}, {})


def test_helper_formats() -> None:
    """key_arg / http_status / size_label / format_duration edge cases."""
    assert key_arg('{"url": "https://x/", "method": "GET"}') == "url=https://x/"
    assert key_arg('{"description": "%s"}' % ("d" * 100)).startswith("description=")
    assert len(key_arg('{"description": "%s"}' % ("d" * 100))) <= 60 + len("description=")
    assert key_arg("not json") == ""
    assert key_arg("[1, 2]") == ""
    assert key_arg("{}") == ""
    assert key_arg('{"zzz": 1, "aaa": {"k": "v"}}') == 'aaa={"k": "v"}'
    assert http_status('{"status": 404, "body": "x"}', "http_get") == "404"
    assert http_status('{"status":200,"reason":"OK"}', "http_post") == "200"
    assert http_status("HTTP/1.1 200 OK\n", "http_get") == "200"
    assert http_status("503", "http_get") == "503"
    assert http_status("prose about 200", "http_get") == ""
    assert http_status("{broken", "http_get") == ""
    assert http_status('{"status": "200"}', "http_get") == ""
    # only http_* results are read: a 200 at the head of other output is prose
    assert http_status('{"status": 200}', "memory_save") == ""
    assert http_status("200 rows", "memory_search") == ""
    # a huge body is never parsed: the head is scanned, the tail ignored
    assert http_status('{"body": "' + "x" * 9000 + '", "status": 404}', "http_get") == ""
    assert size_label(840) == "840"
    assert size_label(1234) == "1.2k"
    assert size_label(2000) == "2k"
    assert format_duration(0.113) == "113ms"
    assert format_duration(5.26) == "5.3s"
    assert format_duration(134) == "2m14s"
    assert format_duration(-1) == "0ms"


def test_race_burst_headline_summarizes_the_group() -> None:
    """Issue 33: ``http_race`` gets a burst headline, not a single argument.

    The four single-request ``http_*`` tools surface ``url=…``; the burst's
    arbitrary-key fallback used to render ``evidence=True`` (or a cut of
    ``requests=[{…``) with the targets hidden — exactly what an operator
    must see *before* approving a verify-class call of up to 30 concurrent
    requests. The headline carries the group size, the target host, the
    methods and the configured delays.
    """
    args = json.dumps(
        {
            "requests": [
                {"method": "POST", "url": "http://t.example.com/checkout", "body": "x"},
                {"method": "GET", "url": "http://t.example.com/cart"},
            ],
            "technique": "last-byte",
            "per_request_delay_ms": [0, 200],
            "evidence": True,
        }
    )
    assert key_arg(args, "http_race") == "n=2 · t.example.com · POST+GET · delays 0/200ms"
    # no positive delay → no delays part; the host drops the scheme
    undelayed = json.dumps(
        {
            "requests": [{"method": "GET", "url": "https://t.example.com/ping"}],
            "per_request_delay_ms": [0],
        }
    )
    assert key_arg(undelayed, "http_race") == "n=1 · t.example.com · GET"
    # a huge group is cut to the shared key-arg width, never spilling
    huge = json.dumps(
        {
            "requests": [
                {"method": "GET", "url": f"http://host-{i}.example.com/long/path"} for i in range(30)
            ]
        }
    )
    assert len(key_arg(huge, "http_race")) <= 60  # KEY_ARG_MAX, ellipsis included
    # degenerate shapes fall back to the generic path, never crash
    assert key_arg(json.dumps({"requests": "not-a-list"}), "http_race") == "requests=not-a-list"
    assert key_arg(json.dumps({"evidence": True}), "http_race") == "evidence=true"


def test_http_status_is_suppressed_for_race_bursts() -> None:
    """Issue 33: one element's status must not stand in for the burst outcome.

    The burst result's first ``status`` belongs to ``requests[0]`` of up to
    30 elements — rendering it as the tool-line status would read
    ``✓ 200`` while elements 2..n timed out or returned 500, on the very
    surface that is supposed to evidence a race. The headline carries the
    group summary instead.
    """
    result = json.dumps({"requests": [{"status": 200}, {"status": None}]})
    assert http_status(result, "http_race") == ""
    # an element-level status deep in the tree never leaks either
    assert http_status(json.dumps({"requests": [{"status": 503}]}), "http_race") == ""


# ---------------------------------------------------------------------------
# The widget: collapsed rows, Enter/click, incremental render, sticky scroll
# ---------------------------------------------------------------------------


async def test_tool_and_reasoning_rows_collapse_and_cycle_on_enter() -> None:
    """Tool/reasoning rows start collapsed; Enter cycles collapsed → budgeted → full → collapsed."""
    app = _Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        await _render(
            pilot,
            transcript,
            [
                _tool_entry(result="x" * (RESULT_BUDGET + 500)),
                ChatEntry(role="reasoning", text="think" * 300, seq=1),
            ],
        )
        tool, reasoning = transcript.entry_widgets
        assert [c.collapsed for c in _collapsibles(transcript)] == [True, True]
        assert "✓ 200 113ms" in static_text(tool.query_one(Collapsible).query_one(Static))
        assert "http_get url=http://127.0.0.1:9/" in static_text(
            tool.query_one(Collapsible).query_one(Static)
        )
        assert "⚪ reasoning · 1.5k" in static_text(
            reasoning.query_one(Collapsible).query_one(Static)
        )
        # the cursor opens on the last row (reasoning): Enter expands it
        assert transcript.cursor_seq == 1
        await pilot.press("enter")
        await pilot.pause()
        assert [c.collapsed for c in _collapsibles(transcript)] == [True, False]
        await pilot.press("up")
        await pilot.press("enter")
        await pilot.pause()
        tool_collapsible = tool.query_one(Collapsible)
        assert tool_collapsible.collapsed is False
        assert transcript_widget_text(tool).count("args") == 1
        assert tool.query_one(".chat-budgeted", Static).display is True
        assert tool.query_one(".chat-full", Static).display is False
        assert "show all" in transcript_widget_text(tool)
        await pilot.press("enter")
        await pilot.pause()
        assert tool.query_one(".chat-full", Static).display is True
        assert tool.query_one(".chat-budgeted", Static).display is False
        assert "show less" in transcript_widget_text(tool)
        await pilot.press("enter")
        await pilot.pause()
        assert tool.query_one(Collapsible).collapsed is True
        # mouse: clicking the show-all line toggles the second level too
        tool.query_one(Collapsible).collapsed = False
        await pilot.pause()
        await pilot.click(".chat-show-all")
        await pilot.pause()
        assert tool.query_one(".chat-full", Static).display is True


async def test_short_result_has_no_second_level() -> None:
    """A result within the budget expands fully at once: no ``show all`` line."""
    app = _Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        await _render(pilot, transcript, [_tool_entry()])
        tool = transcript.entry_widgets[0]
        await pilot.press("enter")
        await pilot.pause()
        assert tool.query_one(Collapsible).collapsed is False
        assert not tool.query(".chat-show-all")
        assert not tool.query(".chat-full")
        assert '{"status": 200}' in transcript_widget_text(tool)


async def test_incremental_render_keeps_the_tail_window_and_widget_identity() -> None:
    """1000 messages → only the tail window in the DOM; appends reuse the old widgets."""
    app = _Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        entries = [ChatEntry(role="ai", text=f"row {index}", seq=index) for index in range(1000)]
        await _render(pilot, transcript, entries)
        assert len(transcript.entry_widgets) == TAIL_WINDOW
        assert transcript.entries[0].seq == 1000 - TAIL_WINDOW
        assert "800 older messages omitted" in static_text(
            transcript.query_one("#chat-notice", Static)
        )
        before = list(transcript.entry_widgets)
        # an append past the window: the oldest row drops, every other widget is reused
        await _render(pilot, transcript, [*entries, ChatEntry(role="ai", text="new", seq=1000)])
        after = transcript.entry_widgets
        assert len(after) == TAIL_WINDOW
        assert after[0].entry.seq == 1001 - TAIL_WINDOW
        assert after[:-1] == before[1:]  # the same widget objects, nothing re-created
        assert "new" in transcript_widget_text(transcript)
        # a changed row re-mounts from it on only (a tool call completing near the end)
        changed = [
            entry.model_copy(update={"text": "edited"}) if entry.seq == 999 else entry
            for entry in transcript.entries
        ]
        before = list(transcript.entry_widgets)
        await _render(pilot, transcript, changed)
        assert transcript.entry_widgets[:198] == before[:198]
        assert transcript.entry_widgets[198] is not before[198]
        assert "edited" in transcript_widget_text(transcript)
        # a shrink to fewer than the window drops the omitted line
        await _render(pilot, transcript, [ChatEntry(role="ai", text="only", seq=0)])
        assert len(transcript.entry_widgets) == 1
        assert transcript.query_one("#chat-notice", Static).has_class("-hidden")


async def test_sticky_scroll_and_new_messages_indicator() -> None:
    """Pinned to the bottom while the operator stays there; scrolled up, new entries only flag."""
    app = _Harness()
    async with app.run_test(size=(40, 12)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        entries = [
            ChatEntry(role="ai", text=f"row {index}\nsecond line", seq=index) for index in range(40)
        ]
        await _render(pilot, transcript, entries)
        assert transcript.max_scroll_y > 0
        assert transcript.scroll_y == pytest.approx(transcript.max_scroll_y)
        indicator = transcript.query_one("#chat-new", Static)
        assert not indicator.has_class("-show")
        # the operator moves up (cursor up scrolls the row into view): unpinned
        for _ in range(6):
            await pilot.press("up")
        await pilot.pause()
        assert transcript.scroll_y < transcript.max_scroll_y
        assert transcript._sticky is False
        position = transcript.scroll_y
        await _render(pilot, transcript, [*entries, ChatEntry(role="ai", text="later", seq=40)])
        assert transcript.scroll_y == pytest.approx(position)  # did not jump
        assert indicator.has_class("-show")
        # back to the end (the ``end`` key): the flag goes and the view pins again
        await pilot.press("end")
        await pilot.pause()
        assert not indicator.has_class("-show")
        assert transcript._sticky is True
        await _render(
            pilot,
            transcript,
            [
                *entries,
                ChatEntry(role="ai", text="later", seq=40),
                ChatEntry(role="ai", text="latest", seq=41),
            ],
        )
        assert transcript.scroll_y == pytest.approx(transcript.max_scroll_y)
        # scrolled up again, a click on the flag returns to the end
        for _ in range(6):
            await pilot.press("up")
        await pilot.pause()
        await _render(
            pilot,
            transcript,
            [
                *entries,
                ChatEntry(role="ai", text="later", seq=40),
                ChatEntry(role="ai", text="latest", seq=41),
                ChatEntry(role="ai", text="one more", seq=42),
            ],
        )
        assert indicator.has_class("-show")
        await pilot.click("#chat-new")
        await pilot.pause()
        assert not indicator.has_class("-show")
        assert transcript.scroll_y == pytest.approx(transcript.max_scroll_y)


async def test_cursor_highlight_click_and_task_enter_requests_inspection() -> None:
    """The cursor row is highlighted; a click moves it; Enter on a ``task`` row asks to inspect."""
    app = _Harness()
    async with app.run_test(size=(80, 24)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        task = ChatEntry(
            role="tool",
            seq=1,
            call=ToolCallView(
                id="c9",
                name="task",
                args='{"subagent_type": "crawler", "description": "crawl the root"}',
                key_arg="subagent_type=crawler",
                status="ok",
                duration="2m14s",
                subagent="crawler",
                label="crawler #1",
            ),
            result="crawl report",
        )
        await _render(
            pilot,
            transcript,
            [
                ChatEntry(role="operator", text="go", seq=0),
                task,
                ChatEntry(role="ai", text="done", seq=2),
            ],
        )
        first, task_view, last = transcript.entry_widgets
        assert last.has_class("-current")
        assert not task_view.has_class("-current")
        assert "task → crawler #1: «crawl the root» ✓ 2m14s" in static_text(
            task_view.query_one(Collapsible).query_one(Static)
        )
        await pilot.press("up")
        await pilot.pause()
        assert task_view.has_class("-current")
        assert not last.has_class("-current")
        assert app.inspected == []
        await pilot.press("enter")
        await pilot.pause()
        assert app.inspected == ["crawler"]
        assert (
            task_view.query_one(Collapsible).collapsed is True
        )  # Enter on task rows inspects, it does not expand
        # a click on the first row moves the cursor onto it
        await pilot.click(first)
        await pilot.pause()
        assert first.has_class("-current")
        assert transcript.cursor_seq == 0
        # up at the top stays; down twice returns to the last row and re-pins
        await pilot.press("up")
        assert transcript.cursor_seq == 0
        await pilot.press("down")
        await pilot.press("down")
        assert transcript.cursor_seq == 2


async def test_empty_hint_and_clear() -> None:
    """The empty hint shows with no rows and hides once rows arrive; ``clear`` resets."""
    app = _Harness(hint="type your goal")
    async with app.run_test(size=(40, 10)) as pilot:
        transcript = app.query_one("#chat-log", Transcript)
        await pilot.pause()
        assert "type your goal" in static_text(transcript.query_one("#chat-notice", Static))
        await _render(pilot, transcript, [ChatEntry(role="ai", text="hello", seq=0)])
        assert transcript.query_one("#chat-notice", Static).has_class("-hidden")
        assert "hello" in transcript_widget_text(transcript)
        transcript.clear()
        await pilot.pause()
        assert transcript.entries == []
        assert transcript.cursor_seq is None


# ---------------------------------------------------------------------------
# §6.8: masking and untrusted markers through the real SessionView
# ---------------------------------------------------------------------------


async def test_masking_and_red_background_through_the_session_view(tmp_path: Path) -> None:
    """Regression: secrets masked, §6.8 markers never printed, untrusted spans on a red background."""
    from swarmy.tools.projector import UNTRUSTED_BEGIN, UNTRUSTED_END

    session = await make_session(
        tmp_path,
        secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE}),
    )
    view = SessionView(session)
    try:
        text = f"token {SECRET_VALUE} quote: {UNTRUSTED_BEGIN} target said <b>hello</b> {UNTRUSTED_END} end"
        app = _Harness()
        async with app.run_test(size=(80, 24)) as pilot:
            transcript = app.query_one("#chat-log", Transcript)
            transcript.render_entries(
                [ChatEntry(role="ai", text=text, seq=0)], parts=view.display_parts
            )
            await pilot.pause()
            shown = transcript_widget_text(transcript, include_hidden=True)
            assert SECRET_VALUE not in shown
            assert "<masked:X-Token>" in shown
            assert UNTRUSTED_BEGIN not in shown
            assert UNTRUSTED_END not in shown
            assert (
                "target said <b>hello</b>" in shown
            )  # untrusted content is verbatim, never markup
            untrusted = transcript.query_one(".chat-untrusted", Static)
            visual = untrusted.render()
            renderable = getattr(visual, "_renderable", visual)
            # Textual 8 may hand the Text on as a Content; both carry the styled span
            assert type(renderable).__name__ in {"Text", "Content"}
            assert any("on dark_red" in str(span.style) for span in renderable.spans)
            assert "token" in transcript_widget_text(transcript)
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# ChatPanel + the real console: thread cache → panel; task row → chip switch
# ---------------------------------------------------------------------------


async def test_chat_panel_switches_targets_and_renders_the_thread_cache(tmp_path: Path) -> None:
    """The panel renders ``TuiState.thread``; a chip switch shows the loading hint until re-read."""
    from swarmy.tui.panels.chat import ChatPanel

    session = await make_session(tmp_path)
    view = SessionView(session)
    try:
        app = _Harness()
        async with app.run_test(size=(60, 14)) as pilot:
            panel = ChatPanel("panel-chat", view.display)
            await app.mount(panel)
            await pilot.pause()
            state = TuiState(view)
            state.thread = (
                MessageInfo(type="human", content="hello"),
                MessageInfo(type="ai", content="hi there"),
            )
            state.thread_agent = "orchestrator"
            panel.refresh_state(state, view)
            await pilot.pause()
            shown = transcript_widget_text(panel.transcript)
            assert "hello" in shown
            assert "operator ▸" in shown
            assert "hi there" in shown
            assert "orchestrator ▸" in shown
            # a subagent with no checkpoint yet: the dedicated hint, not the start line
            state.threads = (
                ThreadInfo(
                    checkpoint_ns="",
                    tool_call_id="c1",
                    subagent="probe_mod",
                    correlation_id="task-1",
                    status="running",
                    label="probe_mod #1",
                    source="ledger",
                ),
            )
            assert state.known_agents() == ("orchestrator", "probe_mod")
            assert state.thread_for("probe_mod") is not None
            assert panel.cycle_target(state) == "probe_mod"
            assert panel.target == "probe_mod"
            panel.refresh_state(state, view)  # the cache still belongs to the orchestrator
            await pilot.pause()
            assert "loading transcript" in transcript_widget_text(panel.transcript)
            assert "hello" not in transcript_widget_text(panel.transcript)
            state.select_agent("probe_mod")
            assert state.thread_agent == ""
            assert state.thread == ()
            assert state.take_dirty() == {"__thread__"}
            await state.load_thread()  # the worker's re-read (the delegation has no checkpoint)
            panel.refresh_state(state, view)
            await pilot.pause()
            assert "no delegation transcript yet" in transcript_widget_text(panel.transcript)
            # back to the orchestrator: the start hint returns for an empty thread
            assert panel.cycle_target(state) == "orchestrator"
            state.select_agent("orchestrator")
            await state.load_thread()
            panel.refresh_state(state, view)
            await pilot.pause()
            assert "Type your goal" in transcript_widget_text(panel.transcript)
    finally:
        await session.close()


async def test_console_task_row_enter_switches_the_chip(tmp_path: Path) -> None:
    """A delegation on the real console: ``task → facmod #1: «…» ✓ …`` and Enter inspects the subagent."""
    session = await make_session(
        tmp_path,
        {
            "orchestrator": [task_call("probe with facmod", "facmod", "fc-1"), final_reply("done")],
            "facmod": [tool_reply("session_info", "fi-1"), final_reply("facmod done")],
        },
        module_name="facmod",
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()  # the harness idle wait, never a timed sleep (arch §15.1)
        app.query_one("#chat-input", ChatInput).focus()
        app.query_one("#chat-input", ChatInput).text = "go"
        await pilot.press("enter")
        transcript = app.query_one("#chat-log", Transcript)

        def the_delegation_completed() -> bool:
            # the task row turns ✓ on TaskCompleted; the orchestrator's final reply
            # renders after it — the cursor walk below needs both on screen
            return any(
                entry.call is not None and entry.call.is_task and entry.call.status == "ok"
                for entry in transcript.entries
            ) and "done" in transcript_widget_text(transcript)

        await wait_until(pilot, the_delegation_completed, what="the facmod delegation completed")
        task_entries = [
            entry for entry in transcript.entries if entry.call is not None and entry.call.is_task
        ]
        assert len(task_entries) == 1
        assert task_entries[0].call is not None
        assert task_entries[0].call.status == "ok"
        assert task_entries[0].call.label == "facmod #1"
        assert "task → facmod #1: «probe with facmod»" in transcript_widget_text(transcript)
        assert "session_info" not in transcript_widget_text(
            transcript
        )  # the subagent's thread is the other view
        # the cursor onto the task row (it precedes the final reply), Enter → the chip
        app.query_one("#chat-log", Transcript).focus()
        await pilot.press("up")
        transcript = app.query_one("#chat-log", Transcript)
        assert transcript.cursor_seq == task_entries[0].seq
        await pilot.press("enter")

        def the_subagent_thread_loaded() -> bool:
            # Enter selects the delegation at once, but its thread is re-read by the
            # session worker (an async journal read) and repainted after that: the
            # chip, the thread cache and the rendered rows must all have switched
            return (
                app.state.selected_agent == "facmod"
                and app.state.thread_agent == "facmod"
                and "facmod done" in transcript_widget_text(transcript)
                and "session_info" in transcript_widget_text(transcript)
                and app.query_one("#panel-chat").border_title is not None
            )

        await wait_until(
            pilot, the_subagent_thread_loaded, what="Enter inspected the facmod thread"
        )
        assert app.state.selected_agent == "facmod"
        assert app.state.thread_agent == "facmod"
        subagent_text = transcript_widget_text(transcript)
        assert "facmod done" in subagent_text
        assert "session_info" in subagent_text
        assert app.query_one("#panel-chat").border_title is not None
    await session.close()
