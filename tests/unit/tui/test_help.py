"""t623 — the ``f1`` help modal: registry, rendering and its non-blocking nature.

The registry and the rendering are unit-tested on a bare themed app (the
modal needs the swarmy ``$variables``); the three acceptance criteria run on
a REAL composed session through the Textual harness: ``f1`` opens the
reference with the active tab's section and ``f1``/``esc`` close it with the
focus returning, a batch that lands while the modal is open is folded into
the feed and is on screen after closing, and a HITL request that queues
meanwhile is decidable right after the modal closes.
"""

from __future__ import annotations

import asyncio
from importlib.metadata import version as distribution_version
from typing import TYPE_CHECKING

import pytest
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import (
    GatedModel,
    _session_with_pending_interrupt,
    make_session,
    richlog_text,
    static_text,
    status_text,
    transcript_text,
)
from textual.app import App
from textual.widgets import DataTable, RichLog, Static

from swarmy.events.models import EndpointsDiscoveredPayload, EventSource
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ApprovalCard, ApprovalDecision
from swarmy.tui.help import KEYS, TAB_LABELS, HelpModal, about_line, help_text, sections
from swarmy.tui.state import CHAT_TAB, TAB_IDS
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

FIXED_SECTIONS: tuple[str, ...] = ("global", "chat", "tabs")
#: The about block names the installed distribution's version.
VERSION: str = distribution_version("swarmy")


class _Host(App[None]):
    """A bare app carrying the swarmy theme (the modal's ``$variables``)."""

    def __init__(self) -> None:
        super().__init__()
        register_swarmy_theme(self)


def _focused_id(app: SwarmyTui) -> str | None:
    focused = app.focused
    return (focused.id or type(focused).__name__) if focused is not None else None


def _body(modal: HelpModal) -> str:
    """The rendered key table of the mounted modal."""
    return static_text(modal.query_one("#help-body", Static))


# ---------------------------------------------------------------------------
# the registry and the rendering (no session)
# ---------------------------------------------------------------------------


def test_keys_cover_the_fixed_contexts_and_every_tab() -> None:
    """The registry holds the three fixed sections and one entry per tab id."""
    assert set(FIXED_SECTIONS) <= KEYS.keys()
    assert set(TAB_IDS) <= KEYS.keys()
    assert set(TAB_LABELS) == set(TAB_IDS)
    for context, rows in KEYS.items():
        assert rows, context
        for key, action in rows:
            assert key.strip(), context
            assert action.strip(), context


def test_sections_name_the_active_tab_and_fold_chat_into_it() -> None:
    """Display order: global, chat, tabs, the active tab; Chat active = one table."""
    assert [title for title, _ in sections("panel-approvals")] == [
        "global",
        "chat",
        "tabs",
        "Approvals — active tab",
    ]
    assert [title for title, _ in sections(CHAT_TAB)] == ["global", "tabs", "Chat — active tab"]


def test_help_text_renders_every_row_of_its_sections() -> None:
    """Each section title and each (key, action) row is in the table; nothing else is."""
    for tab_id in TAB_IDS:
        plain = help_text(tab_id).plain
        for title, rows in sections(tab_id):
            assert title in plain
            for key, action in rows:
                assert key in plain
                assert action in plain
        assert not plain.endswith("\n")  # sized to its rows (fits a 23-row terminal)
    other = help_text(CHAT_TAB).plain
    assert "Approvals — active tab" not in other  # only the active tab's section


def test_about_line_names_version_profile_and_mode() -> None:
    """The about block: version, strictness profile, autonomy mode."""
    line = about_line("paranoid", "mission")
    assert VERSION in line
    assert "profile paranoid" in line
    assert "mode mission" in line


def test_modal_swallows_every_key_but_the_close_keys_and_quit() -> None:
    """``check_consume_key``: the console beneath does not react to a key over the reference."""
    modal = HelpModal(active_tab="panel-plans", profile="normal", mode="interactive")
    assert modal.check_consume_key("1", "1") is True  # no tab switch behind the modal
    assert modal.check_consume_key("tab", "\t") is True
    assert modal.check_consume_key("f1", None) is False
    assert modal.check_consume_key("escape", None) is False
    assert modal.check_consume_key("ctrl+q", None) is False  # quit works from anywhere


async def test_modal_renders_title_about_and_the_active_tab_section() -> None:
    """The box: title "swarmy — keys", the about block, the sections of the active tab."""
    app = _Host()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.push_screen(
            HelpModal(active_tab="panel-approvals", profile="paranoid", mode="mission")
        )
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, HelpModal)
        assert static_text(modal.query_one("#help-title", Static)).strip() == "swarmy — keys"
        about = static_text(modal.query_one("#help-about", Static))
        assert VERSION in about
        assert "profile paranoid" in about
        assert "mode mission" in about
        body = _body(modal)
        for title in ("global", "chat", "tabs", "Approvals — active tab"):
            assert title in body
        assert "approve / edit / reject" in body
        assert "Findings — active tab" not in body  # only the active tab's section


async def test_modal_fits_the_short_layout_regime_without_scrolling() -> None:
    """The whole table is visible on a 23-row terminal (the short regime); smaller scrolls."""
    app = _Host()
    async with app.run_test(size=(140, 23)) as pilot:
        await app.push_screen(
            HelpModal(active_tab="panel-trees", profile="normal", mode="interactive")
        )
        await pilot.pause()
        box = app.screen.query_one("#help-box")
        assert box.max_scroll_y == 0
        assert box.region.height <= 23
    app = _Host()
    async with app.run_test(size=(80, 16)) as pilot:
        await app.push_screen(
            HelpModal(active_tab="panel-trees", profile="normal", mode="interactive")
        )
        await pilot.pause()
        box = app.screen.query_one("#help-box")
        assert box.max_scroll_y > 0  # overflowing: the box scrolls instead of clipping
        assert box.region.width <= 80
        assert box.region.height <= 16


# ---------------------------------------------------------------------------
# AC 1 — f1 opens the reference with the active tab's section; esc/f1 close it
# ------------------------------------------------------------------------


async def test_f1_opens_the_active_tab_section_and_f1_or_escape_closes_it(
    tmp_path: Path,
) -> None:
    """Wide layout: the right-hand tab's section; other keys neither close nor leak."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("7")  # Approvals: the active right-hand tab, its table focused
            await pilot.pause()
            assert app.state.right_tab == "panel-approvals"
            assert _focused_id(app) == "approval-table"
            await pilot.press("f1")
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, HelpModal)
            assert len(app.screen_stack) == 2
            body = _body(modal)
            assert "Approvals — active tab" in body
            for title in FIXED_SECTIONS:
                assert title in body
            about = static_text(modal.query_one("#help-about", Static))
            assert "profile normal" in about
            assert "mode interactive" in about
            # a key over the reference neither closes it nor reaches the console beneath
            await pilot.press("2")
            await pilot.press("x")
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            assert app.state.right_tab == "panel-approvals"
            # esc closes; the focus returns to the table the operator left
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, HelpModal)
            assert len(app.screen_stack) == 1
            assert _focused_id(app) == "approval-table"
            # f1 toggles: opens again, closes again
            await pilot.press("f1")
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            await pilot.press("f1")
            await pilot.pause()
            assert not isinstance(app.screen, HelpModal)
            assert _focused_id(app) == "approval-table"
    finally:
        await session.close()


async def test_stacked_chat_tab_shows_the_chat_section(tmp_path: Path) -> None:
    """Stacked layout with Chat active: the active tab's section is the Chat one."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 23)) as pilot:
            await pilot.pause()
            assert app.state.layout_mode == "narrow"
            await pilot.press("1")  # the Chat tab
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            await pilot.press("f1")
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            body = _body(app.screen)
            assert "Chat — active tab" in body
            assert "next / previous agent chip" in body
            assert app.screen.query_one("#help-box").max_scroll_y == 0  # fits the short regime
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# AC 2 — the session is not paused: a deferred batch lands in the feed and
#         is on screen after the modal closes
# ------------------------------------------------------------------------


async def test_help_does_not_pause_the_session_a_deferred_batch_renders_after_closing(
    tmp_path: Path,
) -> None:
    """A step runs under the modal; an event published meanwhile is folded and shown."""
    gate = asyncio.Event()
    session = await make_session(
        tmp_path, model=GatedModel(gate, scripts={}, fallback_reply="ack: after the gate")
    )
    app = SwarmyTui(session, opening_goal="run the probe")
    try:
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.pause()
            runtime = session.runtime
            assert runtime is not None
            await wait_until(
                pilot, lambda: runtime.active_calls == 1, what="the first step entered the model"
            )
            await pilot.press("f1")  # the reference opens over the running step
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            # the deferred event: journaled and published while the modal is open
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
            await wait_until(
                pilot,
                lambda: [item.type for item in app.state.feed].count("EndpointsDiscovered") == 1,
                what="the deferred event reached the feed",
            )
            assert runtime.active_calls == 1  # the step goes on; the modal is not a pause
            assert isinstance(app.screen, HelpModal)
            # the step completes under the modal as well
            gate.set()
            await wait_until(
                pilot,
                lambda: runtime.active_calls == 0,
                lambda: app.state.turns_completed == 1,
                lambda: "ack: after the gate" in transcript_text(app),
                what="the step completed under the modal",
            )
            assert isinstance(app.screen, HelpModal)
            # after closing, everything that arrived meanwhile is on screen
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, HelpModal)
            assert "EndpointsDiscovered" in richlog_text(app.query_one("#activity-log", RichLog))
            transcript = transcript_text(app)
            assert "run the probe" in transcript
            assert "ack: after the gate" in transcript
            assert "turn complete" in status_text(app)
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# AC 3 — the modal does not block the HITL card: the decision is taken after closing
# ------------------------------------------------------------------------


async def test_help_does_not_block_the_hitl_card_the_decision_follows_the_closing(
    tmp_path: Path,
) -> None:
    """A gated probe queues its approval under the open help; it is decided after esc.

    The decision is served through the app's own decision handler (the
    funnel every decision path — the pinned card's buttons — feeds), so the
    test does not depend on which widget posted it.
    """
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.pause()
            app.select_tab(
                "panel-approvals"
            )  # the queue is watched on its own tab (dirty-tab model)
            await pilot.press("f1")  # the reference is open when the gated probe is requested
            await pilot.pause()
            assert isinstance(app.screen, HelpModal)
            # the mission starts through the facade (the modal owns the keyboard)
            await app.view.send_operator_message("run the gated probe")
            app.state.kick()
            table = app.query_one("#approval-table", DataTable)
            await wait_until(
                pilot,
                lambda: table.row_count == 1,
                lambda: "waiting for operator approval" in status_text(app),
                what="the gated probe queued its approval",
            )
            assert isinstance(app.screen, HelpModal)  # nothing forced its way over it
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1  # the console has the keyboard back
            assert table.row_count == 1  # and the request is still there to decide
            request_id = app.state.approvals[0].request_id
            await app._serve_decision(ApprovalDecision(request_id=request_id, decision="approve"))
            reader = session.reader
            assert reader is not None

            async def the_approved_probe_completed() -> bool:
                # the console's queue is a pulled snapshot: wait for the journal too
                return (
                    not app.query_one(ApprovalCard).display
                    and table.row_count == 0
                    and len(await reader.by_type("TaskCompleted")) == 1
                )

            await wait_until(
                pilot, the_approved_probe_completed, what="the approved probe completed"
            )
            assert not app.query_one(ApprovalCard).display  # the card hid with the queue
            assert table.row_count == 0  # the FIFO drained
            decisions = await reader.by_type("OperatorDecision")
            assert [item.payload.decision for item in decisions] == ["approve"]
            assert len(await reader.by_type("TaskCompleted")) == 1
            assert "turn complete" in status_text(app)  # the console is alive and idle
    finally:
        await session.close()
