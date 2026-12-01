"""The operator's composer: the multi-line input under the chat transcript (arch §10.1).

:class:`ChatInput` is a :class:`~textual.widgets.TextArea` a quarter of the
chat column high (``styles.tcss``). ``enter`` submits the draft: it leaves
the widget as a :class:`ChatInput.Submitted` message and the app routes it
through the facade (``SessionView.send_operator_message``); ``shift+enter``
and ``ctrl+j`` insert a newline; ``up`` / ``down`` on the first / last line
walk the history of the messages sent to the orchestrator
(:class:`~swarmy.tui.state.InputHistory`, owned by ``TuiState`` so it
survives relayouts), while in the middle of the text they move the cursor;
``escape`` releases the focus.

Nudge mode (arch §9.4): with a delegation chip selected
(``tui/chat/agents.py``) the field is framed in the warning colour and
titled ``nudge ▸ crawler #1 · …``; ``enter`` then carries the delegation on
the message (the app calls ``SessionView.nudge_subagent``) instead of
addressing the orchestrator, ``escape`` returns to the orchestrator first,
and a finished delegation disables the field with a hint — a nudge only
reaches a running delegation. The widget never calls the facade itself: it
posts messages and the app owns ``view`` and the Issue #28 system error line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from rich.markup import escape
from textual.message import Message
from textual.widgets import TextArea

from swarmy.tui.chat.agents import AgentSelected
from swarmy.tui.state import ORCHESTRATOR, InputHistory

if TYPE_CHECKING:
    from textual import events

#: The composer's DOM id — the app's focus target for the Chat tab.
CHAT_INPUT_ID: Final[str] = "chat-input"

#: The placeholder while composing for the orchestrator.
ORCHESTRATOR_PLACEHOLDER: Final[str] = (
    "Message the orchestrator… (enter: send · shift+enter: newline · ↑/↓: history · esc: leave)"
)

#: Keys that submit the draft (``ctrl+m`` is ``enter``'s terminal alias).
_SEND_KEYS: Final[frozenset[str]] = frozenset({"enter", "ctrl+m"})

#: Keys that insert a newline instead of submitting.
_NEWLINE_KEYS: Final[frozenset[str]] = frozenset({"shift+enter", "ctrl+j"})


def nudge_title(label: str) -> str:
    """The border title of the composer in nudge mode (``nudge ▸ crawler #1 · …``).

    ``label`` carries the delegation's ``subagent_type`` — the orchestrator's
    own ``task()`` argument — so it is escaped: both the border title and the
    placeholder are rendered as console markup, and a ``[/]`` or ``[red]``
    in a hallucinated name would otherwise crash the console or restyle it.
    """
    return f"nudge ▸ {escape(label)} · delivered at the delegation's next step"


def nudge_placeholder(label: str) -> str:
    """The placeholder while composing a nudge for ``label`` (escaped, see ``nudge_title``)."""
    return f"Nudge {escape(label)} — enter sends · shift+enter breaks the line · esc: back to the orchestrator"


def finished_title(label: str) -> str:
    """The border title while a finished delegation is inspected (the field is disabled)."""
    return f"{escape(label)} · delegation finished — nudges are disabled"


def finished_placeholder(label: str) -> str:
    """The placeholder (hint) while a finished delegation is inspected."""
    return f"{escape(label)} has finished; a nudge cannot reach it (ctrl+t or the orchestrator chip: back to the chat)"


class ChatInput(TextArea):
    """The composer: a multi-line ``TextArea`` with send / newline / history keys.

    The draft survives agent switches and relayouts (the widget is never
    re-mounted, arch §10.1); switching between the orchestrator and a
    delegation changes only the frame/title/placeholder and where ``enter``
    sends the text.
    """

    class Submitted(Message):
        """``enter``: the draft leaves the composer (``delegation``: the nudge target)."""

        def __init__(self, chat_input: ChatInput, text: str, delegation: str) -> None:
            """Carry the stripped text and the target (``""``: the orchestrator)."""
            super().__init__()
            self.input = chat_input
            self.text = text
            self.delegation = delegation

    def __init__(self, history: InputHistory | None = None) -> None:
        """Start empty on the orchestrator, recording sends into ``history``.

        Without a history the widget keeps its own (a standalone panel); the
        app passes ``TuiState.input_history``. It is stored as
        ``message_history``: ``TextArea.history`` is its undo history.
        """
        super().__init__(id=CHAT_INPUT_ID, placeholder=ORCHESTRATOR_PLACEHOLDER)
        self.message_history = history if history is not None else InputHistory()
        # The nudge target: the delegation's correlation id (``""`` = the
        # orchestrator). ``finished`` marks a delegation that completed — the
        # field is then disabled (a nudge cannot reach it).
        self.delegation = ""
        self.delegation_label = ""
        self.finished = False

    # ---- the keys ----

    async def on_key(self, event: events.Key) -> None:
        """The composer's keys, consumed before ``TextArea``'s own bindings.

        ``enter`` submits; ``shift+enter`` / ``ctrl+j`` break the line; ``↑`` /
        ``↓`` on the first / last line walk the orchestrator history (in nudge
        mode there is none, so the keys stay the cursor's); ``escape`` leaves
        the field. Everything else is ``TextArea``'s (typing, selection,
        word moves). Both ``stop`` (no bubbling to the app's bindings) and
        ``prevent_default`` (no ``TextArea._on_key`` insert) are needed.
        """
        key = event.key
        if key in _SEND_KEYS:
            event.stop()
            event.prevent_default()
            self.submit()
        elif key in _NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.newline()
        elif key == "escape":
            event.stop()
            event.prevent_default()
            self.leave()
        elif key == "up" and not self.delegation and self.cursor_location[0] == 0:
            event.stop()
            event.prevent_default()
            self.recall(1)
        elif (
            key == "down"
            and not self.delegation
            and self.cursor_location[0] == self.document.line_count - 1
        ):
            event.stop()
            event.prevent_default()
            self.recall(-1)

    # ---- the actions ----

    def submit(self) -> None:
        """Send the draft: remember it (orchestrator only), clear the field, post ``Submitted``.

        An empty (or whitespace-only) draft is not sent. Nudges are not
        recorded: the history is the operator ↔ orchestrator dialog's.
        """
        text = self.text.strip()
        if not text:
            return
        if not self.delegation:
            self.message_history.add(text)
        self.clear()
        self.post_message(ChatInput.Submitted(self, text, self.delegation))

    def newline(self) -> None:
        """Insert a line break at the cursor (replacing the selection)."""
        start, end = self.selection
        self.replace("\n", start, end, maintain_selection_offset=False)

    def recall(self, step: int) -> None:
        """Walk the orchestrator history: ``step > 0`` older (``↑``), ``< 0`` newer (``↓``).

        The field shows the recalled entry with the cursor at its end; the
        draft it replaced comes back when the walk returns to the present.
        In nudge mode there is nothing to recall.
        """
        if self.delegation:
            return
        text = self.text
        history = self.message_history
        self._set_text(history.older(text) if step > 0 else history.newer(text))

    def leave(self) -> None:
        """``escape``: back to the orchestrator in nudge mode, otherwise release the focus."""
        if self.delegation:
            self.post_message(AgentSelected(ORCHESTRATOR, ""))
        else:
            self.blur()

    def _set_text(self, text: str) -> None:
        """Replace the whole draft (one undoable edit, cursor at the end)."""
        self.replace(text, (0, 0), self.document.end, maintain_selection_offset=False)

    # ---- the mode (set by the chat panel from the selected chip) ----

    @property
    def nudge_mode(self) -> bool:
        """Whether the composer addresses a delegation rather than the orchestrator."""
        return bool(self.delegation)

    def set_orchestrator(self) -> None:
        """Compose for the orchestrator: no frame, no title, the chat placeholder."""
        self.delegation = ""
        self.delegation_label = ""
        self.finished = False
        self.remove_class("-nudge", "-nudge-finished")
        self.border_title = ""
        self.placeholder = ORCHESTRATOR_PLACEHOLDER
        self.disabled = False

    def set_nudge(self, delegation: str, label: str, *, finished: bool) -> None:
        """Compose a nudge for ``delegation`` (``crawler #1``); ``finished`` disables the field.

        Idempotent: the chat panel calls it on every repaint, so unchanged
        reactives/classes cost nothing. A finished delegation is
        fail-closed — the field cannot submit, and the hint says why.
        """
        self.delegation = delegation
        self.delegation_label = label
        self.finished = finished
        self.set_class(True, "-nudge")
        self.set_class(finished, "-nudge-finished")
        if finished:
            self.border_title = finished_title(label)
            self.placeholder = finished_placeholder(label)
            self.disabled = True
        else:
            self.border_title = nudge_title(label)
            self.placeholder = nudge_placeholder(label)
            self.disabled = False


__all__ = [
    "CHAT_INPUT_ID",
    "ORCHESTRATOR_PLACEHOLDER",
    "ChatInput",
    "finished_placeholder",
    "finished_title",
    "nudge_placeholder",
    "nudge_title",
]
