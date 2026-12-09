# Operator Console (TUI)

## Purpose

The operator's window into one open session: a chat-centric Textual console
that renders the inspected agent's full context window beside seven
right-hand tabs, and routes every operator action (chat messages, nudges,
HITL decisions) back into the platform through the `SessionView` facade.
The console observes and steers — it never touches `MemoryStore`,
`EventBus` or the L0 stack directly.

## Key Files

- `src/swarmy/tui/app.py` — `SwarmyTui` (`App[None]`), `SwarmyScreen`,
  `ChatColumn`: compose, the two-regime relayout, the bindings, the session
  worker, the approval-card and decision paths, `action_quit`.
- `src/swarmy/tui/state.py` — `SessionView` (the only core seam),
  `TuiState` (single owner of UI state), `InputHistory`, `TabState`,
  `layout_mode_for`, the projection models (`ApprovalItem`, `AgentChip`,
  `MessageInfo`, `ThreadInfo`, `SessionSummary`, …).
- `src/swarmy/tui/theme.py` — the netprobe palette as Python constants, the
  `swarmy-dark` Textual `Theme`, `CSS_VARIABLES`, `register_swarmy_theme`.
- `src/swarmy/tui/styles.tcss` — the shared stylesheet: `$variables` only,
  no color literals; the two-regime body grid and the panel chrome.
- `src/swarmy/tui/render.py` — §6.8 marker display rendering:
  `render_untrusted` / `split_untrusted` (the red-background spans).
- `src/swarmy/tui/help.py` — `HelpModal` (the `f1` key reference),
  `KEYS`, `TAB_LABELS` (the single source of tab names).
- `src/swarmy/tui/chat/` — the chat column widgets; see
  [chat-column.md](chat-column.md).
- `src/swarmy/tui/panels/` — the eight panels (`chat`, `activity`,
  `findings`, `endpoints`, `trees`, `plan`, `approvals`, `session`), each
  with `refresh_state(state, view)`.
- `src/swarmy/tui/welcome.py` — the start screen and the pre-console
  dialogs; see [start-screen.md](start-screen.md).

## Core Types

The application and its screen — the bindings in code order:

```python
class SwarmyScreen(Screen[None]):        # focus cycle + global keys (priority)
    BINDINGS = [
        Binding("tab",         "app.cycle_focus(1)",  "Focus",      show=False, priority=True),
        Binding("shift+tab",   "app.cycle_focus(-1)", "Focus back", show=False, priority=True),
        Binding("ctrl+left",   "app.previous_tab",    "Previous tab", show=False, priority=True),
        Binding("ctrl+right",  "app.next_tab",        "Next tab",     show=False, priority=True),
        Binding("ctrl+t",      "app.cycle_agent",     "Agent",        show=False, priority=True),
        Binding("ctrl+shift+t","app.previous_agent",  "Agent back",   show=False, priority=True),
        Binding("f1",          "app.help",            "Help",         show=False, priority=True),
    ]

class SwarmyTui(App[None]):
    CSS_PATH = "styles.tcss"
    AUTO_FOCUS: ClassVar[str | None] = "#chat-log"
    BINDINGS = [                            # digits 1-8: panel(n), priority
        Binding("ctrl+q", "quit", "Quit"),
        Binding("1", "panel(1)", "Chat", priority=True),          # … through
        Binding("8", "panel(8)", "Session", priority=True),       # TAB_IDS order
    ]
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (WIDE_MIN_WIDTH, "-wide")]
    VERTICAL_BREAKPOINTS   = [(0, "-short"),  (WIDE_MIN_HEIGHT, "-tall")]

    def __init__(self, session: Session, *, opening_goal: str | None = None) -> None: ...
```

The tab strip and the layout regime (from `tui/state.py`; the regime
switch is pinned by `tests/unit/tui/test_app_layout.py` — wide at 100×24,
the resize round-trip):

```python
CHAT_TAB: Final[str] = "panel-chat"
TAB_IDS: Final[tuple[str, ...]] = (          # digit-key order 1-8
    "panel-chat", "panel-activity", "panel-findings", "panel-endpoints",
    "panel-trees", "panel-plans", "panel-approvals", "panel-session",
)
RIGHT_TAB_IDS: Final[tuple[str, ...]] = TAB_IDS[1:]   # the wide strip
LayoutMode: TypeAlias = Literal["wide", "narrow", "short"]
WIDE_MIN_WIDTH: Final[int] = 100
WIDE_MIN_HEIGHT: Final[int] = 24

def layout_mode_for(size: tuple[int, int]) -> LayoutMode:
    # wide: >= 100 x 24; else narrow when width < 100 (width wins), else short
```

`TuiState` — the single owner of UI state (bounded windows, `tabs`
bookkeeping, the coalescing queue):

```python
class TuiState:
    def __init__(self, view: SessionView, tail_size: int = 200,
                 feed_max: int = FEED_MAX) -> None: ...
    # coalescing queue
    async def wait_batch(self, poll_after: float | None = None) -> list[EventEnvelope]
    def kick(self) -> None                    # wake after an operator action
    def drain_pending(self) -> list[EventEnvelope]   # non-blocking, mid-step
    # selections / regime
    def set_layout_mode(self, mode: LayoutMode) -> bool
    def select_tab(self, tab_id: str) -> None          # ValueError on unknown
    def shown_tabs(self) -> frozenset[str]      # wide: {CHAT_TAB, right_tab}
    def cycle_agent(self, step: int = 1) -> str
    def select_agent(self, agent: str, delegation: str = "") -> None
    # projection caches: feed (deque, FEED_MAX), endpoints, findings,
    # attack_nodes/edges, approvals, todos, replies, threads, thread
    def take_dirty(self) -> set[str]
    def needs_snapshot(self, dirty: set[str]) -> bool  # THREAD_REFRESH | _SNAPSHOT_TYPES
    async def preload(self) -> None            # journal tail + event_count = session total
    async def refresh(self) -> None            # re-pull every snapshot
    def absorb(self, result: object) -> None   # fold a step result (duck-typed)
    def step_started(self) -> None / step_finished(self, *, completed: bool) -> None
```

Constants: `FEED_MAX = 1000`, `REPLIES_MAX = 200`, `SYSTEM_ERRORS_MAX = 20`,
`INPUT_HISTORY_MAX = 100` (the composer's `InputHistory` lives on `TuiState`
so it survives relayouts), `THREAD_REFRESH = "__thread__"` (the pseudo dirty
type of an agent switch), `ORCHESTRATOR = "orchestrator"`.

`TabState` — the dirty-tab model: `tab_id: str`, `stale: bool = True`; a
hidden tab's data changes only set `stale`, its activation renders exactly
once and clears the flag.

`SessionView` — the **full surface** the console has into the core (read
queries plus the operator write seams; signatures exactly as
`tui/state.py`):

```python
class SessionView:
    def __init__(self, session: Session) -> None: ...
    # properties
    session: Session · uptime: float · target_url: str
    profile: str · mode: str · profile_label() -> str   # "profile=… mode=…"
    # subscriptions / masking
    def subscribe(self, handler: Callable[[EventEnvelope], Awaitable[None]],
                  types: set[str] | None = None) -> UiSubscription
    def mask(self, text: str) -> str            # project(mark_untrusted=False, defuse_markers=False)
    def display(self, text: str) -> Text        # mask + §6.8 red background (tui/render.py)
    def display_parts(self, text: str) -> list[tuple[Text, bool]]
    # read-only memory queries (raw values, §6.8)
    async def endpoints() -> list[Endpoint]
    async def findings() -> list[Finding]
    async def finding(self, finding_id: int) -> Finding            # KeyError when missing
    async def evidence(self, evidence_refs: Sequence[int]) -> list[Evidence]
    async def evidence_paths(self, evidence_refs: Sequence[int]) -> list[str]
    async def attack_nodes() -> list[AttackNode]
    async def attack_edges() -> list[AttackEdge]
    async def journal_tail(self, n: int = 200) -> list[EventEnvelope]
    async def journal_count(self, up_to: int | None = None) -> int
    # thread reads (the full context window)
    async def thread_messages() -> tuple[MessageInfo, ...]
    async def subagent_threads() -> tuple[ThreadInfo, ...]
    async def subagent_messages(self, correlation_id: str) -> tuple[MessageInfo, ...]
    def session_summary() -> SessionSummary
    # HITL + operator write seams
    def pending_approvals() -> tuple[ApprovalItem, ...]
    async def submit_decision(self, request_id: str, decision: ApprovalChoice,
                              edited_args: Mapping[str, object] | None = None) -> object
    async def send_operator_message(self, text: str) -> None
    async def nudge_subagent(self, correlation_id: str, text: str) -> None
    async def run_step() -> object
    def pending_injections() -> int
    async def close() -> None
```

`ApprovalChoice = Literal["approve", "edit", "reject"]`.

The theme (`tui/theme.py`) — the netprobe palette, one set of tokens on
three surfaces:

```python
THEME_NAME: Final[str] = "swarmy-dark"
BACKGROUND "#262b36" · SURFACE "#2f3542" · PANEL "#38404f"
BORDER "#646464"    · TITLE "#00aaff"   · TEXT "#ffffff"
MUTED "#a9a9a9"     · EXCELLENT "#00ff00" · GOOD "#aaff00"
WARNING "#ffaa00"   · CRITICAL "#ff0000"  · FOCUSED "#00ffff" · MEDIUM "#ffff00"
SEVERITY_COLORS = {CRITICAL: CRITICAL, HIGH: WARNING, MEDIUM: MEDIUM,
                   LOW: GOOD, INFO: EXCELLENT}        # info rendered dim
SWARMY_DARK = Theme(name=THEME_NAME, primary=TITLE, accent=FOCUSED,
                    foreground=TEXT, background=BACKGROUND, surface=SURFACE,
                    panel=PANEL, success=EXCELLENT, warning=WARNING,
                    error=CRITICAL, dark=True, variables=CSS_VARIABLES)
```

`register_swarmy_theme(app)` registers the theme and makes it active right
after `App.__init__` (the assignment re-parses `styles.tcss` with the new
`$variables` before the first frame). `CSS_VARIABLES` exports
`border`, `text-muted`, `title`, `focused`, `excellent`, `good`, `medium`,
`critical` and `severity-<value>` per severity.

## Flow

Two layout regimes, one DOM (AD-11 — nothing that carries operator state is
ever re-mounted; only CSS classes and one Chat tab change):

```text
terminal >= 100 x 24                terminal < 100 cols or < 24 rows
─────────────────────               ─────────────────────────────────
┌header───────────────────────┐     ┌header───────────────────────┐
│#tabs (right tabs only)      │     │#tabs (Chat prepended)       │
├──────────────┬──────────────┤     ├──────────────────────────────┤
│#chat-column  │#right-block  │     │ the active tab's content:   │
│ (1fr)        │ (2fr)        │     │ #chat-column (-chat) or     │
│ AgentStrip   │ #switcher    │     │ #right-block                │
│ ChatPanel    │ 7 panels     │     │ (body classes -stacked …)   │
├──────────────┴──────────────┤     ├──────────────────────────────┤
│#footer (wide hints)         │     │#footer (stacked hints)       │
└─────────────────────────────┘     └──────────────────────────────┘
Screen classes: -narrow/-wide (HORIZONTAL_BREAKPOINTS)
                -short/-tall  (VERTICAL_BREAKPOINTS)
body classes:   -wide | "-narrow|-short -stacked" (+ -chat when Chat shown)
```

`on_resize` → `layout_mode_for((width, height))` → `_apply_layout` (guarded
by `layout_mode` + an `asyncio.Lock`): `state.set_layout_mode`, body class
swap, `_place_tabs` (the Chat `Tab` enters/leaves the strip inside
`tabs.prevent(Tabs.TabActivated)` so it is not recorded as an operator
choice), `_show_tab`, and a focus stranded in a hidden column moves to the
shown panel.

The session worker — one worker inside the Textual event loop; the
orchestrator step runs as a **task** while the loop keeps serving batches
(D44, single-writer AD-8; pinned by `tests/unit/tui/test_app_harness.py`
and `tests/unit/tui/test_wait_until.py`):

```text
_session_worker (work exclusive=True)
  loop:
    batch = await state.wait_batch(poll_after=0.1)     # coalesced wake
    dirty = state.take_dirty()                        # batch's event types
    if batch or dirty:
        state.extend_feed(batch)                      # nothing is lost
        if batch or state.needs_snapshot(dirty):
            await state.refresh()                     # re-pull snapshots
        refresh_panels()                              # shown tabs only
    while view.pending_injections() > 0:
        result = await _run_step()                    # see below
        state.absorb(result)                          # todos/reply/transcripts
        await state.refresh(); refresh_panels()
    _refresh_status_bar()
  NoMatches (torn-down DOM)  → return
  Exception (one bad pass)   → state.report_error, repaint, back off 0.5 s

_run_step:
    step = asyncio.create_task(view.run_step()); state.step_started()
    while not done: await asyncio.wait({step}, timeout=0.1)
        late = state.drain_pending()                  # fold mid-step events
        if late: serve them (feed + refresh + repaint)
    finally: cancel + await shield(step) until settled (a closed aiosqlite
             connection must not race the unwind); step_finished(completed=…)
```

The dirty-tab model in `refresh_panels`: `state.shown_tabs()` decides; a
tab not shown gets `tabs[tab_id].stale = True` and no frame; its next
activation (or a relayout that shows it) renders it once
(`_render_stale`). Panel render failures are isolated (Issue #28): one
broken panel is reported to the system error line, the others still update.

The status line states (`_status_text`): spinner + step elapsed + last-event
age while working (`⠋ orchestrator working… 42s • last event 3s ago`) →
`⏸ waiting for operator approval — N in the HITL queue` → `… queued N —
starting…` → `✓ plan complete` / `✓ turn complete` → `idle`. One completion
toast per finished turn; one warning toast per newly arrived approval
request (the first repaint sets the baseline silently).

`action_quit`: stop the status timer → `state.stop()` (unsubscribe) →
`_settle_workers` (cancel and await every worker, the step task included) →
`view.close()` → `exit()`. `AUTO_FOCUS "#chat-log"` plus the app's `on_key`
route: any printable key except the panel digits starts a chat message from
any focus (digits stay navigation until the composer is focused).

## Invariants

- `swarmy.tui` reads the core only through `SessionView` and imports only
  `swarmy.core.session` (the facade's subject), `swarmy.events.models` and
  the `swarmy.memory.models` leaf at runtime — annotation-only
  `TYPE_CHECKING` imports (`swarmy.core.session`, `swarmy.events.bus` for
  the `subscribe()` return typing) create no runtime coupling — never the
  L0 stack (the graph-result
  readers `orchestrator_reply` / `orchestrator_todos` /
  `delegation_transcripts` are duck-typed for exactly this reason) —
  enforced by `test_tui_imports_pull_no_core_or_l0`
  (`tests/unit/tui/test_state.py`).
- Panels never mutate the session: every write goes through a facade seam
  (`send_operator_message`, `nudge_subagent`, `submit_decision`, `close`),
  so it is journaled exactly like a headless step — enforced by
  `tests/integration/tui/test_tui_dependency_inversion.py`.
- Events are never dropped — the coalescing queue only collapses redundant
  redraws; every appended envelope reaches the feed exactly once — enforced
  by the coalescing tests (`tests/unit/tui/test_state.py`).
- Nothing that carries operator state is re-mounted on a resize: the body
  is one grid in both regimes, only classes (and the Chat tab) change; the
  draft, the transcript scroll and the strip's `active` state survive —
  enforced by `tests/unit/tui/test_app_layout.py` (the resize round-trip).
- The dirty-tab model: a panel the current regime hides is never
  repainted; its tab goes stale and is rendered exactly once on activation.
- One orchestrator step at a time (the step task is the single writer,
  AD-8): no second step starts before the previous one completed, and a
  cancelled step is fully settled before `Session.close()` runs — enforced
  by `tests/unit/tui/test_app_harness.py`.
- Every target- or model-derived string shown passes through
  `SessionView.mask`/`display`/`display_parts` (secrets masked, §6.8
  markers rendered — never printed verbatim); raw content appears only in
  the findings card and the evidence viewer, which are §6.8-sanctioned
  raw surfaces — enforced by `tests/unit/tui/test_render.py`.
- The §6.8 red background of untrusted spans is a Rich style applied by
  `tui/render.py` to the text itself — not a theme token, so the palette
  can never restyle it away; `styles.tcss` uses `$variables` only —
  enforced by `tests/unit/tui/test_theme.py`.
- The transcript is the full context window of the inspected agent (what
  its model sees), not a curated chat log; the thread cache is keyed by
  `thread_agent` so a switched target never renders the previous agent's
  thread — enforced by `tests/unit/tui/chat/test_transcript.py`.
- A failed worker pass, decision or panel render degrades to the bounded
  system error line (rendered in the transcript as red `system` rows) —
  never a console crash.
- A cancelled or failed step is not a completed turn: the operator never
  sees "turn complete" for aborted work.

## Configuration

None of its own: the console is parameterized entirely by the open session
(`profile`, `mode`, target, modules — shown in the header, the Session tab
and the help modal's about block). The two regime thresholds
(`WIDE_MIN_WIDTH = 100`, `WIDE_MIN_HEIGHT = 24`) are code constants pinned
to the stylesheet breakpoints by a unit test (`tests/unit/tui/test_app_layout.py`).
The `tail_size` / `feed_max`
constructor parameters of `TuiState` are test seams, not a config surface.

## Extension Points

- A new panel: derive a `Vertical` with `refresh_state(state, view)`, add
  it to `compose`'s switcher, `_PANEL_TYPES`, `TAB_IDS` + the digit
  binding, `_TAB_FOCUS`, and `TAB_LABELS`/`KEYS` in `tui/help.py` (the
  labels come from there so the strip and the key reference cannot drift).
- A new read surface: call the facade (`view.display` for one text,
  `view.display_parts` for markdown + red spans) — never the projector,
  never memory directly.
- A new operator action: add a facade seam on the core side first, then a
  widget message; the app owns `view` and the error line (widgets never
  call the facade themselves).

## Related Specs

- [chat-column.md](chat-column.md) — the chat column: transcript, agent
  strip, composer, the pinned approval card.
- [start-screen.md](start-screen.md) — the pre-console start screen and
  existing-session dialog.
- [../nudges.md](../nudges.md) — the nudge path the composer routes into
  (`SessionView.nudge_subagent`).
- [../guardrails/hitl.md](../guardrails/hitl.md) — the approval queue the
  card and the Approvals tab project.
- [../context-projection.md](../context-projection.md) — the §6.8 sanitizer
  behind `mask`/`display`/`display_parts`.
- [../session/README.md](../session/README.md) — the session the console
  binds and the operator seams it calls.
- [../../architecture/layers.md](../../architecture/layers.md) — the L2
  import boundary (tui → SessionView facade only).
