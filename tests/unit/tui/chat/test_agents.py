"""t632 — the agent strip above the chat: one chip per transcript source.

Projection tests pin ``TuiState.agent_chips`` (the orchestrator first, then
every delegation in ``TaskRequested`` order, numbered per subagent type,
merged with the checkpointed threads, the ⏸ badge on running delegations
while approvals pend, the tooltip) and the per-delegation selection
(``select_agent``/``cycle_agent`` over chips, the thread read pinned to the
exact delegation, the resume fallback to the orchestrator). Harness tests
pin the widget contract (the status marks, the click message, in-place
updates) and the console wiring (``ctrl+t``/``ctrl+shift+t``/click change the
selected chip and the transcript; the stacked layout lands on the Chat tab).
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from rich.console import Console
from tests.helpers.textual import wait_until
from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import Vertical

from swarmy.events.models import (
    EventEnvelope,
    EventSource,
    TaskCompletedPayload,
    TaskRequestedPayload,
)
from swarmy.tui.chat import (
    AgentChipView,
    AgentSelected,
    AgentStrip,
    ChatInput,
    InspectAgentRequested,
    Transcript,
    chip_markup,
)
from swarmy.tui.state import (
    ORCHESTRATOR,
    THREAD_REFRESH,
    AgentChip,
    ApprovalItem,
    MessageInfo,
    ThreadInfo,
    TuiState,
    agent_status,
)
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

    from swarmy.tui.app import SwarmyTui

pytestmark = pytest.mark.unit

START = datetime(2026, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Builders: a journal feed of delegations, threads, a bare state
# ---------------------------------------------------------------------------


def _requested(
    cid: str, subagent: str, description: str = "probe the target", *, offset: float = 0.0
) -> EventEnvelope:
    return EventEnvelope(
        id=0,
        ts=START + timedelta(seconds=offset),
        type="TaskRequested",
        source=EventSource.PLATFORM,
        source_detail="runtime",
        correlation_id=cid,
        payload=TaskRequestedPayload(
            correlation_id=cid, subagent=subagent, status="requested", summary_digest=description
        ),
    )


def _completed(
    cid: str, subagent: str, status: str = "completed", *, offset: float = 1.0
) -> EventEnvelope:
    return EventEnvelope(
        id=0,
        ts=START + timedelta(seconds=offset),
        type="TaskCompleted",
        source=EventSource.PLATFORM,
        source_detail="runtime",
        correlation_id=cid,
        payload=TaskCompletedPayload(
            correlation_id=cid, subagent=subagent, status=status, summary_digest="done"
        ),
    )


def _thread(cid: str, subagent: str, status: str, call: str = "") -> ThreadInfo:
    return ThreadInfo(
        checkpoint_ns=f"tools:{cid}",
        tool_call_id=call or f"call-{cid}",
        subagent=subagent,
        correlation_id=cid,
        status=status,
        label=f"{subagent} #{cid}",
        source="ledger",
    )


def _state(
    *envelopes: EventEnvelope, threads: tuple[ThreadInfo, ...] = (), view: object = None
) -> TuiState:
    """A state over a dummy view, preloaded with the journal and the threads."""
    state = TuiState(view if view is not None else SimpleNamespace())  # type: ignore[arg-type]
    state.extend_feed(envelopes)
    state.threads = threads
    return state


def _text(widget: Widget) -> str:
    """The rendered text of a Static (the harness's rich projection)."""
    visual = widget.render()
    console = Console(width=200, file=io.StringIO(), legacy_windows=False)
    console.print(getattr(visual, "_renderable", visual))  # type: ignore[arg-type]
    return str(console.file.getvalue()).strip()


def _chip_texts(strip: AgentStrip) -> list[str]:
    return [_text(chip) for chip in strip.chips]


def _selected_labels(app: SwarmyTui) -> list[str]:
    """The selected chips' labels; ``app.query`` is empty, never ``NoMatches``, unmounted."""
    return [chip.label for chip in app.query(AgentChipView) if chip.has_class("-selected")]


def _click(widget: Widget) -> events.Click:
    return events.Click(
        widget=widget, x=0, y=0, delta_x=0, delta_y=0, button=1, shift=False, meta=False, ctrl=False
    )


def _approval() -> ApprovalItem:
    return ApprovalItem(
        request_id="r1",
        interrupt_id="i1",
        tool="http_get",
        args_digest="{}",
        rule_or_profile="normal",
        origin="profile",
    )


# ---------------------------------------------------------------------------
# Projection: agent_chips
# ---------------------------------------------------------------------------


def test_chips_orchestrator_then_delegations_in_request_order() -> None:
    """AC: orchestrator + delegations in TaskRequested order; same type → #1/#2; statuses."""
    state = _state(
        _requested("c1", "crawler", "crawl the app", offset=0),
        _requested("c2", "xss-detector", "detect xss", offset=1),
        _requested("c3", "crawler", "crawl deeper", offset=2),
        _completed("c3", "crawler", "completed", offset=3),
        _completed("c1", "crawler", "failed", offset=4),
        threads=(
            _thread("c1", "crawler", "failed", call="call-1"),
            _thread("c3", "crawler", "completed", call="call-3"),
        ),
    )
    chips = state.agent_chips()
    assert [chip.key for chip in chips] == [ORCHESTRATOR, "c1", "c2", "c3"]
    assert [chip.label for chip in chips] == [
        "orchestrator",
        "crawler #1",
        "xss-detector #1",
        "crawler #2",
    ]
    assert [chip.status for chip in chips] == ["running", "failed", "running", "completed"]
    assert [chip.subagent for chip in chips] == [
        "orchestrator",
        "crawler",
        "xss-detector",
        "crawler",
    ]
    assert not any(chip.pending for chip in chips)
    # the name-level view stays the legacy vocabulary
    assert state.known_agents() == ("orchestrator", "crawler", "xss-detector")
    # the tooltip carries the short id, the status and the description
    assert chips[1].tooltip == "c1 · failed · crawl the app"
    assert chips[2].tooltip == "c2 · running · detect xss"
    assert chips[3].tooltip == "c3 · completed · crawl deeper"


def test_threads_complete_delegations_the_journal_has_not_finished() -> None:
    """A finished thread is authoritative over a request the journal left running (resume)."""
    state = _state(
        _requested("c1", "crawler"),
        threads=(
            _thread("c1", "crawler", "failed"),
            _thread("c2", "xss-detector", "completed"),  # beyond the journal tail
            _thread("", "ghost", "unknown"),  # unreadable: no correlation id → skipped
        ),
    )
    chips = state.agent_chips()
    assert [chip.label for chip in chips] == ["orchestrator", "crawler #1", "xss-detector #1"]
    assert [chip.status for chip in chips] == ["running", "failed", "completed"]
    assert [chip.key for chip in chips] == [ORCHESTRATOR, "c1", "c2"]


def test_name_only_transcript_sources_get_a_bare_unnumbered_chip() -> None:
    """A type known only from a folded step transcript gets a bare chip, once."""
    state = _state(
        _requested("c1", "crawler"),
        threads=(_thread("c1", "crawler", "running"),),
    )
    state.subagent_transcripts = {"probe_mod": ["task: probe"], "crawler": ["task: crawl"]}
    chips = state.agent_chips()
    assert [chip.label for chip in chips] == ["orchestrator", "crawler #1", "probe_mod"]
    assert [chip.key for chip in chips] == [ORCHESTRATOR, "c1", "probe_mod"]
    assert chips[2].status == "completed"
    assert state.known_agents() == ("orchestrator", "crawler", "probe_mod")


def test_pending_approvals_mark_running_delegations_only() -> None:
    """AC: the ⏸ badge sits on running delegations while an approval is pending."""
    state = _state(
        _requested("c1", "crawler"),
        _requested("c2", "xss-detector"),
        _completed("c2", "xss-detector"),
    )
    state.approvals = (_approval(),)
    chips = state.agent_chips()
    assert [chip.pending for chip in chips] == [False, True, False]
    # the queue drains → the badge goes with it
    state.approvals = ()
    assert not any(chip.pending for chip in state.agent_chips())


def test_agent_status_normalizes_unknown_values() -> None:
    assert agent_status("completed") == "completed"
    assert agent_status("failed") == "failed"
    assert agent_status("requested") == "running"
    assert agent_status("unknown") == "running"


def test_tooltip_budgets_long_descriptions() -> None:
    from swarmy.tui.state import TOOLTIP_DESCRIPTION_MAX, chip_tooltip

    text = chip_tooltip("abcdefghijk", "running", "x" * (TOOLTIP_DESCRIPTION_MAX + 10))
    assert text.startswith("abcdefgh · running · " + "x" * TOOLTIP_DESCRIPTION_MAX + "…")
    assert chip_tooltip("abcdefghijk", "completed", "") == "abcdefgh · completed"


# ---------------------------------------------------------------------------
# Selection: pin, cycle, thread, fallback
# ---------------------------------------------------------------------------


def _two_crawlers() -> TuiState:
    return _state(
        _requested("c1", "crawler", offset=0),
        _requested("c2", "xss-detector", offset=1),
        _requested("c3", "crawler", offset=2),
        _completed("c3", "crawler"),
        threads=(
            _thread("c1", "crawler", "running", call="call-1"),
            _thread("c2", "xss-detector", "running", call="call-2"),
            _thread("c3", "crawler", "completed", call="call-3"),
        ),
    )


def test_select_pins_one_delegation_and_the_thread_follows() -> None:
    """AC: the selection distinguishes crawler #1 from crawler #2 (thread included)."""
    state = _two_crawlers()
    assert state.selected_chip() is not None
    assert state.selected_chip().label == "orchestrator"  # type: ignore[union-attr]
    # a bare name addresses the newest delegation of the type
    state.select_agent("crawler")
    assert state.selected_agent == "crawler"
    assert state.selected_delegation == "c3"
    assert state.selected_chip() is not None
    assert state.selected_chip().label == "crawler #2"  # type: ignore[union-attr]
    assert state.thread_for("crawler") is not None
    assert state.thread_for("crawler").correlation_id == "c3"  # type: ignore[union-attr]
    # the exact chip
    state.select_agent("crawler", "c1")
    assert state.selected_delegation == "c1"
    assert state.thread_for("crawler") is not None
    assert state.thread_for("crawler").correlation_id == "c1"  # type: ignore[union-attr]
    assert state.is_selected(state.agent_chips()[1])
    assert not state.is_selected(state.agent_chips()[3])
    # the switch invalidates the thread cache and marks the thread dirty
    assert state.thread_agent == ""
    assert state.thread == ()
    assert state.take_dirty() == {THREAD_REFRESH}
    # re-selecting the loaded target is a no-op
    state.thread_agent = "crawler"
    state.select_agent("crawler", "c1")
    assert state.thread_agent == "crawler"
    assert state.take_dirty() == set()
    # an explicit delegation argument overrides the pin
    assert state.thread_for("crawler", "c3") is not None
    assert state.thread_for("crawler", "c3").correlation_id == "c3"  # type: ignore[union-attr]
    # the orchestrator never carries a pin
    state.select_agent("orchestrator", "c1")
    assert state.selected_delegation == ""
    assert state.selected_chip() is not None
    assert state.selected_chip().key == ORCHESTRATOR  # type: ignore[union-attr]


def test_cycle_walks_every_chip_and_wraps_both_ways() -> None:
    """AC: ctrl+t / ctrl+shift+t cycle orchestrator → crawler #1 → #2 → xss → orchestrator."""
    state = _two_crawlers()
    assert state.cycle_agent(1) == "crawler"
    assert state.selected_delegation == "c1"
    assert state.cycle_agent(1) == "xss-detector"
    assert state.cycle_agent(1) == "crawler"
    assert state.selected_delegation == "c3"
    assert state.cycle_agent(1) == "orchestrator"  # wrap
    assert state.selected_delegation == ""
    assert state.cycle_agent(-1) == "crawler"
    assert state.selected_delegation == "c3"
    assert state.cycle_agent(-1) == "xss-detector"
    assert state.cycle_agent(-1) == "crawler"
    assert state.selected_delegation == "c1"
    assert state.cycle_agent(-1) == "orchestrator"
    # a cycle is a switch: the thread cache is invalidated
    assert state.thread_agent == ""
    assert THREAD_REFRESH in state.take_dirty()


def test_cycle_falls_back_to_the_first_chip_for_a_vanished_selection() -> None:
    state = _two_crawlers()
    state.selected_agent = "gone_mod"
    state.selected_delegation = "gone-cid"
    assert state.selected_chip() is None
    assert state.cycle_agent(0) == "orchestrator"
    assert state.selected_delegation == ""
    state.selected_agent = "gone_mod"
    assert state.cycle_agent() == "crawler"
    assert state.selected_delegation == "c1"
    # a stale pin of another type does not hold the selection either
    state.select_agent("crawler", "c1")
    state.selected_agent = "xss-detector"
    assert state.selected_chip() is None


def test_delegation_for_tool_call_resolves_the_task_row() -> None:
    state = _two_crawlers()
    assert state.delegation_for_tool_call("call-1") == "c1"
    assert state.delegation_for_tool_call("call-3") == "c3"
    assert state.delegation_for_tool_call("nope") == ""
    assert state.delegation_for_tool_call("") == ""


async def test_vanished_delegation_falls_back_to_orchestrator_without_error() -> None:
    """AC: a selected, finished delegation that disappeared (resume) → orchestrator, no error."""
    rows = (MessageInfo(type="human", content="goal"),)

    async def orchestrator_thread() -> tuple[MessageInfo, ...]:
        return rows

    state = _state(view=SimpleNamespace(thread_messages=orchestrator_thread))
    state.extend_feed(
        [_requested("c1", "crawler"), _requested("c3", "crawler"), _completed("c3", "crawler")]
    )
    state.threads = (
        _thread("c1", "crawler", "completed", call="call-1"),
        _thread("c3", "crawler", "completed", call="call-3"),
    )
    state.select_agent("crawler", "c1")
    state.thread = (MessageInfo(type="ai", content="crawler #1 thread"),)
    state.thread_agent = "crawler"
    assert state.take_dirty() == {THREAD_REFRESH}  # the switch's own re-read request

    # the resume: the journal window and the checkpointer no longer know c1
    state.feed.clear()
    state.extend_feed([_requested("c3", "crawler"), _completed("c3", "crawler")])
    state.threads = (_thread("c3", "crawler", "completed", call="call-3"),)
    chip = state.reconcile_selection()
    assert chip is not None
    assert chip.key == ORCHESTRATOR
    assert state.selected_agent == "orchestrator"
    assert state.selected_delegation == ""
    assert state.thread == ()
    assert state.thread_agent == ""
    assert state.take_dirty() == {THREAD_REFRESH}
    await state.load_thread()  # the worker's re-read: the orchestrator's thread
    assert state.thread_agent == "orchestrator"
    assert state.thread == rows
    assert not state.system_errors  # nothing degraded


def test_reconcile_pins_a_bare_name_to_its_newest_chip() -> None:
    state = _two_crawlers()
    state.selected_agent = "crawler"  # a name-only selection (no pin yet)
    chip = state.reconcile_selection()
    assert chip is not None
    assert chip.key == "c3"
    assert state.selected_delegation == "c3"
    assert state.take_dirty() == {THREAD_REFRESH}  # the empty cache is re-read
    # nothing changes for a consistent, loaded selection
    state.thread_agent = "crawler"
    assert state.reconcile_selection() is not None
    assert state.thread_agent == "crawler"
    assert state.take_dirty() == set()


def test_markup_uses_theme_variables() -> None:
    """The dots/badges reference theme variables (never color literals)."""
    live = AgentChip(key="c1", subagent="crawler", label="crawler #1", status="running")
    done = AgentChip(key="c2", subagent="crawler", label="crawler #2", status="completed")
    failed = AgentChip(key="c3", subagent="crawler", label="crawler #3", status="failed")
    paused = AgentChip(key="c4", subagent="xss", label="xss #1", status="running", pending=True)
    assert chip_markup(live) == "[$success]●[/] crawler #1"
    assert chip_markup(done) == "○ crawler #2 ✓"
    assert chip_markup(failed) == "○ crawler #3 [$error]✗[/]"
    assert chip_markup(paused) == "[$success]●[/] xss #1 [$warning]⏸[/]"
    # a label is markup-escaped, never interpreted
    odd = AgentChip(key="c5", subagent="a[b]", label="a[b] #1", status="completed")
    assert chip_markup(odd) == r"○ a\[b] #1 ✓"


# ---------------------------------------------------------------------------
# The strip widget (harness)
# ---------------------------------------------------------------------------


class _Harness(App[None]):
    """The strip alone, with the swarmy theme and a selection recorder."""

    def __init__(self, state: TuiState) -> None:
        super().__init__()
        register_swarmy_theme(self)
        self.state = state
        self.picked: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield AgentStrip()

    def on_mount(self) -> None:
        self.query_one("#agent-ribbon", AgentStrip).refresh_agents(self.state)

    @on(AgentSelected)
    def _agent_selected(self, event: AgentSelected) -> None:
        self.picked.append((event.agent, event.delegation))


async def test_strip_renders_chips_with_status_marks_and_selection() -> None:
    """AC: live ●, finished ○ … ✓/✗, ⏸ on a pending running delegation, selected class."""
    state = _state(
        _requested("c1", "crawler", "crawl the app"),
        _requested("c2", "xss-detector", "detect xss", offset=1),
        _requested("c3", "crawler", "crawl deeper", offset=2),
        _completed("c3", "crawler", "completed", offset=3),
        _completed("c1", "crawler", "failed", offset=4),
    )
    state.approvals = (_approval(),)
    app = _Harness(state)
    async with app.run_test(size=(120, 10)) as pilot:
        await pilot.pause()
        strip = app.query_one("#agent-ribbon", AgentStrip)
        assert isinstance(strip, AgentStrip)
        assert [chip.chip_key for chip in strip.chips] == [ORCHESTRATOR, "c1", "c2", "c3"]
        assert [chip.agent for chip in strip.chips] == [
            "orchestrator",
            "crawler",
            "xss-detector",
            "crawler",
        ]
        assert [chip.label for chip in strip.chips] == [
            "orchestrator",
            "crawler #1",
            "xss-detector #1",
            "crawler #2",
        ]
        assert _chip_texts(strip) == [
            "● orchestrator",
            "○ crawler #1 ✗",
            "● xss-detector #1 ⏸",
            "○ crawler #2 ✓",
        ]
        selected = list(app.query("#agent-ribbon .agent-chip.-selected"))
        assert [chip.chip_key for chip in selected] == [ORCHESTRATOR]
        # the tooltip is a Rich Text (never parsed as markup), compared by its plain text
        assert strip.chips[1].tooltip is not None
        assert strip.chips[1].tooltip.plain == "c1 · failed · crawl the app"
        assert strip.chips[0].tooltip is not None
        assert "orchestrator" in str(strip.chips[0].tooltip)
        # the approval drains → the badge disappears in place (same widget)
        before = strip.chips[2]
        state.approvals = ()
        strip.refresh_agents(state)
        await pilot.pause()
        assert strip.chips[2] is before
        assert _text(strip.chips[2]) == "● xss-detector #1"


async def test_chip_click_posts_the_exact_delegation_and_selection_follows() -> None:
    state = _two_crawlers()
    app = _Harness(state)
    async with app.run_test(size=(120, 10)) as pilot:
        await pilot.pause()
        strip = app.query_one("#agent-ribbon", AgentStrip)
        assert isinstance(strip, AgentStrip)
        strip.chips[3].post_message(_click(strip.chips[3]))
        await pilot.pause()
        assert app.picked == [("crawler", "c3")]
        strip.chips[0].post_message(_click(strip.chips[0]))
        await pilot.pause()
        assert app.picked[-1] == ("orchestrator", "")
        # the selection (made by the app in production) lights the chip in place
        state.select_agent("crawler", "c3")
        strip.refresh_agents(state)
        await pilot.pause()
        selected = list(app.query("#agent-ribbon .agent-chip.-selected"))
        assert [chip.label for chip in selected] == ["crawler #2"]
        assert not strip.chips[1].has_class("-selected")


async def test_strip_rebuilds_only_when_the_chip_set_changes() -> None:
    """A new delegation appends a chip; a status change keeps the existing widgets."""
    state = _state(
        _requested("c1", "crawler"),
        threads=(_thread("c1", "crawler", "running"),),
    )
    app = _Harness(state)
    async with app.run_test(size=(120, 10)) as pilot:
        await pilot.pause()
        strip = app.query_one("#agent-ribbon", AgentStrip)
        assert isinstance(strip, AgentStrip)
        first = strip.chips[1]
        # completion: text in place, same widget
        state.extend_feed([_completed("c1", "crawler")])
        state.threads = (_thread("c1", "crawler", "completed"),)
        strip.refresh_agents(state)
        await pilot.pause()
        assert strip.chips[1] is first
        assert _text(first) == "○ crawler #1 ✓"
        # a new delegation: the set changes → rebuilt, order kept, selection kept
        state.extend_feed([_requested("c2", "crawler", offset=5)])
        strip.refresh_agents(state)
        await pilot.pause()
        assert [chip.label for chip in strip.chips] == [
            "orchestrator",
            "crawler #1",
            "crawler #2",
        ]
        assert [chip.chip_key for chip in strip.chips] == [ORCHESTRATOR, "c1", "c2"]
        assert strip.chips[0].has_class("-selected")


# ---------------------------------------------------------------------------
# The console: keys, clicks, the stacked layout, the resume fallback
# ---------------------------------------------------------------------------


async def _drive_until(app: SwarmyTui, pilot: Pilot, *, chips: int) -> list[AgentChipView]:
    """Type the goal and wait until ``chips`` chips exist and the delegations finished."""

    chat_input = app.query_one("#chat-input", ChatInput)
    chat_input.focus()  # Enter must reach the input, not the transcript
    await pilot.pause()
    chat_input.text = "go"
    await pilot.press("enter")

    def the_delegations_finished() -> bool:
        # a type query is empty (never NoMatches) until the strip has built its chips
        found = list(app.query(AgentChipView))
        return len(found) == chips and all("✓" in _text(chip) for chip in found[1:])

    # the whole session (three model steps, two delegations) runs under this one wait:
    # the per-step default is too tight for a loaded runner, the former budget was 16 s
    await wait_until(pilot, the_delegations_finished, timeout=20.0, what="the delegations finished")
    return list(app.query(AgentChipView))


async def test_console_ctrl_t_shift_t_and_click_change_agent_and_transcript(tmp_path: Path) -> None:
    """AC: ctrl+t/ctrl+shift+t and a click change the selected agent and the transcript."""
    from tests.helpers.fake_models import final_reply, task_call
    from tests.unit.tui.test_app_harness import (
        make_session,
        transcript_text,
        transcript_widget_text,
    )

    from swarmy.tui.app import SwarmyTui
    from swarmy.tui.panels.chat import ChatPanel

    # sequential delegations of ONE type: tc-1 is probe_mod #1, tc-2 is #2
    session = await make_session(
        tmp_path,
        {
            "orchestrator": [
                task_call("probe one", "probe_mod", "tc-1"),
                task_call("probe two", "probe_mod", "tc-2"),
                final_reply("all done"),
            ],
            "probe_mod": [final_reply("sub done one"), final_reply("sub done two")],
        },
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()  # the harness idle wait, never a timed sleep (arch §15.1)
        found = await _drive_until(app, pilot, chips=3)
        state = app.state
        cid1, cid2 = state.delegation_for_tool_call("tc-1"), state.delegation_for_tool_call("tc-2")
        assert cid1
        assert cid2
        assert cid1 != cid2
        assert [chip.chip_key for chip in found] == [ORCHESTRATOR, cid1, cid2]
        assert [chip.label for chip in found] == ["orchestrator", "probe_mod #1", "probe_mod #2"]
        assert state.selected_agent == "orchestrator"
        assert state.selected_delegation == ""
        chat = app.query_one("#panel-chat", ChatPanel)
        transcript = app.query_one("#chat-log", Transcript)  # mounted; the waits read it

        # ctrl+t: the next chip — the transcript follows (worker re-read)
        await pilot.press("ctrl+t")

        def the_first_delegation_selected() -> bool:
            return (
                state.selected_agent == "probe_mod"
                and state.selected_delegation == cid1
                and chat.target == "probe_mod"
                and chat.target_label == "probe_mod #1"
                and state.thread_agent == "probe_mod"
                and "sub done one" in transcript_widget_text(transcript)
                and _selected_labels(app) == ["probe_mod #1"]
            )

        await wait_until(
            pilot, the_first_delegation_selected, what="ctrl+t selected the first delegation"
        )
        assert state.selected_agent == "probe_mod"
        assert state.selected_delegation == cid1
        assert chat.target == "probe_mod"
        assert chat.target_label == "probe_mod #1"
        assert state.thread_agent == "probe_mod"
        assert "sub done one" in transcript_text(app)
        assert "sub done two" not in transcript_text(app)
        selected = list(app.query("#agent-ribbon .agent-chip.-selected"))
        assert [chip.label for chip in selected] == ["probe_mod #1"]
        # the second delegation of the same type is its own stop
        await pilot.press("ctrl+t")

        def the_second_delegation_selected() -> bool:
            return (
                state.selected_delegation == cid2
                and chat.target_label == "probe_mod #2"
                and "sub done two" in transcript_widget_text(transcript)
            )

        await wait_until(
            pilot, the_second_delegation_selected, what="ctrl+t selected the second delegation"
        )
        assert state.selected_delegation == cid2
        assert chat.target_label == "probe_mod #2"
        assert "sub done two" in transcript_text(app)
        assert "sub done one" not in transcript_text(app)
        # ctrl+shift+t walks back
        await pilot.press("ctrl+shift+t")

        def the_selection_walked_back_to_the_first() -> bool:
            # settled (the worker's thread re-read included) before the next key
            return (
                state.selected_delegation == cid1
                and state.thread_agent == "probe_mod"
                and chat.target_label == "probe_mod #1"
            )

        await wait_until(
            pilot, the_selection_walked_back_to_the_first, what="ctrl+shift+t walked back to #1"
        )
        assert state.selected_delegation == cid1
        await pilot.press("ctrl+shift+t")

        def the_orchestrator_selected() -> bool:
            return (
                state.selected_agent == "orchestrator"
                and chat.target == "orchestrator"
                and chat.target_label == "orchestrator"
                and "all done" in transcript_widget_text(transcript)
            )

        await wait_until(
            pilot, the_orchestrator_selected, what="ctrl+shift+t returned to the orchestrator"
        )
        assert state.selected_agent == "orchestrator"
        assert chat.target == "orchestrator"
        assert chat.target_label == "orchestrator"
        assert "all done" in transcript_text(app)
        # a chip click selects that delegation exactly
        strip = app.query_one("#agent-ribbon", AgentStrip)
        assert isinstance(strip, AgentStrip)
        strip.chips[2].post_message(_click(strip.chips[2]))

        def the_clicked_delegation_selected() -> bool:
            return (
                state.selected_agent == "probe_mod"
                and state.selected_delegation == cid2
                and chat.target_label == "probe_mod #2"
                and "sub done two" in transcript_widget_text(transcript)
            )

        await wait_until(
            pilot, the_clicked_delegation_selected, what="the chip click selected delegation #2"
        )
        assert state.selected_agent == "probe_mod"
        assert state.selected_delegation == cid2
        assert chat.target_label == "probe_mod #2"
        assert "sub done two" in transcript_text(app)
        # Enter on a task row (InspectAgentRequested carries the call id) → that delegation
        app._on_inspect_agent_requested(InspectAgentRequested("probe_mod", "tc-1"))  # type: ignore[attr-defined]

        def the_task_row_inspected() -> bool:
            return (
                state.selected_delegation == cid1
                and state.thread_agent == "probe_mod"
                and chat.target_label == "probe_mod #1"
            )

        await wait_until(pilot, the_task_row_inspected, what="the task row inspected #1")
        assert state.selected_delegation == cid1
        assert state.thread_agent == "probe_mod"
        assert chat.target_label == "probe_mod #1"
    await session.close()


async def test_console_stacked_selection_lands_on_the_chat_tab(tmp_path: Path) -> None:
    """AC: in the stacked layout a selection (key or click) activates the Chat tab."""
    from tests.helpers.fake_models import final_reply, task_call
    from tests.unit.tui.test_app_harness import is_shown, make_session

    from swarmy.tui.app import SwarmyTui
    from swarmy.tui.state import CHAT_TAB

    session = await make_session(
        tmp_path,
        {
            "orchestrator": [
                task_call("probe with facmod", "probe_mod", "fc-1"),
                final_reply("done"),
            ],
            "probe_mod": [final_reply("probe done")],
        },
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()  # the harness idle wait, never a timed sleep (arch §15.1)
        found = await _drive_until(app, pilot, chips=2)
        assert [chip.label for chip in found] == ["orchestrator", "probe_mod #1"]
        await pilot.resize_terminal(99, 40)

        def the_stacked_regime_applied() -> bool:
            return app.state.layout_mode == "narrow"

        await wait_until(
            pilot, the_stacked_regime_applied, what="the relayout to the stacked regime"
        )
        assert app.state.layout_mode == "narrow"
        app.query_one("#chat-log").focus()  # type: ignore[attr-defined]  # digits are text in the input
        await pilot.pause()
        await pilot.press("3")  # Findings: the chat column is hidden
        await pilot.pause()
        assert app.state.active_tab == "panel-findings"
        assert not is_shown(app.query_one("#chat-column"))
        # ctrl+t from a right-hand tab: the selection lands on the Chat tab
        await pilot.press("ctrl+t")

        def the_selection_landed_on_the_chat_tab() -> bool:
            # a query is empty (never NoMatches) until the column is mounted
            chat_column = app.query("#chat-column")
            return (
                app.state.active_tab == CHAT_TAB
                and len(chat_column) == 1
                and is_shown(chat_column[0])
                and app.state.selected_agent == "probe_mod"
                and app.state.thread_agent == "probe_mod"
            )

        await wait_until(
            pilot, the_selection_landed_on_the_chat_tab, what="ctrl+t landed on the Chat tab"
        )
        assert app.state.active_tab == CHAT_TAB
        assert is_shown(app.query_one("#chat-column"))
        assert app.state.selected_agent == "probe_mod"
        assert app.state.thread_agent == "probe_mod"
        # (the hidden Findings table's focus relocated to the Chat tab's target —
        # the input — where digits are text; leave it before navigating again)
        app.query_one("#chat-log").focus()  # type: ignore[attr-defined]
        await pilot.pause()
        # back to Findings; a chip click (the strip's message path) lands on Chat too
        await pilot.press("3")
        await pilot.pause()
        assert app.state.active_tab == "panel-findings"
        strip = app.query_one("#agent-ribbon", AgentStrip)
        assert isinstance(strip, AgentStrip)
        strip.chips[0].post_message(_click(strip.chips[0]))

        def the_click_landed_on_the_chat_tab() -> bool:
            return app.state.active_tab == CHAT_TAB and app.state.selected_agent == "orchestrator"

        await wait_until(
            pilot, the_click_landed_on_the_chat_tab, what="the chip click landed on the Chat tab"
        )
        assert app.state.active_tab == CHAT_TAB
        assert app.state.selected_agent == "orchestrator"
        # wide again: the strip stays on the selected chip, the Chat tab leaves the strip
        await pilot.resize_terminal(120, 44)

        def the_wide_regime_applied() -> bool:
            return app.state.layout_mode == "wide" and _selected_labels(app) == ["orchestrator"]

        await wait_until(pilot, the_wide_regime_applied, what="the relayout to the wide regime")
        assert app.state.layout_mode == "wide"
        selected = list(app.query("#agent-ribbon .agent-chip.-selected"))
        assert [chip.label for chip in selected] == ["orchestrator"]
    await session.close()


async def test_console_resume_falls_back_to_orchestrator_without_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC: a selected finished delegation that vanished after a resume → orchestrator, no error."""
    from tests.helpers.fake_models import final_reply, task_call
    from tests.unit.tui.test_app_harness import (
        make_session,
        transcript_text,
        transcript_widget_text,
    )

    from swarmy.tui.app import SwarmyTui
    from swarmy.tui.panels.chat import ChatPanel
    from swarmy.tui.state import SessionView

    session = await make_session(
        tmp_path,
        {
            "orchestrator": [
                task_call("probe with facmod", "probe_mod", "fc-1"),
                final_reply("done"),
            ],
            "probe_mod": [final_reply("probe done")],
        },
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()  # the harness idle wait, never a timed sleep (arch §15.1)
        await _drive_until(app, pilot, chips=2)
        state = app.state
        cid = state.delegation_for_tool_call("fc-1")
        assert cid
        transcript = app.query_one("#chat-log", Transcript)  # mounted; the waits read it
        app._inspect_agent("probe_mod", cid)  # type: ignore[attr-defined]

        def the_delegation_inspected() -> bool:
            return (
                state.selected_delegation == cid
                and state.thread_agent == "probe_mod"
                and "probe done" in transcript_widget_text(transcript)
            )

        await wait_until(pilot, the_delegation_inspected, what="the delegation's thread loaded")
        assert state.selected_delegation == cid
        assert state.thread_agent == "probe_mod"
        assert "probe done" in transcript_text(app)

        # the resume: the journal window and the checkpointer no longer know it
        async def no_threads(self: SessionView) -> tuple[ThreadInfo, ...]:
            return ()

        monkeypatch.setattr(SessionView, "subagent_threads", no_threads)
        state.feed.clear()
        state.subagent_transcripts.clear()
        await state.refresh()
        app.refresh_panels()  # type: ignore[attr-defined]
        chat = app.query_one("#panel-chat", ChatPanel)

        def the_selection_fell_back_to_the_orchestrator() -> bool:
            # the transcript is repainted after the re-read: wait for the old thread to go
            return (
                state.selected_agent == "orchestrator"
                and state.selected_delegation == ""
                and chat.target == "orchestrator"
                and chat.target_label == "orchestrator"
                and state.thread_agent == "orchestrator"
                and _selected_labels(app) == ["orchestrator"]
                and "done" in transcript_widget_text(transcript)
                and "probe done" not in transcript_widget_text(transcript)
            )

        await wait_until(
            pilot,
            the_selection_fell_back_to_the_orchestrator,
            what="the vanished selection fell back to the orchestrator",
        )
        assert state.selected_agent == "orchestrator"
        assert state.selected_delegation == ""
        assert chat.target == "orchestrator"
        assert chat.target_label == "orchestrator"
        assert state.thread_agent == "orchestrator"
        selected = list(app.query("#agent-ribbon .agent-chip.-selected"))
        assert [chip.label for chip in selected] == ["orchestrator"]
        assert "done" in transcript_text(app)  # the orchestrator's thread, not an error line
        assert "probe done" not in transcript_text(app)
        assert not state.system_errors  # nothing degraded
    await session.close()
