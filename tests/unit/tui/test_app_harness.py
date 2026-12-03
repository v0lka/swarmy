"""T4.1.2 - T4.4.2 acceptance criteria against the Textual harness (headless).

Every panel of the D10 grid is exercised on a REAL composed session with a
scripted chat model (no network, no API keys — the M3 pattern). The harness
drives the same event loop the workers run on, so the session worker serves
coalesced batches exactly like in production.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.text import Text
from tests.helpers.agent_modules import make_module
from tests.helpers.fake_models import ScriptedChatModel, final_reply, one_shot_model
from tests.helpers.sessions import track
from tests.helpers.textual import wait_until
from textual.widgets import Button, DataTable, RichLog, Static, Tab, TextArea

from swarmy.core.config import (
    PolicySpec,
    ScopeEntries,
    SecretsConfig,
    SessionConfig,
    TargetConfig,
)
from swarmy.core.session import Session
from swarmy.memory.models import (
    AttackEdgeDraft,
    AttackNodeDraft,
    EndpointDraft,
    EvidenceDraft,
    FindingDraft,
    Severity,
)
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ApprovalCard, ApprovalDecision, ChatInput, Transcript
from swarmy.tui.panels.activity import ActivityPanel
from swarmy.tui.panels.approvals import ApprovalsPanel
from swarmy.tui.panels.chat import ChatPanel
from swarmy.tui.panels.endpoints import EndpointsPanel
from swarmy.tui.panels.findings import FindingCardRequested, FindingsPanel
from swarmy.tui.panels.plan import PlanPanel
from swarmy.tui.panels.trees import TreesPanel
from swarmy.tui.state import MessageInfo, SessionView, ThreadInfo
from swarmy.tui.theme import CRITICAL, GOOD, WARNING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

pytestmark = pytest.mark.unit

SECRET_VALUE = "op-secret-123"


def _tool_call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _ai(*tool_calls: dict[str, object]) -> Any:
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=list(tool_calls))  # type: ignore[arg-type]


def renderable_text(renderable: object) -> str:
    """Render one rich renderable to plain text (the §6.8 scan surface)."""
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


def is_shown(widget: Widget) -> bool:
    """Whether the widget and every ancestor are displayed (not ``display: none``)."""
    return all(node.display for node in widget.ancestors_with_self)


def transcript_widget_text(transcript: Transcript, *, include_hidden: bool = False) -> str:
    """The rendered text of the chat transcript: every Static, in DOM order.

    Only displayed widgets by default (what the operator sees); the
    ``include_hidden`` scan also covers collapsed/undisplayed blocks — the
    masking regression must hold for content that is merely not shown yet.
    """
    return "\n".join(
        static_text(widget)
        for widget in transcript.walk_children(Static)
        if include_hidden or is_shown(widget)
    )


def transcript_text(app: SwarmyTui) -> str:
    """The rendered text of the console's chat transcript."""
    return transcript_widget_text(app.query_one("#chat-log", Transcript))


def status_text(app: SwarmyTui) -> str:
    """The rendered text of the global status bar."""
    return static_text(app.query_one("#status-bar", Static))


class GatedModel(ScriptedChatModel):
    """Scripted model whose answers wait for ``gate`` (a step that takes long)."""

    def __init__(self, gate: asyncio.Event, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._gate = gate

    async def _agenerate(self, messages: Any, stop: Any = None, **kwargs: Any) -> Any:
        await self._gate.wait()
        return await super()._agenerate(messages, stop=stop, **kwargs)


async def make_session(
    tmp_path: Path,
    scripts: dict[str, list[object]] | None = None,
    *,
    risk: str = "passive",
    module_name: str = "probe_mod",
    secrets: SecretsConfig | None = None,
    model: ScriptedChatModel | None = None,
    policies: list[PolicySpec] | None = None,
) -> Session:
    """One composed session with a scripted model and one fixture module.

    ``model`` overrides the scripted default (a gated/slow double for the
    step-in-progress scenarios). ``policies`` replaces the built-in event
    policies — a panel scenario that publishes a ``GuardrailBlocked`` feed
    event passes ``ignore`` so the runtime does not queue an orchestrator
    notification (and a step) behind it.
    """
    agents = tmp_path / "agents"
    make_module(
        agents,
        module_name,
        description="Fixture module for the harness.",
        prompt=f"You are {module_name}: probe the authorized target.",
        risk=risk,  # type: ignore[arg-type]
    )
    model_: ScriptedChatModel | Any
    if model is not None:
        model_ = model
    elif scripts is None:
        model_ = one_shot_model()
    else:
        model_ = ScriptedChatModel(scripts=scripts, fallback_reply="done")
    config = SessionConfig(
        target=TargetConfig(base_url="http://127.0.0.1:9/"),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], schemes=["http"]),
        agents_dirs=[str(agents)],
        profile="normal",
        policies=policies if policies is not None else [],
    )
    opened = await Session.open(
        config=config, session_dir=tmp_path / "s", secrets=secrets, model=model_
    )
    return track(opened)  # closed by the conftest fixture if a test fails first


@contextlib.asynccontextmanager
async def console(
    tmp_path: Path,
    scripts: dict[str, list[object]] | None = None,
    *,
    session: Session | None = None,
    size: tuple[int, int] = (120, 44),
    opening_goal: str | None = None,
    **session_kwargs: Any,
) -> AsyncIterator[tuple[SwarmyTui, Pilot, Session]]:
    """The console over a composed session — ``(app, pilot, session)``, closed on every path.

    The session is ``make_session(tmp_path, scripts, **session_kwargs)`` unless
    ``session`` is given (a pending-interrupt session); the console is built
    with ``opening_goal`` and driven on the Textual harness at ``size``. The
    session closes in ``finally``: a failing assertion must not leak it (its
    non-daemon aiosqlite threads keep the interpreter alive at exit).
    """
    opened = (
        session if session is not None else await make_session(tmp_path, scripts, **session_kwargs)
    )
    try:
        app = SwarmyTui(opened, opening_goal=opening_goal)
        async with app.run_test(size=size) as pilot:
            yield app, pilot, opened
    finally:
        await opened.close()


# ---------------------------------------------------------------------------
# T4.1.2 — the app starts on a real session; workers do not block the UI
# ---------------------------------------------------------------------------


async def test_app_starts_with_six_panels(tmp_path: Path) -> None:
    """AC T4.1.2: the D10 grid mounts over a real composed session."""
    async with console(tmp_path) as (app, pilot, _session):
        await pilot.pause()
        for panel_id in (
            "#panel-chat",
            "#panel-activity",
            "#panel-findings",
            "#panel-approvals",
            "#panel-trees",
            "#panel-plans",
        ):
            assert app.query_one(panel_id) is not None
        # the preloaded journal tail is on screen (TargetSet of the fresh session)
        activity = app.query_one("#activity-log", RichLog)
        await wait_until(
            pilot, lambda: "TargetSet" in richlog_text(activity), what="the journal tail rendered"
        )


async def test_typing_starts_in_the_chat_input(tmp_path: Path) -> None:
    """The opening goal can be typed without hunting for the input.

    Regression: Textual's default ``AUTO_FOCUS = "*"`` focused the Chat
    panel's ``RichLog`` (the first focusable widget in the DOM), so operator
    keystrokes went into the transcript viewer — no ``OperatorMessage`` was
    journaled and the mission never started. The digit bindings stay global
    (``2`` still switches to Activity); every other printable key starts a
    chat message.
    """
    async with console(tmp_path) as (app, pilot, _session):
        await pilot.pause()
        assert not isinstance(app.focused, ChatInput)
        await pilot.press("h")
        await pilot.pause()
        assert isinstance(app.focused, ChatInput)
        assert app.focused.id == "chat-input"
        assert app.query_one("#chat-input", ChatInput).text == "h"
        # the digit panel bindings still work while the chat is not focused
        app.query_one("#chat-log", Transcript).focus()
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert app.focused is not None
        assert app.focused.id == "delegation-table"


async def test_tab_cycle_reaches_the_filter_chips(tmp_path: Path) -> None:
    """``tab`` walks the active panel's filter chips — the help table promises it.

    Regression: the explicit cycle (``SwarmyScreen``'s priority ``tab``)
    stopped only on the panel's focus target, so the Endpoints/Activity
    ``Button``/``Checkbox`` chips were unreachable from the keyboard, which
    Textual's default walk had reached before M6. ``enter`` presses a status
    chip, ``space`` ticks the out-of-scope box; neither key lands in the
    composer, and ``shift+tab`` walks back.
    """
    async with console(tmp_path) as (app, pilot, _session):
        await pilot.pause()
        app.select_tab("panel-endpoints")
        await pilot.pause()
        assert [widget.id for widget in app._focus_stops()] == [
            "chat-input",
            "agent-ribbon",
            "tabs",
            "endpoints-table",
            "filter-all",
            "filter-undiscovered",
            "filter-probed",
            "filter-analyzed",
            "filter-oos",
        ]
        app.query_one("#tabs").focus()
        await pilot.press("tab")  # the strip → the panel's focus target
        await pilot.pause()
        assert app.focused is app.query_one("#endpoints-table", DataTable)
        for chip in ("filter-all", "filter-undiscovered", "filter-probed"):
            await pilot.press("tab")
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == chip
        await pilot.press("enter")  # a status chip filters the table
        await pilot.pause()
        endpoints = app.query_one("#panel-endpoints", EndpointsPanel)
        assert endpoints.status_filter == "probed"
        await pilot.press("tab")
        await pilot.press("tab")
        await pilot.pause()
        assert app.focused is not None
        assert app.focused.id == "filter-oos"
        await pilot.press("space")  # the box ticks; the composer does not take the key
        await pilot.pause()
        assert endpoints.oos_only is True
        assert not isinstance(app.focused, ChatInput)
        await pilot.press("shift+tab")
        await pilot.pause()
        assert app.focused is not None
        assert app.focused.id == "filter-analyzed"
        # the Activity chips and the feed log follow the delegation table the same way
        app.select_tab("panel-activity")
        await pilot.pause()
        assert [widget.id for widget in app._focus_stops()][3:] == [
            "delegation-table",
            "filter-all",
            "filter-http",
            "filter-task",
            "filter-guardrail",
            "filter-memory",
            "activity-log",
        ]


async def test_empty_chat_shows_the_start_hint(tmp_path: Path) -> None:
    """The empty chat panel tells the operator how to start the mission."""
    async with console(tmp_path) as (app, pilot, _session):
        await wait_until(
            pilot, lambda: "Type your goal" in transcript_text(app), what="the start hint rendered"
        )


async def test_typing_the_goal_starts_the_mission(tmp_path: Path) -> None:
    """No panel key, no click: typing the goal starts the orchestrator step.

    Regression for the "panels open but nothing happens" report: with the
    Chat ``RichLog`` focused, the typed goal never reached the input, so no
    ``OperatorMessage`` was journaled and the swarm stayed idle.
    """
    async with console(tmp_path, {"orchestrator": [final_reply("ack: starting the probe")]}) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        for char in "run the probe":
            await pilot.press("space" if char == " " else char)
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: "ack: starting the probe" in transcript_text(app),
            what="the orchestrator step completed",
        )
        reader = session.reader
        assert reader is not None
        assert len(await reader.by_type("OperatorMessage")) == 1
        assert "ack: starting the probe" in transcript_text(app)


async def test_opening_goal_starts_the_mission_without_keystrokes(tmp_path: Path) -> None:
    """A goal file handed to the console starts the mission by itself (arch §3.4).

    The opening goal is journaled as the first ``OperatorMessage`` on mount
    and the worker's first pass runs the orchestrator step — nothing is
    typed, and the "Type your goal" hint never shows.
    """
    async with console(
        tmp_path,
        {"orchestrator": [final_reply("ack: goal file received")]},
        opening_goal="run the probe",
    ) as (app, pilot, session):
        await wait_until(
            pilot,
            lambda: "ack: goal file received" in transcript_text(app),
            what="the opening goal's step completed",
        )
        reader = session.reader
        assert reader is not None
        assert len(await reader.by_type("OperatorMessage")) == 1
        assert app.view.pending_injections() == 0
        transcript = transcript_text(app)
        assert "run the probe" in transcript
        assert "ack: goal file received" in transcript
        assert "Type your goal" not in transcript


async def test_opening_goal_is_served_while_the_first_step_runs(tmp_path: Path) -> None:
    """The goal reaches the feed at once; live events keep flowing during a step.

    Regression (the "panels open, nothing happens" report of the goal-file
    auto-start): the worker used to await ``run_step`` directly, so a step
    that takes minutes — a ``task()`` delegation runs inside the graph
    invocation — froze every panel, and the opening goal stayed unserved
    behind an empty first batch with the "Type your goal" hint on screen for
    the whole step. The step now runs as a task while the loop keeps serving
    (arch §10.1).
    """
    gate = asyncio.Event()
    async with console(
        tmp_path,
        model=GatedModel(gate, scripts={}, fallback_reply="ack: after the gate"),
        opening_goal="run the probe",
    ) as (app, pilot, session):
        await pilot.pause()
        runtime = session.runtime
        assert runtime is not None
        await wait_until(
            pilot,
            lambda: runtime.active_calls == 1,
            lambda: "run the probe" in transcript_text(app),  # served while the step runs
            what="the first step started on the opening goal",
        )
        transcript = transcript_text(app)
        assert "Type your goal" not in transcript
        # a swarm event landing mid-step reaches the panels without waiting
        journal, bus = session.journal, session.bus
        assert journal is not None
        assert bus is not None
        from swarmy.events.models import EndpointsDiscoveredPayload, EventSource

        envelope = await journal.append(
            type="EndpointsDiscovered",
            source=EventSource.PLATFORM,
            source_detail="test",
            correlation_id="",
            payload=EndpointsDiscoveredPayload(endpoints=[], out_of_scope_count=0),
        )
        activity = app.query_one("#activity-log", RichLog)
        await bus.publish(envelope)
        await wait_until(
            pilot,
            lambda: "EndpointsDiscovered" in richlog_text(activity),
            what="the mid-step event reached the activity log",
        )
        assert runtime.active_calls == 1  # still the one step (AD-8: single writer)
        gate.set()
        await wait_until(
            pilot,
            lambda: runtime.active_calls == 0,
            lambda: "ack: after the gate" in transcript_text(app),
            what="the gated step completed",
        )


async def test_console_closes_while_a_step_is_still_running(tmp_path: Path) -> None:
    """ctrl+q during a long step: the step task is cancelled, the console exits.

    The step runs as a task (arch §10.1), so app shutdown cancels it instead
    of waiting for a model that may answer minutes later.
    """
    gate = asyncio.Event()
    async with console(
        tmp_path,
        model=GatedModel(gate, scripts={}, fallback_reply="never delivered"),
        opening_goal="run the probe",
    ) as (_app, pilot, session):
        await pilot.pause()
        runtime = session.runtime
        assert runtime is not None
        await wait_until(pilot, lambda: runtime.active_calls == 1, what="the first step started")
        # leaving the context quits the app with the step still inside the model
    assert gate.is_set() is False  # the model never answered: the step was cancelled


async def test_the_worker_stops_cleanly_when_the_console_is_torn_down_under_it(
    tmp_path: Path,
) -> None:
    """An external teardown closes the DOM before Textual cancels the workers.

    The harness leaving ``run_test`` (and a lost terminal) dismantle the widgets
    first and cancel the workers after; a worker pass resuming from an await in
    that window used to fail on ``NoMatches`` and surface as ``WorkerFailed`` at
    exit. It stops instead: nothing is left to paint. The repaint runs only
    after the step returned, so a ``NoMatches`` never abandons a step in flight
    (the gated-step test above is that half).
    """
    async with console(tmp_path, {"orchestrator": [final_reply("must not run")]}) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        worker = next(w for w in app.workers if w.name == "_session_worker")
        assert worker.is_running
        with app.batch_update():  # as `_shutdown` does: no repaint while the DOM goes
            await app.screen.remove_children()  # what an external teardown does to the DOM
        # a real batch: the pass repaints (the idle tick only touches the status
        # bar, which swallows its own errors) and finds nothing to paint
        from swarmy.events.models import EndpointsDiscoveredPayload, EventSource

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
        await wait_until(pilot, lambda: not worker.is_running, what="the session worker stopped")
        assert not worker.is_cancelled  # it returned from its loop…
        assert worker.error is None  # …rather than failing on the missing widgets
    # leaving the context raises no WorkerFailed: the worker is already finished


async def test_without_an_opening_goal_the_console_stays_idle(tmp_path: Path) -> None:
    """No goal file: nothing is sent and the start hint shows (chat-only start)."""
    async with console(tmp_path, {"orchestrator": [final_reply("must not run")]}) as (
        app,
        pilot,
        session,
    ):
        await wait_until(
            pilot, lambda: "Type your goal" in transcript_text(app), what="the start hint rendered"
        )
        reader = session.reader
        assert reader is not None
        assert await reader.by_type("OperatorMessage") == []
        assert app.view.pending_injections() == 0
        assert "must not run" not in transcript_text(app)


async def test_status_bar_is_idle_on_a_fresh_session(tmp_path: Path) -> None:
    """No goal, no step: the bar tells the operator how to start."""
    async with console(tmp_path) as (app, pilot, _session):
        await wait_until(pilot, lambda: "idle" in status_text(app), what="the idle bar rendered")
        text = status_text(app)
        assert "type a goal" in text
        assert "working" not in text


async def test_status_bar_shows_working_and_elapsed_while_the_step_runs(
    tmp_path: Path,
) -> None:
    """A slow model step is visible as a spinner + elapsed time + last-event age.

    Regression for the "is the app frozen or waiting for the LLM?" report:
    before the status bar the console showed nothing at all for the whole
    model call.
    """
    gate = asyncio.Event()
    async with console(
        tmp_path,
        model=GatedModel(gate, scripts={}, fallback_reply="ack: after the gate"),
        opening_goal="run the probe",
    ) as (app, pilot, _session):
        await pilot.pause()
        await wait_until(
            pilot, lambda: "working" in status_text(app), what="the step showed as working"
        )
        first_elapsed = app.state.step_elapsed()
        # time passing is the thing under test: wait for the step clock itself to advance
        await wait_until(
            pilot,
            lambda: app.state.step_elapsed() > first_elapsed,
            what="the step clock advanced while the step ran",
        )
        assert app.state.step_elapsed() > first_elapsed  # the clock really advances
        assert "working" in status_text(app)
        gate.set()
        await wait_until(
            pilot,
            lambda: "turn complete" in status_text(app),
            lambda: app._notified_turns >= 1,  # one completion toast, not a storm
            what="the bar reported the completed turn",
        )


async def test_status_bar_reports_turn_complete(tmp_path: Path) -> None:
    """After a normal step the bar persistently says the turn is over."""
    async with console(
        tmp_path, {"orchestrator": [final_reply("ack: all done")]}, opening_goal="run the probe"
    ) as (app, pilot, _session):
        await wait_until(
            pilot, lambda: "turn complete" in status_text(app), what="the bar said turn complete"
        )


async def test_status_bar_reports_waiting_for_operator_approval(tmp_path: Path) -> None:
    """A pending HITL request is visible in the bar, not only in its panel."""
    async with console(
        tmp_path,
        session=await _session_with_pending_interrupt(tmp_path),
        opening_goal="run the gated probe",
    ) as (app, pilot, _session):
        await wait_until(
            pilot,
            lambda: "waiting for operator approval" in status_text(app),
            lambda: "1 in the HITL queue" in status_text(app),
            what="the bar reported the pending approval",
        )
        text = status_text(app)
        assert "waiting for operator approval" in text
        assert "1 in the HITL queue" in text


async def test_status_bar_reports_plan_complete(tmp_path: Path) -> None:
    """All todos completed + nothing pending → the plan is complete, not just idle."""
    async with console(tmp_path) as (app, pilot, _session):
        await pilot.pause()
        app.state.step_started()
        app.state.step_finished()
        app.state.absorb({"todos": [{"content": "map the target", "status": "completed"}]})
        app._refresh_status_bar()
        assert "plan complete" in status_text(app)


async def test_chat_renders_untrusted_markers_as_red_background(tmp_path: Path) -> None:
    """§6.8 markers in a reply never appear as text; the content stays visible."""
    from swarmy.tools.projector import UNTRUSTED_BEGIN, UNTRUSTED_END

    async with console(
        tmp_path,
        {
            "orchestrator": [
                final_reply(f"quote: {UNTRUSTED_BEGIN} target said hello {UNTRUSTED_END}")
            ]
        },
        opening_goal="run the probe",
    ) as (app, pilot, _session):
        await wait_until(
            pilot, lambda: "target said hello" in transcript_text(app), what="the reply rendered"
        )
        transcript = transcript_text(app)
        assert "untrusted-target-content" not in transcript
        assert "target said hello" in transcript


async def test_opening_goal_failure_degrades_to_the_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A journaling failure of the opening goal keeps the console up (Issue #28)."""

    async def broken(self: SessionView, text: str) -> None:
        raise RuntimeError("journal is closed")

    session = await make_session(tmp_path, {"orchestrator": [final_reply("unused")]})
    monkeypatch.setattr(SessionView, "send_operator_message", broken)
    app = SwarmyTui(session, opening_goal="run the probe")
    async with app.run_test(size=(120, 44)) as pilot:
        await wait_until(
            pilot,
            lambda: any("journal is closed" in line for line in app.state.system_errors),
            what="the journaling failure reached the error line",
        )
        # the console is still alive: the worker loop serves the preloaded feed
        assert app.state.event_count >= 1
        # the failed message was never queued, so the orchestrator did not step
        assert "unused" not in transcript_text(app)


async def test_workers_do_not_block_ui(tmp_path: Path) -> None:
    """AC T4.1.2: rendering ticks during an event flow; keys keep working."""
    async with console(tmp_path) as (app, pilot, session):
        await pilot.pause()
        writer = session.journal
        bus = session.bus
        assert writer is not None
        assert bus is not None
        from swarmy.events.models import EndpointsDiscoveredPayload, EventSource

        for _index in range(12):
            envelope = await writer.append(
                type="EndpointsDiscovered",
                source=EventSource.PLATFORM,
                source_detail="test",
                correlation_id="",
                payload=EndpointsDiscoveredPayload(endpoints=[], out_of_scope_count=0),
            )
            await bus.publish(envelope)
        activity = app.query_one("#activity-log", RichLog)
        await wait_until(
            pilot,
            lambda: len(activity.lines) >= 12,  # every event reached the feed
            what="the twelve events reached the activity log",
        )
        await pilot.press("1")  # focus the chat panel's input
        await pilot.pause()
        assert isinstance(app.focused, ChatInput)


# ---------------------------------------------------------------------------
# T4.2.1 — chat round trip + sanitized subagent inspection
# ---------------------------------------------------------------------------


async def test_delegation_table_matches_the_journal(tmp_path: Path) -> None:
    """AC T4.2.2: the delegation tree mirrors TaskRequested/TaskCompleted.

    The Swarm Activity delegation table is compared row-by-row with the
    journal (the source of truth): one row per TaskRequested correlation_id,
    the subagent name from the request, and the status/digest taken from the
    matching TaskCompleted payload.
    """
    session = await make_session(
        tmp_path,
        {
            "orchestrator": [
                _ai(
                    _tool_call(
                        "task",
                        {"description": "probe once", "subagent_type": "probe_mod"},
                        "call-o1",
                    )
                ),
                final_reply("delegation finished"),
            ],
            "probe_mod": [
                _ai(_tool_call("probe_mod_probe", {"message": "ping"}, "m1")),
                final_reply("probe done"),
            ],
        },
        risk="passive",
    )
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.pause()
            await pilot.press("1")  # focus the chat input
            app.query_one("#chat-input", ChatInput).text = "run the probe"
            await pilot.press("enter")
            # the journal is the truth: wait until the delegation completed AND the
            # session worker finished draining the step before close (otherwise the
            # app worker dies mid-run_step)
            reader = session.reader
            runtime = session.runtime
            assert reader is not None
            assert runtime is not None

            async def the_delegation_completed() -> bool:
                return (
                    bool(await reader.by_type("TaskCompleted"))
                    and app.view.pending_injections() == 0
                    and runtime.active_calls == 0
                )

            await wait_until(pilot, the_delegation_completed, what="the delegation completed")
            completed = await reader.by_type("TaskCompleted")
            requested = await reader.by_type("TaskRequested")
            assert len(requested) == 1, "the delegation never reached the journal"
            assert len(completed) == 1, "the delegation never completed"
            request_payload = requested[0].payload
            completion_payload = completed[0].payload
            assert completion_payload.correlation_id == request_payload.correlation_id
            # reconcile the on-screen delegation table against the journal
            app.refresh_panels()
            table = app.query_one("#delegation-table", DataTable)
            await wait_until(
                pilot, lambda: table.row_count == 1, what="the delegation table got its row"
            )
            row_keys = list(table.rows)
            cells = table.get_row(row_keys[0])
            assert str(row_keys[0].value) == request_payload.correlation_id
            assert cells[0] == request_payload.correlation_id[:8]
            assert str(cells[1]) == request_payload.subagent
            assert str(cells[2]) == completion_payload.status
            # the status is colored (the traffic light of the Plans panel)
            assert isinstance(cells[2], Text)
            assert cells[2].style == {"completed": GOOD, "failed": CRITICAL}.get(
                str(cells[2]), WARNING
            )
            # The digest cell is the projected summary: masked, with the §6.8
            # markers never printed as text — the TUI renderer paints the
            # enclosed content with a red background instead.
            digest_cell = cells[3]
            assert completion_payload.summary_digest in str(digest_cell)
            assert "untrusted-target-content" not in str(digest_cell)
            # the Plans panel shows the live delegation plan (no todos yet);
            # it is a hidden tab until shown (dirty-tab model)
            app.select_tab("panel-plans")
            await pilot.pause()
            plans = app.query_one("#panel-plans", PlanPanel)
            plans_text = static_text(plans.query_one("#plans-todos", Static))
            assert request_payload.subagent in plans_text
            assert completion_payload.status in plans_text
            assert "delegations" in static_text(plans.query_one("#plans-stats", Static))
    finally:
        await session.close()


async def test_chat_round_trip(tmp_path: Path) -> None:
    """AC T4.2.1: send → orchestrator → reply rendered, OperatorMessage journaled."""
    async with console(tmp_path, {"orchestrator": [final_reply("ack: continuing recon")]}) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        await pilot.press("1")  # focus the chat input
        app.query_one("#chat-input", ChatInput).text = "please continue"
        await pilot.press("enter")
        await wait_until(
            pilot,
            lambda: "ack: continuing recon" in transcript_text(app),
            what="the round trip's reply rendered",
        )
        transcript = transcript_text(app)
        assert "please continue" in transcript
        assert "ack: continuing recon" in transcript
        reader = session.reader
        assert reader is not None
        assert len(await reader.by_type("OperatorMessage")) == 1


async def test_subagent_inspection_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC T4.2.1: the delegation thread masks operator secrets (§6.8).

    The chip switch goes the real way: ``_inspect_agent`` invalidates the
    thread cache and marks it dirty, the worker's next pass reads the
    delegation thread through the facade (``subagent_messages``), and the
    transcript renders it masked.
    """
    session = await make_session(
        tmp_path,
        secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE}),
    )
    rows = (
        MessageInfo(type="human", content="probe with token " + SECRET_VALUE),
        MessageInfo(type="ai", content="result recorded"),
    )

    async def fake_subagent_messages(
        self: SessionView, correlation_id: str
    ) -> tuple[MessageInfo, ...]:
        assert correlation_id == "task-1"
        return rows

    threads = (
        ThreadInfo(
            checkpoint_ns="tools:c1",
            tool_call_id="c1",
            subagent="probe_mod",
            correlation_id="task-1",
            status="completed",
            label="probe_mod #1",
            source="ledger",
        ),
    )

    async def fake_subagent_threads(self: SessionView) -> tuple[ThreadInfo, ...]:
        return threads

    monkeypatch.setattr(SessionView, "subagent_messages", fake_subagent_messages)
    monkeypatch.setattr(SessionView, "subagent_threads", fake_subagent_threads)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app.state.threads = threads
        app._inspect_agent("probe_mod")
        chat = app.query_one("#panel-chat", ChatPanel)
        await wait_until(
            pilot,
            lambda: "result recorded" in transcript_widget_text(chat.transcript),
            what="the delegation thread rendered in the chat panel",
        )
        assert app.state.selected_agent == "probe_mod"
        assert app.state.thread_agent == "probe_mod"
        transcript = transcript_widget_text(chat.transcript)
        assert SECRET_VALUE not in transcript  # masked away
        assert "<masked:X-Token>" in transcript
        assert "result recorded" in transcript
        assert "probe with token" in transcript


# ---------------------------------------------------------------------------
# T4.2.3 — findings card, plans, approvals (t634: the pinned card)
# ---------------------------------------------------------------------------


async def test_finding_card_shows_raw_values_and_evidence(tmp_path: Path) -> None:
    """AC T4.2.3: the card carries raw payload + resolvable evidence paths."""
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    evidence_dir = session.session_dir / "evidence" / "ev-1"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    raw_file = evidence_dir / "request.txt"
    raw_file.write_text("GET /q?q=EVIL_XSS_PAYLOAD\n", encoding="utf-8")
    evidence = await memory.add_evidence(
        EvidenceDraft(
            kind="http_request_response",
            session_paths=["evidence/ev-1/request.txt"],
            metadata={"ts": "now", "tool": "test", "correlation_id": ""},
        )
    )
    finding = await memory.save_finding(
        FindingDraft(
            type="xss",
            severity=Severity.HIGH,
            title="reflected XSS",
            description="the q parameter reflects EVIL_XSS_PAYLOAD unescaped",
            reproduction=["GET /q?q=EVIL_XSS_PAYLOAD"],
            evidence_refs=[evidence.id],
            created_by="test",
        )
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await app._open_finding_card(FindingCardRequested(finding.id))
        await pilot.pause()
        findings = app.query_one("#panel-findings", FindingsPanel)
        card_text = static_text(findings.query_one("#finding-card", Static))
        assert "EVIL_XSS_PAYLOAD" in card_text  # RAW (arch §6.8)
        # The card shows the OS-native absolute path (what an operator pastes
        # into a shell) — backslashes on Windows, so no as_posix() here.
        assert str(raw_file) in card_text
        assert raw_file.is_file()
        assert (await memory.list_findings())[0].status.value == "candidate"
    await session.close()


async def test_plans_stats_and_todos(tmp_path: Path) -> None:
    """AC T4.2.4: statistics match MemoryStore; todos come from the L0 state."""
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    await memory.upsert_endpoint(EndpointDraft(host="h1", method="GET", path="/a"))
    probed = await memory.upsert_endpoint(EndpointDraft(host="h2", method="GET", path="/b"))
    probed_row = probed.model_copy(update={"research_status": "probed"})
    del probed_row  # statuses change only via tools; counts below use candidates
    await memory.save_finding(
        FindingDraft(
            type="xss",
            severity=Severity.HIGH,
            title="f1",
            description="d",
            created_by="test",
        )
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app.select_tab("panel-plans")  # the panel renders on its own tab (dirty-tab model)
        app.state.absorb({"todos": [{"content": "crawl target", "status": "in_progress"}]})
        app.refresh_panels()
        await pilot.pause()
        plans = app.query_one("#panel-plans", PlanPanel)
        todos_text = static_text(plans.query_one("#plans-todos", Static))
        stats_text = static_text(plans.query_one("#plans-stats", Static))
        assert "crawl target" in todos_text
        assert "endpoints" in stats_text
        assert "delegations" in stats_text
        # statistics reconcile with the store (AC: the counts match MemoryStore)
        endpoints = await memory.list_endpoints()
        findings = await memory.list_findings()
        assert (
            f"undiscovered: {sum(1 for e in endpoints if e.research_status == 'undiscovered')}"
            in stats_text
        )
        assert stats_text.count("high: 1") == 1
        assert len(findings) == 1
    await session.close()


async def _session_with_pending_interrupt(tmp_path: Path) -> Session:
    """A session whose scripted subagent hits the profile's verify gate."""
    return await make_session(
        tmp_path,
        {
            "orchestrator": [
                _ai(
                    _tool_call(
                        "task",
                        {"description": "run the gated probe", "subagent_type": "probe_mod"},
                        "call-o1",
                    )
                ),
                final_reply("delegation finished"),
            ],
            "probe_mod": [
                _ai(_tool_call("probe_mod_probe", {"message": "ping"}, "m1")),
                final_reply("probe done"),
            ],
        },
        risk="verify",
    )


async def test_approval_queue_visible_and_decision_drains_it(tmp_path: Path) -> None:
    """AC T4.3.1: FIFO visible, decision addresses the request, queue drains.

    Since t46 the decision is no longer taken in a modal: ``enter`` on the
    Approvals tab hands over to the pinned card in Chat (t634), and the
    card's Approve serves the decision through the app seam
    (``_serve_decision``) — the card's own form is covered in
    ``tests/unit/tui/chat/test_approval_card.py``.
    """
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        app.select_tab("panel-approvals")  # the gate lands on a shown table (dirty-tab model)
        await pilot.press("1")  # focus chat input
        app.query_one("#chat-input", ChatInput).text = "run the gated probe"
        await pilot.press("enter")
        table = app.query_one("#approval-table", DataTable)
        tab = app.query_one("Tab#panel-approvals", Tab)

        def the_queue_shows_the_request() -> bool:
            # the step returns with the interrupt → the queue fills (AC: badge included)
            return table.row_count == 1 and tab.label_text == "Approvals (1)"

        await wait_until(
            pilot, the_queue_shows_the_request, what="the gated probe queued its approval"
        )
        request_id = next(iter(table.rows)).value
        # AC: the queue shows the pending request, badge included...
        approvals = app.query_one("#panel-approvals", ApprovalsPanel)
        assert approvals is not None
        assert table.row_count == 1
        assert tab.label_text == "Approvals (1)"
        assert request_id is not None, "the gated probe never produced an approval"
        # ...and the swarm is not blocked while the decision is pending (AC 2):
        writer = session.journal
        bus = session.bus
        assert writer is not None
        assert bus is not None
        from swarmy.events.models import EventSource, TargetSetPayload

        envelope = await writer.append(
            type="TargetSet",
            source=EventSource.PLATFORM,
            source_detail="test",
            correlation_id="",
            payload=TargetSetPayload(target_id=1, base_url="http://127.0.0.1:9/"),
        )
        activity = app.query_one("#activity-log", RichLog)
        await bus.publish(envelope)
        await wait_until(
            pilot, lambda: "TargetSet" in richlog_text(activity), what="the event reached the feed"
        )
        # decide on the pinned card: approve → the interrupt resumes, the tool runs
        assert app.focus_approval_card(request_id) is True
        assert app.focused is app.query_one("#btn-approve", Button)
        reader = session.reader
        assert reader is not None
        card = app.query_one(ApprovalCard)
        await pilot.press("enter")

        async def the_approved_probe_completed() -> bool:
            # the console's queue is a pulled snapshot: wait for the journal too
            return (
                not card.display
                and table.row_count == 0
                and tab.label_text == "Approvals"
                and len(await reader.by_type("TaskCompleted")) == 1
            )

        await wait_until(pilot, the_approved_probe_completed, what="the approved probe completed")
        assert not card.display  # the card hid with the queue
        assert table.row_count == 0  # the FIFO drained
        assert tab.label_text == "Approvals"
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["approve"]
        assert len(await reader.by_type("TaskCompleted")) == 1
        blocked = await reader.by_type("GuardrailBlocked")
        assert blocked == []  # approve authorizes; the invariants still ran


async def test_approval_edit_form_validation(tmp_path: Path) -> None:
    """AC T4.3.1: bad JSON keeps the card; valid JSON submits the edit through the app."""
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        await pilot.press("1")
        app.query_one("#chat-input", ChatInput).text = "run the gated probe"
        await pilot.press("enter")
        # the step returns with the interrupt → the queue fills
        await wait_until(
            pilot, lambda: bool(app.state.approvals), what="the gated probe queued its approval"
        )
        card = app.query_one(ApprovalCard)
        assert card.display
        assert card.head_request_id == app.state.approvals[0].request_id
        card.query_one("#btn-edit", Button).press()
        await pilot.pause()
        editor = card.query_one("#approval-edit-args", TextArea)
        editor.text = "{not valid json"
        card.query_one("#btn-edit-save", Button).press()
        await pilot.pause()
        error_text = static_text(card.query_one("#approval-error", Static))
        assert "not valid JSON" in error_text  # validation keeps the card (and the form)
        assert card.display
        assert not card.busy
        editor.text = '{"message": "edited-by-operator"}'
        reader = session.reader
        assert reader is not None
        card.query_one("#btn-edit-save", Button).press()

        async def the_edited_probe_completed() -> bool:
            return not card.display and len(await reader.by_type("TaskCompleted")) == 1

        await wait_until(pilot, the_edited_probe_completed, what="the edited probe completed")
        assert not card.display  # the served request's card hid with the queue
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["edit"]
        # the sanitized edited args rode the journaled decision (§10.3), and
        # the resume carried them into the L0 resume payload — the delegation
        # completed (the subagent-internal tool result stays in its own graph).
        assert decisions[0].payload.edited_args_digest is not None
        assert "edited-by-operator" in decisions[0].payload.edited_args_digest
        assert len(await reader.by_type("TaskCompleted")) == 1


async def _seed_tree(session: Session) -> int:
    """Fixture tree: precondition → finding(#1) → goal (written via the store)."""
    memory = session.memory
    assert memory is not None
    finding = await memory.save_finding(
        FindingDraft(
            type="sqli",
            severity=Severity.CRITICAL,
            title="SQLi in /login",
            description="payload ' OR 1=1 --",
            created_by="test",
        )
    )
    root = await memory.link_attack_node(
        AttackNodeDraft(kind="precondition", title="login form reachable"),
    )
    finding_node = await memory.link_attack_node(
        AttackNodeDraft(kind="finding", finding_ref=finding.id, title="inject login"),
        edges=[AttackEdgeDraft(src=root.id, kind="enables")],
    )
    await memory.link_attack_node(
        AttackNodeDraft(kind="goal", title="dump users"),
        edges=[AttackEdgeDraft(src=finding_node.id, kind="leads_to")],
    )
    return finding.id


# ---------------------------------------------------------------------------
# T4.4.1 — attack trees on fixture data
# ---------------------------------------------------------------------------


async def test_trees_fixture_render_and_node_to_finding(tmp_path: Path) -> None:
    """AC T4.4.1: the tree renders fixture data; a finding node opens the card."""
    session = await make_session(tmp_path)
    finding_id = await _seed_tree(session)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app.select_tab("panel-trees")  # the tree renders on its own tab (dirty-tab model)
        await pilot.pause()
        trees = app.query_one("#panel-trees", TreesPanel)
        tree = trees.tree_widget
        # RD-9: the forest renders from the fixture store rows — one root,
        # three nodes chained by typed edges.
        assert len(tree.root.children) == 1
        root_node = tree.root.children[0]
        assert len(root_node.children) == 1
        finding_node = root_node.children[0]
        assert finding_node.data is not None
        kind, finding_ref, _title = finding_node.data
        assert (kind, finding_ref) == ("finding", finding_id)
        assert len(finding_node.children) == 1  # the goal hangs below
        # AC: node → finding card transition (arch §10.1) through the real key
        tree.focus()
        _ = tree.last_line  # lays the fresh nodes out, so each one knows its line
        tree.move_cursor(finding_node)
        await pilot.pause()
        await pilot.press("enter")
        findings = app.query_one("#panel-findings", FindingsPanel)
        await wait_until(
            pilot,
            lambda: (
                app.state.right_tab == "panel-findings" and findings.selected_finding is not None
            ),
            what="the finding node opened the Findings card",
        )
        assert findings.selected_finding is not None
        assert findings.selected_finding.id == finding_id
        card_text = static_text(findings.query_one("#finding-card", Static))
        assert "SQLi in /login" in card_text
    await session.close()


async def test_masking_scan_no_secret_anywhere(tmp_path: Path) -> None:
    """AC T4.4.2: no secret value in ANY panel; raw payload only in the card.

    Seeds: an operator secret, feed/chat activity, a finding with a raw
    payload + evidence file, and a fixture tree — then scans every rendered
    text surface of the console.
    """
    session = await make_session(
        tmp_path,
        secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE}),
    )
    memory = session.memory
    assert memory is not None
    evidence_dir = session.session_dir / "evidence" / "ev-1"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    (evidence_dir / "request.txt").write_text("q=EVIL_XSS_PAYLOAD\n", encoding="utf-8")
    evidence = await memory.add_evidence(
        EvidenceDraft(
            kind="http_request_response",
            session_paths=["evidence/ev-1/request.txt"],
            metadata={"ts": "now", "tool": "test", "correlation_id": ""},
        )
    )
    finding = await memory.save_finding(
        FindingDraft(
            type="xss",
            severity=Severity.HIGH,
            title="reflected XSS",
            description=f"reflects EVIL_XSS_PAYLOAD via token {SECRET_VALUE}",
            evidence_refs=[evidence.id],
            created_by="test",
        )
    )
    await _seed_tree(session)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        # the card surface is the ONLY raw surface (arch §6.8):
        await app._open_finding_card(FindingCardRequested(finding.id))
        app.refresh_panels()
        await pilot.pause()
        findings = app.query_one("#panel-findings", FindingsPanel)
        card_text = static_text(findings.query_one("#finding-card", Static))
        assert "EVIL_XSS_PAYLOAD" in card_text
        # the secret is masked even in the raw card (AGENTS.md security rule)
        assert SECRET_VALUE not in card_text
        assert "<masked:X-Token>" in card_text
        # scan every other rendered surface:
        surfaces = {
            "feed": richlog_text(app.query_one("#activity-log", RichLog)),
            "chat": transcript_text(app),
            "plans": static_text(
                app.query_one("#panel-plans", PlanPanel).query_one("#plans-stats", Static)
            ),
        }
        tables = [
            app.query_one("#finding-table", DataTable),
            app.query_one("#delegation-table", DataTable),
            app.query_one("#approval-table", DataTable),
        ]
        for table in tables:
            for row_key in table.rows:
                cells = table.get_row(row_key)
                surfaces[f"table-{table.id}"] = surfaces.get(f"table-{table.id}", "") + " ".join(
                    str(cell) for cell in cells
                )
        app.select_tab("panel-endpoints")
        app.refresh_panels()
        await pilot.pause()
        endpoints_table = app.query_one("#endpoints-table", DataTable)
        for row_key in endpoints_table.rows:
            surfaces["table-endpoints-table"] = " ".join(
                str(cell) for cell in endpoints_table.get_row(row_key)
            )
        # the endpoint map renders on its own tab (D46(3)): show it, then scan it
        app.select_tab("panel-endpoints")
        app.refresh_panels()
        await pilot.pause()
        endpoints_table = app.query_one("#endpoints-table", DataTable)
        for row_key in endpoints_table.rows:
            surfaces["table-endpoints-table"] = " ".join(
                str(cell) for cell in endpoints_table.get_row(row_key)
            )
        for name, text in surfaces.items():
            assert SECRET_VALUE not in text, f"secret leaked in {name}"
            assert "EVIL_XSS_PAYLOAD" not in text, f"raw payload leaked in {name}"
    await session.close()


# ---------------------------------------------------------------------------
# Consolidated-review regression pins: F-15, #19↔F-13, #15, #28, F-21, #45, #33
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


async def test_endpoint_method_markup_does_not_crash_loop(tmp_path: Path) -> None:
    """F-15 pin: a poisoned ``method`` value renders escaped across refreshes.

    The old code interpolated ``endpoint.method`` raw into a markup-parsing
    DataTable cell; the worker re-renders every ~100 ms, so one poisoned row
    deterministically crash-looped the console — and persisted across resume.
    """
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    await memory.upsert_endpoint(EndpointDraft(host="h1", method="GET", path="/a"))
    await memory.upsert_endpoint(EndpointDraft(host="h2", method="[/etc/passwd]", path="/x"))
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        # the preload reaches the state cache over several worker ticks — no crash loop
        await wait_until(pilot, lambda: len(app.state.endpoints) == 2, what="the endpoints loaded")
        app.select_tab("panel-endpoints")  # the table renders on its own tab (dirty-tab model)
        table = app.query_one("#endpoints-table", DataTable)
        await wait_until(pilot, lambda: table.row_count == 2, what="the endpoints rendered")
        methods = " | ".join(str(table.get_row(key)[2]) for key in table.rows)
        # The cell is a rich Text (literal, not markup): markup-looking
        # values cannot inject styles, so no escaping is needed on screen.
        assert "[/etc/passwd]" in methods
    await session.close()


async def test_finding_card_markup_title_renders(tmp_path: Path) -> None:
    """#19↔F-13 pin: an unbalanced markup token in a finding title is literal."""
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    finding = await memory.save_finding(
        FindingDraft(
            type="xss",
            severity=Severity.HIGH,
            title="Path traversal — arbitrary read of [/etc/passwd]",
            description="read of [/Authorization] confirmed",
            created_by="test",
        )
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await app._open_finding_card(FindingCardRequested(finding.id))
        card = app.query_one("#panel-findings", FindingsPanel).query_one("#finding-card", Static)
        # the worker re-renders the card — still alive, the title stays literal
        await wait_until(
            pilot, lambda: "[/etc/passwd]" in static_text(card), what="the finding card rendered"
        )
        assert "[/etc/passwd]" in static_text(card)  # literal characters (raw display)
    await session.close()


async def test_markup_surfaces_render_without_markuperror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#19↔F-13 pin: border titles, activity cells and the status line escape.

    Hostile (target/agent-influenced) strings flow through the trees/chat
    border titles and the approvals status line without a MarkupError.
    """
    session = await make_session(tmp_path)
    queue = session.approvals
    assert queue is not None
    await queue.enqueue_external(
        tool="[/tool]",
        args_digest="d",
        origin="judge",  # origin is a bounded literal; tool is the free-form cell
        rule_or_profile="[/rule]",
    )
    memory = session.memory
    assert memory is not None
    finding = await memory.save_finding(
        FindingDraft(
            type="sqli",
            severity=Severity.HIGH,
            title="[/title]",
            description="d",
            created_by="test",
        )
    )
    await memory.link_attack_node(
        AttackNodeDraft(kind="finding", finding_ref=finding.id, title="[/node]"),
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        # approvals status line: hostile tool/origin render as literals
        app.refresh_panels()
        await pilot.pause()
        status_text = static_text(
            app.query_one("#panel-activity", ActivityPanel).query_one("#approvals-status", Static)
        )
        assert "[/tool]" in status_text  # hostile tool name renders as literal
        assert "[/rule]" not in status_text  # the rule rides the panel row, not here
        # chat border title: hostile subagent inspection name
        chat = app.query_one("#panel-chat", ChatPanel)
        app.state.subagent_transcripts["[/sub]"] = ["probe [/x]"]
        chat.cycle_target(app.state)
        assert rich_escape("[/sub]") in str(chat.border_title)
        app.refresh_panels()
        # trees border title: hostile node title on selection
        app.select_tab("panel-trees")  # the tree renders on its own tab (dirty-tab model)
        await pilot.pause()
        trees = app.query_one("#panel-trees", TreesPanel)
        node = trees.tree_widget.root.children[0]
        assert node.data is not None
        # the node label is a literal Text: the hostile title never opens a tag
        assert node.label.plain == "high [/node]"
        assert renderable_text(node.label).strip() == "high [/node]"
        # the console keeps running under the worker: a liveness tick passes and the
        # session worker is still serving (not failed, not cancelled)
        ticks = {"n": 0}
        original_tick = app._refresh_status_bar

        def counting_tick() -> None:
            ticks["n"] += 1
            original_tick()

        # counted through the status-bar repaint ``_tick`` looks up on ``self``
        monkeypatch.setattr(app, "_refresh_status_bar", counting_tick)
        await wait_until(pilot, lambda: ticks["n"] >= 1, what="one liveness tick passed")
        workers = [worker for worker in app.workers if worker.name == "_session_worker"]
        assert len(workers) == 1
        assert workers[0].is_running
        assert workers[0].error is None
    await session.close()


async def test_cyclic_attack_graph_renders_with_cycle_marker(tmp_path: Path) -> None:
    """Issue #15 pin: a cycle reachable from a root terminates with a marker.

    Old behavior: ``_attach_children`` recursed until ``RecursionError`` on
    every refresh. Edges are LLM-authored; the store imposes no acyclicity.
    """
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    root = await memory.link_attack_node(AttackNodeDraft(kind="goal", title="dump users"))
    a = await memory.link_attack_node(
        AttackNodeDraft(kind="precondition", title="A"),
        edges=[AttackEdgeDraft(src=root.id, kind="enables")],  # root → A
    )
    b = await memory.link_attack_node(
        AttackNodeDraft(kind="precondition", title="B"),
        edges=[AttackEdgeDraft(src=a.id, kind="leads_to")],  # A → B
    )
    await memory.link_attack_node(
        AttackNodeDraft(kind="precondition", title="D"),
        edges=[
            AttackEdgeDraft(src=b.id, kind="requires"),  # B → D
            AttackEdgeDraft(src=None, dst=a.id, kind="enables"),  # D → A (cycle)
        ],
    )
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()  # the worker's first passes run over the cyclic graph
        app.select_tab("panel-trees")  # the tree renders on its own tab (dirty-tab model)
        tree = app.query_one("#panel-trees", TreesPanel).tree_widget
        await wait_until(
            pilot, lambda: len(tree.root.children) == 1, what="the cyclic graph rendered"
        )
        assert len(tree.root.children) == 1  # the root
        root_branch = tree.root.children[0]
        assert len(root_branch.children) == 1  # A
        branch_a = root_branch.children[0]
        assert len(branch_a.children) == 1  # B
        branch_b = branch_a.children[0]
        assert len(branch_b.children) == 1  # D
        branch_d = branch_b.children[0]
        assert len(branch_d.children) == 1  # the back-edge D → A: ONE marker
        marker = branch_d.children[0]
        assert marker.data == ("precondition", None, "A")  # points at the cycle head
        assert "cycle" in str(marker.label)
    await session.close()


async def test_session_worker_survives_step_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #28 pin: one failed ``run_step`` costs one step, not the console."""
    async with console(tmp_path, {"orchestrator": [final_reply("recovered reply")]}) as (
        app,
        pilot,
        _session,
    ):
        await pilot.pause()

        async def boom() -> object:
            raise RuntimeError("provider exploded")

        monkeypatch.setattr(app.view, "run_step", boom)
        await pilot.press("1")
        app.query_one("#chat-input", ChatInput).text = "trigger a failing step"
        await pilot.press("enter")
        # the failure surfaces as a system> chat line
        await wait_until(
            pilot,
            lambda: "provider exploded" in transcript_text(app),
            what="the step failure reached the chat",
        )
        assert "provider exploded" in transcript_text(app)
        monkeypatch.undo()
        app.query_one("#chat-input", ChatInput).text = "please continue"
        await pilot.press("enter")
        # the loop keeps running and the step succeeds
        await wait_until(
            pilot,
            lambda: "recovered reply" in transcript_text(app),
            what="the step after the failure succeeded",
        )
        assert "recovered reply" in transcript_text(app)


async def test_double_approval_press_is_guarded(tmp_path: Path) -> None:
    """F-21 pin (a): a double Approve on the card posts ONE decision for the request.

    The card goes busy the moment the decision is posted (buttons disabled,
    a ``Pressed`` already in the pump ignored) until the app settles it —
    the key-repeat / click-racing-the-pump case that used to stack modals.
    """
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        app.select_tab("panel-approvals")  # the gate lands on a shown table (dirty-tab model)
        await pilot.press("1")  # focus the chat input
        app.query_one("#chat-input", ChatInput).text = "run the gated probe"
        await pilot.press("enter")
        table = app.query_one("#approval-table", DataTable)
        await wait_until(
            pilot, lambda: table.row_count == 1, what="the gated probe queued its approval"
        )
        request_id = next(iter(table.rows)).value
        assert request_id is not None, "the gated probe never produced an approval"
        card = app.query_one(ApprovalCard)
        assert card.display
        approve = card.query_one("#btn-approve", Button)
        reader = session.reader
        assert reader is not None
        approve.press()
        card.on_button_pressed(Button.Pressed(approve))  # the repeat already in the pump

        async def the_one_decision_settled() -> bool:
            return not card.busy and len(await reader.by_type("TaskCompleted")) == 1

        await wait_until(pilot, the_one_decision_settled, what="the one decision settled")
        assert not card.busy  # settled: the one decision was served
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["approve"]  # exactly one
        assert len(await reader.by_type("TaskCompleted")) == 1


async def test_stale_approval_decision_resyncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-21 pin (b): a decision for an unknown request id must not crash."""
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        _session,
    ):
        await pilot.pause()
        severities: list[str | None] = []
        monkeypatch.setattr(app, "notify", lambda *a, **k: severities.append(k.get("severity")))
        await app._serve_decision(
            ApprovalDecision(request_id="no-such-request", decision="approve")
        )
        await pilot.pause()
        assert "warning" in severities  # the stale-decision toast; the queue re-syncs
        assert app.query_one("#approval-table", DataTable) is not None


async def test_decision_path_survives_transient_refresh_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read error in the post-decision snapshot refresh cannot kill the console.

    The refresh re-pull sits inside the decision guard (Issue #28): the
    failure degrades to the system error line and the console stays alive.
    """
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        _session,
    ):
        await pilot.pause()
        await pilot.press("1")
        app.query_one("#chat-input", ChatInput).text = "run the gated probe"
        await pilot.press("enter")
        app.select_tab("panel-approvals")  # the gate lands on a shown table (dirty-tab model)
        table = app.query_one("#approval-table", DataTable)
        await wait_until(
            pilot, lambda: table.row_count == 1, what="the gated probe queued its approval"
        )
        request_id = next(iter(table.rows)).value
        assert request_id is not None, "the gated probe never produced an approval"

        async def failing_refresh() -> None:
            raise RuntimeError("transient read error")

        monkeypatch.setattr(app.state, "refresh", failing_refresh)
        await app._serve_decision(ApprovalDecision(request_id=request_id, decision="approve"))
        await pilot.pause()
        assert any("transient read error" in str(error) for error in app.state.system_errors), (
            "the refresh failure must surface in the system error line"
        )
        # the console is alive: the approvals table still queries fine
        assert app.query_one("#approval-table", DataTable) is not None


async def test_chat_send_failure_does_not_kill_the_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing ``send_operator_message`` degrades to the error line (#28)."""
    async with console(tmp_path, {"orchestrator": [final_reply("unused")]}) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()

        async def boom(_text: str) -> None:
            raise RuntimeError("journal write failed")

        monkeypatch.setattr(app.view, "send_operator_message", boom)
        await pilot.press("1")
        app.query_one("#chat-input", ChatInput).text = "this send will fail"
        await pilot.press("enter")
        await pilot.pause()
        assert any("journal write failed" in str(error) for error in app.state.system_errors), (
            "the send failure must surface in the system error line"
        )
        assert app.query_one("#chat-log", Transcript) is not None  # console alive
        reader = session.reader
        assert reader is not None
        assert len(await reader.by_type("OperatorMessage")) == 0


async def test_approval_edit_accepts_nested_args(tmp_path: Path) -> None:
    """Issue #45 pin: 'Save edit' with nested dict/list args must not crash (card form)."""
    async with console(tmp_path, session=await _session_with_pending_interrupt(tmp_path)) as (
        app,
        pilot,
        session,
    ):
        await pilot.pause()
        await pilot.press("1")
        app.query_one("#chat-input", ChatInput).text = "run the gated probe"
        await pilot.press("enter")
        # the step returns with the interrupt → the queue fills
        await wait_until(
            pilot, lambda: bool(app.state.approvals), what="the gated probe queued its approval"
        )
        card = app.query_one(ApprovalCard)
        assert card.display
        card.query_one("#btn-edit", Button).press()
        await pilot.pause()
        editor = card.query_one("#approval-edit-args", TextArea)
        editor.text = json.dumps({"edited": {"X-A": "b"}, "refs": [1, 2]}, indent=0)
        reader = session.reader
        assert reader is not None
        card.query_one("#btn-edit-save", Button).press()

        async def the_edited_probe_completed() -> bool:
            return not card.display and len(await reader.by_type("TaskCompleted")) == 1

        await wait_until(pilot, the_edited_probe_completed, what="the edited probe completed")
        assert not card.display  # the served request's card hid with the queue
        decisions = await reader.by_type("OperatorDecision")
        assert [d.payload.decision for d in decisions] == ["edit"]


async def test_idle_ticks_skip_panel_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #33 pin: idle poll ticks do not re-render the six panels."""
    async with console(tmp_path) as (app, pilot, session):
        await pilot.pause()
        calls = {"n": 0}
        panels = [
            app.query_one(panel_id, panel_type)
            for panel_id, panel_type in (
                ("#panel-chat", ChatPanel),
                ("#panel-activity", ActivityPanel),
                ("#panel-findings", FindingsPanel),
                ("#panel-approvals", ApprovalsPanel),
                ("#panel-trees", TreesPanel),
                ("#panel-plans", PlanPanel),
            )
        ]
        for panel in panels:
            original = panel.refresh_state

            def counting(state: object, view: object, _original: object = original) -> None:
                calls["n"] += 1
                _original(state, view)  # type: ignore[operator]

            monkeypatch.setattr(panel, "refresh_state", counting)
        before = calls["n"]
        ticks = {"n": 0}
        original_tick = app._refresh_status_bar

        def counting_tick() -> None:
            ticks["n"] += 1
            original_tick()

        # the 0.2 s liveness timer captures ``_tick`` itself, but ``_tick`` looks
        # the status-bar repaint up on ``self`` at each firing — count that.
        monkeypatch.setattr(app, "_refresh_status_bar", counting_tick)
        await wait_until(pilot, lambda: ticks["n"] >= 5, what="five liveness ticks passed")
        assert calls["n"] == before  # idle ticks do NOT re-render
        # a real batch still renders:
        writer = session.journal
        bus = session.bus
        assert writer is not None
        assert bus is not None
        from swarmy.events.models import EndpointsDiscoveredPayload, EventSource

        envelope = await writer.append(
            type="EndpointsDiscovered",
            source=EventSource.PLATFORM,
            source_detail="test",
            correlation_id="",
            payload=EndpointsDiscoveredPayload(endpoints=[], out_of_scope_count=0),
        )
        await bus.publish(envelope)
        await wait_until(pilot, lambda: calls["n"] > before, what="the real batch re-rendered")
        assert calls["n"] > before
