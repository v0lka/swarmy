"""The composer (``tui/chat/input.py``): keys, history, nudge mode, the facade routes.

Three layers: the pure :class:`~swarmy.tui.state.InputHistory` and the
``SessionView.nudge_subagent`` facade seam; the widget alone in a host app
(pilot presses — Enter sends, Shift+Enter / Ctrl+J break the line, ↑/↓ walk
the history on the edge lines and move the cursor elsewhere, Esc leaves, the
nudge frame/disable modes); and the real console (``SwarmyTui``): Enter goes
through ``send_operator_message`` or ``nudge_subagent``, a facade failure
lands in the system line with the console alive, the composer is a quarter
of the chat column, a finished delegation leaves the focus cycle.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from tests.unit.tui.test_app_harness import make_session, transcript_text
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Vertical

from swarmy.events.models import EventEnvelope, EventSource, TaskCompletedPayload
from swarmy.events.models import TaskRequestedPayload as Requested
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import AgentSelected, ChatInput
from swarmy.tui.chat.input import (
    ORCHESTRATOR_PLACEHOLDER,
    finished_placeholder,
    finished_title,
    nudge_placeholder,
    nudge_title,
)
from swarmy.tui.panels.chat import ChatPanel
from swarmy.tui.state import CHAT_TAB, ORCHESTRATOR, InputHistory, SessionView, TuiState
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

pytestmark = pytest.mark.unit

START = datetime(2026, 1, 1, tzinfo=UTC)


def _requested(cid: str, subagent: str, description: str = "crawl the app") -> EventEnvelope:
    return EventEnvelope(
        id=0,
        ts=START,
        type="TaskRequested",
        source=EventSource.PLATFORM,
        source_detail="runtime",
        correlation_id=cid,
        payload=Requested(
            correlation_id=cid, subagent=subagent, status="requested", summary_digest=description
        ),
    )


def _completed(cid: str, subagent: str, status: str = "completed") -> EventEnvelope:
    return EventEnvelope(
        id=0,
        ts=START + timedelta(seconds=1),
        type="TaskCompleted",
        source=EventSource.PLATFORM,
        source_detail="runtime",
        correlation_id=cid,
        payload=TaskCompletedPayload(
            correlation_id=cid, subagent=subagent, status=status, summary_digest="done"
        ),
    )


# ---------------------------------------------------------------------------
# InputHistory (TuiState.input_history)
# ---------------------------------------------------------------------------


def test_history_is_bounded_and_keeps_the_newest() -> None:
    history = InputHistory(maxlen=3)
    for text in ("one", "two", "three", "four"):
        history.add(text)
    assert len(history) == 3
    assert history.entries == ("two", "three", "four")


def test_history_walk_older_then_newer_and_the_draft_comes_back() -> None:
    history = InputHistory()
    history.add("one")
    history.add("two")
    assert history.older("draft") == "two"  # ↑ from the fresh draft: the newest
    assert history.older("two") == "one"
    assert history.older("one") == "one"  # the oldest entry repeats
    assert history.newer("one") == "two"
    assert history.newer("two") == "draft"  # ↓ past the newest: the draft is restored
    assert history.newer("draft") == "draft"  # nothing newer than the present
    assert history.older("draft") == "two"  # and the walk starts over


def test_history_of_one_entry_and_the_empty_history() -> None:
    empty = InputHistory()
    assert empty.older("draft") == "draft"
    assert empty.newer("draft") == "draft"
    single = InputHistory()
    single.add("only")
    assert single.older("x") == "only"
    assert single.older("only") == "only"
    assert single.newer("only") == "x"


def test_add_resets_the_cursor_and_the_saved_draft() -> None:
    history = InputHistory()
    history.add("one")
    assert history.older("unsent") == "one"
    history.add("two")
    assert history.newer("two") == "two"  # the cursor is on the fresh draft again
    assert history.older("typed later") == "two"  # and the old draft is forgotten


def test_tui_state_owns_the_composer_history() -> None:
    state = TuiState(SimpleNamespace())  # type: ignore[arg-type]
    assert isinstance(state.input_history, InputHistory)
    assert len(state.input_history) == 0


# ---------------------------------------------------------------------------
# SessionView.nudge_subagent (the facade seam)
# ---------------------------------------------------------------------------


async def test_facade_nudge_delegates_to_the_session() -> None:
    calls: list[tuple[str, str]] = []

    async def record(correlation_id: str, text: str) -> None:
        calls.append((correlation_id, text))

    await SessionView(SimpleNamespace(nudge_subagent=record)).nudge_subagent(  # type: ignore[arg-type]
        "c1", "steer left"
    )
    assert calls == [("c1", "steer left")]


async def test_facade_nudge_propagates_the_fail_closed_error() -> None:
    async def refuse(correlation_id: str, text: str) -> None:
        raise ValueError("delegation already finished")

    with pytest.raises(ValueError, match="already finished"):
        await SessionView(SimpleNamespace(nudge_subagent=refuse)).nudge_subagent(  # type: ignore[arg-type]
            "c1", "late"
        )


# ---------------------------------------------------------------------------
# The widget alone: keys, history, the modes
# ---------------------------------------------------------------------------


class _Harness(App[None]):
    """The composer alone, with the swarmy theme and message recorders."""

    def __init__(self, history: InputHistory | None = None) -> None:
        super().__init__()
        register_swarmy_theme(self)
        self.history = history if history is not None else InputHistory()
        self.submitted: list[tuple[str, str]] = []
        self.picked: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield ChatInput(self.history)

    def on_mount(self) -> None:
        self.query_one("#chat-input", ChatInput).focus()

    @on(ChatInput.Submitted)
    def _submitted(self, event: ChatInput.Submitted) -> None:
        self.submitted.append((event.delegation, event.text))

    @on(AgentSelected)
    def _agent_selected(self, event: AgentSelected) -> None:
        self.picked.append((event.agent, event.delegation))


def _composer(app: _Harness) -> ChatInput:
    chat_input = app.query_one("#chat-input", ChatInput)
    assert isinstance(chat_input, ChatInput)
    return chat_input


async def test_enter_submits_the_stripped_draft_clears_the_field_and_records_it() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        assert app.focused is chat_input
        assert chat_input.text == ""
        assert chat_input.placeholder == ORCHESTRATOR_PLACEHOLDER
        assert not chat_input.nudge_mode
        chat_input.text = "  probe the target  "
        await pilot.press("enter")
        await pilot.pause()
        assert app.submitted == [("", "probe the target")]
        assert chat_input.text == ""
        assert app.history.entries == ("probe the target",)


async def test_shift_enter_and_ctrl_j_break_the_line_without_submitting() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        for key in ("a", "shift+enter", "b", "ctrl+j", "c"):
            await pilot.press(key)
        await pilot.pause()
        assert chat_input.text == "a\nb\nc"
        assert app.submitted == []
        await pilot.press("enter")
        await pilot.pause()
        assert app.submitted == [("", "a\nb\nc")]


async def test_a_whitespace_only_draft_is_not_sent() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.text = "   \n  "
        await pilot.press("enter")
        await pilot.pause()
        assert app.submitted == []
        assert chat_input.text == "   \n  "  # nothing happened to the draft


async def test_arrows_walk_the_history_on_the_edge_lines() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        for sent in ("one", "two"):
            chat_input.text = sent
            await pilot.press("enter")
        chat_input.text = "thr"  # a draft in progress
        await pilot.press("up")
        assert chat_input.text == "two"
        await pilot.press("up")
        assert chat_input.text == "one"
        await pilot.press("up")
        assert chat_input.text == "one"  # the oldest entry repeats
        await pilot.press("down")
        assert chat_input.text == "two"
        await pilot.press("down")
        assert chat_input.text == "thr"  # the draft comes back
        await pilot.press("down")
        assert chat_input.text == "thr"
        assert app.submitted == [("", "one"), ("", "two")]  # the walk sent nothing


async def test_arrows_move_the_cursor_in_the_middle_of_a_multiline_draft() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.text = "l1\nl2\nl3"
        chat_input.move_cursor((1, 1))  # the middle line
        await pilot.press("up")
        assert chat_input.cursor_location == (0, 1)
        await pilot.press("down")
        assert chat_input.cursor_location == (1, 1)
        await pilot.press("down")
        assert chat_input.cursor_location == (2, 1)
        assert chat_input.text == "l1\nl2\nl3"
        assert chat_input.cursor_location[0] == 2  # now on the last line: ↓ recalls
        await pilot.press("down")
        assert chat_input.text == "l1\nl2\nl3"  # no history → the draft is kept


async def test_escape_releases_the_focus_in_orchestrator_mode() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        assert app.focused is chat_input
        await pilot.press("escape")
        await pilot.pause()
        assert app.focused is not chat_input
        assert app.picked == []  # no agent selection involved


async def test_nudge_mode_frames_the_field_and_routes_enter_to_the_delegation() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.set_nudge("c1", "crawler #1", finished=False)
        await pilot.pause()
        assert chat_input.nudge_mode
        assert chat_input.delegation == "c1"
        assert chat_input.delegation_label == "crawler #1"
        assert not chat_input.disabled
        assert chat_input.has_class("-nudge")
        assert not chat_input.has_class("-nudge-finished")
        assert chat_input.border_title == nudge_title("crawler #1")
        assert "nudge ▸ crawler #1" in str(chat_input.border_title)
        assert "next step" in str(chat_input.border_title)
        assert chat_input.placeholder == nudge_placeholder("crawler #1")
        # the orchestrator history never leaks into a nudge, even when asked directly
        app.history.add("earlier orchestrator message")
        chat_input.recall(1)
        chat_input.recall(-1)
        assert chat_input.text == ""
        for key in "steer left":
            await pilot.press("space" if key == " " else key)
        await pilot.press("enter")
        await pilot.pause()
        assert app.submitted == [("c1", "steer left")]
        assert chat_input.text == ""
        assert app.history.entries == (
            "earlier orchestrator message",
        )  # the nudge was not recorded
        assert app.picked == []


async def test_escape_in_nudge_mode_returns_to_the_orchestrator() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.set_nudge("c1", "crawler #1", finished=False)
        chat_input.text = "half typed"
        await pilot.press("escape")
        await pilot.pause()
        assert app.picked == [(ORCHESTRATOR, "")]
        assert app.focused is chat_input  # the typing focus stays in the composer
        assert chat_input.text == "half typed"  # and so does the draft
        assert app.submitted == []


async def test_a_finished_delegation_disables_the_field_with_a_hint() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.set_nudge("c1", "crawler #1", finished=True)
        await pilot.pause()
        assert chat_input.disabled
        assert chat_input.finished
        assert chat_input.has_class("-nudge")
        assert chat_input.has_class("-nudge-finished")
        assert chat_input.border_title == finished_title("crawler #1")
        assert "nudges are disabled" in str(chat_input.border_title)
        assert chat_input.placeholder == finished_placeholder("crawler #1")
        assert "cannot reach" in chat_input.placeholder
        assert app.focused is not chat_input  # disabling blurred it
        await pilot.press("enter")
        await pilot.pause()
        assert app.submitted == []


async def test_set_orchestrator_restores_the_chat_mode_and_the_draft_survives() -> None:
    app = _Harness()
    async with app.run_test(size=(60, 10)) as pilot:
        await pilot.pause()
        chat_input = _composer(app)
        chat_input.text = "half typed"
        chat_input.set_nudge("c1", "crawler #1", finished=False)
        assert chat_input.text == "half typed"  # the draft survives the switch
        chat_input.set_nudge("c1", "crawler #1", finished=True)
        chat_input.set_orchestrator()
        assert not chat_input.nudge_mode
        assert chat_input.delegation == ""
        assert chat_input.delegation_label == ""
        assert not chat_input.finished
        assert not chat_input.disabled
        assert not chat_input.has_class("-nudge")
        assert not chat_input.has_class("-nudge-finished")
        assert chat_input.border_title == ""
        assert chat_input.placeholder == ORCHESTRATOR_PLACEHOLDER
        assert chat_input.text == "half typed"
        # the mode setters are idempotent (the chat panel calls them per repaint)
        chat_input.set_orchestrator()
        chat_input.set_orchestrator()
        chat_input.set_nudge("c1", "crawler #1", finished=True)
        chat_input.set_nudge("c1", "crawler #1", finished=True)
        assert chat_input.disabled
        await pilot.pause()


# ---------------------------------------------------------------------------
# The real console: the facade routes, the failure line, the layout, the focus
# ---------------------------------------------------------------------------


class _Routes:
    """Recorders standing in for the two facade actions the composer feeds."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.nudged: list[tuple[str, str]] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def nudge(self, correlation_id: str, text: str) -> None:
        self.nudged.append((correlation_id, text))


def _install(app: SwarmyTui, monkeypatch: pytest.MonkeyPatch) -> _Routes:
    routes = _Routes()
    monkeypatch.setattr(app.view, "send_operator_message", routes.send)
    monkeypatch.setattr(app.view, "nudge_subagent", routes.nudge)
    return routes


def _console_composer(app: SwarmyTui) -> ChatInput:
    chat_input = app.query_one("#chat-input", ChatInput)
    assert isinstance(chat_input, ChatInput)
    return chat_input


async def _select_running_crawler(app: SwarmyTui, pilot: Pilot) -> ChatInput:
    """Give the console one running delegation chip, select it, focus the composer."""
    app.state.feed.extend([_requested("c1", "crawler")])
    app.refresh_panels()
    app.state.select_agent("crawler", "c1")
    app.refresh_panels()
    await pilot.press("1")  # the Chat tab: the composer takes the focus
    await pilot.pause()
    return _console_composer(app)


async def test_console_enter_sends_through_the_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        routes = _install(app, monkeypatch)
        await pilot.press("1")
        chat_input = _console_composer(app)
        assert app.focused is chat_input
        chat_input.text = "hello swarm"
        await pilot.press("enter")
        await pilot.pause()
        assert routes.sent == ["hello swarm"]
        assert routes.nudged == []
        assert chat_input.text == ""
        assert app.state.input_history.entries == ("hello swarm",)
        # the transcript stays above the composer, the approval card hidden
        assert app.query_one("#chat-log").region.bottom <= chat_input.region.y
    await session.close()


async def test_console_send_failure_lands_in_the_system_line_and_the_console_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)

        async def boom(_text: str) -> None:
            raise RuntimeError("journal exploded")

        monkeypatch.setattr(app.view, "send_operator_message", boom)
        await pilot.press("1")
        chat_input = _console_composer(app)
        chat_input.text = "this send will fail"
        await pilot.press("enter")
        await pilot.pause()
        assert any("journal exploded" in str(error) for error in app.state.system_errors)
        assert chat_input.text == ""  # the draft left the field…
        await pilot.press("up")  # …and ↑ brings it back from the history
        assert chat_input.text == "this send will fail"
        # the console is alive: the panel keys still work (from the transcript —
        # digits are text while the composer has the focus) and the error line renders
        app.query_one("#chat-log").focus()
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert app.state.active_tab == "panel-activity"
        await pilot.press("1")
        await pilot.pause()
        assert "journal exploded" in transcript_text(app)
    await session.close()


async def test_console_nudge_mode_follows_the_selected_chip_and_routes_to_nudge_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        routes = _install(app, monkeypatch)
        chat_input = _console_composer(app)
        assert not chat_input.nudge_mode  # the orchestrator is selected at start
        chat_input = await _select_running_crawler(app, pilot)
        assert app.state.selected_agent == "crawler"
        assert app.state.selected_delegation == "c1"
        assert chat_input.nudge_mode
        assert chat_input.has_class("-nudge")
        assert not chat_input.disabled
        assert chat_input.border_title == nudge_title("crawler #1")
        assert chat_input.placeholder == nudge_placeholder("crawler #1")
        chat_input.text = "steer left"
        await pilot.press("enter")
        await pilot.pause()
        assert routes.nudged == [("c1", "steer left")]
        assert routes.sent == []  # never the orchestrator message path
        assert len(app.state.input_history) == 0
        # the delegation finishes: the composer is disabled with the hint
        app.state.feed.extend([_completed("c1", "crawler")])
        app.refresh_panels()
        await pilot.pause()
        assert chat_input.disabled
        assert chat_input.has_class("-nudge-finished")
        assert chat_input.border_title == finished_title("crawler #1")
        assert chat_input.placeholder == finished_placeholder("crawler #1")
        assert app.focused is not chat_input
        assert chat_input.text == ""  # the sent nudge did not come back
    await session.close()


async def test_console_nudge_failure_lands_in_the_system_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        routes = _install(app, monkeypatch)

        async def late(correlation_id: str, text: str) -> None:
            raise ValueError("delegation c1 already finished")

        monkeypatch.setattr(app.view, "nudge_subagent", late)
        chat_input = await _select_running_crawler(app, pilot)
        chat_input.text = "too late"
        await pilot.press("enter")
        await pilot.pause()
        assert routes.sent == []
        assert any("already finished" in str(error) for error in app.state.system_errors)
        assert app.query_one("#chat-log") is not None  # the console is alive
        app.query_one("#chat-log").focus()  # digits are text while the composer is focused
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert app.state.active_tab == "panel-activity"
    await session.close()


async def test_console_escape_in_nudge_mode_returns_to_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        _install(app, monkeypatch)
        chat_input = await _select_running_crawler(app, pilot)
        chat_input.text = "draft kept"
        await pilot.press("escape")
        await pilot.pause()
        assert app.state.selected_agent == ORCHESTRATOR
        assert app.state.selected_delegation == ""
        assert app.query_one("#panel-chat", ChatPanel).target == ORCHESTRATOR
        assert not chat_input.nudge_mode
        assert not chat_input.has_class("-nudge")
        assert app.focused is chat_input  # typing continues, now for the orchestrator
        assert chat_input.text == "draft kept"
        await pilot.press("enter")
        await pilot.pause()
        assert app.state.input_history.entries == ("draft kept",)
    await session.close()


async def test_console_composer_is_a_quarter_of_the_chat_column(tmp_path: Path) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        chat_input = _console_composer(app)
        panel = app.query_one("#panel-chat", ChatPanel)
        assert panel.input_widget is chat_input
        share = chat_input.region.height / panel.content_region.height
        assert 0.2 <= share <= 0.3, (chat_input.region, panel.content_region)
        transcript = app.query_one("#chat-log")
        assert transcript.region.bottom <= chat_input.region.y
        assert transcript.region.height >= 5  # the transcript keeps the remaining rows
    await session.close()


async def test_console_disabled_composer_leaves_the_focus_cycle(tmp_path: Path) -> None:
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause(0.3)
        app.state.feed.extend([_requested("c1", "crawler"), _completed("c1", "crawler")])
        app.refresh_panels()
        app.state.select_agent("crawler", "c1")
        app.refresh_panels()
        await pilot.pause()
        chat_input = _console_composer(app)
        assert chat_input.disabled
        assert chat_input not in app._focus_stops()
        assert "chat-input" not in [widget.id for widget in app._focus_stops()]
        # the Chat tab's focus target falls back to the transcript, not the disabled field
        app.select_tab(CHAT_TAB)
        await pilot.pause()
        assert app.focused is app.query_one("#chat-log")
        # back on the orchestrator chip the composer is a focus stop again
        app.state.select_agent(ORCHESTRATOR)
        app.refresh_panels()
        await pilot.pause()
        assert not chat_input.disabled
        assert chat_input in app._focus_stops()
        app.select_tab(CHAT_TAB)
        await pilot.pause()
        assert app.focused is chat_input
    await session.close()


def test_nudge_label_builders_name_the_target() -> None:
    assert (
        nudge_title("crawler #2") == "nudge ▸ crawler #2 · delivered at the delegation's next step"
    )
    assert "Nudge crawler #2" in nudge_placeholder("crawler #2")
    assert finished_title("crawler #2") == "crawler #2 · delegation finished — nudges are disabled"
    assert "crawler #2 has finished" in finished_placeholder("crawler #2")


def test_history_typed_as_the_state_attribute() -> None:
    """The widget keeps the state's history object (not a copy of it)."""
    history = InputHistory(maxlen=5)
    widget = ChatInput(history)
    assert widget.message_history is history
    assert isinstance(ChatInput().message_history, InputHistory)


def test_the_composer_is_a_text_area_with_the_chat_id() -> None:
    """The app's text-field check (``isinstance(focused, TextArea)``) covers the composer."""
    from textual.widgets import TextArea

    assert issubclass(ChatInput, TextArea)
    assert ChatInput().id == "chat-input"
