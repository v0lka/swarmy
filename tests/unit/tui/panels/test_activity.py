"""Unit tests of the Swarm Activity panel: incremental feed, filters, delegations, queue.

The panel is exercised on the Textual harness (headless) exactly like the
console panels: a minimal ``App`` hosts it, ``refresh_state`` is fed a
``TuiState`` snapshot cache, and the widgets are inspected after one frame.
The dirty-tab model (``TabState.stale`` / ``shown_tabs``) is verified both on
the bare state and on the real console: a hidden tab costs no render and
catches up in exactly one on activation.
"""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from rich.console import Console
from rich.text import Text
from tests.helpers.textual import wait_until
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, RichLog, Static

from swarmy.core.config import PolicySpec
from swarmy.events.models import (
    EVENT_TYPES,
    EndpointsDiscoveredPayload,
    EventEnvelope,
    EventSource,
    FindingCandidatePayload,
    GuardrailBlockedPayload,
    OperatorMessagePayload,
    TaskCompletedPayload,
    TaskRequestedPayload,
)
from swarmy.memory.models import FindingType
from swarmy.tui.app import SwarmyTui
from swarmy.tui.panels.activity import FEED_LINES, ActivityPanel, feed_group
from swarmy.tui.panels.chat import ChatPanel
from swarmy.tui.render import UNTRUSTED_STYLE, render_untrusted
from swarmy.tui.state import (
    CHAT_TAB,
    RIGHT_TAB_IDS,
    TAB_IDS,
    ApprovalItem,
    SessionView,
    TabState,
    TuiState,
)
from swarmy.tui.theme import CRITICAL, FOCUSED, GOOD, TITLE, WARNING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pydantic import BaseModel

pytestmark = pytest.mark.unit

#: Snapshot of the registry at collection (import) time: the built-in
#: taxonomy. Module event types register only at loader-``load()`` time in
#: later tests of the same process, so this set is exactly the built-ins
#: the Activity group map must cover (issue 28 drift guard).
_BUILTIN_EVENT_NAMES: frozenset[str] = frozenset(EVENT_TYPES)

#: A local-time stamp: the feed renders ``ts.astimezone()`` (the header clock's
#: zone), so the expected ``HH:MM:SS`` is pinned in the test's own zone.
_BASE_TS = datetime(2026, 12, 1, 12, 0, 0).astimezone()

#: Event policies of the console scenarios that publish ``GuardrailBlocked``
#: feed lines through the real bus. Under the built-in policy such an event
#: also queues an orchestrator notification, so the runtime runs a step and
#: repaints the panels mid-scenario — extra renders the dirty-tab assertions
#: must not race (they measure the console, not the runtime). ``ignore``
#: keeps the journal → bus → feed path exactly as the console sees it.
_FEED_POLICIES = [PolicySpec(on="GuardrailBlocked", action="ignore")]


def envelope(
    index: int,
    event_type: str = "EndpointsDiscovered",
    payload: BaseModel | None = None,
    *,
    source: EventSource = EventSource.PLATFORM,
    detail: str = "test",
    correlation_id: str = "",
) -> EventEnvelope:
    """One journal envelope: ``index`` is the id and the second offset of the stamp."""
    return EventEnvelope(
        id=index,
        ts=_BASE_TS + timedelta(seconds=index),
        type=event_type,
        source=source,
        source_detail=detail,
        correlation_id=correlation_id,
        payload=payload
        if payload is not None
        else EndpointsDiscoveredPayload(endpoints=[index], out_of_scope_count=0),
    )


def guardrail(index: int, reason: str = "") -> GuardrailBlockedPayload:
    """One guardrail deny (the reason carries the test's marker text)."""
    return GuardrailBlockedPayload(
        tool_name="http_get",
        rule_id="scope",
        layer="engine",
        reason=reason or f"event {index}",
        tool_args_digest="",
    )


def task_request(cid: str, subagent: str, summary: str = "probe once") -> TaskRequestedPayload:
    """One ``task()`` request."""
    return TaskRequestedPayload(
        correlation_id=cid, subagent=subagent, status="running", summary_digest=summary
    )


def task_done(cid: str, subagent: str, status: str, summary: str = "done") -> TaskCompletedPayload:
    """One ``task()`` completion."""
    return TaskCompletedPayload(
        correlation_id=cid, subagent=subagent, status=status, summary_digest=summary
    )


def finding(finding_id: int) -> FindingCandidatePayload:
    """One finding candidate."""
    return FindingCandidatePayload(
        finding_id=finding_id,
        finding_type=FindingType.XSS,
        endpoint_ref=7,
        evidence_refs=[],
    )


def make_state(envelopes: list[EventEnvelope]) -> TuiState:
    """A snapshot cache carrying the given feed (the facade stays unused)."""
    state = TuiState(cast("SessionView", object()))
    state.extend_feed(envelopes)
    return state


def approval(request_id: str, tool: str = "http_post") -> ApprovalItem:
    """One pending approval row."""
    return ApprovalItem(
        request_id=request_id,
        interrupt_id=f"i-{request_id}",
        tool=tool,
        args_digest="d",
        rule_or_profile="normal",
        origin="profile",
    )


def renderable_text(renderable: object) -> str:
    """Render one rich renderable to plain text (the widget scan surface)."""
    console = Console(width=200, file=io.StringIO(), legacy_windows=False)
    console.print(renderable)  # type: ignore[arg-type]
    return str(console.file.getvalue())


def static_text(widget: Static) -> str:
    """The rendered text of a Static (unwraps the harness RichVisual)."""
    visual = widget.render()
    return renderable_text(getattr(visual, "_renderable", visual))


def richlog_text(log: RichLog) -> str:
    """The rendered text of a RichLog widget."""
    return "\n".join(strip.text for strip in log.lines)


def log_text(log: RichLog) -> str:
    """The rendered feed with wrapping collapsed to single spaces.

    A ``RichLog`` wraps a line at the widget width, which the layout decides
    asynchronously (a resize, a slower runner): a phrase such as
    ``hidden 2`` is then rendered as two strips, and a substring assertion on
    the raw line list races the width. Collapsing whitespace asserts what the
    panel showed, not where its window happened to break the line.
    """
    return " ".join(richlog_text(log).split())


def row_text(table: DataTable, key: str) -> list[str]:
    """The cells of one row as plain strings (Text cells are flattened)."""
    return [str(cell) for cell in table.get_row(key)]


def span_styles(line: Text, piece: str) -> list[str]:
    """The styles of the spans covering exactly ``piece``."""
    return [span.style for span in line.spans if line.plain[span.start : span.end] == piece]


class PanelApp(App):
    """A minimal host: the panel fills the screen; the masker wraps values."""

    def __init__(self, masker: Callable[[str], Text] | None = None) -> None:
        super().__init__()
        self.masker = masker if masker is not None else Text

    def compose(self) -> ComposeResult:
        yield ActivityPanel("panel-activity", self.masker)


def spy_writes(monkeypatch: pytest.MonkeyPatch, log: RichLog) -> list[object]:
    """Record every ``RichLog.write`` call (the incremental-append counter)."""
    written: list[object] = []
    original = log.write

    def counting(content: object, *args: object, **kwargs: object) -> RichLog:
        written.append(content)
        return original(content, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(log, "write", counting)
    return written


def spy(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> list[int]:
    """Count the calls of one method (``owner.<name>``) while keeping its behavior."""
    calls: list[int] = []
    original = getattr(owner, name)

    def counting(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, counting)
    return calls


async def publish_event(app: SwarmyTui, reason: str) -> None:
    """One journal + bus event, as the platform would emit it."""
    session = app.view.session
    journal, bus = session.journal, session.bus
    assert journal is not None
    assert bus is not None
    appended = await journal.append(
        type="GuardrailBlocked",
        source=EventSource.PLATFORM,
        source_detail="test",
        correlation_id="",
        payload=guardrail(0, reason),
    )
    await bus.publish(appended)


# ---------------------------------------------------------------------------
# the feed: one pass over the window, then appends only
# ---------------------------------------------------------------------------


async def test_first_pass_writes_every_event_of_the_window_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC: 400 events render in ONE pass — 400 writes, no clear+rewrite."""
    state = make_state([envelope(index) for index in range(1, 401)])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        log = panel.query_one("#activity-log", RichLog)
        written = spy_writes(monkeypatch, log)
        clears = spy(monkeypatch, log, "clear")
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert len(written) == 400
        assert clears == []  # nothing was cleared and rebuilt
        assert len(log.lines) >= FEED_LINES  # the whole window is on screen
        assert panel._last_id == 400


async def test_refresh_appends_only_the_new_events_and_never_recreates_old_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC: later refreshes write only the new envelopes; old lines are untouched objects."""
    state = make_state([envelope(index) for index in range(1, 401)])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        log = panel.query_one("#activity-log", RichLog)
        written = spy_writes(monkeypatch, log)
        before = list(panel._lines)
        # a redundant refresh writes nothing
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert written == []
        # ten new events: exactly ten writes
        state.extend_feed(
            [envelope(index, "GuardrailBlocked", guardrail(index)) for index in range(401, 411)]
        )
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert len(written) == 10
        assert all("GuardrailBlocked" in str(line) for line in written)
        assert panel._last_id == 410
        # the window stays bounded at FEED_LINES and its survivors are the very
        # same rendered lines (ids 11..410), never re-created
        assert len(panel._lines) == FEED_LINES
        for index in range(FEED_LINES - 10):
            assert panel._lines[index][1] is before[index + 10][1]
        assert panel._lines[0][1].plain.startswith("12:00:11 EndpointsDiscovered")
        assert [group for group, _line in list(panel._lines)[-10:]] == ["guardrail"] * 10


async def test_feed_line_carries_time_colored_type_source_and_masked_digest() -> None:
    """AC: time, type colored by group, source, digest — every digest through the §6.8 masker."""
    envelopes = [
        envelope(1, "HttpRequest"),  # a module-defined Http* type → the http group
        envelope(
            2, "TaskRequested", task_request("cid-1", "crawler"), source=EventSource.ORCHESTRATOR
        ),
        envelope(3, "GuardrailBlocked", guardrail(3, "blocked")),
        envelope(4, "FindingCandidate", finding(1), detail="xss-detector"),
        envelope(5, "OperatorMessage", OperatorMessagePayload(text_digest="run the probe")),
        envelope(6, "WhateverModuleEvent", detail="probe_mod"),
    ]
    state = make_state(envelopes)
    app = PanelApp(masker=lambda value: Text(f"<{value}>"))
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        task_line = panel._lines[1][1]
        # time (local), type, source/detail and the masked digest on one line
        assert (
            task_line.plain
            == "12:00:02 TaskRequested orchestrator/test <crawler · running · probe once>"
        )
        assert "platform/xss-detector" in panel._lines[3][1].plain
        assert "platform/probe_mod" in panel._lines[5][1].plain
        # the type token carries the group color (theme tokens); time/source are dim
        assert span_styles(panel._lines[0][1], "HttpRequest") == [TITLE]  # http → primary
        assert span_styles(task_line, "TaskRequested") == [GOOD]
        assert span_styles(panel._lines[2][1], "GuardrailBlocked") == [WARNING]
        assert span_styles(panel._lines[3][1], "FindingCandidate") == ["dim"]  # memory → dim
        assert span_styles(panel._lines[4][1], "OperatorMessage") == [FOCUSED]  # operator → cyan
        assert span_styles(panel._lines[5][1], "WhateverModuleEvent") == []  # unknown → plain
        assert span_styles(task_line, "12:00:02") == ["dim"]
        assert span_styles(task_line, "orchestrator/test") == ["dim"]
        # the whole feed is on screen, oldest first
        text = richlog_text(panel.query_one("#activity-log", RichLog))
        assert (
            text.index("HttpRequest") < text.index("TaskRequested") < text.index("OperatorMessage")
        )


def test_feed_group_covers_the_taxonomy_and_the_http_prefix() -> None:
    """The groups: built-ins by name, ``Http*`` module types → http, anything else → other."""
    assert feed_group("TaskRequested") == feed_group("TaskCompleted") == "task"
    assert feed_group("SubagentNudged") == "task"
    assert feed_group("GuardrailBlocked") == feed_group("OutboundSecretWarn") == "guardrail"
    assert feed_group("EndpointsDiscovered") == feed_group("AttackTreeUpdated") == "memory"
    assert feed_group("OperatorMessage") == feed_group("OperatorDecision") == "operator"
    assert (
        feed_group("HttpRequest") == feed_group("HTTPResponse") == feed_group("http_get") == "http"
    )
    assert feed_group("PageFetched") == "other"


def test_feed_group_covers_every_builtin_type() -> None:
    """Issue 28 drift guard: no built-in taxonomy type falls to ``other``.

    ``RaceBurstExecuted`` initially landed in ``other`` — a group no filter
    chip selects and no style colors, so every burst's audit row vanished
    under the **http** filter and rendered uncolored under ``all``. The
    hand-picked map test could not catch the drift because it pinned a
    list instead of the taxonomy; this test iterates the registry snapshot
    taken at collection time (module types register only at load time, in
    later tests) and asserts every built-in has a *styled* group.
    """
    for event_type in _BUILTIN_EVENT_NAMES:
        group = feed_group(event_type)
        assert group in {"task", "guardrail", "memory", "operator", "http"}, (
            f"built-in event type {event_type!r} lands in the unreachable, "
            f"uncolored group {group!r} (issue 28: no filter chip selects it)"
        )
    # The regression pin of this issue: the burst audit row rides with the
    # network rows it reconciles (AD-15).
    assert feed_group("RaceBurstExecuted") == "http"


# ---------------------------------------------------------------------------
# filters
# ---------------------------------------------------------------------------


async def test_filter_chips_narrow_the_feed_and_new_events_follow_the_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC: the chips hide/show type groups; new events are written only when they match."""
    state = make_state(
        [
            envelope(1, "TaskRequested", task_request("c1", "crawler")),
            envelope(2, "GuardrailBlocked", guardrail(2)),
            envelope(3, "OperatorMessage", OperatorMessagePayload(text_digest="go")),
        ]
    )
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        log = panel.query_one("#activity-log", RichLog)
        assert "TaskRequested" in richlog_text(log)
        assert "GuardrailBlocked" in richlog_text(log)
        # click the task chip: only the task line stays, the chip lights up
        await pilot.click("#filter-task")
        await pilot.pause()
        text = richlog_text(log)
        assert "TaskRequested" in text
        assert "GuardrailBlocked" not in text
        assert "OperatorMessage" not in text  # the operator group shows under all only
        assert panel.query_one("#filter-task", Button).variant == "primary"
        assert panel.query_one("#filter-all", Button).variant == "default"
        # new events: the log gets the matching one only, the cache keeps both
        written = spy_writes(monkeypatch, log)
        state.extend_feed(
            [
                envelope(4, "EndpointsDiscovered"),
                envelope(5, "TaskCompleted", task_done("c1", "crawler", "completed")),
            ]
        )
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert len(written) == 1
        assert "TaskCompleted" in str(written[0])
        assert len(panel._lines) == 5
        # the http group is empty in the v0.1 taxonomy: an honest empty feed
        await pilot.click("#filter-http")
        await pilot.pause()
        assert richlog_text(log) == ""
        # back to all: the whole window again, in order
        await pilot.click("#filter-all")
        await pilot.pause()
        text = richlog_text(log)
        assert all(
            token in text
            for token in ("TaskRequested", "GuardrailBlocked", "OperatorMessage", "TaskCompleted")
        )
        assert (
            text.index("TaskRequested")
            < text.index("GuardrailBlocked")
            < text.index("TaskCompleted")
        )


def test_unknown_filter_fails_fast() -> None:
    """A filter outside the chips is a defect, not a silent all."""
    with pytest.raises(ValueError, match="unknown feed filter"):
        ActivityPanel("panel-activity", Text).set_filter("nonsense")


# ---------------------------------------------------------------------------
# the delegation table
# ---------------------------------------------------------------------------


async def test_delegation_table_pairs_requests_and_completions_with_colored_status() -> None:
    """AC: one row per cid; running/completed/failed colored; the summary masked."""
    state = make_state(
        [
            envelope(1, "TaskRequested", task_request("cid-crawler", "crawler", "map the target")),
            envelope(2, "TaskRequested", task_request("cid-xss", "xss-detector", "probe params")),
            envelope(
                3, "TaskCompleted", task_done("cid-crawler", "crawler", "completed", "12 endpoints")
            ),
            envelope(
                4, "TaskCompleted", task_done("cid-xss", "xss-detector", "failed", "marker lost")
            ),
            envelope(5, "TaskRequested", task_request("cid-running", "generalist")),
        ]
    )
    app = PanelApp(masker=lambda value: Text(f"<{value}>"))
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#delegation-table", DataTable)
        assert [str(column.label) for column in table.ordered_columns] == [
            "correlation",
            "subagent",
            "status",
            "summary",
        ]
        assert [key.value for key in table.rows] == ["cid-crawler", "cid-xss", "cid-running"]
        assert row_text(table, "cid-crawler") == [
            "cid-craw",
            "crawler",
            "completed",
            "<12 endpoints>",
        ]
        assert row_text(table, "cid-xss") == ["cid-xss", "xss-detector", "failed", "<marker lost>"]
        assert row_text(table, "cid-running") == [
            "cid-runn",
            "generalist",
            "running",
            "<probe once>",
        ]
        # the status is a colored Text (the traffic light of the Plans panel)
        styles = {key.value: table.get_row(key)[2].style for key in table.rows}
        assert styles == {"cid-crawler": GOOD, "cid-xss": CRITICAL, "cid-running": WARNING}


async def test_delegation_table_and_queue_line_rebuild_on_change_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The §5.3 contract: an unchanged snapshot rebuilds neither the table nor the queue line."""
    state = make_state([envelope(1, "TaskRequested", task_request("c1", "crawler"))])
    state.approvals = (approval("r1"),)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#delegation-table", DataTable)
        status = panel.query_one("#approvals-status", Static)
        rebuilds = spy(monkeypatch, table, "clear")
        updates = spy(monkeypatch, status, "update")
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert rebuilds == []
        assert updates == []
        # a completion flips the row; a resolved queue empties the line
        state.extend_feed([envelope(2, "TaskCompleted", task_done("c1", "crawler", "completed"))])
        state.approvals = ()
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert len(rebuilds) == 1
        assert len(updates) == 1
        assert row_text(table, "c1")[2] == "completed"
        assert static_text(status).strip() == "approvals queue: empty"


# ---------------------------------------------------------------------------
# the approvals queue line
# ---------------------------------------------------------------------------


async def test_approvals_queue_line_counts_and_names_the_head_masked() -> None:
    """AC: the FIFO length and head; the tool name is masked and markup-safe."""
    state = make_state([])
    app = PanelApp(masker=lambda value: Text(value.replace("SECRET", "<masked:X>")))
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        status = panel.query_one("#approvals-status", Static)
        assert static_text(status).strip() == "approvals queue: empty"
        state.approvals = (approval("r1", tool="[/tool] SECRET"), approval("r2", tool="http_get"))
        panel.refresh_state(state, state.view)
        await pilot.pause()
        text = static_text(status)
        assert "approvals queue: 2 pending; head: [/tool] <masked:X> (profile)" in text
        assert "SECRET" not in text
        assert "[/tool]" in text  # literal, never markup


# ---------------------------------------------------------------------------
# §6.8 regression: secrets masked, untrusted markers painted, never printed
# ---------------------------------------------------------------------------


async def test_feed_masks_secrets_and_paints_untrusted_markers() -> None:
    """AC (regression): the digests reach the screen only as §6.8 projections."""

    def marker_masker(text: str) -> Text:
        return render_untrusted(text.replace("op-secret-123", "<masked:X-Token>"), "<B>", "</B>")

    state = make_state(
        [
            envelope(
                1, "GuardrailBlocked", guardrail(1, "reflected <B>EVIL_PAYLOAD op-secret-123</B>")
            )
        ]
    )
    app = PanelApp(masker=marker_masker)
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(ActivityPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        line = panel._lines[0][1]
        text = richlog_text(panel.query_one("#activity-log", RichLog))
        assert "op-secret-123" not in text
        assert "<masked:X-Token>" in text
        assert "<B>" not in text  # the markers never print
        assert "</B>" not in text
        assert "EVIL_PAYLOAD <masked:X-Token>" in text  # the untrusted span itself stays
        assert UNTRUSTED_STYLE in [span.style for span in line.spans]


# ---------------------------------------------------------------------------
# the dirty-tab model: shown_tabs / TabState
# ---------------------------------------------------------------------------


def test_every_tab_has_a_stale_bookkeeping_record() -> None:
    """``TuiState.tabs`` covers every tab; a never-rendered tab is stale."""
    state = TuiState(cast("SessionView", object()))
    assert set(state.tabs) == set(TAB_IDS)
    assert all(isinstance(tab, TabState) for tab in state.tabs.values())
    assert all(tab.stale for tab in state.tabs.values())
    assert state.tabs[CHAT_TAB].tab_id == CHAT_TAB


def test_shown_tabs_follow_the_regime() -> None:
    """Wide shows the chat column and the right tab; stacked shows the active tab only."""
    state = TuiState(cast("SessionView", object()))
    assert state.shown_tabs() == {CHAT_TAB, RIGHT_TAB_IDS[0]}  # wide by default
    state.select_tab("panel-findings")
    assert state.shown_tabs() == {CHAT_TAB, "panel-findings"}
    state.set_layout_mode("narrow")
    assert state.shown_tabs() == {"panel-findings"}  # the active tab alone
    state.select_tab(CHAT_TAB)
    assert state.shown_tabs() == {CHAT_TAB}  # Chat hides the right block
    assert state.right_tab == "panel-findings"  # the remembered right tab survives
    state.set_layout_mode("wide")
    assert state.shown_tabs() == {CHAT_TAB, "panel-findings"}


# ---------------------------------------------------------------------------
# the dirty-tab model on the real console
# ---------------------------------------------------------------------------


async def test_hidden_tab_is_not_repainted_and_renders_once_on_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC: an inactive tab is not re-rendered; its activation renders exactly once."""
    from tests.unit.tui.test_app_harness import make_session

    session = await make_session(tmp_path, policies=_FEED_POLICIES)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            panel = app.query_one("#panel-activity", ActivityPanel)
            calls = spy(monkeypatch, panel, "refresh_state")
            # the operator looks at Findings: Activity is hidden
            app.select_tab("panel-findings")
            await pilot.pause()
            assert "panel-activity" not in app.state.shown_tabs()
            before = len(calls)
            served = app.state.event_count
            for index in range(3):
                await publish_event(app, f"hidden {index}")

            def the_hidden_batch_was_served_without_a_repaint() -> bool:
                # the worker folds the batch (event_count) and skips the hidden tab
                # (its stale flag) in one pass; the spy must not have moved
                return (
                    app.state.event_count >= served + 3
                    and app.state.tabs["panel-activity"].stale is True
                    and len(calls) == before
                )

            await wait_until(
                pilot,
                the_hidden_batch_was_served_without_a_repaint,
                what="the hidden batch was served without a repaint",
            )
            assert len(calls) == before  # hidden: no repaint, however many batches
            assert app.state.tabs["panel-activity"].stale is True
            # activation: exactly one render, the backlog included, the flag cleared.
            # ``select_tab`` repaints synchronously, so the count is read before any
            # await — a batch that is still in flight can only repaint after this line.
            app.select_tab("panel-activity")
            assert len(calls) == before + 1
            await pilot.pause()
            assert app.state.tabs["panel-activity"].stale is False
            assert "hidden 2" in log_text(panel.query_one("#activity-log", RichLog))
            # a batch while shown keeps painting as before
            await publish_event(app, "shown 3")

            def the_shown_batch_repainted_the_feed() -> bool:
                return len(calls) > before + 1 and "shown 3" in log_text(
                    panel.query_one("#activity-log", RichLog)
                )

            await wait_until(
                pilot, the_shown_batch_repainted_the_feed, what="the shown batch repainted the feed"
            )
            assert len(calls) > before + 1
            assert "shown 3" in log_text(panel.query_one("#activity-log", RichLog))
    finally:
        await session.close()


async def test_relayout_renders_a_newly_shown_stale_tab_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC: a resize that brings a hidden tab back renders it once; an up-to-date one is untouched."""
    from tests.unit.tui.test_app_harness import make_session

    session = await make_session(tmp_path, policies=_FEED_POLICIES)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            activity = app.query_one("#panel-activity", ActivityPanel)
            chat = app.query_one("#panel-chat", ChatPanel)
            activity_calls = spy(monkeypatch, activity, "refresh_state")
            chat_calls = spy(monkeypatch, chat, "refresh_state")
            # stacked with Chat active: Activity hidden, its data changes go stale
            await pilot.resize_terminal(99, 40)

            def the_stacked_layout_applied() -> bool:
                return app.state.layout_mode == "narrow"

            await wait_until(pilot, the_stacked_layout_applied, what="the stacked layout applied")
            app.select_tab(CHAT_TAB)  # stacked: Chat hides the right block (Activity)
            await pilot.pause()
            assert app.state.shown_tabs() == {CHAT_TAB}
            chat_before, served = len(chat_calls), app.state.event_count
            await publish_event(app, "while-hidden")

            def the_hidden_batch_was_served() -> bool:
                # the worker folds the batch (event_count), then repaints the shown
                # Chat column in the pass that marks the hidden Activity stale
                return (
                    app.state.event_count >= served + 1
                    and len(chat_calls) > chat_before
                    and app.state.tabs["panel-activity"].stale is True
                )

            await wait_until(pilot, the_hidden_batch_was_served, what="the hidden batch was served")
            assert app.state.tabs["panel-activity"].stale is True
            before_activity, before_chat = len(activity_calls), len(chat_calls)
            # wide again: both columns shown, only the stale Activity catches up
            await pilot.resize_terminal(140, 40)

            def the_relayout_rendered_the_stale_activity_once() -> bool:
                return (
                    app.state.layout_mode == "wide"
                    and len(activity_calls) == before_activity + 1
                    and app.state.tabs["panel-activity"].stale is False
                    and "while-hidden" in log_text(activity.query_one("#activity-log", RichLog))
                )

            await wait_until(
                pilot,
                the_relayout_rendered_the_stale_activity_once,
                what="the relayout rendered the stale Activity once",
            )
            assert len(activity_calls) == before_activity + 1
            assert len(chat_calls) == before_chat
            assert app.state.tabs["panel-activity"].stale is False
            assert "while-hidden" in log_text(activity.query_one("#activity-log", RichLog))
    finally:
        await session.close()
