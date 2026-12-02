"""t622 — the two-regime console: layout, resize preservation, keys (harness).

Every acceptance criterion runs on a REAL composed session through the
Textual harness: the wide two-column layout (>= 100 x 24), the stacked
layout of narrow/short terminals with the single [Chat | Activity | ...]
strip, the operator's choices surviving a resize round trip, the worker
serving batches across resizes, and the global keys working from every
focus — including while the operator types in the chat input.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import (
    GatedModel,
    make_session,
    richlog_text,
    static_text,
    status_text,
    transcript_text,
)
from textual.widgets import ContentSwitcher, RichLog, Tab, Tabs

from swarmy.events.models import EndpointsDiscoveredPayload, EventSource
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ChatInput, Transcript
from swarmy.tui.help import TAB_LABELS, HelpModal
from swarmy.tui.state import (
    CHAT_TAB,
    RIGHT_TAB_IDS,
    TAB_IDS,
    WIDE_MIN_HEIGHT,
    WIDE_MIN_WIDTH,
    layout_mode_for,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

RIGHT_TABS: list[str] = list(RIGHT_TAB_IDS)
ALL_TABS: list[str] = list(TAB_IDS)


def _tabs(app: SwarmyTui) -> list[str]:
    """The tab ids of the strip, in order."""
    return [tab.id or "" for tab in app.query_one("#tabs", Tabs).query(Tab)]


def _shown(app: SwarmyTui, selector: str) -> bool:
    """Whether the widget (and every ancestor) is displayed."""
    return app._is_shown(app.query_one(selector))


def _focused_id(app: SwarmyTui) -> str | None:
    focused = app.focused
    return (focused.id or type(focused).__name__) if focused is not None else None


async def _publish_endpoint_event(app: SwarmyTui) -> None:
    """One journal + bus event, as the platform would emit it."""
    session = app.view.session
    journal, bus = session.journal, session.bus
    assert journal is not None
    assert bus is not None
    envelope = await journal.append(
        type="EndpointsDiscovered",
        source=EventSource.PLATFORM,
        source_detail="test",
        correlation_id="",
        payload=EndpointsDiscoveredPayload(endpoints=[], out_of_scope_count=0),
    )
    await bus.publish(envelope)


# ---------------------------------------------------------------------------
# The regimes (arch §10.1 breakpoints: 100 columns, 24 rows)
# ---------------------------------------------------------------------------


def test_layout_mode_thresholds_match_the_breakpoints() -> None:
    """``layout_mode_for`` and the breakpoint tables name the same rule."""
    assert SwarmyTui.HORIZONTAL_BREAKPOINTS == [
        (0, "-narrow"),
        (WIDE_MIN_WIDTH, "-wide"),
    ]
    assert SwarmyTui.VERTICAL_BREAKPOINTS == [
        (0, "-short"),
        (WIDE_MIN_HEIGHT, "-tall"),
    ]
    assert (WIDE_MIN_WIDTH, WIDE_MIN_HEIGHT) == (100, 24)
    assert layout_mode_for((140, 40)) == "wide"
    assert layout_mode_for((100, 24)) == "wide"  # the inclusive corner
    assert layout_mode_for((99, 40)) == "narrow"
    assert layout_mode_for((140, 23)) == "short"
    assert layout_mode_for((99, 23)) == "narrow"  # width is the stronger constraint
    assert layout_mode_for((0, 0)) == "narrow"


async def test_wide_terminal_two_columns_with_header_and_footer(tmp_path: Path) -> None:
    """AC: at 140x40 the chat column (1fr) beside the tabbed block (2fr), header + footer."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            assert app.state.layout_mode == "wide"
            assert app.query_one("#body").classes == {"-wide"}
            assert {"-wide", "-tall"} <= app.screen.classes
            # two columns: chat shown, right block shown, ~1:2
            assert _shown(app, "#chat-column")
            assert _shown(app, "#right-block")
            chat = app.query_one("#chat-column").size.width
            right = app.query_one("#right-block").size.width
            assert chat > 0
            assert abs(right - 2 * chat) <= 2, (chat, right)
            # the strip heads the right block only: no Chat tab in the wide layout
            assert _tabs(app) == RIGHT_TABS
            assert app.query_one("#tabs", Tabs).active == "panel-activity"
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-activity"
            # the header: target, clock, elapsed, profile/mode and the liveness line
            assert "127.0.0.1" in static_text(app.query_one("#header-target"))
            clock = static_text(app.query_one("#header-clock")).strip()
            assert len(clock) == 8  # HH:MM:SS
            assert clock[2] == ":"
            assert static_text(app.query_one("#header-elapsed")).startswith("elapsed 00:00:")
            assert (
                static_text(app.query_one("#header-profile")).strip()
                == "profile=normal mode=interactive"
            )
            assert "idle" in status_text(app)
            assert "ctrl+q" in static_text(app.query_one("#footer"))
            # the six panels all exist (D10) — five in the switcher, chat in its column
            for panel_id in RIGHT_TABS:
                assert app.query_one(f"#{panel_id}") is not None
            assert app.query_one("#panel-chat") is not None
    finally:
        await session.close()


async def test_narrow_terminal_stacks_with_the_chat_tab_first(tmp_path: Path) -> None:
    """AC: at 99x40 the stacked layout — [Chat | Activity | ...], Chat active."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await pilot.pause()
            assert app.state.layout_mode == "narrow"
            assert app.query_one("#body").classes == {"-narrow", "-stacked", "-chat"}
            assert {"-narrow", "-tall"} <= app.screen.classes
            assert _tabs(app) == ALL_TABS
            assert app.state.active_tab == CHAT_TAB
            assert app.query_one("#tabs", Tabs).active == CHAT_TAB
            # the chat column IS the content of the Chat tab; the right block waits
            assert _shown(app, "#chat-column")
            assert not _shown(app, "#right-block")
            assert app.query_one("#tabs").region.width == 99  # the strip spans the body
            # narrow: the clock and the elapsed time give way to the target
            assert not _shown(app, "#header-clock")
            assert not _shown(app, "#header-elapsed")
            assert _shown(app, "#header-target")
            assert _shown(app, "#status-bar")
            assert "ctrl+q" in static_text(app.query_one("#footer"))
    finally:
        await session.close()


async def test_short_terminal_stacks_even_when_wide(tmp_path: Path) -> None:
    """AC: at 140x23 the stacked layout (fewer than 24 rows)."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 23)) as pilot:
            await pilot.pause()
            assert app.state.layout_mode == "short"
            assert app.query_one("#body").classes == {"-short", "-stacked", "-chat"}
            assert {"-wide", "-short"} <= app.screen.classes
            assert _tabs(app) == ALL_TABS
            assert app.state.active_tab == CHAT_TAB
            assert _shown(app, "#chat-column")
            assert not _shown(app, "#right-block")
    finally:
        await session.close()


async def test_selecting_a_right_tab_in_the_stacked_layout(tmp_path: Path) -> None:
    """In the stacked layout a right tab shows the right block and hides the chat."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await pilot.pause()
            await pilot.press("3")  # Findings: the digit shows its tab and focuses its table
            await pilot.pause()
            assert app.state.active_tab == "panel-findings"
            assert app.query_one("#tabs", Tabs).active == "panel-findings"
            assert not _shown(app, "#chat-column")
            assert _shown(app, "#right-block")
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-findings"
            assert _focused_id(app) == "finding-table"
            # back to Chat: the column returns under the strip
            await pilot.press("1")
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            assert _shown(app, "#chat-column")
            assert not _shown(app, "#right-block")
            assert _focused_id(app) == "chat-input"
    finally:
        await session.close()


async def test_right_tabs_follow_the_approved_order_and_digits_open_them(tmp_path: Path) -> None:
    """The strip carries Activity · Findings · Endpoints · Trees · Plans · Approvals · Session (D6).

    The first three digits are exercised by the neighbours; this pins the
    order of the whole right-hand strip and that digits 4-8 open the five
    tabs they label, with each tab's own focus target.
    """
    assert TAB_IDS == (
        "panel-chat",
        "panel-activity",
        "panel-findings",
        "panel-endpoints",
        "panel-trees",
        "panel-plans",
        "panel-approvals",
        "panel-session",
    )
    assert TAB_LABELS["panel-endpoints"] == "Endpoints"
    assert TAB_LABELS["panel-session"] == "Session"
    assert RIGHT_TAB_IDS[0] == "panel-activity"
    assert RIGHT_TAB_IDS[-1] == "panel-session"
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            assert _tabs(app) == RIGHT_TABS
            assert [tab.label_text for tab in app.query_one("#tabs", Tabs).query(Tab)] == [
                TAB_LABELS[tab_id] for tab_id in RIGHT_TABS
            ]
            for digit, tab_id, target in (
                ("4", "panel-endpoints", "endpoints-table"),
                ("5", "panel-trees", "attack-tree"),
                ("6", "panel-plans", ""),
                ("7", "panel-approvals", "approval-table"),
                ("8", "panel-session", ""),
            ):
                await pilot.press(digit)
                await pilot.pause()
                assert app.state.right_tab == tab_id
                assert app.query_one("#switcher", ContentSwitcher).current == tab_id
                if target:
                    assert _focused_id(app) == target
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# A resize round trip keeps the operator's choices
# ---------------------------------------------------------------------------


async def test_resize_round_trip_keeps_tab_agent_and_draft(tmp_path: Path) -> None:
    """AC: switching wide <-> stacked preserves the active tab and the inspected agent.

    The draft in the chat input survives too: nothing that holds operator
    state is re-parented by a relayout (see the app module docstring).
    """
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.state.subagent_transcripts["probe_mod"] = ["task: probe", "done"]
            app.refresh_panels()
            # the operator's choices: the Findings tab, a subagent transcript, a draft
            await pilot.press("3")
            await pilot.pause()
            # The draft is typed for the orchestrator first: a finished
            # delegation's composer is disabled (a nudge cannot reach it), and
            # the type-anywhere route takes no text into a disabled field.
            chat_input = app.query_one("#chat-input", ChatInput)
            chat_input.focus()
            await pilot.pause()
            for char in "half typed":
                await pilot.press("space" if char == " " else char)
            await pilot.pause()
            assert chat_input.text == "half typed"
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert app.state.selected_agent == "probe_mod"
            assert app.query_one("#panel-chat").target == "probe_mod"
            assert chat_input.disabled  # the transcript chip is a finished delegation
            assert chat_input.text == "half typed"  # the draft survived the target switch

            await pilot.resize_terminal(99, 40)
            await pilot.pause()
            assert app.state.layout_mode == "narrow"
            assert _tabs(app) == ALL_TABS
            # the active tab is preserved: Findings stays active in the strip
            assert app.state.active_tab == "panel-findings"
            assert app.query_one("#tabs", Tabs).active == "panel-findings"
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-findings"
            assert not _shown(app, "#chat-column")
            assert _shown(app, "#right-block")
            assert app.query_one("#chat-input", ChatInput) is chat_input
            assert chat_input.text == "half typed"  # the draft is intact
            assert app.state.selected_agent == "probe_mod"
            assert app.query_one("#panel-chat").target == "probe_mod"

            # back wide: the chat column returns, the right block keeps Findings
            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            assert app.state.layout_mode == "wide"
            assert _tabs(app) == RIGHT_TABS
            assert _shown(app, "#chat-column")
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-findings"
            assert chat_input.text == "half typed"
            assert app.state.selected_agent == "probe_mod"

            # Chat chosen in the stacked layout, then wide, then stacked again:
            # the Chat tab is active again — the choice survived the round trip
            await pilot.resize_terminal(99, 40)
            await pilot.pause()
            await pilot.press("1")
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB  # remembered while wide
            assert _shown(app, "#chat-column")
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-findings"
            await pilot.resize_terminal(140, 23)
            await pilot.pause()
            assert app.state.layout_mode == "short"
            assert app.query_one("#tabs", Tabs).active == CHAT_TAB
            assert _shown(app, "#chat-column")
            assert not _shown(app, "#right-block")
    finally:
        await session.close()


async def test_tab_click_in_the_strip_records_the_choice(tmp_path: Path) -> None:
    """Mouse: activating a tab on the strip (what a click does) is an operator choice."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.query_one(
                "#tabs", Tabs
            ).active = "panel-trees"  # the Tabs widget posts TabActivated
            await pilot.pause()
            assert app.state.active_tab == "panel-trees"
            assert app.query_one("#switcher", ContentSwitcher).current == "panel-trees"
            assert app.query_one("#panel-trees").display
            assert not app.query_one("#panel-activity").display
    finally:
        await session.close()


async def test_rapid_resizes_do_not_interleave(tmp_path: Path) -> None:
    """A burst of resizes settles on the final regime with a consistent strip."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            for size in ((99, 40), (140, 40), (140, 23), (99, 23), (120, 44)):
                await pilot.resize_terminal(*size)
            await wait_until(
                pilot,
                lambda: (
                    app.state.layout_mode == "wide"
                    and _tabs(app) == RIGHT_TABS
                    and _shown(app, "#chat-column")
                    and _shown(app, "#right-block")
                ),
                what="the resize burst settled on the wide regime",
            )
            assert app._dom_mode == "wide"
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# The worker keeps serving batches across resizes
# ---------------------------------------------------------------------------


async def test_worker_serves_batches_across_resizes(tmp_path: Path) -> None:
    """AC: events published after (and during) resizes reach the panels; the step survives.

    A gated model keeps the orchestrator step running while the terminal is
    resized wide -> stacked -> wide; an event landing mid-step shows in the
    feed right after the relayout, and the step completes normally.
    """
    gate = asyncio.Event()
    session = await make_session(
        tmp_path, model=GatedModel(gate, scripts={}, fallback_reply="ack: after the resize")
    )
    app = SwarmyTui(session, opening_goal="run the probe")
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            runtime = session.runtime
            assert runtime is not None
            await wait_until(
                pilot, lambda: runtime.active_calls == 1, what="the step entered the model"
            )
            await pilot.resize_terminal(99, 40)
            await pilot.pause()
            app.select_tab(CHAT_TAB)  # stacked: Chat hides the right block (Activity)
            await pilot.pause()
            await _publish_endpoint_event(app)
            activity = app.query_one("#activity-log", RichLog)
            # the worker folds the event into the feed (so the backlog below is real)…
            await wait_until(
                pilot,
                lambda: any(item.type == "EndpointsDiscovered" for item in app.state.feed),
                what="the mid-step event reached the feed",
            )
            # Stacked with Chat active, the Activity tab is hidden: the dirty-tab
            # model paints nothing there — the event waits as a stale flag, and
            # activating the tab renders the backlog exactly once.
            # (the log keeps its pre-resize content; the new event is simply not appended)
            assert richlog_text(activity).count("EndpointsDiscovered") == 0
            app.select_tab("panel-activity")  # the Activity tab (the input owns the digits)
            await wait_until(
                pilot,
                lambda: richlog_text(activity).count("EndpointsDiscovered") == 1,
                what="the hidden tab's backlog rendered once",
            )
            assert runtime.active_calls == 1  # the resize did not disturb the step
            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            await _publish_endpoint_event(app)
            await wait_until(
                pilot,
                lambda: richlog_text(activity).count("EndpointsDiscovered") == 2,
                what="the second event reached the relaid-out activity log",
            )
            assert runtime.active_calls == 1
            gate.set()
            await wait_until(
                pilot,
                lambda: runtime.active_calls == 0,
                lambda: "ack: after the resize" in transcript_text(app),
                lambda: "turn complete" in status_text(app),
                what="the step completed across the resizes",
            )
    finally:
        await session.close()


async def test_completion_toast_once_per_turn_in_the_stacked_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC: one completion toast per finished turn, in the stacked layout too."""
    from tests.helpers.fake_models import final_reply

    session = await make_session(tmp_path, {"orchestrator": [final_reply("ack: done")]})
    app = SwarmyTui(session, opening_goal="run the probe")
    toasts: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **kwargs: toasts.append(str(message)))
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await wait_until(
                pilot, lambda: "turn complete" in status_text(app), what="the turn completed"
            )
            assert app.state.turns_completed == 1
            # five more liveness ticks must not re-toast: counted, not slept through
            ticks = {"n": 0}
            original_tick = app._refresh_status_bar

            def counting_tick() -> None:
                ticks["n"] += 1
                original_tick()

            # ``_tick`` looks the status-bar repaint up on ``self`` at each firing
            monkeypatch.setattr(app, "_refresh_status_bar", counting_tick)
            await wait_until(pilot, lambda: ticks["n"] >= 5, what="five liveness ticks passed")
            completions = [t for t in toasts if "turn complete" in t]
            assert completions == ["Orchestrator turn complete — nothing pending"]
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# Keys: the focus cycle and the global keys, from every focus
# ---------------------------------------------------------------------------


async def test_tab_cycles_input_agents_tabs_active_panel(tmp_path: Path) -> None:
    """AC: tab/shift+tab cycle the focus: input -> agent ribbon -> tabs -> active panel."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            assert _focused_id(app) == "chat-log"  # the transcript opens focused
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "chat-input"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "agent-ribbon"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "tabs"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "delegation-table"  # the active panel (Activity)
            # the panel's other controls follow its target: the filter chips,
            # then the feed log (help: "reach the filter chips")
            for control in (
                "filter-all",
                "filter-http",
                "filter-task",
                "filter-guardrail",
                "filter-memory",
                "activity-log",
            ):
                await pilot.press("tab")
                await pilot.pause()
                assert _focused_id(app) == control
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "chat-input"  # wrapped around
            await pilot.press("shift+tab")
            await pilot.pause()
            assert _focused_id(app) == "activity-log"  # back into the panel's last control
            for _ in range(7):  # back through the chips and the table to the strip
                await pilot.press("shift+tab")
            await pilot.pause()
            assert _focused_id(app) == "tabs"
            # stacked with Chat active: the transcript is the active panel's stop
            await pilot.resize_terminal(99, 40)
            await pilot.pause()
            await pilot.press("1")  # the Chat tab (the digit works from the strip too)
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            app.query_one("#chat-input", ChatInput).focus()
            await pilot.pause()
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "agent-ribbon"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "tabs"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "chat-log"
            await pilot.press("tab")
            await pilot.pause()
            assert _focused_id(app) == "chat-input"
    finally:
        await session.close()


async def test_global_keys_work_while_typing_in_the_chat_input(tmp_path: Path) -> None:
    """AC: the global keys fire from the chat input and never fight the text entry."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.state.subagent_transcripts["probe_mod"] = ["task: probe"]
            app.refresh_panels()
            chat_input = app.query_one("#chat-input", ChatInput)
            chat_input.focus()
            await pilot.pause()
            # digits typed in the input are text, not navigation
            before_tab = app.state.active_tab  # Activity: the strip's first tab
            await pilot.press("5")
            await pilot.pause()
            assert chat_input.text == "5"
            assert app.state.active_tab == before_tab
            # ctrl+right / ctrl+left switch the strip's tabs from the input
            assert before_tab == "panel-activity"
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert app.state.active_tab == "panel-findings"
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert app.state.active_tab == "panel-endpoints"
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert app.state.active_tab == "panel-findings"
            assert _focused_id(app) == "chat-input"  # the typing focus stays
            assert chat_input.text == "5"  # and the draft is untouched
            # ctrl+t inspects the next agent transcript
            await pilot.press("ctrl+t")
            await pilot.pause()
            assert app.state.selected_agent == "probe_mod"
            assert app.query_one("#panel-chat").target == "probe_mod"
            # f1 opens the help; escape (or f1) closes it
            await pilot.press("f1")
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            assert len(app.screen_stack) == 2
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, HelpModal)
            assert len(app.screen_stack) == 1
            # the digits still navigate when a text field is NOT focused
            app.query_one("#chat-log", Transcript).focus()
            await pilot.pause()
            await pilot.press("2")
            await pilot.pause()
            assert _focused_id(app) == "delegation-table"
    finally:
        await session.close()


async def test_ctrl_arrow_tabs_wrap_within_the_regime(tmp_path: Path) -> None:
    """ctrl+left/right cycle the tabs available in the current regime (wrap-around)."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("2")  # Activity, the first right tab
            await pilot.pause()
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert app.state.active_tab == "panel-session"  # wraps to the last right tab
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert app.state.active_tab == "panel-activity"
            # stacked: the cycle includes the Chat tab
            await pilot.resize_terminal(99, 40)
            await pilot.pause()
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            assert _shown(app, "#chat-column")
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert app.state.active_tab == "panel-session"  # the last tab of the strip
    finally:
        await session.close()


async def test_agent_chips_click_and_ribbon_arrows(tmp_path: Path) -> None:
    """Mouse: a chip click selects the agent; left/right on the ribbon cycle it."""
    from textual import events

    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.state.subagent_transcripts["probe_mod"] = ["task: probe"]
            app.refresh_panels()
            await pilot.pause()
            chips = app.query("#agent-ribbon .agent-chip")
            assert [chip.agent for chip in chips] == ["orchestrator", "probe_mod"]
            selected = app.query("#agent-ribbon .agent-chip.-selected")
            assert [chip.agent for chip in selected] == ["orchestrator"]
            chips[1].post_message(
                events.Click(
                    widget=chips[1],
                    x=0,
                    y=0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                )
            )
            await pilot.pause()
            assert app.state.selected_agent == "probe_mod"
            assert app.query_one("#panel-chat").target == "probe_mod"
            assert [chip.agent for chip in app.query("#agent-ribbon .agent-chip.-selected")] == [
                "probe_mod"
            ]
            app.query_one("#agent-ribbon").focus()
            await pilot.pause()
            await pilot.press("right")  # wraps back to the orchestrator
            await pilot.pause()
            assert app.state.selected_agent == "orchestrator"
            await pilot.press("left")
            await pilot.pause()
            assert app.state.selected_agent == "probe_mod"
    finally:
        await session.close()


async def test_quit_works_from_the_stacked_layout(tmp_path: Path) -> None:
    """ctrl+q: the session is released from either regime (the existing exit path)."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(99, 40)) as pilot:
        await pilot.pause()
        assert app.state.layout_mode == "narrow"
        await pilot.press("ctrl+q")
        await pilot.pause()
    assert app.return_code == 0
    assert app._status_timer is None
    await session.close()


# ---------------------------------------------------------------------------
# TuiState: the selection vocabulary (pure unit)
# ---------------------------------------------------------------------------


def test_state_tab_and_agent_selection_rules() -> None:
    """select_tab/right_tab/cycle_agent: the preserved choices and their edge rules."""
    from types import SimpleNamespace

    from swarmy.tui.state import TuiState

    state = TuiState(SimpleNamespace())  # type: ignore[arg-type]
    assert state.layout_mode == "wide"
    assert state.active_tab == CHAT_TAB
    assert state.right_tab == "panel-activity"  # the default right-hand tab
    assert state.selected_agent == "orchestrator"
    assert state.known_agents() == ("orchestrator",)
    assert state.cycle_agent() == "orchestrator"  # alone: wraps onto itself
    state.select_tab("panel-findings")
    assert state.right_tab == "panel-findings"
    state.select_tab(CHAT_TAB)
    assert state.active_tab == CHAT_TAB
    assert state.right_tab == "panel-findings"  # remembered while Chat is active
    with pytest.raises(ValueError, match="unknown tab"):
        state.select_tab("panel-nope")
    assert state.set_layout_mode("narrow") is True
    assert state.set_layout_mode("narrow") is False
    assert state.layout_mode == "narrow"
    state.subagent_transcripts["b_mod"] = ["x"]
    state.subagent_transcripts["a_mod"] = ["y"]
    assert state.known_agents() == ("orchestrator", "a_mod", "b_mod")
    assert state.cycle_agent(1) == "a_mod"
    assert state.cycle_agent(1) == "b_mod"
    assert state.cycle_agent(1) == "orchestrator"  # wrap
    assert state.cycle_agent(-1) == "b_mod"
    state.select_agent("a_mod")
    assert state.selected_agent == "a_mod"
    state.selected_agent = "gone_mod"  # a vanished agent falls back to the first...
    assert state.cycle_agent(0) == "orchestrator"
    state.selected_agent = "gone_mod"
    assert state.cycle_agent() == "a_mod"  # ...and the requested step is applied from there
