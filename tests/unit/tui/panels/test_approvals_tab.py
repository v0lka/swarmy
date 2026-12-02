"""t46 — the Approvals tab: FIFO table, count badge on the tab label, enter → the card.

Two levels. The panel itself runs on a minimal Textual host fed a
``TuiState`` snapshot cache (rows, masking, cursor retention, the message
on ``enter``). The tab-level behaviour runs on the REAL console through the
Textual harness: the count badge on the strip's label, and ``enter`` on a
row switching to Chat (the stacked layout activates the Chat tab) and
landing the focus on the pinned decision card — the real card of t634
(``tui/chat/approvals.py``), shown by the chat panel once the queue fills.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from rich.markup import escape as rich_escape
from rich.text import Text
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import (
    _session_with_pending_interrupt,
    make_session,
    static_text,
)
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, Tab, Tabs

from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ApprovalCard, ChatInput
from swarmy.tui.help import TAB_LABELS
from swarmy.tui.panels.approvals import (
    APPROVAL_CARD_ID,
    APPROVAL_HINT,
    APPROVALS_TAB_ID,
    APPROVALS_TAB_LABEL,
    ApprovalCardRequested,
    ApprovalsPanel,
    approval_border_title,
    approval_tab_label,
)
from swarmy.tui.state import CHAT_TAB, TAB_IDS, ApprovalItem, SessionView, TuiState

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.unit


def approval(
    request_id: str,
    *,
    tool: str = "http_post",
    origin: str = "profile",
    rule: str = "normal: network-write",
    digest: str = '{"message": "ping"}',
) -> ApprovalItem:
    """One pending request row with exactly the fields the tab renders."""
    return ApprovalItem(
        request_id=request_id,
        interrupt_id=f"{request_id}-interrupt",
        tool=tool,
        args_digest=digest,
        rule_or_profile=rule,
        origin=origin,
    )


def state_with(*items: ApprovalItem) -> TuiState:
    """A snapshot cache carrying the given queue (the facade stays unused)."""
    state = TuiState(cast("SessionView", object()))
    state.approvals = items
    return state


class RecordingRenderer:
    """The §6.8 display renderer stand-in: records every digest it projects."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, digest: str) -> Text:
        self.seen.append(digest)
        return Text(f"<masked> {digest}")


class PanelHost(App[None]):
    """A minimal host for the panel alone (no session, no strip)."""

    def __init__(self, render_text: Callable[[str], Text] | None = None) -> None:
        super().__init__()
        self.render_text = render_text or Text.from_markup
        self.requested: list[str] = []

    def compose(self) -> ComposeResult:
        yield ApprovalsPanel(APPROVALS_TAB_ID, self.render_text)

    def on_approval_card_requested(self, event: ApprovalCardRequested) -> None:
        self.requested.append(event.request_id)


def row_keys(table: DataTable) -> list[str]:
    """The request ids of the table rows, in FIFO (display) order."""
    return [str(key.value) for key in table.rows]


async def feed(host: PanelHost, *items: ApprovalItem) -> None:
    """One refresh pass with the given queue (synchronous: the table is rebuilt inline)."""
    host.query_one(ApprovalsPanel).refresh_state(state_with(*items), cast("SessionView", object()))


# ---------------------------------------------------------------------------
# Label / title formats and the constants they hang on
# ---------------------------------------------------------------------------


def test_tab_label_carries_the_count_only_while_the_queue_is_non_empty() -> None:
    """AC: the badge is the pending count; an empty queue keeps the plain label."""
    assert approval_tab_label(0) == APPROVALS_TAB_LABEL
    assert approval_tab_label(3) == f"{APPROVALS_TAB_LABEL} [bold](3)[/]"
    assert Text.from_markup(approval_tab_label(3)).plain == "Approvals (3)"


def test_border_title_names_the_count_and_where_the_decision_lives() -> None:
    """The panel title tells the operator the queue size and the chat route."""
    assert "empty" in approval_border_title(0)
    assert "Chat" in approval_border_title(0)
    assert "2 pending" in approval_border_title(2)
    assert "enter" in approval_border_title(2)


def test_constants_follow_the_console_strip() -> None:
    """The tab id is one of the strip's tabs and the base label is the strip's."""
    assert APPROVALS_TAB_ID in TAB_IDS
    assert APPROVALS_TAB_LABEL == TAB_LABELS[APPROVALS_TAB_ID]
    assert "decision — in Chat" in APPROVAL_HINT


# ---------------------------------------------------------------------------
# The panel on a minimal host: rows, masking, cursor, enter
# ---------------------------------------------------------------------------


async def test_empty_queue_renders_the_hint_and_the_columns() -> None:
    """AC: no rows, the hint under the table, the five columns in place."""
    host = PanelHost()
    async with host.run_test() as pilot:
        await feed(host)
        panel = host.query_one(ApprovalsPanel)
        table = panel.table
        assert table.row_count == 0
        assert [column.label.plain for column in table.ordered_columns] == [
            "request",
            "tool",
            "origin",
            "rule/profile",
            "args (sanitized)",
        ]
        assert static_text(panel.hint).strip() == APPROVAL_HINT
        assert "empty" in (panel.border_title or "")
        await pilot.pause()


async def test_rows_follow_the_fifo_and_args_go_through_the_masker() -> None:
    """Rows in queue order; tool/origin/rule escaped, args through the §6.8 renderer."""
    renderer = RecordingRenderer()
    host = PanelHost(renderer)
    async with host.run_test():
        first = approval("r1", tool="http_post", origin="module", rule="xss: http_post")
        second = approval("r2", tool="probe_mod_probe", origin="profile", rule="normal: verify")
        await feed(host, first, second)
        table = host.query_one(ApprovalsPanel).table
        assert row_keys(table) == ["r1", "r2"]
        cells = [str(cell) for cell in table.get_row("r1")]
        assert cells[:4] == ["r1", "http_post", "module", "xss: http_post"]
        assert cells[4].startswith("<masked>")  # the sanitized digest, projected
        assert renderer.seen == [first.args_digest, second.args_digest]


async def test_markup_in_tool_names_is_escaped_not_parsed() -> None:
    """F-15 pin for this tab: a poisoned tool name renders literally."""
    host = PanelHost()
    async with host.run_test():
        await feed(host, approval("r1", tool="[bold]evil[/]"))
        table = host.query_one(ApprovalsPanel).table
        # the cell holds the markup-escaped name: DataTable parses str cells as markup
        assert str(table.get_row("r1")[1]) == rich_escape("[bold]evil[/]")


async def test_queue_change_rebuilds_rows_and_keeps_the_cursor_on_its_request() -> None:
    """AC: the table follows the queue; the cursor follows its row key, not its index."""
    host = PanelHost()
    async with host.run_test():
        items = (approval("r1"), approval("r2"), approval("r3"))
        await feed(host, *items)
        table = host.query_one(ApprovalsPanel).table
        table.move_cursor(row=2)
        assert table.cursor_coordinate.row == 2
        # a new request joins the tail: the selection stays on r3
        await feed(host, *items, approval("r4"))
        assert row_keys(table) == ["r1", "r2", "r3", "r4"]
        assert table.cursor_coordinate.row == 2
        assert str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value) == "r3"
        # the head is decided: r3 moves up one row and the cursor follows it
        await feed(host, approval("r2"), approval("r3"), approval("r4"))
        assert table.cursor_coordinate.row == 1
        assert str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value) == "r3"
        # the selected request itself is gone: the cursor stays in range
        await feed(host, approval("r1"))
        assert table.cursor_coordinate.row == 0


async def test_unchanged_queue_does_not_rebuild_the_table() -> None:
    """Issue #33 spirit: the worker's repeated refreshes leave a stable queue alone."""
    host = PanelHost()
    async with host.run_test():
        await feed(host, approval("r1"), approval("r2"))
        table = host.query_one(ApprovalsPanel).table
        calls = {"clears": 0}
        original = table.clear

        def counting_clear(*args: object, **kwargs: object) -> DataTable:
            calls["clears"] += 1
            return original(*args, **kwargs)  # type: ignore[arg-type]

        table.clear = counting_clear  # type: ignore[method-assign]
        host.query_one(ApprovalsPanel).refresh_state(
            state_with(approval("r1"), approval("r2")), cast("SessionView", object())
        )
        host.query_one(ApprovalsPanel).refresh_state(
            state_with(approval("r1"), approval("r2")), cast("SessionView", object())
        )
        assert calls["clears"] == 0
        assert row_keys(table) == ["r1", "r2"]


async def test_enter_on_a_row_posts_the_card_request_for_that_request() -> None:
    """The table's ``enter`` names the request under the cursor (no modal)."""
    host = PanelHost()
    async with host.run_test() as pilot:
        await feed(host, approval("r1"), approval("r2"))
        table = host.query_one(ApprovalsPanel).table
        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert host.requested == ["r2"]
        assert len(host.screen_stack) == 1  # nothing was pushed: no modal


# ---------------------------------------------------------------------------
# The tab on the real console: badge on the strip, enter → Chat + the card
# ---------------------------------------------------------------------------


def approvals_tab(app: SwarmyTui) -> Tab:
    """The Approvals tab widget of the strip."""
    return app.query_one(f"Tab#{APPROVALS_TAB_ID}", Tab)


async def test_badge_follows_the_queue_on_the_real_strip(tmp_path: Path) -> None:
    """AC: the label shows the pending count and drops the badge when the queue empties."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            # The dirty-tab model: only the shown tab's panel is rendered, so
            # the queue is watched on its own tab (what the operator does).
            app.select_tab(APPROVALS_TAB_ID)
            tab = approvals_tab(app)
            assert tab.label_text == "Approvals"
            app.state.approvals = (approval("r1"), approval("r2"))
            app.refresh_panels()
            await pilot.pause()
            assert tab.label_text == "Approvals (2)"
            assert row_keys(app.query_one("#approval-table", DataTable)) == ["r1", "r2"]
            app.state.approvals = (approval("r1"),)
            app.refresh_panels()
            await pilot.pause()
            assert tab.label_text == "Approvals (1)"
            app.state.approvals = ()
            app.refresh_panels()
            await pilot.pause()
            assert tab.label_text == "Approvals"
            assert app.query_one("#approval-table", DataTable).row_count == 0
    finally:
        await session.close()


async def test_unchanged_count_leaves_the_tab_label_alone(tmp_path: Path) -> None:
    """The badge is re-set on change only — not on every batch repaint."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            tab = approvals_tab(app)
            app.state.approvals = (approval("r1"),)
            app.refresh_panels()
            await pilot.pause()
            updates = {"n": 0}
            original = tab.update

            def counting_update(content: object = "") -> None:
                updates["n"] += 1
                original(content)  # type: ignore[arg-type]

            tab.update = counting_update  # type: ignore[method-assign]
            for _ in range(3):
                app.refresh_panels()
            assert updates["n"] == 0
            assert tab.label_text == "Approvals (1)"
    finally:
        await session.close()


async def test_enter_in_stacked_activates_chat_and_focuses_the_card(tmp_path: Path) -> None:
    """AC: in the stacked layout enter switches to the Chat tab and focuses the card."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await wait_until(
                pilot, lambda: app.state.layout_mode == "narrow", what="the stacked layout applied"
            )
            assert app.state.layout_mode == "narrow"
            app.state.approvals = (approval("r1"),)
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            await pilot.pause()
            assert "-chat" not in app.query_one("#body").classes
            card = app.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard)
            # The Chat tab is hidden: the dirty-tab model has not painted the
            # card yet — enter renders it (the next head) before the focus lands.
            assert not app._is_shown(card)
            table = app.query_one("#approval-table", DataTable)
            table.focus()
            await pilot.pause()
            assert app.focused is table
            await pilot.press("enter")
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            assert app.query_one("#tabs", Tabs).active == CHAT_TAB
            assert "-chat" in app.query_one("#body").classes
            assert app._is_shown(card)
            assert card.head_request_id == "r1"
            assert app.focused is card.query_one("#btn-approve", Button)
    finally:
        await session.close()


async def test_enter_focuses_the_approve_button_of_the_real_card(tmp_path: Path) -> None:
    """The card is a plain container: the focus lands on its first control (Approve)."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await pilot.pause()
            app.state.approvals = (approval("r1"),)
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            await pilot.pause()
            app.query_one("#approval-table", DataTable).focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert app.state.active_tab == CHAT_TAB
            assert isinstance(app.focused, Button)
            assert app.focused.id == "btn-approve"
    finally:
        await session.close()


async def test_enter_in_wide_keeps_the_right_tab_and_focuses_the_card(tmp_path: Path) -> None:
    """Wide: the chat column is always shown — only the focus moves to the card."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(
                pilot, lambda: app.state.layout_mode == "wide", what="the wide layout applied"
            )
            assert app.state.layout_mode == "wide"
            app.state.approvals = (approval("r1"),)
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            card = app.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard)
            await pilot.pause()
            assert app._is_shown(card)  # the wide layout paints the card at once
            assert CHAT_TAB not in [tab.id for tab in app.query_one("#tabs", Tabs).query(Tab)]
            app.query_one("#approval-table", DataTable).focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert app.state.right_tab == APPROVALS_TAB_ID
            assert app.query_one("#switcher").current == APPROVALS_TAB_ID
            assert app.focused is card.query_one("#btn-approve", Button)
    finally:
        await session.close()


async def test_enter_without_a_card_lands_on_the_chat_input(tmp_path: Path) -> None:
    """No card on screen (empty queue): enter's hand-off lands on the chat input."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await pilot.pause()
            app.state.approvals = ()
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            await pilot.pause()
            assert not app.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard).display
            assert app.focus_approval_card() is False  # nothing pending: no card to focus
            assert app.state.active_tab == CHAT_TAB
            assert isinstance(app.focused, ChatInput)
            assert app.focused.id == "chat-input"
    finally:
        await session.close()


async def test_hidden_card_is_skipped_for_the_chat_input(tmp_path: Path) -> None:
    """A card that is ``display: none`` must not take the focus (``_is_shown`` rule).

    The real card is shown exactly while the queue is non-empty (a repaint
    re-shows it), so the skip is checked on the target lookup itself, which
    ``focus_approval_card`` runs right after the repaint. The wide layout
    keeps the chat column (and the card) displayed whatever tab is active.
    """
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(
                pilot, lambda: app.state.layout_mode == "wide", what="the wide layout applied"
            )
            assert app.state.layout_mode == "wide"
            app.state.approvals = (approval("r1"),)
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            await pilot.pause()
            card = app.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard)
            assert app._approval_card_target() is not None  # shown: Approve is the target
            card.styles.display = "none"
            assert app._approval_card_target() is None  # hidden: skipped, no repaint between
    finally:
        await session.close()


async def test_stale_request_is_ignored(tmp_path: Path) -> None:
    """A request that is no longer pending never moves the operator (F-21 rule)."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await pilot.pause()
            app.state.approvals = (approval("r1"),)
            app.select_tab(APPROVALS_TAB_ID)
            app.refresh_panels()
            await pilot.pause()
            assert app.focus_approval_card("gone") is False
            assert app.state.active_tab == APPROVALS_TAB_ID
    finally:
        await session.close()


async def test_real_gate_raises_the_badge_and_the_decision_clears_it(tmp_path: Path) -> None:
    """AC end to end: a gated call puts the count on the label; deciding removes it."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app.select_tab(APPROVALS_TAB_ID)  # the gate lands on a shown table (dirty-tab model)
            await pilot.press("1")
            app.query_one("#chat-input", ChatInput).text = "run the gated probe"
            await pilot.press("enter")
            table = app.query_one("#approval-table", DataTable)
            tab = approvals_tab(app)

            def the_queue_shows_the_request() -> bool:
                # the step returns with the interrupt → the queue fills
                return table.row_count == 1 and tab.label_text == "Approvals (1)"

            await wait_until(
                pilot, the_queue_shows_the_request, what="the gated probe queued its approval"
            )
            assert table.row_count == 1
            assert tab.label_text == "Approvals (1)"
            request_id = app.state.approvals[0].request_id
            reader = session.reader
            assert reader is not None
            await app.view.submit_decision(request_id, "approve")
            await app.state.refresh()
            app.refresh_panels()

            async def the_decision_cleared_the_queue() -> bool:
                # the console's queue is a pulled snapshot: wait for the journal too
                return (
                    table.row_count == 0
                    and tab.label_text == "Approvals"
                    and [d.payload.decision for d in await reader.by_type("OperatorDecision")]
                    == ["approve"]
                )

            await wait_until(
                pilot, the_decision_cleared_the_queue, what="the decision cleared the queue"
            )
            assert table.row_count == 0
            assert tab.label_text == "Approvals"
            decisions = await reader.by_type("OperatorDecision")
            assert [decision.payload.decision for decision in decisions] == ["approve"]
    finally:
        await session.close()
