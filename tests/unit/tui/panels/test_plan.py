"""Unit tests of the Progress & Plans panel: todos/delegations, statistics, bar.

The panel is exercised on the Textual harness (headless) exactly like the
other console panels: a minimal ``App`` hosts it, ``refresh_state`` is fed a
``TuiState`` snapshot cache, and the two columns are inspected after one
frame. The facade is a stub carrying only the session clock the panel reads
(``view.session.uptime`` — the same clock the header shows).
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, cast

import pytest
from rich.console import Console
from tests.unit.tui.test_app_harness import make_session
from textual.app import App
from textual.widgets import Static

from swarmy.events.models import (
    EventEnvelope,
    EventSource,
    TaskCompletedPayload,
    TaskRequestedPayload,
)
from swarmy.memory.models import Endpoint, Finding, FindingStatus, FindingType, Severity
from swarmy.tui.app import SwarmyTui
from swarmy.tui.panels import plan as plan_module
from swarmy.tui.panels.plan import PlanPanel
from swarmy.tui.state import SessionView, TodoItem, TuiState, hms_label

if TYPE_CHECKING:
    from pathlib import Path

    from textual.app import ComposeResult

pytestmark = pytest.mark.unit

ResearchStatus = Literal["undiscovered", "probed", "analyzed"]
FULL_BLOCK = "\u2588"  # █ — the filled cells of ``rich.bar.Bar``


class PanelApp(App):
    """A minimal host: the panel fills the screen."""

    def compose(self) -> ComposeResult:
        yield PlanPanel("panel-plans")


def endpoint(
    endpoint_id: int, *, status: ResearchStatus = "undiscovered", oos: bool = False
) -> Endpoint:
    """One endpoint row with exactly the fields the panel renders."""
    return Endpoint(
        id=endpoint_id,
        host="example.test",
        method="GET",
        path=f"/{endpoint_id}",
        research_status=status,
        out_of_scope=oos,
    )


def finding(
    finding_id: int,
    severity: Severity,
    status: FindingStatus = FindingStatus.CANDIDATE,
) -> Finding:
    """One finding row with exactly the fields the panel renders."""
    return Finding(
        id=finding_id,
        type=FindingType.XSS,
        status=status,
        severity=severity,
        title=f"finding {finding_id}",
        description="",
        created_by="test",
        created_at=datetime.now(UTC),
    )


def envelope(index: int, payload: TaskRequestedPayload | TaskCompletedPayload) -> EventEnvelope:
    """One journal envelope of a delegation request/completion."""
    return EventEnvelope(
        id=index,
        ts=datetime.now(UTC),
        type=type(payload).__name__,
        source=EventSource.ORCHESTRATOR,
        source_detail="test",
        correlation_id=payload.correlation_id,
        payload=payload,
    )


def delegation_feed() -> list[EventEnvelope]:
    """Three requests (crawler, xss-detector, crawler) and two completions."""
    return [
        envelope(
            1,
            TaskRequestedPayload(
                correlation_id="c-aaaa1111", subagent="crawler", status="running", summary_digest=""
            ),
        ),
        envelope(
            2,
            TaskRequestedPayload(
                correlation_id="c-bbbb2222",
                subagent="xss-detector",
                status="running",
                summary_digest="",
            ),
        ),
        envelope(
            3,
            TaskRequestedPayload(
                correlation_id="c-cccc3333", subagent="crawler", status="running", summary_digest=""
            ),
        ),
        envelope(
            4,
            TaskCompletedPayload(
                correlation_id="c-aaaa1111",
                subagent="crawler",
                status="completed",
                summary_digest="",
            ),
        ),
        envelope(
            5,
            TaskCompletedPayload(
                correlation_id="c-bbbb2222",
                subagent="xss-detector",
                status="failed",
                summary_digest="",
            ),
        ),
    ]


def make_state(*, uptime: float = 0.0) -> tuple[TuiState, SessionView]:
    """An empty snapshot cache plus a facade stub carrying the session clock."""
    state = TuiState(cast("SessionView", object()))
    view = cast("SessionView", SimpleNamespace(uptime=uptime))  # the facade property
    return state, view


def renderable_text(renderable: object, width: int = 200) -> str:
    """Render one rich renderable to plain text (the widget scan surface)."""
    console = Console(width=width, file=io.StringIO(), legacy_windows=False)
    console.print(renderable)  # type: ignore[arg-type]
    return str(console.file.getvalue())


def static_text(widget: Static, width: int = 200) -> str:
    """The rendered text of a Static (unwraps the harness RichVisual)."""
    visual = widget.render()
    return renderable_text(getattr(visual, "_renderable", visual), width)


def todos_text(panel: PlanPanel) -> str:
    """The rendered left column (todos or live delegations)."""
    return static_text(panel.query_one("#plans-todos", Static))


def stats_text(panel: PlanPanel, width: int = 200) -> str:
    """The rendered right column (session statistics)."""
    return static_text(panel.query_one("#plans-stats", Static), width)


def explored_row(text: str) -> str:
    """The explored-endpoints row: its bar line plus the share line beneath."""
    after = text.split("endpoints explored", 1)[1]
    lines = after.split("\n")
    return lines[0] + lines[1]


# ---------------------------------------------------------------------------
# todos / live delegations (the left column)
# ---------------------------------------------------------------------------


async def test_todos_render_with_status_marks() -> None:
    """AC: todos reflect the graph state — one row per todo, its status mark."""
    state, view = make_state()
    state.todos = [
        TodoItem(content="crawl target", status="pending"),
        TodoItem(content="probe endpoints", status="in_progress"),
        TodoItem(content="write report", status="completed"),
    ]
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = todos_text(panel)
        assert "todos" in text
        assert "[ ]" in text
        assert "[~]" in text
        assert "[x]" in text
        assert "crawl target" in text
        assert "probe endpoints" in text
        assert "write report" in text
        # the marks sit on their own row in todo order
        assert text.index("[ ]") < text.index("[~]") < text.index("[x]")


async def test_unknown_todo_status_gets_a_question_mark() -> None:
    """An unknown L0 status is shown, never dropped (``[?]`` mark)."""
    state, view = make_state()
    state.todos = [TodoItem(content="odd", status="blocked")]
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = todos_text(panel)
        assert "[?]" in text
        assert "odd" in text


async def test_no_todos_fall_back_to_live_delegations() -> None:
    """AC: without todos the column shows the live delegation plan (journal pairs)."""
    state, view = make_state()
    state.extend_feed(delegation_feed())
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = todos_text(panel)
        assert "live delegations" in text
        # rows keep the request order of the journal: c-aaaa, c-bbbb, c-cccc
        assert text.index("c-aaaa11") < text.index("c-bbbb22") < text.index("c-cccc33")
        for prefix, mark, status, subagent in (
            ("c-aaaa11", "✓", "completed", "crawler"),
            ("c-bbbb22", "✗", "failed", "xss-detector"),
            ("c-cccc33", "▶", "running", "crawler"),
        ):
            line = next(line for line in text.splitlines() if prefix in line)
            assert mark in line
            assert status in line
            assert subagent in line


async def test_no_todos_no_delegations_shows_the_hint() -> None:
    """Nothing to show yet: an explicit hint instead of an empty column."""
    state, view = make_state()
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        assert "no todos or delegations yet" in todos_text(panel)


async def test_todos_win_over_delegations() -> None:
    """Todos, once written, replace the delegation fallback (delegations stay in the stats)."""
    state, view = make_state()
    state.extend_feed(delegation_feed())
    state.todos = [TodoItem(content="plan the work", status="in_progress")]
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = todos_text(panel)
        assert "plan the work" in text
        assert "live delegations" not in text
        assert "running: 1, completed: 1, failed: 1" in stats_text(panel)


# ---------------------------------------------------------------------------
# session statistics (the right column)
# ---------------------------------------------------------------------------


def test_share_label_matches_the_snapshot() -> None:
    """The share is explored/total with a rounded percent; empty is ``0/0 (0%)``."""
    assert plan_module._share_label(3, 5) == "3/5 (60%)"
    assert plan_module._share_label(1, 3) == "1/3 (33%)"
    assert plan_module._share_label(0, 4) == "0/4 (0%)"
    assert plan_module._share_label(4, 4) == "4/4 (100%)"
    assert plan_module._share_label(0, 0) == "0/0 (0%)"


def test_hms_label_is_the_header_clock_format() -> None:
    """Uptime renders as ``HH:MM:SS``; a negative clock clamps to zero."""
    assert hms_label(3725.9) == "01:02:05"
    assert hms_label(0) == "00:00:00"
    assert hms_label(-5) == "00:00:00"


async def test_statistics_converge_with_the_snapshot() -> None:
    """AC: every figure equals the count over the snapshot caches + the journal."""
    state, view = make_state(uptime=3725.0)
    state.endpoints = [
        endpoint(1, status="undiscovered"),
        endpoint(2, status="undiscovered", oos=True),
        endpoint(3, status="probed"),
        endpoint(4, status="probed"),
        endpoint(5, status="probed"),
        endpoint(6, status="analyzed"),
    ]
    state.findings = [
        finding(1, Severity.CRITICAL),
        finding(2, Severity.HIGH, FindingStatus.VERIFIED),
        finding(3, Severity.HIGH, FindingStatus.VERIFIED),
        finding(4, Severity.MEDIUM, FindingStatus.REJECTED),
        finding(5, Severity.LOW),
        finding(6, Severity.INFO),
    ]
    state.extend_feed(delegation_feed())  # 5 events: 1 running, 1 completed, 1 failed
    assert state.event_count == 5
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = stats_text(panel)
        # endpoints by research status, in progression order (not alphabetical)
        assert "undiscovered: 2, probed: 3, analyzed: 1" in text
        assert "endpoints out of scope" in text
        assert " 1 " in text
        # explored = probed + analyzed over every endpoint (the out-of-scope one included)
        assert "4/6 (67%)" in text
        # findings by severity, in severity order (critical…info), verified count
        assert "critical: 1, high: 2, medium: 1, low: 1, info: 1" in text
        assert "findings verified" in text
        assert " 2 " in text
        # journal-derived figures
        assert "running: 1, completed: 1, failed: 1" in text
        assert "journal events (session)" in text
        assert " 5 " in text
        # the uptime comes from the facade's session clock
        assert "uptime" in text
        assert "01:02:05" in text


async def test_empty_snapshot_renders_zero_statistics() -> None:
    """No endpoints/findings/delegations yet: dashes and zeros, no exception."""
    state, view = make_state()
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = stats_text(panel)
        assert "endpoints" in text
        assert "—" in text
        assert "0/0 (0%)" in explored_row(text)
        assert "findings verified" in text
        assert " 0 " in text
        assert "running: 0, completed: 0, failed: 0" in text
        assert "00:00:00" in text
        assert FULL_BLOCK not in explored_row(text)


# ---------------------------------------------------------------------------
# the explored-endpoints bar
# ---------------------------------------------------------------------------


async def test_bar_reflects_the_explored_share() -> None:
    """AC: the bar fills with explored/total; the row names the share."""
    state, view = make_state()
    state.endpoints = [
        endpoint(1, status="undiscovered"),
        endpoint(2, status="undiscovered"),
        endpoint(3, status="probed"),
        endpoint(4, status="analyzed"),
        endpoint(5, status="probed", oos=True),  # out of scope still counts in the total
    ]
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        row = explored_row(stats_text(panel))
        assert " 3/5 (60%)" in row
        # 60% of a 10-cell bar = 6 filled cells
        assert row.count(FULL_BLOCK) == 6
        assert plan_module.BAR_WIDTH == 10


async def test_bar_full_partial_and_empty() -> None:
    """100% fills every cell, a third fills three, and an empty list paints no fill."""
    cases: list[tuple[list[Endpoint], str, int]] = [
        ([endpoint(1, status="probed"), endpoint(2, status="analyzed")], "2/2 (100%)", 10),
        ([endpoint(1, status="probed"), endpoint(2), endpoint(3)], "1/3 (33%)", 3),
        ([endpoint(1), endpoint(2)], "0/2 (0%)", 0),
        ([], "0/0 (0%)", 0),
    ]
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        for endpoints, label, blocks in cases:
            state, view = make_state()
            state.endpoints = endpoints
            panel.refresh_state(state, view)
            await pilot.pause()
            row = explored_row(stats_text(panel))
            assert label in row
            assert row.count(FULL_BLOCK) == blocks


async def test_bar_is_fixed_width_on_a_narrow_panel() -> None:
    """A half-width column (the stacked layout): the bar keeps its width, the text wraps."""
    state, view = make_state()
    state.endpoints = [endpoint(number, status="probed") for number in range(1, 5)] + [endpoint(5)]
    state.findings = [finding(1, Severity.HIGH, FindingStatus.VERIFIED)]
    app = PanelApp()
    async with app.run_test(size=(60, 30)) as pilot:
        panel = app.query_one(PlanPanel)
        panel.refresh_state(state, view)
        await pilot.pause()
        text = stats_text(panel, width=30)
        # the share stays one token on its own line; the bar keeps its width
        assert "4/5 (80%)" in text
        assert text.count(FULL_BLOCK) == 8
        assert "00:00:00" in text


# ---------------------------------------------------------------------------
# the rename kept the tab wiring
# ---------------------------------------------------------------------------


async def test_panel_keeps_the_plans_tab_id_and_title() -> None:
    """``panel-plans`` is the tab id of arch §10.1; the title is unchanged."""
    from swarmy.tui.state import TAB_IDS

    assert "panel-plans" in TAB_IDS
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(PlanPanel)
        assert panel.id == "panel-plans"
        assert PlanPanel.BORDER_TITLE == "Progress & Plans"
        await pilot.pause()


async def test_columns_split_the_row_in_the_real_app(tmp_path: Path) -> None:
    """The two columns share the row inside the real console: the statistics
    column ends at the panel's right edge (a full-width todo column used to
    push it off-screen) and the bar renders at the column's real width."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.3)
            app.select_tab("panel-plans")  # the dirty-tab model repaints shown tabs only
            await pilot.pause()
            app.state.endpoints = [endpoint(1), endpoint(2), endpoint(3, status="probed")]
            app.state.absorb({"todos": [{"content": "crawl", "status": "completed"}]})
            app.refresh_panels()
            await pilot.pause()
            panel = app.query_one(PlanPanel)
            todos = panel.query_one("#plans-todos", Static)
            stats = panel.query_one("#plans-stats", Static)
            assert todos.region.width < panel.region.width
            assert stats.region.x >= todos.region.right
            assert stats.region.right <= panel.region.right
            text = static_text(stats, width=stats.size.width)
            assert "endpoints explored" in text
            assert "1/3 (33%)" in text
            assert "uptime" in text
    finally:
        await session.close()
