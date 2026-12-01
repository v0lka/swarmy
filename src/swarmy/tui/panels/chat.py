"""Chat panel: the operator ↔ orchestrator dialog as the agent's context window (arch §10.1).

The transcript is the **full context window of the inspected agent**
(arch §10.2): the checkpointed thread read through ``SessionView``
(``thread_messages`` for the orchestrator, ``subagent_messages`` for a
delegation), cached in ``TuiState.thread`` and projected into
:class:`~swarmy.tui.chat.ChatEntry` rows by ``tui/chat/transcript.py`` —
operator messages, AI prose (markdown), tool calls with their results,
reasoning, nudges and system lines. Messages the operator sent but the next
step has not injected yet are appended from the feed, so nothing the operator
typed is ever missing from the screen.

Sending routes through the facade (``SessionView.send_operator_message`` →
platform ``OperatorMessage`` in the journal → runtime interactive contour).
Switching the inspection target to a subagent shows that delegation's
thread; §6.8 masking is applied at render time (``SessionView.display_parts``).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from rich.markup import escape
from textual.containers import Vertical

from swarmy.tui.chat import (
    ApprovalCard,
    ChatEntry,
    ChatInput,
    ThreadProjector,
    Transcript,
    delegation_views,
    operator_texts,
)
from swarmy.tui.panels.approvals import APPROVAL_CARD_ID
from swarmy.tui.state import ORCHESTRATOR

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.text import Text
    from textual.app import ComposeResult

    from swarmy.tui.state import InputHistory, SessionView, TuiState

#: Shown while the inspected thread is being read (an agent switch).
_LOADING_HINT = "loading transcript…"

#: Shown for a subagent whose delegation has no checkpoint yet.
_NO_THREAD_HINT = "no delegation transcript yet"


class ChatPanel(Vertical):
    """Transcript (the inspected agent's context window) + the operator input.

    The inspection target is one chip of the agent strip (``tui/chat/agents.py``):
    the orchestrator thread or one delegation's thread, cycled with
    ``ctrl+t`` / ``ctrl+shift+t`` and picked by a chip click.
    """

    BORDER_TITLE = "Chat (ctrl+t: inspect subagent)"

    def __init__(
        self,
        widget_id: str,
        masker: Callable[[str], Text],
        *,
        history: InputHistory | None = None,
    ) -> None:
        """Start on the orchestrator transcript with an empty history.

        ``masker`` is the §6.8 display projection of the panel (kept for the
        single-line ``display`` contract; the transcript renders through
        ``SessionView.display_parts`` so markdown and red spans coexist).
        ``history`` is the composer's ↑/↓ history (``TuiState.input_history``;
        a standalone panel keeps its own).
        """
        super().__init__(id=widget_id)
        self.masker = masker
        self.target = "orchestrator"
        # The chip label shown in the border/headers (``crawler #2`` for a
        # delegation; the name itself for the orchestrator).
        self.target_label = "orchestrator"
        self._projector = ThreadProjector()
        self._history = history

    def compose(self) -> ComposeResult:
        """The transcript, the pinned approval card and the operator composer.

        The card is NOT docked: Textual stacks several widgets docked to the
        same edge on top of each other, so a second ``dock: bottom`` would
        cover the input. Left in the flow (``height: auto``) it lands right
        above the docked input and the transcript keeps the remaining rows.
        """
        yield Transcript(id="chat-log")
        yield ApprovalCard(APPROVAL_CARD_ID)
        yield ChatInput(history=self._history)

    @property
    def transcript(self) -> Transcript:
        """The transcript widget (the inspected agent's context window)."""
        return self.query_one("#chat-log", Transcript)

    @property
    def approval_card(self) -> ApprovalCard:
        """The pinned HITL decision card above the input (hidden on an empty queue)."""
        return self.query_one(f"#{APPROVAL_CARD_ID}", ApprovalCard)

    @property
    def log_widget(self) -> Transcript:
        """The transcript widget (legacy name of :attr:`transcript`)."""
        return self.transcript

    @property
    def input_widget(self) -> ChatInput:
        """The operator's composer (``tui/chat/input.py``)."""
        return self.query_one("#chat-input", ChatInput)

    def set_target(self, target: str, label: str = "") -> None:
        """Inspect one transcript source (``orchestrator`` or a subagent name).

        ``label`` is the chip label to display (``crawler #1``); it defaults
        to the target. Two delegations of one type share ``target`` and
        differ in ``label`` — the transcript is cleared either way.
        """
        self.target = target
        self.target_label = label or target
        self.border_title = f"Chat — inspecting: {escape(self.target_label)}"
        self.transcript.clear()

    def cycle_target(self, state: TuiState) -> str:
        """Switch inspection to the next chip (orchestrator → delegations)."""
        target = state.cycle_agent(1)
        chip = state.selected_chip()
        self.set_target(target, chip.label if chip is not None else "")
        return target

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Render the inspected agent's thread (masked) and the pinned HITL card."""
        # The composer follows the selected chip first: its mode (orchestrator
        # / nudge / finished delegation) must hold even while the thread is
        # still being read and the transcript is blank.
        self._sync_input(state)
        # The card follows the queue, not the inspected thread: it is synced
        # before the thread switch check so a hidden transcript never hides
        # a pending decision (and the card hides on an empty queue at once).
        self.approval_card.refresh_state(state, view)
        transcript = self.transcript
        transcript.agent = self.target_label
        if state.thread_agent != self.target:
            # The target changed and the worker has not re-read the thread
            # yet (≤ one poll tick): never show the previous agent's thread.
            transcript.empty_hint = _LOADING_HINT
            transcript.render_entries(())
            return
        labels, durations = delegation_views(state.threads, state.feed)
        entries = self._projector(
            state.thread,
            operator_feed=operator_texts(state.feed),
            system_errors=tuple(state.system_errors),
            task_labels=labels,
            task_durations=durations,
            now=time.monotonic(),
        )
        transcript.empty_hint = self._empty_hint()
        transcript.render_entries(entries, parts=view.display_parts)

    def _sync_input(self, state: TuiState) -> None:
        """Point the composer at the selected chip: the orchestrator, a running or a finished delegation.

        The orchestrator chip (or a selection that no longer names a chip —
        the resume fallback reconciles it) composes for the orchestrator; a
        delegation chip switches the field into nudge mode for exactly that
        delegation (its correlation id is what ``nudge_subagent`` addresses),
        disabled once the delegation finished. Idempotent per repaint.
        """
        chip = state.selected_chip()
        composer = self.input_widget
        if chip is None or chip.key == ORCHESTRATOR:
            composer.set_orchestrator()
        else:
            composer.set_nudge(chip.key, chip.label, finished=chip.status != "running")

    def _empty_hint(self) -> str:
        """The hint shown while the inspected thread is empty."""
        # The TUI deliberately seeds no first chat message (D15), so without
        # this line the panel looks idle and the goal is never typed.
        return (
            "Type your goal in the field below and press Enter to start the mission (keys 1-8 switch panels; ctrl+q quits)."
            if self.target == "orchestrator"
            else _NO_THREAD_HINT
        )

    def entries(self, state: TuiState, view: SessionView) -> list[ChatEntry]:
        """The projected entries of the current snapshot (what ``refresh_state`` renders)."""
        del view  # masking happens at render; the projection needs the raw cache
        labels, durations = delegation_views(state.threads, state.feed)
        return self._projector(
            state.thread,
            operator_feed=operator_texts(state.feed),
            system_errors=tuple(state.system_errors),
            task_labels=labels,
            task_durations=durations,
            now=time.monotonic(),
        )
