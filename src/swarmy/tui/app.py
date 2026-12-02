"""SwarmyTui: the operator console (arch §10, roadmap T4.1.2).

Layout (arch §10.1): a header — brand, target, clock, session elapsed,
profile/mode and the liveness status line — over a body, with a footer of key
hints. The body has two regimes, switched by the terminal size:
``HORIZONTAL_BREAKPOINTS`` / ``VERTICAL_BREAKPOINTS`` put the breakpoint
classes on the screen for the stylesheet, and :func:`layout_mode_for` (the
same thresholds) names the regime for the DOM.

* ``wide`` (>= 100 x 24) — the chat column (1fr) beside the tabbed block
  (2fr: Activity | Findings | Endpoints | Attack Trees | Plan | Approvals | Session);
* ``narrow`` (< 100 columns) and ``short`` (< 24 rows) — one tab strip
  [Chat | Activity | ...] over the whole body: the chat column is drawn under
  the strip as the content of the Chat tab.

Nothing that carries operator state is ever re-parented. Textual re-composes
a re-mounted widget (its message pump dispatches ``Compose`` on every
re-register), which would replace the chat ``RichLog``/``Input`` with new
instances and drop the draft and the transcript scroll on every resize — and
a re-mounted ``Tabs`` strip loses its nested tab list for a moment. So the
body is a grid in both regimes and only classes change: the strip heads the
body (wide: above the right block, stacked: above everything) and the Chat
tab is added to or removed from it; the chat column and the right block are
shown or hidden by the body's layout classes. The operator's choices (layout
regime, active tab, inspected agent) live in ``TuiState``, so switching back
and forth restores them.

The session loop runs as a Textual **worker** inside the app's event loop
(arch §2.2: the core never knows about Textual): every pass serves one
coalesced state batch (feed, snapshots, panels), then drains pending runtime
injections with one orchestrator step — the step runs as a task while the
loop keeps serving batches, so a long delegation never freezes the panels
(and a relayout, which only awaits cheap mounts, never blocks the worker).
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, ClassVar, Final, TypeAlias, TypeVar

from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import (
    Checkbox,
    ContentSwitcher,
    RadioButton,
    Static,
    Switch,
    Tab,
    Tabs,
    TextArea,
)
from textual.worker import WorkerCancelled, WorkerFailed

from swarmy.tui.chat import (
    AgentSelected,
    AgentStrip,
    ApprovalCard,
    ApprovalDecision,
    ChatEntryView,
    ChatInput,
    InspectAgentRequested,
    Transcript,
)
from swarmy.tui.help import TAB_LABELS, HelpModal
from swarmy.tui.panels.activity import ActivityPanel
from swarmy.tui.panels.approvals import (
    APPROVAL_CARD_ID,
    APPROVALS_TAB_ID,
    ApprovalCardRequested,
    ApprovalsPanel,
    approval_tab_label,
)
from swarmy.tui.panels.chat import ChatPanel
from swarmy.tui.panels.endpoints import EndpointsPanel
from swarmy.tui.panels.findings import FindingCardRequested, FindingsPanel
from swarmy.tui.panels.plan import PlanPanel
from swarmy.tui.panels.session import SessionPanel
from swarmy.tui.panels.trees import TabSwitchRequested, TreesPanel
from swarmy.tui.state import (
    CHAT_TAB,
    RIGHT_TAB_IDS,
    TAB_IDS,
    WIDE_MIN_HEIGHT,
    WIDE_MIN_WIDTH,
    LayoutMode,
    SessionView,
    TuiState,
    hms_label,
    layout_mode_for,
)
from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.text import Text
    from textual.timer import Timer

    from swarmy.core.session import Session
    from swarmy.events.models import EventEnvelope
    from swarmy.tui.state import InputHistory

_W = TypeVar("_W", bound="Widget")

#: The right-hand tabs of the wide layout in strip order: (tab id = the DOM
#: id of the panel the tab shows, label). The stacked layout prepends the
#: Chat tab (``CHAT_TAB``). The labels come from the help modal's table
#: (``tui/help.py``) so the strip and the key reference cannot drift apart.
_RIGHT_TABS: tuple[tuple[str, str], ...] = tuple(
    (tab_id, TAB_LABELS[tab_id]) for tab_id in RIGHT_TAB_IDS
)

#: Where the digit keys and the focus cycle land inside each tab (``""``: the
#: panel has nothing focusable of its own).
_TAB_FOCUS: dict[str, str] = {
    CHAT_TAB: "#chat-input",
    "panel-activity": "#delegation-table",
    "panel-findings": "#finding-table",
    "panel-endpoints": "#endpoints-table",
    "panel-trees": "#attack-tree",
    "panel-plans": "",
    "panel-approvals": "#approval-table",
    "panel-session": "",
}

#: Focused widgets that keep their keys: text fields take the printable
#: keys as text, and the toggles (the Endpoints "out of scope only" box)
#: take ``space``/``enter`` through their own binding — Textual dispatches
#: the app's ``on_key`` after that binding all the same, so the composer
#: must not also receive the key. ``ToggleButton`` itself is not exported
#: from ``textual.widgets``; the three public toggles stand in for it.
_TYPING_OR_TOGGLE: Final[tuple[type[Widget], ...]] = (TextArea, Checkbox, RadioButton, Switch)

# The console's panels: every panel carries ``refresh_state`` and is keyed
# by its tab id (= its DOM id, ``TAB_IDS``). The refresh loop walks this
# table; the union keeps each ``query_one`` typed as its concrete panel.
_Panel: TypeAlias = (
    type[ChatPanel]
    | type[ActivityPanel]
    | type[FindingsPanel]
    | type[EndpointsPanel]
    | type[TreesPanel]
    | type[PlanPanel]
    | type[ApprovalsPanel]
    | type[SessionPanel]
)
_PANEL_TYPES: Final[tuple[tuple[str, _Panel], ...]] = (
    (CHAT_TAB, ChatPanel),
    ("panel-activity", ActivityPanel),
    ("panel-findings", FindingsPanel),
    ("panel-endpoints", EndpointsPanel),
    ("panel-trees", TreesPanel),
    ("panel-plans", PlanPanel),
    ("panel-approvals", ApprovalsPanel),
    ("panel-session", SessionPanel),
)

#: The global digit bindings (``1`` = Chat ... ``8`` = Session, in
#: ``TAB_IDS`` order).
_DIGIT_TABS: dict[str, str] = {str(index + 1): tab_id for index, tab_id in enumerate(TAB_IDS)}

#: Spinner frames of the status line while an orchestrator step runs. The
#: frame advances with the elapsed time, so a frozen UI (no timer ticks) is
#: itself visible — the operator can tell "waiting for the model" from a
#: hang.
_SPINNER_FRAMES: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

_FOOTER_WIDE: str = (
    "[dim]tab/shift+tab focus • ctrl+←/→ tabs • ctrl+t/ctrl+shift+t agent • "
    "1-8 tabs • f1 help • ctrl+q quit[/]"
)
_FOOTER_STACKED: str = (
    "[dim]ctrl+←/→ tabs • tab/shift+tab focus • ctrl+t agent • 1-8 tabs • f1 help • ctrl+q quit[/]"
)


def _framed(panel: _W) -> _W:
    """Mark a panel for the shared chrome rule (``.panel`` in styles.tcss)."""
    panel.add_class("panel", update=False)
    return panel


class ChatColumn(Vertical):
    """The chat column: the agent strip over the chat panel.

    Never re-mounted (see the module docstring): the body's layout classes
    show or hide the column instead of re-parenting it into the tab strip,
    so the operator's draft and the transcript scroll survive resizes.
    """

    def __init__(self, masker: Callable[[str], Text], history: InputHistory | None = None) -> None:
        """Bind the §6.8 display renderer the chat panel renders through and the composer's history."""
        super().__init__(id="chat-column")
        self.masker = masker
        self.history = history

    def compose(self) -> ComposeResult:
        """The agent strip (``tui/chat/agents.py``) and the framed chat panel."""
        yield AgentStrip()
        yield _framed(ChatPanel("panel-chat", self.masker, history=self.history))


class SwarmyScreen(Screen[None]):
    """The console screen: the focus cycle and the global keys live here.

    Declared on the screen (not the app) so they take precedence over
    Textual's default ``tab``/``shift+tab`` (``app.focus_next``), and with
    ``priority`` so they also beat the ``Input``'s own ``ctrl+left``/
    ``ctrl+right`` word-move bindings while the operator types: the global
    keys work from every focus (the ``Input`` consumes only printable keys,
    so the consume-filter never drops them). The help modal (``tui/help.py``)
    and the evidence viewer are separate screens with their own close keys;
    the HITL decision lives on the pinned card inside this screen (t634).
    """

    BINDINGS: ClassVar[list] = [
        Binding("tab", "app.cycle_focus(1)", "Focus", show=False, priority=True),
        Binding("shift+tab", "app.cycle_focus(-1)", "Focus back", show=False, priority=True),
        Binding("ctrl+left", "app.previous_tab", "Previous tab", show=False, priority=True),
        Binding("ctrl+right", "app.next_tab", "Next tab", show=False, priority=True),
        Binding("ctrl+t", "app.cycle_agent", "Agent", show=False, priority=True),
        Binding("ctrl+shift+t", "app.previous_agent", "Agent back", show=False, priority=True),
        Binding("f1", "app.help", "Help", show=False, priority=True),
    ]


class SwarmyTui(App[None]):
    """The console over one open session: header, two-regime body, footer.

    With an ``opening_goal`` (arch §3.4) the mission starts on mount: the
    goal is journaled as the first ``OperatorMessage`` and the worker's first
    pass runs the orchestrator step — no keystrokes needed.
    """

    # The shared stylesheet (styles.tcss, resolved relative to this file)
    # carries the layout and the panel chrome; every color there is a
    # $variable of the swarmy-dark theme registered in __init__ (tui/theme.py).
    CSS_PATH = "styles.tcss"

    # Breakpoint classes on the screen (arch §10.1): "-narrow" below 100
    # columns, "-wide" from 100; "-short" below 24 rows, "-tall" from 24.
    # The DOM regime (layout_mode_for) is computed from the same numbers.
    # (Textual declares these as ``ClassVar[...] | None``, which neither ruff
    # nor ty accepts as written; a plain ClassVar with a targeted ty ignore
    # is the form both checkers agree on.)
    HORIZONTAL_BREAKPOINTS: ClassVar[list[tuple[int, str]]] = [  # ty: ignore[incompatible-attribute-override]
        (0, "-narrow"),
        (WIDE_MIN_WIDTH, "-wide"),
    ]
    VERTICAL_BREAKPOINTS: ClassVar[list[tuple[int, str]]] = [  # ty: ignore[incompatible-attribute-override]
        (0, "-short"),
        (WIDE_MIN_HEIGHT, "-tall"),
    ]

    # The transcript gets the initial focus (not the first focusable widget
    # in DOM order, the agent ribbon): the global keys stay usable and
    # on_key routes every other printable key into the chat input, so the
    # operator types the opening goal without first hunting for the input.
    AUTO_FOCUS: ClassVar[str | None] = "#chat-log"

    BINDINGS: ClassVar[list] = [
        Binding("ctrl+q", "quit", "Quit"),
        Binding("1", "panel(1)", "Chat", priority=True),
        Binding("2", "panel(2)", "Activity", priority=True),
        Binding("3", "panel(3)", "Findings", priority=True),
        Binding("4", "panel(4)", "Endpoints", priority=True),
        Binding("5", "panel(5)", "Attack Trees", priority=True),
        Binding("6", "panel(6)", "Plan", priority=True),
        Binding("7", "panel(7)", "Approvals", priority=True),
        Binding("8", "panel(8)", "Session", priority=True),
    ]

    def __init__(self, session: Session, *, opening_goal: str | None = None) -> None:
        """Bind one OPEN session (composition stays with open/resume).

        ``opening_goal`` — the mission goal from a goal file (arch §3.4). On
        mount the console journals it as the first ``OperatorMessage`` — the
        same path as a typed message — so the mission starts by itself
        instead of waiting for the operator to type the goal.
        """
        super().__init__()
        # The theme must be registered before it is assigned (App.theme
        # validates the name); the assignment re-parses the stylesheet with
        # the swarmy-dark variables before the first frame.
        register_swarmy_theme(self)
        self.view = SessionView(session)
        self.state = TuiState(self.view)
        self.opening_goal = opening_goal
        # Header/status bookkeeping: the timer repaints on change only, and
        # the completion toast fires once per finished turn (no toast storm).
        self._status_timer: Timer | None = None
        self._last_status: str = ""
        self._last_clock: str = ""
        self._last_elapsed: str = ""
        self._notified_turns: int = 0
        # The pending count last painted on the Approvals tab label (t46):
        # the label is re-set only when it changes, never on every batch.
        self._badge_count: int | None = None
        # The request ids of the last seen queue (t634): a request id that is
        # new since the previous repaint raises one arrival toast. ``None``
        # until the first repaint — a resumed session's pending requests are
        # announced by the card itself, not by a toast on mount.
        self._seen_approvals: tuple[str, ...] | None = None
        # The regime the DOM currently reflects (None until the first
        # relayout); serialized so rapid resizes cannot interleave moves.
        self._dom_mode: LayoutMode | None = None
        self._layout_lock = asyncio.Lock()

    def get_default_screen(self) -> SwarmyScreen:
        """The console screen (carries the focus-cycle and global keys)."""
        return SwarmyScreen()

    # ---- layout ----

    def compose(self) -> ComposeResult:
        """Header, the two-regime body (arch §10.1) and the key-hint footer."""
        with Vertical(id="header"):
            with Horizontal(id="header-row"):
                yield Static("SWARMY", id="brand", markup=False)
                yield Static("", id="header-target", markup=False)
                yield Static("", id="header-clock", markup=False)
                yield Static("", id="header-elapsed", markup=False)
                yield Static("", id="header-profile", markup=False)
            yield Static("", id="status-bar", markup=False)
        with Horizontal(id="body"):
            # Wide: a 2x2 grid — an empty spacer cell above the chat column,
            # the tab strip above the right block (2 rows high), then the chat
            # column (1fr) beside the right block (2fr). Stacked: the spacer
            # hides and the single column is [strip | chat or right block].
            yield Static("", id="tab-spacer", markup=False)
            yield Tabs(
                *(Tab(label, id=tab_id) for tab_id, label in _RIGHT_TABS),
                id="tabs",
            )
            yield ChatColumn(self.view.display, self.state.input_history)
            with Vertical(id="right-block"):
                with ContentSwitcher(id="switcher", initial=RIGHT_TAB_IDS[0]):
                    yield _framed(ActivityPanel("panel-activity", self.view.display))
                    yield _framed(FindingsPanel("panel-findings", self.view.display))
                    yield _framed(EndpointsPanel("panel-endpoints", self.view.display))
                    yield _framed(TreesPanel("panel-trees", self.view.display))
                    yield _framed(PlanPanel("panel-plans"))
                    yield _framed(ApprovalsPanel("panel-approvals", self.view.display))
                    yield _framed(SessionPanel("panel-session", self.view.display))
        yield Static("", id="footer")

    async def on_mount(self) -> None:
        """Subscribe the state, preload the journal, start the worker, send the goal."""
        self.state.start()
        await self.state.preload()
        self._refresh_header_identity()
        self.refresh_panels()
        # The first relayout: the first Resize event normally lands right
        # after mount, but a size known already saves the unclassed frame.
        if self.size.width and self.size.height:
            await self._apply_layout(layout_mode_for((self.size.width, self.size.height)))
        # The status line is the liveness/completion signal (arch §10.1): a
        # 0.2 s tick advances the spinner, the clock and the elapsed/last-event
        # ages even when no bus event arrives — exactly the "is it frozen or
        # waiting for the model?" question. The repaint is skipped when the
        # text is unchanged (Issue #33: no idle churn).
        self._status_timer = self.set_interval(0.2, self._tick)
        self._tick()
        # The worker starts BEFORE the opening goal is journaled on purpose:
        # the goal then reaches the feed through the ordinary bus path (its
        # dispatcher wakes the waiting worker with a real batch). Started
        # after the send, the worker's first ``wait_batch`` saw the wake flag
        # pre-set by ``kick()`` with the envelope still in the dispatcher's
        # queue — an empty batch, the "Type your goal" hint on screen and a
        # jump straight into the (minutes-long) first step with the goal
        # unserved: the "panels open, nothing happens" report.
        self.run_session_loop()
        await self._send_opening_goal()

    async def _send_opening_goal(self) -> None:
        """Journal the goal-file goal as the first operator message (arch §3.4).

        Same route as a typed message (:meth:`_send_chat`): the platform
        journals ``OperatorMessage`` and queues the injection, and the
        worker's first pass drains it into an orchestrator step. A journaling
        failure degrades to the error line (Issue #28 philosophy): the console
        stays up and the operator can still type the goal in the chat.
        """
        if not self.opening_goal:
            return
        try:
            await self.view.send_operator_message(self.opening_goal)
        except Exception as exc:  # a journaling failure must not kill the console
            self._report_error(exc)
            return
        self.state.kick()
        self._refresh_status_bar()

    # ---- responsive layout (arch §10.1) ----

    async def on_resize(self, event: events.Resize) -> None:
        """Relayout when the terminal crosses a breakpoint (same thresholds as the CSS)."""
        await self._apply_layout(layout_mode_for((event.size.width, event.size.height)))

    async def _apply_layout(self, mode: LayoutMode) -> None:
        """Bring the DOM into ``mode``; a no-op when it already reflects it.

        Only class changes and one tab in or out run here, so the session
        worker keeps serving batches across a relayout and nothing that holds
        operator state (the chat column, the panels, the strip's tabs) is
        touched.
        """
        if self._dom_mode == mode:
            return
        async with self._layout_lock:
            if self._dom_mode == mode:
                return
            try:
                body = self.query_one("#body", Horizontal)
                if not self._tab_ids():  # the strip is not composed yet
                    self.call_after_refresh(self._apply_layout, mode)
                    return
            except NoMatches:  # before compose: the next Resize applies the mode
                return
            self.state.set_layout_mode(mode)
            body.set_classes(f"-{mode}" if mode == "wide" else f"-{mode} -stacked")
            await self._place_tabs(mode)
            self._show_tab(self.state.active_tab if mode != "wide" else self.state.right_tab)
            # A focus inside a column that just became hidden (the chat input
            # after a wide -> stacked switch) would keep swallowing keys
            # invisibly: move it to the panel now shown.
            if self._focused_is_hidden():
                target = self._active_panel_target()
                if target is not None and self._is_shown(target):
                    self.set_focus(target)
                else:
                    self.query_one("#tabs", Tabs).focus()
            self._refresh_footer()
            self._dom_mode = mode

    async def _place_tabs(self, mode: LayoutMode) -> None:
        """Set the strip's tab set for the regime.

        Wide: the five panel tabs. Stacked: the Chat tab first. The strip
        itself never moves (it heads the body's grid in both regimes), so
        its ``Tab`` widgets and the ``active`` state are untouched by a
        resize; the programmatic changes are wrapped in ``prevent`` so they
        do not masquerade as operator choices (the restore must not
        overwrite the remembered tab).
        """
        tabs = self.query_one("#tabs", Tabs)
        stacked = mode != "wide"
        with tabs.prevent(Tabs.TabActivated):
            has_chat = CHAT_TAB in self._tab_ids()
            if stacked and not has_chat:
                first = tabs.query(Tab).first()
                await tabs.add_tab(Tab("Chat", id=CHAT_TAB), before=first)
            elif not stacked and has_chat:
                await tabs.remove_tab(CHAT_TAB)

    def _tab_ids(self) -> tuple[str, ...]:
        """The tab ids currently in the strip (``""`` for an id-less tab)."""
        return tuple(tab.id or "" for tab in self.query_one("#tabs", Tabs).query(Tab))

    def _show_tab(self, tab_id: str) -> None:
        """Draw ``tab_id`` as active without recording an operator choice.

        In the wide layout ``panel-chat`` is the column, not a tab: the right
        block then shows the remembered right-hand tab (``right_tab``).
        """
        stacked = self.state.layout_mode != "wide"
        shown = tab_id if stacked or tab_id != CHAT_TAB else self.state.right_tab
        tabs = self.query_one("#tabs", Tabs)
        with tabs.prevent(Tabs.TabActivated):
            if shown in self._tab_ids() and tabs.active != shown:
                tabs.active = shown
        if shown != CHAT_TAB:
            self.query_one("#switcher", ContentSwitcher).current = shown
        body = self.query_one("#body", Horizontal)
        (body.add_class if shown == CHAT_TAB else body.remove_class)("-chat")
        # The shown set may have changed (an activation, or a relayout that
        # brings a hidden tab back): a stale tab catches up in one render.
        self._render_stale()

    def select_tab(self, tab_id: str, *, focus: bool = True) -> None:
        """Operator action: record the tab choice, show it, land the focus.

        ``focus=False`` keeps the typing focus where it is (``ctrl+left``/
        ``ctrl+right`` while composing a message); a focus inside a pane
        that just became hidden always moves to the newly shown panel.
        """
        self.state.select_tab(tab_id)
        self._show_tab(tab_id)
        target = _TAB_FOCUS.get(tab_id, "")
        if focus and target:
            self.set_focus(self._typing_target(self.query_one(target)))
        elif self._focused_is_hidden():
            if target:
                self.set_focus(self._typing_target(self.query_one(target)))
            else:
                self.query_one("#tabs", Tabs).focus()

    @on(Tabs.TabActivated)
    def _on_tab_activated(self, event: Tabs.TabActivated) -> None:
        """A click or key on the strip: the operator's tab choice.

        A stale activation is ignored: Textual's own first-tab pick on the
        strip's mount is posted to the message queue and can arrive after a
        relayout already restored the remembered Chat tab — it must not
        masquerade as the operator choosing the first panel.
        """
        tab_id = event.tab.id or ""
        if tab_id not in TAB_IDS:
            return
        if self.query_one("#tabs", Tabs).active != tab_id:
            return
        self.select_tab(tab_id, focus=False)

    # ---- the session worker (arch §10.1: workers inside the Textual loop) ----

    def run_session_loop(self) -> None:
        """Start the session-loop worker (separate method for test seams).

        The worker is not stored: quit settles every worker through
        ``self.workers`` (:meth:`_settle_workers`), the session loop included.
        """
        self._session_worker()

    @work(exclusive=True)
    async def _session_worker(self) -> None:
        """Serve coalesced batches; drain runtime injections step by step.

        One orchestrator step at a time, run as a task (:meth:`_run_step`) so
        the loop keeps serving bus batches while the graph works: a ``task()``
        delegation runs inside the graph invocation and can take minutes, and
        awaiting it directly froze every panel for that time while the journal
        kept growing — the "panels open, nothing happens" trap of the goal-file
        auto-start. The step task stays the single writer (AD-8): no second
        step starts before the previous one completed.

        Idle poll ticks (no batch, no dirty types,
        no injections) skip the panel re-render entirely (Issue #33: the
        console used to re-render all six panels ~10x/s even when nothing
        happened).

        An **external** teardown (the test harness leaving ``run_test``, a lost
        terminal) closes the console's DOM *before* Textual cancels its
        workers; a pass that resumes from an await in that window finds no
        widgets to paint (:class:`NoMatches`). ``action_quit`` never gets here
        — it settles the workers before ``exit`` — and the worker has nothing
        left to serve once the widgets are gone, so it stops instead of
        failing: a ``NoMatches`` can only come from the synchronous repaint
        after the step returned, never with a step in flight.
        """
        while True:
            try:
                batch = await self.state.wait_batch(poll_after=0.1)
                dirty = self.state.take_dirty()
                if batch or dirty:
                    await self._serve_batch(batch, dirty)
                while self.view.pending_injections() > 0:
                    result = await self._run_step()
                    self.state.absorb(result)
                    await self.state.refresh()
                    self.refresh_panels()
                self._refresh_status_bar()  # completion reaches the bar without waiting for the tick
            except asyncio.CancelledError:
                raise
            except NoMatches:  # the console was torn down underneath the worker
                return
            except Exception as exc:  # one failed pass must not kill the TUI
                self._report_error(exc)
                try:
                    self.refresh_panels()  # the new system> line must reach the chat
                except NoMatches:
                    return
                await asyncio.sleep(0.5)  # back off before the retry pass

    async def _serve_batch(self, batch: list[EventEnvelope], dirty: set[str]) -> None:
        """Fold one coalesced batch into the feed/snapshots and repaint.

        ``dirty`` is the type set of exactly this batch (``take_dirty`` is
        read right after the drain, with no await in between — arch §5.3:
        nothing is lost, only redundant redraws collapse).
        """
        if batch:
            self.state.extend_feed(batch)  # coalescing: nothing is lost
        if batch or self.state.needs_snapshot(dirty):
            await self.state.refresh()
        self.refresh_panels()

    async def _run_step(self) -> object:
        """Run one orchestrator step as a task while the loop keeps serving batches.

        While the step works, every batch the bus dispatcher delivers is folded
        into the feed (the non-blocking :meth:`TuiState.drain_pending`) so the
        Activity/Findings panels show the swarm's progress as it happens
        instead of after the step. The result — or the step's exception — is
        returned exactly as ``view.run_step`` would; a worker cancellation
        takes the step task down with it.
        """
        step = asyncio.create_task(self.view.run_step())
        self.state.step_started()  # status bar: the model/tools are working
        try:
            while True:
                done, _ = await asyncio.wait({step}, timeout=0.1)
                late = self.state.drain_pending()
                if late:
                    await self._serve_batch(late, self.state.take_dirty())
                if done:
                    return step.result()
        finally:
            if not step.done():
                step.cancel()
                # Settle the step before returning: a cancelled graph
                # invocation still unwinds through the checkpointer and the
                # session's connections, and ``Session.close()`` (quit) must
                # not race that unwind — an aiosqlite thread interrupted by a
                # closed connection is what kept the interpreter alive at
                # exit. The await can only surface the step's own cancellation
                # (or an unwinding error, logged); the worker's in-flight
                # CancelledError continues after the ``finally`` either way.
                # ``shield`` + the loop: a second cancel reaching this
                # coroutine while it waits must not cut the wait short — the
                # step is settled exactly when it is done, never before.
                while not step.done():
                    try:
                        await asyncio.shield(step)
                    except asyncio.CancelledError:
                        continue
                    except Exception as exc:  # reported, never propagated
                        self._report_error(exc)
                        break
            # A cancelled or failed step is not a completed turn — the
            # operator must not see "turn complete" for aborted work.
            completed = step.done() and not step.cancelled() and step.exception() is None
            self.state.step_finished(completed=completed)

    # ---- rendering ----

    def refresh_panels(self) -> None:
        """Push the current snapshot cache into every SHOWN panel.

        The dirty-tab model (arch §10.1): a panel the current regime hides
        is not repainted — its tab goes stale (:class:`TabState`) and its
        next activation renders it exactly once (:meth:`_render_stale`), so
        a hidden tab costs no frame. Panel render failures are isolated
        (Issue #28): one broken panel is reported to the error line and the
        others still update — a render defect can no longer crash the
        session worker through this path.
        """
        # A selection whose delegation vanished (resume) reconciles to the
        # orchestrator first, and the chat panel follows the target before
        # any panel renders — the strip is repainted last, from the final state.
        self.state.reconcile_selection()
        self._sync_chat_target()
        focus_in_card = self._focus_in_approval_card()  # before a repaint hides the card
        shown = self.state.shown_tabs()
        for tab_id, panel_type in _PANEL_TYPES:
            if tab_id not in shown:
                self.state.tabs[tab_id].stale = True
                continue
            self._render_panel(tab_id, panel_type)
        self.query_one("#agent-ribbon", AgentStrip).refresh_agents(self.state)
        self._refresh_approvals_badge()
        self._notify_approval_arrivals()
        self._park_card_focus(focus_in_card)

    def _notify_approval_arrivals(self) -> None:
        """One warning toast per repaint that brought new HITL requests (t634).

        The pinned card shows the head and the strip badge the count; the
        toast is what pulls the operator's eye from another tab. The queue
        snapshot is compared by request id — a request appended behind the
        head counts as an arrival too. The first repaint (mount, or a
        resumed session) sets the baseline silently: the card itself is the
        signal there, and a toast on every start would be noise.
        """
        items = self.state.approvals
        seen = tuple(item.request_id for item in items)
        if self._seen_approvals is not None:
            fresh = [item for item in items if item.request_id not in self._seen_approvals]
            if fresh:
                first = fresh[0]
                more = f" (+{len(fresh) - 1} more)" if len(fresh) > 1 else ""
                self.notify(
                    f"{first.tool}{more} — approval requested; decide in Chat",
                    title="HITL approval",
                    severity="warning",
                    timeout=8,
                    markup=False,
                )
        self._seen_approvals = seen

    def _park_card_focus(self, focus_was_in_card: bool) -> None:
        """Move a focus left inside a just-hidden approval card to the chat input.

        Textual does not re-home the focus when a container goes ``display:
        none`` — the keystrokes would go on feeding an invisible edit form,
        or the focus simply drops to nothing. The decision is served and the
        queue drained (or the head replaced while the operator typed in the
        old head's form): typing continues in the chat input, which is where
        the operator was before the card took it. ``focus_was_in_card`` is
        read BEFORE the repaint (hiding the card may blur its button); the
        card's own ``focus_inside`` covers the busy window, during which the
        disabled button already lost the focus (``ApprovalCard.settle``).
        """
        if (
            not focus_was_in_card
            and not self.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard).focus_inside
        ):
            return
        focused = self.focused
        if focused is not None and self._is_shown(focused) and self._focus_in_approval_card():
            return  # the next head took the card: the focus stays on it
        self.set_focus(self._typing_target(self.query_one("#chat-input", ChatInput)))

    def _typing_target(self, widget: Widget) -> Widget:
        """``widget`` unless it is the disabled composer — then the transcript.

        A finished delegation disables the composer (nudge mode, arch §9.4)
        and ``Screen.set_focus`` ignores a non-focusable widget, which would
        strand the focus cycle: the transcript is where the keys go instead.
        """
        if isinstance(widget, ChatInput) and widget.disabled:
            return self.query_one("#chat-log", Transcript)
        return widget

    def _sync_chat_target(self) -> None:
        """Point the chat panel at the selected chip (clears the transcript on a change)."""
        chip = self.state.selected_chip()
        label = chip.label if chip is not None else self.state.selected_agent
        chat = self.query_one("#panel-chat", ChatPanel)
        if chat.target != self.state.selected_agent or chat.target_label != label:
            chat.set_target(self.state.selected_agent, label)

    def _render_stale(self) -> None:
        """Render the stale panels the current regime shows — once each.

        Runs after a tab activation or a relayout changed the shown set
        (:meth:`_show_tab`): a tab that was hidden while the swarm worked
        catches up in one render; an up-to-date one is not touched.
        """
        shown = self.state.shown_tabs()
        for tab_id, panel_type in _PANEL_TYPES:
            if tab_id in shown and self.state.tabs[tab_id].stale:
                self._render_panel(tab_id, panel_type)

    def _render_panel(self, tab_id: str, panel_type: type[_Panel]) -> None:
        """Render one shown panel through its ``refresh_state`` and clear its stale flag."""
        try:
            self.query_one(f"#{tab_id}", panel_type).refresh_state(self.state, self.view)
        except Exception as exc:  # per-panel isolation is the point (Issue #28)
            self._report_error(exc)
        self.state.tabs[tab_id].stale = False

    def _refresh_approvals_badge(self) -> None:
        """The pending count on the Approvals tab label (t46); re-set on change only.

        The label carries a count badge while the queue is non-empty so a
        waiting request is visible from the strip whichever tab is active;
        the strip is shared by both layouts and never re-mounted, so the
        badge survives resizes. Before the strip is composed there is
        nothing to label — the next refresh paints it.
        """
        count = len(self.state.approvals)
        if count == self._badge_count:
            return
        try:
            tab = self.query_one(f"Tab#{APPROVALS_TAB_ID}", Tab)
        except NoMatches:  # before compose: the mount refresh paints the badge
            return
        tab.label = approval_tab_label(count)
        self._badge_count = count

    def _report_error(self, exc: Exception) -> None:
        """Surface one loop/render/decision failure without exiting (Issue #28).

        Must never raise itself: it only logs and appends to the bounded
        system-error buffer that the chat panel renders.
        """
        self.log.error(f"console failure: {type(exc).__name__}: {exc}")
        self.state.report_error(f"{type(exc).__name__}: {exc}")

    # ---- header: identity row, clock, liveness (arch §10.1) ----

    def _refresh_header_identity(self) -> None:
        """The target and the profile/mode label (fixed for the session)."""
        self.query_one("#header-target", Static).update(self.view.target_url)
        self.query_one("#header-profile", Static).update(self.view.profile_label())

    def _refresh_clock(self) -> None:
        """Wall clock and session uptime; repainted on change only (Issue #33)."""
        now = time.strftime("%H:%M:%S")
        if now != self._last_clock:
            self.query_one("#header-clock", Static).update(now)
            self._last_clock = now
        elapsed = f"elapsed {hms_label(self.view.uptime)}"
        if elapsed != self._last_elapsed:
            self.query_one("#header-elapsed", Static).update(elapsed)
            self._last_elapsed = elapsed

    def _refresh_footer(self) -> None:
        """The key hints of the current regime."""
        text = _FOOTER_WIDE if self.state.layout_mode == "wide" else _FOOTER_STACKED
        self.query_one("#footer", Static).update(text)

    def _tick(self) -> None:
        """The 0.2 s liveness tick: clock, elapsed time and the status line."""
        try:
            self._refresh_clock()
        except Exception as exc:  # the header must never break the console
            self.log.warning(f"clock refresh failed: {type(exc).__name__}: {exc}")
        self._refresh_status_bar()

    def _status_text(self) -> str:
        """The current status line: working, approval, queued, complete or idle.

        The working state carries a spinner frame, the elapsed step time and
        the age of the last folded event — the operator can distinguish
        "waiting for the model" from a frozen console. The completion states
        are persistent (the line stays visible after the toast is gone).
        """
        state = self.state
        if state.step_active:
            elapsed = state.step_elapsed()
            frame = _SPINNER_FRAMES[int(elapsed * 8) % len(_SPINNER_FRAMES)]
            age = state.last_event_age()
            last = f" • last event {age:.0f}s ago" if age is not None else ""
            return f"{frame} orchestrator working… {elapsed:.0f}s{last}"
        if state.approvals:
            return f"⏸ waiting for operator approval — {len(state.approvals)} in the HITL queue"
        pending = self.view.pending_injections()
        if pending:
            return f"… queued {pending} — starting…"
        if state.todos and all(todo.status == "completed" for todo in state.todos):
            return "✓ plan complete — idle (type a message to continue; ctrl+q quits)"
        if state.turns_completed:
            return "✓ turn complete — idle (type a message to continue; ctrl+q quits)"
        return (
            "idle — type a goal in Chat to start the mission (keys 1-8 switch panels; ctrl+q quits)"
        )

    def _refresh_status_bar(self) -> None:
        """Repaint the status line when its text changed; check for completion."""
        try:
            text = self._status_text()
            if text != self._last_status:
                self.query_one("#status-bar", Static).update(text)
                self._last_status = text
            self._maybe_notify_completion()
        except Exception as exc:  # the status bar must never break the console
            self.log.warning(f"status bar refresh failed: {type(exc).__name__}: {exc}")

    def _maybe_notify_completion(self) -> None:
        """One toast per finished turn that leaves nothing pending."""
        state = self.state
        if state.step_active or state.approvals or self.view.pending_injections() > 0:
            return
        if state.turns_completed > self._notified_turns:
            self._notified_turns = state.turns_completed
            self.notify(
                "Orchestrator turn complete — nothing pending",
                title="Session",
                severity="information",
                timeout=5,
            )

    # ---- navigation ----

    def action_panel(self, index: str | int) -> None:
        """Show the digit's tab and focus its target (1 = the chat input).

        Textual evaluates the binding's parameter as a Python literal, so
        ``panel(2)`` arrives as the int ``2``; both forms are accepted.
        """
        tab_id = _DIGIT_TABS.get(str(index))
        if tab_id is not None:
            self.select_tab(tab_id)

    def action_next_tab(self) -> None:
        """``ctrl+right``: the next tab of the current regime."""
        self._move_tab(1)

    def action_previous_tab(self) -> None:
        """``ctrl+left``: the previous tab of the current regime."""
        self._move_tab(-1)

    def _move_tab(self, step: int) -> None:
        """Cycle the tabs available in the regime; the typing focus stays."""
        stacked = self.state.layout_mode != "wide"
        tab_ids = TAB_IDS if stacked else RIGHT_TAB_IDS
        current = self.state.active_tab if stacked else self.state.right_tab
        index = tab_ids.index(current) if current in tab_ids else 0
        self.select_tab(tab_ids[(index + step) % len(tab_ids)], focus=False)

    def action_cycle_focus(self, direction: int) -> None:
        """``tab``/``shift+tab``: chat input → agent ribbon → tabs → active panel → the card.

        The active panel contributes its focus target and then its other
        focusable controls (the Activity and Endpoints filter chips, the feed
        log, the finding card) — ``tab`` reaches them as Textual's default
        walk did before the cycle became explicit (help: "reach the filter
        chips"). Inside a modal screen — or inside the pinned approval card
        (t634), whose buttons and edit form are walked in Textual's own
        order — the stock focus walk takes over: ``tab`` on the card's
        Approve goes to Edit, then Reject, then wraps on to the chat input.
        """
        if len(self.screen_stack) > 1 or self._focus_in_approval_card():
            if direction > 0:
                self.screen.focus_next()
            else:
                self.screen.focus_previous()
            return
        stops = self._focus_stops()
        if not stops:
            return
        current = self._focus_stop_index(stops)
        if current < 0:
            index = 0 if direction > 0 else -1
        else:
            index = (current + direction) % len(stops)
        self.set_focus(stops[index])

    def _focus_stops(self) -> list[Widget]:
        """The focus cycle's visible, focusable stops in order.

        The pinned approval card (its first focusable child) is the LAST
        stop and only while a request is pending: the rest of the cycle is
        unchanged for an empty queue, and ``tab`` from the active panel
        lands on the waiting decision before wrapping to the input.
        """
        stops: list[Widget] = []
        for selector in ("#chat-input", "#agent-ribbon", "#tabs"):
            try:
                widget = self.query_one(selector)
            except NoMatches:
                continue
            # ``focusable`` too: the disabled composer (a finished delegation)
            # must not become a stop the cycle cannot leave.
            if self._is_shown(widget) and widget.focusable:
                stops.append(widget)
        stops.extend(self._active_panel_stops(stops))
        card = self._approval_card_target()
        if card is not None:
            stops.append(card)
        return stops

    def _active_panel_stops(self, collected: list[Widget]) -> list[Widget]:
        """The active panel's focus target, then its other focusable controls.

        The target is where the digit keys land (:data:`_TAB_FOCUS`); what
        follows is every other focusable widget the panel shows, in DOM
        order — the filter chips (``Button``/``Checkbox``) of the Activity
        and Endpoints tabs, the feed log, the finding card — so ``tab``
        reaches them although the cycle is explicit (before M6 Textual's
        default walk did, and the help table promises it for the chips).
        Left out: the stops already ``collected`` (the Chat tab's composer),
        the target's own descendants and the pinned approval card's
        children, which keep their single stop at the end of the cycle.
        A panel without a focus target (Plan, Session) still contributes
        its scrollable content when it has one.
        """
        target = self._active_panel_target()
        stops: list[Widget] = []
        if target is not None and self._is_shown(target):
            stops.append(target)
        stacked = self.state.layout_mode != "wide"
        tab_id = self.state.active_tab if stacked else self.state.right_tab
        try:
            panel = self.query_one(f"#{tab_id}")
        except NoMatches:  # pragma: no cover - every tab id is a mounted panel
            return stops
        inside_target = set(target.ancestors_with_self) if target is not None else set()
        for widget in panel.walk_children(Widget):
            if (
                widget in inside_target
                or any(widget is stop for stop in collected)
                or any(widget is stop for stop in stops)
                or not self._is_shown(widget)
                or not widget.focusable
                or self._inside_approval_card(widget)
                or self._inside_chat_entry(widget)
            ):
                continue
            stops.append(widget)
        return stops

    def _inside_chat_entry(self, widget: Widget) -> bool:
        """Whether ``widget`` sits inside a transcript row (a ``CollapsibleTitle``).

        Every ``tool``/``reasoning`` row is a ``Collapsible`` whose title is
        focusable; walked as stops they would put dozens of presses between
        the panel's target and the pinned card. The transcript reaches each
        row itself (``up``/``down``/``enter``), so the rows keep out of the
        cycle (Textual's default walk skipped them before M6 for the same
        reason: the transcript is one stop).
        """
        return any(isinstance(node, ChatEntryView) for node in widget.ancestors_with_self)

    def _focus_in_approval_card(self) -> bool:
        """Whether the focused widget sits inside the pinned approval card."""
        focused = self.focused
        return focused is not None and self._inside_approval_card(focused)

    def _inside_approval_card(self, widget: Widget) -> bool:
        """Whether ``widget`` is the pinned approval card or one of its descendants."""
        return any(node.id == APPROVAL_CARD_ID for node in widget.ancestors_with_self)

    def _active_panel_target(self) -> Widget | None:
        """The focus target inside the panel the active tab shows."""
        stacked = self.state.layout_mode != "wide"
        tab_id = self.state.active_tab if stacked else self.state.right_tab
        selector = "#chat-log" if tab_id == CHAT_TAB else _TAB_FOCUS.get(tab_id, "")
        if not selector:
            return None
        try:
            return self.query_one(selector)
        except NoMatches:
            return None

    def _focus_stop_index(self, stops: list[Widget]) -> int:
        """Index of the stop holding the focus (or containing it), ``-1`` if none."""
        focused = self.focused
        if focused is None:
            return -1
        chain = set(focused.ancestors_with_self)
        for index, widget in enumerate(stops):
            if widget in chain:
                return index
        return -1

    def _is_shown(self, widget: Widget) -> bool:
        """Whether the widget (and every ancestor) is displayed."""
        return all(node.display for node in widget.ancestors_with_self)

    def _focused_is_hidden(self) -> bool:
        """Whether the focused widget sits inside a hidden container."""
        focused = self.focused
        return focused is not None and not self._is_shown(focused)

    def action_cycle_agent(self) -> None:
        """``ctrl+t``: inspect the next chip (orchestrator → delegations in order)."""
        self.state.cycle_agent(1)
        self._show_inspection()

    def action_next_agent(self) -> None:
        """``right`` on the strip: the next chip."""
        self.state.cycle_agent(1)
        self._show_inspection()

    def action_previous_agent(self) -> None:
        """``ctrl+shift+t`` / ``left`` on the strip: the previous chip."""
        self.state.cycle_agent(-1)
        self._show_inspection()

    def _inspect_agent(self, agent: str, delegation: str = "") -> None:
        """Record the inspected agent (one delegation of it), point the chat at it, repaint."""
        self.state.select_agent(agent, delegation)
        self._show_inspection()

    def _show_inspection(self) -> None:
        """Follow a selection change: the chat target, the strip, the stacked Chat tab."""
        self._sync_chat_target()
        if self.state.layout_mode != "wide":
            # Stacked: the chat column is the Chat tab — selecting an agent
            # (a key or a chip click) must show the transcript it selects.
            self.select_tab(CHAT_TAB, focus=False)
        self.refresh_panels()

    @on(AgentSelected)
    def _on_agent_selected(self, event: AgentSelected) -> None:
        """A chip click (mouse: chips) inspects that delegation."""
        self._inspect_agent(event.agent, event.delegation)

    @on(InspectAgentRequested)
    def _on_inspect_agent_requested(self, event: InspectAgentRequested) -> None:
        """Enter on a ``task`` row of the transcript: inspect that delegation's thread."""
        delegation = self.state.delegation_for_tool_call(event.tool_call_id)
        self._inspect_agent(event.agent, delegation)

    def action_help(self) -> None:
        """``f1``: the key reference (the modal's own ``f1``/``esc`` close it).

        The active tab's section names the tab the strip shows as active:
        the right-hand tab in the wide layout (the chat column stands beside
        the strip), the active tab itself in the stacked one. The about
        block carries the session's profile and mode; the version is the
        package's. Another screen on the stack (the evidence viewer) keeps
        the keyboard: no stacking. The HITL card needs no screen — a request
        that queued meanwhile is decided on the card after the reference closes.
        """
        if len(self.screen_stack) > 1:
            return
        stacked = self.state.layout_mode != "wide"
        tab_id = self.state.active_tab if stacked else self.state.right_tab
        self.push_screen(
            HelpModal(active_tab=tab_id, profile=self.view.profile, mode=self.view.mode)
        )

    async def on_key(self, event: events.Key) -> None:
        """Start a chat message from any printable key except the panel digits.

        The console opens with the transcript focused so the global ``1``-``8``
        panel bindings stay live. Every other printable key is routed into the
        chat input: the operator can type the opening goal without first
        clicking the input (the "panels open but nothing happens" trap). Digits
        remain navigation until the input is focused; afterwards they are
        ordinary text (Textual's consume-filter drops the bindings then).
        """
        if len(self.screen_stack) > 1:
            return  # a modal owns the keyboard
        if isinstance(self.focused, _TYPING_OR_TOGGLE):
            # already typing in a text field — or on a toggle: its ``space``/
            # ``enter`` binding ticks it, and Textual still dispatches
            # ``on_key`` afterwards, so the same key must not also start a
            # chat message (``_TYPING_OR_TOGGLE``).
            return
        if not event.is_printable or event.character is None:
            return
        if event.key in _DIGIT_TABS:
            return
        chat_input = self.query_one("#chat-input", ChatInput)
        if chat_input.disabled:
            return  # a finished delegation's composer: nothing to type into
        event.stop()
        chat_input.focus()
        chat_input.insert(event.character)

    # ---- chat (T4.2.1) ----

    @on(ChatInput.Submitted)
    async def _send_chat(self, event: ChatInput.Submitted) -> None:
        """Send the composer's draft: an operator message, or a nudge to the selected delegation.

        The composer picks the route from the selected chip (``delegation``
        is set in nudge mode, arch §9.4): the orchestrator gets an
        ``OperatorMessage``; a running delegation gets
        ``SessionView.nudge_subagent``. Either facade failure — a journal/bus
        fault, or ``ValueError`` from a delegation that finished while the
        operator typed — is reported to the error line instead of crashing
        the console (Issue #28). The worker picks the injection up.
        """
        text = event.text.strip()
        if not text:
            return
        try:
            if event.delegation:
                await self.view.nudge_subagent(event.delegation, text)
            else:
                await self.view.send_operator_message(text)
        except Exception as exc:  # a journaling failure must not kill the console
            self._report_error(exc)
            self.refresh_panels()  # the new system> line reaches the chat at once
        self.state.kick()
        self._refresh_status_bar()

    # ---- approvals tab → the pinned card (t46: the decision is a chat action) ----

    @on(ApprovalCardRequested)
    def _focus_approval_card(self, event: ApprovalCardRequested) -> None:
        """``enter`` on an Approvals row: show Chat, land the focus on the pinned card."""
        self.focus_approval_card(event.request_id)

    def focus_approval_card(self, request_id: str | None = None) -> bool:
        """Switch to the Chat tab (stacked) and focus the pinned HITL card.

        In the stacked layout the chat column is the content of the Chat tab,
        so the tab activates first; in the wide layout the column is always
        shown and only the focus moves. ``request_id`` is the row the
        operator picked: a request that is no longer pending (resolved while
        the row was still drawn) is ignored — the same stale-guard rule as
        the decision path (F-21), nothing acts on a vanished request. The
        focus lands on the card itself or, for a plain container, on its
        first focusable child (the Approve button); without a card (empty
        queue, or none shown yet) it lands on the chat input, which is where
        the decision is typed anyway. Returns whether a card took the focus.
        """
        if request_id is not None and request_id not in {
            item.request_id for item in self.state.approvals
        }:
            return False
        self.select_tab(CHAT_TAB, focus=False)
        target = self._approval_card_target()
        card_focused = target is not None
        if target is None:
            target = self._typing_target(self.query_one("#chat-input", ChatInput))
        self.set_focus(target)
        return card_focused

    def _approval_card_target(self) -> Widget | None:
        """The shown pinned card's first focusable child; ``None`` when absent.

        The card is looked up by its DOM id (:data:`APPROVAL_CARD_ID`) — the
        chat column owns the widget (t634), the tab only names it. The card
        itself is a plain container (not focusable), so the walk lands on
        its Approve button; the hidden card (empty queue) is skipped.
        """
        try:
            card = self.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard)
        except NoMatches:
            return None
        if not self._is_shown(card):
            return None
        if card.focusable:
            return card
        for widget in card.walk_children(Widget):
            if widget.focusable and self._is_shown(widget):
                return widget
        return None

    # ---- HITL decisions (T4.3.1: the card gates the operator, not the swarm) ----

    @on(ApprovalCard.DecisionRequested)
    def _on_card_decision(self, event: ApprovalCard.DecisionRequested) -> None:
        """The pinned card posted a decision: serve it through the facade, off the pump."""
        self._serve_decision_off_pump(event.decision)

    @work(exclusive=False)
    async def _serve_decision_off_pump(self, decision: ApprovalDecision) -> None:
        """Serve one card decision in a worker, never on the message pump.

        ``submit_decision`` resumes the graph, and the resumed step can take
        as long as any orchestrator step (a ``task()`` delegation runs inside
        it): awaited on the pump it froze every panel and keystroke for that
        time. The card stays busy (F-21) until the worker settles it, so a
        second decision cannot race the first; failures degrade exactly as
        before (:meth:`_serve_decision`).
        """
        await self._serve_decision(decision)

    async def _serve_decision(self, decision: ApprovalDecision | None) -> None:
        """Serve one card decision through the facade; wake the worker.

        Failure paths degrade instead of crashing (F-21 / Issue #28): an
        unknown request id (a stale card — the request was resolved while
        the decision was on its way) re-syncs the queue with a warning toast;
        any resume/provider failure lands in the system error line. The card
        is settled in every path (its busy state ends before the repaint):
        a served request's card is replaced by the next head or hidden in the
        same pass, a failed one takes input again for a retry.
        """
        if decision is None:
            return
        completed = False
        self.state.step_started()  # resuming the interrupt is graph work too
        try:
            result = await self.view.submit_decision(
                decision.request_id, decision.decision, decision.edited_args
            )
            completed = result is not None
            # The post-decision snapshot re-pull sits inside the same guard:
            # a transient read error must degrade to the error line, never
            # kill the console on the decision path (Issue #28 philosophy).
            if result is not None:
                self.state.absorb(result)
                await self.state.refresh()
        except ValueError as exc:
            self.notify(
                "approval already resolved — queue refreshed",
                title="Approvals",
                severity="warning",
                markup=False,
            )
            self.log.warning(f"stale approval decision: {exc}")
            await self._resync_after_stale_decision()
            return
        except Exception as exc:  # resume/provider failures keep the console up
            self._report_error(exc)
            self.state.kick()
            return
        finally:
            self.state.step_finished(completed=completed)
            self._settle_approval_card()
        self.refresh_panels()
        self.state.kick()

    def _settle_approval_card(self) -> None:
        """End the card's busy state (F-21) if it is on screen."""
        try:
            self.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard).settle()
        except NoMatches:  # pragma: no cover - the chat column composes it
            return

    async def _resync_after_stale_decision(self) -> None:
        """Re-pull the snapshots after a stale decision (F-21b re-sync)."""
        try:
            await self.state.refresh()
        except Exception as exc:  # even the re-sync must not kill the console
            self._report_error(exc)
        self.refresh_panels()

    # ---- finding cards (T4.2.3 / T4.4.1: node → finding transition) ----

    @on(FindingCardRequested)
    async def _open_finding_card(self, event: FindingCardRequested) -> None:
        """Resolve the raw finding + evidence paths and render the card."""
        try:
            finding = await self.view.finding(event.finding_id)
        except KeyError:
            return
        paths = await self.view.evidence_paths(finding.evidence_refs)
        panel = self.query_one("#panel-findings", FindingsPanel)
        panel.show_card(finding, paths)
        self.focus_panel_by_id("#panel-findings", "#finding-table")

    def focus_panel_by_id(self, panel_id: str, target: str) -> None:
        """Show the panel's tab, then focus its inner widget (tree → findings)."""
        tab_id = panel_id.lstrip("#")
        if tab_id in TAB_IDS:
            self.select_tab(tab_id, focus=False)
        widget: Widget = self.query_one(target)
        self.set_focus(widget)

    @on(TabSwitchRequested)
    def _switch_tab(self, event: TabSwitchRequested) -> None:
        """A panel asked for its target tab (t644: a finding node opens Findings).

        An unknown tab id is ignored: ``select_tab`` is ``ValueError``-strict
        by design, and a panel's request must never take the console down.
        """
        if event.tab_id in TAB_IDS:
            self.select_tab(event.tab_id)

    # ---- lifecycle ----

    async def action_quit(self) -> None:
        """Stop the workers (and the step they run), release the session, exit.

        The session worker is cancelled and **awaited** before
        ``Session.close``: its ``_run_step`` cancels and settles its own step
        task in its ``finally``, so no graph invocation is still unwinding
        when the connections close — an aiosqlite thread interrupted by a
        closed connection (non-daemon) was what kept the interpreter alive
        at exit.
        """
        if self._status_timer is not None:
            self._status_timer.stop()
            self._status_timer = None
        self.state.stop()
        await self._settle_workers()
        await self.view.close()
        self.exit()

    async def _settle_workers(self) -> None:
        """Cancel every running worker and wait until each one has settled."""
        workers = list(self.workers)
        for worker in workers:
            worker.cancel()
        for worker in workers:
            try:
                await worker.wait()
            except (WorkerCancelled, WorkerFailed):
                pass  # cancelled on purpose; a failure was reported by its own loop
