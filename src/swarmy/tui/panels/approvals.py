"""Approvals tab: the visible FIFO of pending HITL requests (arch §10.3, t46).

Decisions are given in **Chat** — the pinned approval card above the input
holds the head of the queue with ``approve`` / ``reject`` / ``edit`` (t634).
This tab is the operator's overview: every pending request in FIFO order
with its gate origin, the active rule/profile and the sanitized arguments,
the queue count as a badge on the tab label, and a hint pointing at Chat.

``enter`` on a row posts :class:`ApprovalCardRequested`; the app shows the
Chat tab (the stacked layout activates it — the card lives in the chat
column) and lands the focus on the pinned card (:data:`APPROVAL_CARD_ID`).
Nothing here opens a modal: the tab is read-only, the decision is a chat
action.

The table is rebuilt only when the queue snapshot changed (``ApprovalItem``
is a frozen model, so the tuples compare by value) and the cursor follows
its row key across a rebuild, so the swarm's ~10 Hz refreshes never pull
the operator's selection back to the top while they read the queue.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from rich.markup import escape
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import DataTable, Static

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.text import Text
    from textual.app import ComposeResult

    from swarmy.tui.state import ApprovalItem, SessionView, TuiState

#: The DOM id of this panel — the same string is its tab id (``TAB_IDS``).
APPROVALS_TAB_ID: Final[str] = "panel-approvals"

#: The Approvals tab label without the count badge.
APPROVALS_TAB_LABEL: Final[str] = "Approvals"

#: The DOM id of the pinned decision card in the chat column (t634). The
#: contract between the two tabs: ``enter`` here lands the focus on it.
APPROVAL_CARD_ID: Final[str] = "approval-card"

#: The hint under the table: the decision is a chat action, not a modal.
APPROVAL_HINT: Final[str] = (
    "decision — in Chat: enter shows the pinned card (approve / reject / edit)"
)

_COLUMNS: Final[tuple[str, ...]] = (
    "request",
    "tool",
    "origin",
    "rule/profile",
    "args (sanitized)",
)


def approval_tab_label(count: int) -> str:
    """The Approvals tab label with the pending count as a badge.

    An empty queue keeps the plain label — a ``0`` badge would be noise on
    every idle session; a non-empty one reads ``Approvals (N)`` with the
    count in bold so the operator spots a waiting request from the strip.
    """
    if count <= 0:
        return APPROVALS_TAB_LABEL
    return f"{APPROVALS_TAB_LABEL} [bold]({count})[/]"


def approval_border_title(count: int) -> str:
    """The panel's border title: the queue size and where the decision lives."""
    if count == 0:
        return "HITL Approvals — FIFO empty (decision: in Chat)"
    return f"HITL Approvals — {count} pending (enter: the pinned card in Chat)"


class ApprovalCardRequested(Message):
    """A row asked the app to show and focus the pinned card (``enter``)."""

    def __init__(self, request_id: str) -> None:
        """Carry the request id of the selected FIFO row up to the app."""
        super().__init__()
        self.request_id = request_id


class ApprovalsPanel(Vertical):
    """The FIFO table of pending approval requests plus the Chat hint."""

    BORDER_TITLE = approval_border_title(0)

    def __init__(self, widget_id: str, render_text: Callable[[str], Text]) -> None:
        """Bind the grid cell id and the §6.8 display renderer (args masking)."""
        super().__init__(id=widget_id)
        self.render_text = render_text
        #: The queue snapshot the table was last built from.
        self._rendered: tuple[ApprovalItem, ...] | None = None

    def compose(self) -> ComposeResult:
        """The FIFO table over the hint line."""
        yield DataTable(id="approval-table", cursor_type="row")
        yield Static(APPROVAL_HINT, id="approvals-hint", markup=False)

    def on_mount(self) -> None:
        """One-time column setup."""
        self.query_one("#approval-table", DataTable).add_columns(*_COLUMNS)

    # ---- interactions ----

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """``enter`` on a row: ask the app for the pinned card of that request."""
        if event.data_table.id == "approval-table" and event.row_key.value is not None:
            self.post_message(ApprovalCardRequested(event.row_key.value))

    # ---- rendering ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Re-render the FIFO from the snapshot cache (digests already sanitized).

        The rebuild is skipped while the queue is unchanged — the worker
        repaints every batch (Issue #33) and a ``clear`` + re-add would reset
        the cursor on every pass. The border title always follows the count.
        """
        del view  # the snapshot cache carries the approvals; facade unused here
        items = state.approvals
        if items != self._rendered:
            self._rendered = items
            self._render_rows(items)
        self.border_title = approval_border_title(len(items))

    def _render_rows(self, items: tuple[ApprovalItem, ...]) -> None:
        """Rebuild the rows, keeping the cursor on the same request (by key)."""
        table = self.query_one("#approval-table", DataTable)
        cursor_key: str | None = None
        if table.row_count:
            cursor_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        table.clear()
        for item in items:
            table.add_row(
                item.request_id,
                escape(item.tool),
                escape(item.origin),
                escape(item.rule_or_profile),
                self.render_text(item.args_digest),
                key=item.request_id,
            )
        if cursor_key is not None and cursor_key in table.rows:
            table.move_cursor(row=table.get_row_index(cursor_key), animate=False, scroll=False)

    @property
    def table(self) -> DataTable:
        """The FIFO table (the digit key and the focus cycle land here)."""
        return self.query_one("#approval-table", DataTable)

    @property
    def hint(self) -> Static:
        """The "decision — in Chat" hint line under the table."""
        return self.query_one("#approvals-hint", Static)
