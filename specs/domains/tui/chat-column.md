# Chat Column

## Role

The chat-centric half of the console: the agent strip, the inspected
agent's transcript (its full context window), the pinned HITL approval
card and the composer — plus the console's two modals, the `f1` key
reference and the read-only evidence viewer.

## Key Files

- `src/swarmy/tui/chat/transcript.py` — `ThreadProjector` (thread →
  `ChatEntry` rows), `ToolCallView`, `ChatEntryView`, `Transcript`
  (incremental reconcile, tail window), `TAIL_WINDOW`, `RESULT_BUDGET`.
- `src/swarmy/tui/chat/agents.py` — `AgentStrip`, `AgentChipView`,
  `AgentSelected`, `chip_markup`.
- `src/swarmy/tui/chat/input.py` — `ChatInput` (the composer, nudge mode),
  `CHAT_INPUT_ID`, the nudge/finished title+placeholder helpers.
- `src/swarmy/tui/chat/approvals.py` — `ApprovalCard`, `ApprovalDecision`,
  `editable_args` (the edit-round-trip rule, ASI09).
- `src/swarmy/tui/panels/chat.py` — `ChatPanel`: owns the inspection
  target, feeds the `ThreadProjector`, composes `Transcript` +
  `ApprovalCard` + `ChatInput`.
- `src/swarmy/tui/render.py` — the §6.8 red background the transcript
  paints untrusted spans with.
- `src/swarmy/tui/help.py` — `HelpModal` (the `f1` modal), `KEYS`.
- `src/swarmy/tui/panels/findings.py` — `EvidenceViewer` (the `v` modal,
  `EVIDENCE_VIEW_MAX_BYTES`).

## Behavior

Widget behavior below is pinned by `tests/unit/tui/chat/`
(`test_transcript.py`, `test_agents.py`, `test_input.py`,
`test_approval_card.py`) and `tests/unit/tui/test_help.py`.

### The transcript — the full context window

`ThreadProjector` projects the checkpointed thread of the inspected agent
(`SessionView.thread_messages` / `subagent_messages`, cached in
`TuiState.thread`) into `ChatEntry` rows. Constants:
`TAIL_WINDOW = 200` (entries kept in the DOM), `RESULT_BUDGET = 2000`
(chars of a tool result at expansion level 1); `ChatRole` is one of
`operator | ai | tool | reasoning | nudge | system`; the call shape is
`ThreadProjector()(messages, *, operator_feed=(), system_errors=(),
task_labels=None, task_durations=None, now=0.0) -> list[ChatEntry]`.

- `human` messages are classified in order: a text starting with
  `"[operator nudge]"` is a nudge **inside** the subagent (the prefix is
  stripped, the row keeps the text); a text matching the orchestrator-side
  notice `Operator nudged <label>: <body>` is a nudge row with `target`;
  else the first unconsumed journaled operator text with the same content
  becomes an `operator` row (duplicates count separately, in feed order);
  a text starting with `"Event: "` is a platform note (`system`); anything
  else is still the operator's own stream (D25).
- an `ai` message yields a collapsed `reasoning` row (`⚪ reasoning · 1.2k`)
  when reasoning is present, an `ai` row (markdown + `tokens in N · out N`),
  and one `tool` row per `tool_call` (status starts `running`).
- a `tool` message binds its result to the call row **by call id**
  (`ToolCallView.status` → `ok`/`error`, `duration` from the journal map or
  the live-observed start time, `http_status` parsed from the first
  4096 bytes of an `http_*` JSON result). An orphan result (its call left
  the thread) is still shown, as a completed call without arguments.
- operator texts journaled but not yet injected by the thread are appended
  as pending `operator` rows (the operator's words are on screen
  immediately); `system_errors` are appended as red `system` rows.

A `tool` row renders as one collapsed `Collapsible` line — a Rich `Text`
title, never console markup (a `[/]` in a scraped regex or a quoted
`[red]` would crash or restyle the console; only the status glyph, the
HTTP status and the duration carry styles):

```text
▸ http_get url=https://target/x ✓ 200 113ms
▸ task → crawler #1: «…description…» ✓ 2m14s        (label from the ledger)
```

Expansion stages (`set_stage`): 0 collapsed → 1 the arguments plus the
budgeted result (`RESULT_BUDGET` chars) → 2 everything (the `▸ show all
(N chars)` line toggles). `enter` on a `task` row posts
`InspectAgentRequested(subagent, tool_call_id)` — the app switches the
agent chip to that delegation; `enter` on other rows cycles the stages;
`reasoning` rows toggle their `Collapsible`.

Text bodies render per §6.8 segment (`SessionView.display_parts`): trusted
segments as markdown (a literal `<` escaped so a `<masked:name>`
placeholder survives the parser), untrusted segments as verbatim red
`Static`s — the red background is the Rich style from `tui/render.py`
applied to the text itself, and target content is never interpreted as
markup.

`Transcript.render_entries` reconciles the DOM with the projection by the
longest unchanged prefix of `seq`-keyed entries: unchanged entries keep
their widgets (and their expansion state), only the suffix re-mounts; only
the tail window (`TAIL_WINDOW`) lives in the DOM with an
`… N older messages omitted` notice above it. Sticky bottom: new entries
are followed while the operator has not scrolled up; then a docked
`new messages ↓` indicator appears until they return to the end. Keys
while focused: `up`/`down` move the entry cursor (the view follows),
`enter` activates the current entry, `pageup`/`pagedown`/`home`/`end` keep
their scroll meaning.

### The agent strip

`AgentStrip` (id `agent-ribbon`) mirrors `TuiState.agent_chips`: the
orchestrator, then one chip per delegation in `TaskRequested` order,
numbered per subagent type (`crawler #1`, `crawler #2`). Chip markup
(`chip_markup`): a live delegation carries `●` in `$success`; a finished
one is muted `○ <label> ✓` (or `○ <label> ✗` in `$error`); a running
delegation with a pending approval wears `⏸` in `$warning` (best effort —
approval requests carry no delegation id). The tooltip is a Rich `Text`
(correlation id · status · description clipped at
`TOOLTIP_DESCRIPTION_MAX = 60`) — never markup, because the description is
orchestrator-typed `task()` text. The chip set is rebuilt only when it
changes; status and selection update the widgets in place. A click posts
`AgentSelected`; `ctrl+t` / `ctrl+shift+t` cycle from anywhere, `left` /
`right` while the strip has the focus.

### The composer (nudge mode)

`ChatInput` is a multi-line `TextArea` (id `chat-input`, a quarter of the
chat column high). Keys: `enter` / `ctrl+m` submit; `shift+enter` /
`ctrl+j` newline; `escape` leaves the field — in nudge mode back to the
orchestrator first; `↑` / `↓` on the first / last line walk the
`InputHistory` of sent messages (orchestrator dialog only, nudges are not
recorded; mid-text the keys move the cursor). An empty draft is not sent.
The draft survives agent switches and relayouts — the widget is never
re-mounted.

Nudge mode (`set_nudge(delegation, label, finished)`, idempotent per
repaint): with a delegation chip selected the field is framed in the
warning colour (`-nudge` class, `tall $warning` border) and titled
`nudge ▸ crawler #1 · delivered at the delegation's next step`; `enter`
then carries the delegation's correlation id on `Submitted` and the app
routes it to `SessionView.nudge_subagent` instead of
`send_operator_message`. A finished delegation disables the field
(`-nudge-finished`, the border back to `$border`) with a hint — a nudge
only reaches a running delegation.

### The pinned approval card

`ApprovalCard` (DOM id `approval-card`, owned by the chat column) is the
operator's decision surface — modal for the operator only, never for the
swarm. Pinned above the composer (not docked: a second `dock: bottom`
would stack over the input), it shows the **head of the FIFO**:
`⏸ <tool> · approval 1 of N pending · <key arg>` as the border title,
the gate origin, the rule/profile, the request id, and the sanitized
`args_digest` in a collapsed `Collapsible` (masked through §6.8, pretty
printed, expanded on click). Buttons `Approve` / `Edit` / `Reject`.

`Edit` reveals an inline JSON `TextArea` prefilled with the head's
arguments and `Save edit` / `Cancel`. The edit-round-trip rule (ASI09):
`editable_args(digest)` parses the digest back into the argument object —
a digest cut by the §6.8 context budget does not round-trip, `Edit` is
refused (the args title becomes `args (sanitized · cut by the context
budget — edit unavailable)`, the error line explains that an edit would
drop arguments), and only approve/reject remain. On save the JSON is
validated (must parse and be an object; values must be JSON-shaped —
`ApprovalDecision`'s validator enforces the recursive `JsonValue` shape)
before anything leaves the card; invalid input keeps the card and the
form and shows the error line.

Re-entrancy (F-21): posting a decision makes the card **busy** — every
button disabled, further presses ignored — until the app `settle()`s it
after the submit finished. A served request is replaced by the next head
(or the card hides) in the same repaint; a failed one takes input again
for a retry. A decision leaves as `ApprovalCard.DecisionRequested`
carrying a frozen `ApprovalDecision` (`request_id`, `decision`,
`edited_args`); the app serves it through `SessionView.submit_decision`
in a worker, never on the message pump (a resumed step can run a long
`task()`).

The composer is the queue's complement: `enter` on an Approvals-tab row
posts `ApprovalCardRequested`, the app switches to the Chat tab (stacked)
and lands the focus on the card's first focusable child (the Approve
button — the `CollapsibleTitle` is disarmed from the focus chain so the
args toggle cannot swallow `enter`).

### The modals

`f1` — `HelpModal` (`tui/help.py`): the key-reference screen, sections
`global`, `chat`, `tabs` plus the **active tab's** rows (`KEYS` is the
single source), an about block (`swarmy <version> · profile <p> · mode
<m>`). `f1`/`escape` close it; every other key is swallowed
(`check_consume_key`, passthrough `{f1, escape, ctrl+q}`), so the console
beneath does not react — but the session worker never pauses: batches
keep folding and the panels keep repainting behind it.

`v` — `EvidenceViewer` (`tui/panels/findings.py`): the read-only evidence
modal of the Findings tab, opened from the raw finding card. It reads the
evidence files from `evidence/` **unmasked** (SECURITY.md D21: evidence is
byte-exact for pentester verification; the header keeps the raw/untrusted
provenance visible) — at most `EVIDENCE_VIEW_MAX_BYTES = 1 MiB` per file,
the remainder named in an explicit note. Control characters become control
pictures (`␛` for ESC, `␀` for NUL — a terminal escape sequence inside a
target response is *shown*, never executed; TAB and LF stay themselves).
`left` / `right` move between the finding's files, `escape` closes.

## Error Handling

- The widgets never call the facade: they post messages; the app owns
  `view` and the Issue #28 degradation path. A send failure (journal/bus
  fault, or a `ValueError` from a delegation that finished while the
  operator typed the nudge) is reported to the system error line and
  re-rendered as a red `system` row — the console stays up.
- The card's busy state plus the app's stale-request guard (a decision for
  a request id no longer pending re-syncs the queue with a warning toast)
  make a double submit or a vanished request safe.
- `ChatPanel.refresh_state` never renders the previous agent's thread: if
  `state.thread_agent` still differs from the target (≤ one poll tick),
  the transcript is blanked with the `loading transcript…` hint.
- `subagent_messages` raising `KeyError` (a delegation that vanished on
  resume) degrades to an empty thread, not a crash.

## Invariants

- The transcript is the inspected agent's **full context window** — every
  message its model sees, projected — not a curated log; only the DOM is
  bounded (the tail window) — enforced by `tests/unit/tui/chat/test_transcript.py`.
- No target- or model-derived string is ever parsed as console markup:
  tool titles and tooltips are Rich `Text`, headers and hints are
  `markup=False`, chip/nudge titles escape their interpolations — enforced
  by `tests/unit/tui/test_render.py` and `tests/unit/tui/chat/`.
- Untrusted spans keep the §6.8 red background (a Rich style on the text,
  not a CSS class the theme could restyle) and are shown verbatim — never
  parsed as markdown — enforced by `tests/unit/tui/test_render.py`.
- The edit path is fail-closed: a digest that does not round-trip into the
  complete argument object refuses `Edit`; invalid JSON never leaves the
  card; a decision for an unknown request is a stale-guard re-sync —
  enforced by `tests/unit/tui/chat/test_approval_card.py`.
- One decision in flight at a time (the busy guard); the decision is
  served off the message pump — enforced by `tests/unit/tui/chat/test_approval_card.py`.
- The composer in nudge mode can only target a running delegation (a
  finished one disables it); the draft survives switches and relayouts —
  enforced by `tests/unit/tui/chat/test_input.py`.
- A nudge is journaled before it is queued (the facade's ordering); the
  transcript shows it in both threads — the orchestrator notice row and
  the `[operator nudge]` row inside the subagent — enforced by
  `tests/unit/tui/chat/test_transcript.py` and
  `tests/integration/test_nudge_e2e.py`.
- The evidence viewer is read-only and renders control bytes as pictures;
  raw never means "unmasked secrets" on any other chat surface.

## Related Specs

- [README.md](README.md) — the console around the column: regimes, the
  session worker, the `SessionView` facade.
- [../nudges.md](../nudges.md) — the nudge delivery path
  (`NudgeInbox`, `NudgeMiddleware`) the composer feeds.
- [../guardrails/hitl.md](../guardrails/hitl.md) — the approval queue
  whose FIFO head the card shows.
- [../context-projection.md](../context-projection.md) — the §6.8
  sanitizer and the marker contract `tui/render.py` implements.
- [../../architecture/security-model.md](../../architecture/security-model.md) —
  the untrusted-content boundary the red spans enforce.
