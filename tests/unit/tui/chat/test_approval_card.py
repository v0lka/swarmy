"""t634 — the pinned HITL approval card over the chat input.

Two levels. The card itself runs on a minimal Textual host fed a
``TuiState`` snapshot cache (visibility, the FIFO head and its counter, the
masked collapsed args, the inline edit form and its validation, the F-21
busy state and its settle). The console-level behaviour runs on the REAL
console through the Textual harness: the card pinned above the input and
hidden on an empty queue, ``enter`` on an Approvals row landing on Approve
and the decision draining the FIFO, the double-Enter guard (F-21), the
stale-decision warning toast and re-sync, the arrival toast, the header
line and the in-card ``tab`` walk.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import (
    SECRET_VALUE,
    _session_with_pending_interrupt,
    is_shown,
    make_session,
    static_text,
    status_text,
)
from textual import on
from textual.app import App, ComposeResult
from textual.widget import Widget
from textual.widgets import Button, Collapsible, DataTable, RichLog, Static, TextArea
from textual.widgets.collapsible import CollapsibleTitle

from swarmy.core.config import SecretsConfig
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ApprovalCard, ApprovalDecision, ChatInput
from swarmy.tui.chat.approvals import ARGS_TITLE, ARGS_TITLE_TRUNCATED, EDIT_REFUSED, editable_args
from swarmy.tui.panels.approvals import APPROVAL_CARD_ID, APPROVALS_TAB_ID
from swarmy.tui.state import CHAT_TAB, ApprovalItem, SessionView, TuiState
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

pytestmark = pytest.mark.unit

#: The gated tool of the harness's pending-interrupt session (``probe_mod``).
GATED_TOOL = "probe_mod_probe"


def approval(
    request_id: str,
    *,
    tool: str = "http_post",
    origin: str = "profile",
    rule: str = "normal: network-write",
    digest: str = '{"message": "ping"}',
) -> ApprovalItem:
    """One pending request row with exactly the fields the card renders."""
    return ApprovalItem(
        request_id=request_id,
        interrupt_id=f"{request_id}-interrupt",
        tool=tool,
        args_digest=digest,
        rule_or_profile=rule,
        origin=origin,
    )


def title_text(card: ApprovalCard) -> str:
    """The card's border title as plain text (it is a Rich ``Text``, never markup)."""
    title = card.border_title
    return title.plain if hasattr(title, "plain") else str(title)


def focused_id(app: SwarmyTui) -> str | None:
    """The DOM id of the focused widget (``None`` when nothing has the focus)."""
    focused = app.focused
    return None if focused is None else focused.id


def first_focusable(card: ApprovalCard) -> Widget | None:
    """The card's first focusable descendant in DOM order (the landing target)."""
    for widget in card.walk_children(Widget):
        if widget.focusable:
            return widget
    return None


@pytest.fixture(autouse=True)
def toasts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str]]:
    """Record every toast of the console under test instead of raising a real one.

    The arrival / stale toasts are asserted through this recorder; a live
    ``ToastRack`` timer is not what these tests are about.
    """
    recorded: list[tuple[str | None, str]] = []
    monkeypatch.setattr(
        SwarmyTui,
        "notify",
        lambda self, message, **kwargs: recorded.append((kwargs.get("severity"), str(message))),
    )
    return recorded


class _Host(App[None]):
    """The card alone, with the swarmy theme and a decision recorder."""

    def __init__(self) -> None:
        super().__init__()
        register_swarmy_theme(self)
        self.decisions: list[ApprovalDecision] = []

    def compose(self) -> ComposeResult:
        yield ApprovalCard(APPROVAL_CARD_ID)

    @on(ApprovalCard.DecisionRequested)
    def _record(self, event: ApprovalCard.DecisionRequested) -> None:
        self.decisions.append(event.decision)


# ---------------------------------------------------------------------------
# The decision model (moved from the modal: D9 boundary, Issue #45)
# ---------------------------------------------------------------------------


def test_approval_decision_accepts_nested_json() -> None:
    """Issue #45 (model level): edited args may hold nested dicts/lists."""
    decision = ApprovalDecision(
        request_id="r",
        decision="edit",
        edited_args={
            "url": "http://127.0.0.1:9/",
            "headers": {"X-A": "1"},
            "evidence_refs": [1, 2, {"k": None}],
        },
    )
    assert decision.edited_args is not None
    assert decision.edited_args["headers"] == {"X-A": "1"}


def test_approval_decision_rejects_non_json_edited_args() -> None:
    """The recursive JSON-shape validator refuses non-JSON values (D9)."""
    with pytest.raises(ValidationError):
        ApprovalDecision(request_id="r", decision="edit", edited_args={"x": object()})


# ---------------------------------------------------------------------------
# The card on a minimal host: visibility, head, args, edit form, busy state
# ---------------------------------------------------------------------------


async def test_card_hides_on_an_empty_queue_and_shows_the_head_with_a_counter(
    tmp_path: Path,
) -> None:
    """AC: visible only with a pending queue; the head of the FIFO and ``1 of N pending``."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            await pilot.pause()
            assert not card.display  # nothing pending: no card
            state.approvals = (approval("r1"), approval("r2"), approval("r3"))
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.display
            assert card.head_request_id == "r1"  # the FIFO head, not the tail
            assert "approval 1 of 3 pending" in title_text(card)
            details = static_text(card.query_one("#approval-details", Static))
            assert "gate profile" in details
            assert "normal: network-write" in details
            assert "r1" in details
            assert "http_post" in title_text(card)
    finally:
        await session.close()


async def test_card_advances_to_the_next_head_then_hides(tmp_path: Path) -> None:
    """AC: after a decision the next card is shown; an empty queue hides it."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"), approval("r2"))
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.head_request_id == "r1"
            assert "1 of 2" in title_text(card)
            state.approvals = (approval("r2"),)
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.display
            assert card.head_request_id == "r2"
            assert "approval 1 of 1 pending" in title_text(card)
            state.approvals = ()
            card.refresh_state(state, view)
            await pilot.pause()
            assert not card.display
            assert card.head_request_id is None
    finally:
        await session.close()


async def test_args_are_masked_and_collapsed_until_expanded(tmp_path: Path) -> None:
    """AC: args are masked (§6.8), collapsed by default and expand on a click."""
    session = await make_session(
        tmp_path, secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE})
    )
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (
                approval(
                    "r1",
                    digest='{"headers": {"X-Token": "'
                    + SECRET_VALUE
                    + '"}, "url": "http://127.0.0.1:9/x"}',
                ),
            )
            card.refresh_state(state, view)
            await pilot.pause()
            collapsible = card.query_one("#approval-args", Collapsible)
            assert collapsible.collapsed  # collapsed until the operator asks
            body = static_text(card.query_one("#approval-args-body", Static))
            assert SECRET_VALUE not in body  # masked on the card (§6.8)
            assert "masked" in body
            assert "http://127.0.0.1:9/x" in body  # the rest of the args stay readable
            assert "url=http://127.0.0.1:9/x" in title_text(card)  # key arg headline
            await pilot.click("#approval-args CollapsibleTitle")
            await pilot.pause()
            assert not collapsible.collapsed  # expanded: the args are on screen
            assert is_shown(card.query_one("#approval-args-body", Static))
    finally:
        await session.close()


async def test_hostile_tool_name_is_a_literal_on_the_card(tmp_path: Path) -> None:
    """F-13 pin: a markup-looking tool name never raises MarkupError on the card."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1", tool="[/tool]"),)
            card.refresh_state(state, view)
            await pilot.pause()
            assert "[/tool]" in title_text(card)
    finally:
        await session.close()


async def test_approve_button_is_the_landing_target(tmp_path: Path) -> None:
    """t46 contract: the card's first focusable child is Approve, not the args toggle."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"),)
            card.refresh_state(state, view)
            await wait_until(
                pilot,
                lambda: card.query_one(CollapsibleTitle).can_focus is False,
                what="the post-mount disarm of the args toggle",
            )
            assert card.query_one(CollapsibleTitle).can_focus is False
            target = first_focusable(card)
            assert target is not None
            assert target.id == "btn-approve"
    finally:
        await session.close()


async def test_approve_and_reject_post_the_head_and_go_busy_until_settled(
    tmp_path: Path,
) -> None:
    """AC: Approve/Reject post ``submit_decision``'s request id; busy blocks repeats (F-21)."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"), approval("r2"))
            card.refresh_state(state, view)
            await pilot.pause()
            approve = card.query_one("#btn-approve", Button)
            edit = card.query_one("#btn-edit", Button)
            reject = card.query_one("#btn-reject", Button)
            approve.press()

            def the_approve_press_went_busy() -> bool:
                return (
                    [(d.request_id, d.decision) for d in app.decisions] == [("r1", "approve")]
                    and card.busy
                    and approve.disabled
                    and edit.disabled
                    and reject.disabled
                )

            await wait_until(pilot, the_approve_press_went_busy, what="the approve press went busy")
            assert [(d.request_id, d.decision) for d in app.decisions] == [("r1", "approve")]
            assert card.busy
            assert approve.disabled
            assert edit.disabled
            assert reject.disabled
            # A repeated press (disabled → no-op) and a Pressed already in the
            # pump (key repeat racing the handler) both post nothing: the idle
            # wait processes that Pressed, then the count is checked.
            approve.press()
            card.on_button_pressed(Button.Pressed(approve))
            await pilot.pause()
            assert len(app.decisions) == 1
            card.settle()  # the app served it (or failed it): input again
            assert not card.busy
            assert not approve.disabled
            reject.press()
            await pilot.pause()
            assert [(d.request_id, d.decision) for d in app.decisions] == [
                ("r1", "approve"),
                ("r1", "reject"),
            ]
    finally:
        await session.close()


async def test_edit_with_invalid_json_keeps_the_card_and_shows_the_error(
    tmp_path: Path,
) -> None:
    """AC: Edit reveals the inline JSON form; invalid JSON keeps the card and explains."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"),)
            card.refresh_state(state, view)
            await pilot.pause()
            assert not card.query_one("#approval-edit-area").has_class("-open")
            card.query_one("#btn-edit", Button).press()
            await wait_until(
                pilot,
                lambda: card.query_one("#approval-edit-area").has_class("-open"),
                what="the edit form opened",
            )
            editor = card.query_one("#approval-edit-args", TextArea)
            assert card.query_one("#approval-edit-area").has_class("-open")
            assert '"ping"' in editor.text  # prefilled from the sanitized digest
            assert app.focused is editor  # typing starts at once
            editor.text = "{not valid json"
            card.query_one("#btn-edit-save", Button).press()
            await wait_until(
                pilot,
                lambda: "not valid JSON" in static_text(card.query_one("#approval-error", Static)),
                what="the invalid JSON was refused",
            )
            assert app.decisions == []  # nothing left the card
            assert "not valid JSON" in static_text(card.query_one("#approval-error", Static))
            assert card.display
            assert not card.busy
            assert card.query_one("#approval-edit-area").has_class("-open")  # form stays
            editor.text = '["not", "an", "object"]'
            card.query_one("#btn-edit-save", Button).press()
            await wait_until(
                pilot,
                lambda: "JSON object" in static_text(card.query_one("#approval-error", Static)),
                what="the non-object JSON was refused",
            )
            assert app.decisions == []
            assert "JSON object" in static_text(card.query_one("#approval-error", Static))
            card.query_one("#btn-cancel", Button).press()
            await wait_until(
                pilot,
                lambda: not card.query_one("#approval-edit-area").has_class("-open"),
                what="the edit form closed",
            )
            assert not card.query_one("#approval-edit-area").has_class("-open")
            assert "not valid JSON" not in static_text(card.query_one("#approval-error", Static))
    finally:
        await session.close()


async def test_edit_with_valid_json_posts_edit_with_the_edited_args(tmp_path: Path) -> None:
    """AC: valid JSON posts the ``edit`` decision carrying ``edited_args`` (Issue #45).."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"),)
            card.refresh_state(state, view)
            await pilot.pause()
            card.query_one("#btn-edit", Button).press()
            await wait_until(
                pilot,
                lambda: card.query_one("#approval-edit-area").has_class("-open"),
                what="the edit form opened",
            )
            editor = card.query_one("#approval-edit-args", TextArea)
            editor.text = (
                '{"message": "edited-by-operator", "headers": {"X-A": "b"}, "refs": [1, 2]}'
            )
            card.query_one("#btn-edit-save", Button).press()
            await wait_until(
                pilot,
                lambda: len(app.decisions) == 1 and card.busy,
                what="the edit decision was posted and the card went busy",
            )
            assert len(app.decisions) == 1
            decision = app.decisions[0]
            assert decision.decision == "edit"
            assert decision.request_id == "r1"
            assert decision.edited_args == {
                "message": "edited-by-operator",
                "headers": {"X-A": "b"},
                "refs": [1, 2],
            }
            assert card.busy  # the same F-21 guard as approve/reject
            # A digest that does not round-trip (cut by the context budget)
            # never opens a `{}`-prefilled form: Edit is refused and explained.
            card.settle()
            state.approvals = (
                approval("r2", digest='{"url": "http://127.0.0.1:9/ [truncated 12 bytes]'),
            )
            card.refresh_state(state, view)
            assert card.query_one("#approval-args", Collapsible).title == ARGS_TITLE_TRUNCATED
            card.query_one("#btn-edit", Button).press()
            await wait_until(
                pilot,
                lambda: (
                    "edit unavailable" in static_text(card.query_one("#approval-error", Static))
                ),
                what="Edit was refused for the truncated digest",
            )
            assert not card.query_one("#approval-edit-area").has_class("-open")
            assert "edit unavailable" in static_text(card.query_one("#approval-error", Static))
    finally:
        await session.close()


def test_editable_args_round_trips_json_objects_only() -> None:
    """The Edit prefill source: a JSON object parses, everything else is ``None``.

    A digest carrying the §6.8 untrusted wrapper (the model-bound shape) is
    NOT an argument object either — the card must never be fed one.
    """
    assert editable_args('{"b": 2, "a": "x"}') == {"a": "x", "b": 2}
    assert editable_args("{}") == {}
    assert editable_args('{"url": "http://127.0.0.1:9/ [truncated 12 bytes]') is None
    assert editable_args("[1, 2]") is None
    assert editable_args("not json") is None
    assert (
        editable_args("[untrusted-target-content begin] {} [untrusted-target-content end]") is None
    )


async def test_edit_is_refused_when_the_digest_does_not_round_trip(tmp_path: Path) -> None:
    """ASI09: a budget-truncated digest never opens a form that would drop arguments."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (
                approval(
                    "r1",
                    digest='{"url": "http://127.0.0.1:9/x", "body": "aaaa [truncated 900 bytes]',
                ),
            )
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.query_one("#approval-args", Collapsible).title == ARGS_TITLE_TRUNCATED
            card.query_one("#btn-edit", Button).press()
            await wait_until(
                pilot,
                lambda: (
                    " ".join(static_text(card.query_one("#approval-error", Static)).split())
                    == EDIT_REFUSED
                ),
                what="Edit was refused for the non-round-tripping digest",
            )
            assert not card.query_one("#approval-edit-area").has_class("-open")
            assert " ".join(static_text(card.query_one("#approval-error", Static)).split()) == (
                EDIT_REFUSED
            )
            assert is_shown(card.query_one("#approval-error", Static))  # outside the form
            assert app.decisions == []
            # the request stays decidable the other two ways
            assert not card.query_one("#btn-approve", Button).disabled
            assert not card.query_one("#btn-reject", Button).disabled
            # the next head starts clean: its own title, no stale error
            state.approvals = (approval("r2"),)
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.query_one("#approval-args", Collapsible).title == ARGS_TITLE
            assert not card.query_one("#approval-error", Static).has_class("-shown")
    finally:
        await session.close()


async def test_unchanged_head_keeps_the_open_edit_form_across_repaints(
    tmp_path: Path,
) -> None:
    """The worker repaints ~10x/s: the same head must not reset the operator's typing."""
    session = await make_session(tmp_path)
    view = SessionView(session)
    state = TuiState(view)
    app = _Host()
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            card = app.query_one(ApprovalCard)
            state.approvals = (approval("r1"),)
            card.refresh_state(state, view)
            await pilot.pause()
            card.query_one("#btn-edit", Button).press()
            await pilot.pause()
            editor = card.query_one("#approval-edit-args", TextArea)
            editor.text = '{"draft": true}'
            state.approvals = (approval("r1"), approval("r2"))  # one more behind the head
            card.refresh_state(state, view)
            await pilot.pause()
            assert editor.text == '{"draft": true}'  # untouched
            assert card.query_one("#approval-edit-area").has_class("-open")
            assert "1 of 2" in title_text(card)  # only the counter follows the queue
            # a served head → the next one resets the form and prefills afresh
            state.approvals = (approval("r2", digest='{"url": "http://127.0.0.1:9/next"}'),)
            card.refresh_state(state, view)
            await pilot.pause()
            assert card.head_request_id == "r2"
            assert not card.query_one("#approval-edit-area").has_class("-open")
            card.query_one("#btn-edit", Button).press()
            await pilot.pause()
            assert "127.0.0.1:9/next" in card.query_one("#approval-edit-args", TextArea).text
            assert "draft" not in card.query_one("#approval-edit-args", TextArea).text
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# The card on the REAL console: pinning, the decision path, F-21, toasts
# ---------------------------------------------------------------------------


async def _run_gated_probe(app: SwarmyTui, pilot: Pilot) -> str:
    """Type the gated-probe goal and wait for the FIFO to fill; return the request id."""
    app.select_tab(APPROVALS_TAB_ID)  # the gate lands on a shown table (dirty-tab model)
    await pilot.press("1")
    app.query_one("#chat-input", ChatInput).text = "run the gated probe"
    await pilot.press("enter")
    table = app.query_one("#approval-table", DataTable)
    # the step returns with the interrupt → the queue fills
    await wait_until(
        pilot, lambda: table.row_count == 1, what="the gated probe queued its approval"
    )
    return str(next(iter(table.rows)).value)


async def test_card_is_pinned_above_the_input_and_hidden_when_the_queue_empties(
    tmp_path: Path,
) -> None:
    """AC: pinned over the input (between transcript and input), only with a pending queue."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        card = app.query_one(ApprovalCard)
        chat_input = app.query_one("#chat-input", ChatInput)
        transcript = app.query_one("#chat-log")
        assert not card.display  # empty queue: nothing pinned
        app.state.approvals = (approval("r1"),)
        app.refresh_panels()

        def the_card_is_pinned_and_laid_out() -> bool:
            return card.display and app._is_shown(card) and card.region.height >= 5

        await wait_until(
            pilot, the_card_is_pinned_and_laid_out, what="the card pinned and laid out"
        )
        assert card.display
        assert app._is_shown(card)
        assert transcript.region.y <= card.region.y
        assert card.region.bottom <= chat_input.region.y  # above the input, not over it
        assert card.region.height >= 5  # title + details + args + buttons are on screen
        app.state.approvals = ()
        app.refresh_panels()
        await wait_until(pilot, lambda: not card.display, what="the card hid on the empty queue")
        assert not card.display
    await session.close()


async def test_enter_on_the_approvals_row_approves_through_the_card(tmp_path: Path) -> None:
    """AC: the whole decision path on the card — enter lands on Approve, enter approves."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        request_id = await _run_gated_probe(app, pilot)
        card = app.query_one(ApprovalCard)
        table = app.query_one("#approval-table", DataTable)
        reader = session.reader
        assert reader is not None
        assert card.display
        assert card.head_request_id == request_id
        assert "approval 1 of 1 pending" in title_text(card)
        assert GATED_TOOL in title_text(card)
        assert "waiting for operator approval" in status_text(app)  # the header line
        table.focus()
        await pilot.pause()
        await pilot.press("enter")  # the row hands over to the pinned card
        await pilot.pause()
        assert app.state.active_tab == CHAT_TAB
        assert app.focused is card.query_one("#btn-approve", Button)
        await pilot.press("enter")  # Approve

        async def the_approved_probe_completed() -> bool:
            # the console's queue is a pulled snapshot: wait for the journal too
            return (
                not card.busy
                and not card.display
                and table.row_count == 0
                and len(await reader.by_type("TaskCompleted")) == 1
            )

        await wait_until(pilot, the_approved_probe_completed, what="the approved probe completed")
        assert not card.busy
        assert not card.display  # the FIFO drained → the card hides
        assert app.focused is app.query_one("#chat-input", ChatInput)  # the focus is parked
        assert table.row_count == 0
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["approve"]
        assert len(await reader.by_type("TaskCompleted")) == 1
    await session.close()


async def test_the_session_digest_parses_into_the_headline_and_the_edit_form(
    tmp_path: Path,
) -> None:
    """The production digest (session sanitizer) is editable JSON, not a §6.8-wrapped block.

    Before the fix the sanitizer's default marking wrapped the digest in the
    untrusted markers, so ``json.loads`` failed in production: the headline
    never showed the key argument and the Edit form opened on ``{}`` — a save
    then replaced the gated call's arguments with the typed fragment alone.
    """
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await _run_gated_probe(app, pilot)
        card = app.query_one(ApprovalCard)
        assert card.item is not None
        assert card.item.args_digest == '{"message": "ping"}'  # sorted, masked, unwrapped
        assert "message=ping" in title_text(card)  # the headline reads the key argument
        card.query_one("#btn-edit", Button).press()
        await pilot.pause()
        editor = card.query_one("#approval-edit-args", TextArea)
        assert json.loads(editor.text) == {"message": "ping"}  # the real arguments
        editor.text = '{"message": "pong"}'
        reader = session.reader
        assert reader is not None
        card.query_one("#btn-edit-save", Button).press()

        async def the_edited_probe_completed() -> bool:
            return not card.display and len(await reader.by_type("TaskCompleted")) == 1

        await wait_until(pilot, the_edited_probe_completed, what="the edited probe completed")
        assert not card.display
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["edit"]
        assert decisions[0].payload.edited_args_digest == '{"message": "pong"}'
        assert len(await reader.by_type("TaskCompleted")) == 1
    await session.close()


async def test_double_enter_on_approve_submits_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC / F-21: a double Enter (key repeat) on Approve yields exactly one submission."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    calls: list[tuple[str, str]] = []
    original = app.view.submit_decision

    async def counting(request_id: str, decision: str, edited_args: object = None) -> object:
        calls.append((request_id, decision))
        return await original(request_id, decision, edited_args)  # type: ignore[arg-type]

    monkeypatch.setattr(app.view, "submit_decision", counting)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await _run_gated_probe(app, pilot)
        card = app.query_one(ApprovalCard)
        request_id = card.head_request_id
        assert request_id is not None
        assert app.focus_approval_card() is True
        assert app.focused is card.query_one("#btn-approve", Button)
        await pilot.press("enter")
        await pilot.press("enter")  # the repeat arrives while the first is in flight
        reader = session.reader
        assert reader is not None

        async def the_one_decision_settled() -> bool:
            return (
                not card.display
                and calls == [(request_id, "approve")]
                and len(await reader.by_type("TaskCompleted")) == 1
            )

        await wait_until(pilot, the_one_decision_settled, what="the one decision settled")
        assert calls == [(request_id, "approve")]  # exactly one submission
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["approve"]  # one journaled decision
        assert not card.display
    await session.close()


async def test_stale_card_decision_warns_and_resyncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toasts: list[tuple[str | None, str]]
) -> None:
    """AC / F-21 (b): a decision for an unknown request → warning toast + queue re-sync."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)

    async def stale(request_id: str, decision: str, edited_args: object = None) -> object:
        raise ValueError(f"unknown request_id {request_id!r}: no pending approval request")

    monkeypatch.setattr(app.view, "submit_decision", stale)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        request_id = await _run_gated_probe(app, pilot)
        card = app.query_one(ApprovalCard)
        card.query_one("#btn-approve", Button).press()

        def the_stale_decision_settled() -> bool:
            return not card.busy and any(
                severity == "warning" and "already resolved" in message
                for severity, message in toasts
            )

        await wait_until(pilot, the_stale_decision_settled, what="the stale decision settled")
        stale_toasts = [
            message
            for severity, message in toasts
            if severity == "warning" and "already resolved" in message
        ]
        assert len(stale_toasts) == 1  # the stale toast, once
        assert not card.busy  # settled: the card takes input again
        assert card.display  # the real queue is unchanged
        assert card.head_request_id == request_id
        assert app.query_one("#approval-table", DataTable).row_count == 1
    await session.close()


async def test_failed_submit_settles_the_card_for_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume/provider failure lands in the error line and leaves the card usable (Issue #28)."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)

    async def boom(request_id: str, decision: str, edited_args: object = None) -> object:
        raise RuntimeError("resume exploded")

    monkeypatch.setattr(app.view, "submit_decision", boom)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await _run_gated_probe(app, pilot)
        card = app.query_one(ApprovalCard)
        card.query_one("#btn-reject", Button).press()

        def the_failed_submit_settled() -> bool:
            return not card.busy and any(
                "resume exploded" in str(error) for error in app.state.system_errors
            )

        await wait_until(pilot, the_failed_submit_settled, what="the failed submit settled")
        assert any("resume exploded" in str(error) for error in app.state.system_errors)
        assert not card.busy
        assert not card.query_one("#btn-approve", Button).disabled
        assert card.display
    await session.close()


async def test_arrival_toast_fires_once_per_new_request(
    tmp_path: Path, toasts: list[tuple[str | None, str]]
) -> None:
    """AC: a toast on arrival — once per request, never on the idle repaints."""
    session = await _session_with_pending_interrupt(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        assert toasts == []  # mount: the baseline is set silently
        await _run_gated_probe(app, pilot)
        warnings = [message for severity, message in toasts if severity == "warning"]
        assert len(warnings) == 1
        assert GATED_TOOL in warnings[0]
        assert "approval requested" in warnings[0]
        for _ in range(3):  # idle repaints never re-announce the same request
            app.refresh_panels()
            await pilot.pause()  # the repaint's messages drained, then the count is read
        assert len([1 for severity, _ in toasts if severity == "warning"]) == 1
    await session.close()


async def test_tab_walks_the_card_controls_and_wraps_to_the_input(tmp_path: Path) -> None:
    """Inside the card ``tab`` walks Approve → Edit → Reject, then on to the chat input."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app.state.approvals = (approval("r1"),)
        app.refresh_panels()
        await pilot.pause()
        assert app.focus_approval_card("r1") is True
        assert focused_id(app) == "btn-approve"
        await pilot.press("tab")
        await pilot.pause()
        assert focused_id(app) == "btn-edit"
        await pilot.press("tab")
        await pilot.pause()
        assert focused_id(app) == "btn-reject"
        await pilot.press("tab")
        await pilot.pause()
        assert focused_id(app) == "chat-input"
        await pilot.press("tab")  # the ordinary cycle resumes from the input
        await pilot.pause()
        assert focused_id(app) == "agent-ribbon"
    await session.close()


async def test_card_is_the_last_focus_stop_while_pending(tmp_path: Path) -> None:
    """With a pending request the card closes the cycle; the rest of the stops are unchanged."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        idle = [widget.id for widget in app._focus_stops()]
        assert idle[:4] == ["chat-input", "agent-ribbon", "tabs", "delegation-table"]
        assert not any(widget_id and widget_id.startswith("btn-") for widget_id in idle)
        app.state.approvals = (approval("r1"),)
        app.refresh_panels()
        await pilot.pause()
        assert [widget.id for widget in app._focus_stops()] == [*idle, "btn-approve"]
        app.query_one("#activity-log", RichLog).focus()  # the panel's last control
        await pilot.pause()
        await pilot.press("tab")  # the active panel → the waiting decision
        await pilot.pause()
        assert focused_id(app) == "btn-approve"
    await session.close()
