"""Session panel: the header/statistics projection of the open session (arch §10.2).

A pure projection of the facade's :class:`~swarmy.tui.state.SessionSummary`
(``SessionView.session_summary()``): the target base URL, the scope entries,
the strictness profile and the autonomy mode, the configured model, the
loaded module roster (name + description), the session folder, the uptime and
the session-global limiter counters — one Rich table, a row per field, a row
per scope entry and a row per module. The one figure the summary does not
carry is the journal event counter: it lives in ``TuiState`` (the number the
Plans panel shows too), so ``refresh_state`` takes it from the snapshot cache
next to the summary.

Nothing is read from the session directly and nothing is written back.
Module names and descriptions are module-author text — data, never
instructions (F-9): they go through the §6.8 display renderer like every
other module-authored string of the console. Every other cell is
markup-escaped, so a bracket in a URL or a path can never open a Rich tag.
No secret reaches the panel because the summary has none: ``secrets.yaml``
is not projected into it.

Repainting on change only: the panel keeps the key of the summary it last
rendered (the uptime at second resolution — the resolution it displays) and
rebuilds the table only when a displayed value changed. Whether the panel is
rendered at all is the dirty-tab model's decision (``TabState.stale`` in
``tui/state.py``, driven by ``app.refresh_panels``): a hidden tab is painted
exactly once on activation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.markup import escape
from rich.table import Table as RichTable
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from swarmy.tui.state import hms_label

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from rich.text import Text
    from textual.app import ComposeResult

    from swarmy.tui.state import SessionSummary, SessionView, TuiState

#: The placeholder of an empty list (no scope entry, no module).
_EMPTY: str = "—"


class SessionPanel(Vertical):
    """The session summary: one read-only table of everything the facade projects."""

    BORDER_TITLE = "Session"

    def __init__(self, widget_id: str, masker: Callable[[str], Text]) -> None:
        """Bind the grid cell id and the §6.8 display renderer.

        ``masker`` projects the module names and descriptions (module-author
        text): secrets never reach the screen and §6.8 markers are painted as
        a red background instead of printed.
        """
        super().__init__(id=widget_id)
        self.masker = masker
        self._key: tuple[object, ...] | None = None  # the summary last rendered

    def compose(self) -> ComposeResult:
        """One scrolling table: a long scope list or roster must not push rows off."""
        with VerticalScroll(id="session-scroll"):
            yield Static("no session data yet", id="session-summary", markup=False)

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Re-render the table when a displayed value of the summary changed.

        The summary comes through the facade; the event counter is the one
        figure the facade does not project, so it is read from the snapshot
        cache (the same ``event_count`` the Plans panel shows). An unchanged
        summary (uptime included, at the second it displays) touches nothing.
        """
        summary = view.session_summary()
        key = self._render_key(summary, state.event_count)
        if key == self._key:
            return
        self._key = key
        self.query_one("#session-summary", Static).update(self._table(summary, state.event_count))

    @staticmethod
    def _render_key(summary: SessionSummary, event_count: int) -> tuple[object, ...]:
        """Everything the table displays, as one comparable tuple.

        The uptime is floored to the second: the table shows ``HH:MM:SS``,
        so a refresh within the same second changed nothing on screen.
        """
        return (
            summary.target,
            summary.scope,
            summary.profile,
            summary.mode,
            summary.model,
            summary.modules,
            tuple(summary.module_descriptions.items()),
            summary.session_dir,
            int(summary.uptime_s),
            event_count,
            summary.budget_used,
            summary.budget_total,
            summary.requests_in_flight,
        )

    def _table(self, summary: SessionSummary, event_count: int) -> RichTable:
        """The whole summary as one two-column table (field, value).

        Scope entries and modules are one row each: the first carries the
        field name, the rest an empty label, so a long list reads as one
        block. An empty list shows ``—`` rather than nothing.
        """
        table = RichTable(show_header=False, show_edge=False, padding=(0, 1))
        table.add_column("field")
        table.add_column("value")
        table.add_row("target", escape(summary.target))
        self._list_rows(table, "scope", [escape(entry) for entry in summary.scope])
        table.add_row("profile", escape(summary.profile))
        table.add_row("mode", escape(summary.mode))
        table.add_row("model", escape(summary.model))
        self._list_rows(
            table,
            "modules",
            [self._module_cell(name, summary.module_descriptions) for name in summary.modules],
        )
        table.add_row("session dir", escape(summary.session_dir))
        table.add_row("uptime", hms_label(summary.uptime_s))
        table.add_row("events", str(event_count))
        table.add_row("budget", f"{summary.budget_used} / {summary.budget_total} requests")
        table.add_row("in flight", str(summary.requests_in_flight))
        return table

    @staticmethod
    def _list_rows(table: RichTable, label: str, cells: list[str | Text]) -> None:
        """One row per cell under ``label`` (the first row only), ``—`` when empty.

        A long list reads as one block: the field name heads it, the
        following rows carry an empty label.
        """
        if not cells:
            table.add_row(label, _EMPTY)
            return
        for index, cell in enumerate(cells):
            table.add_row(label if index == 0 else "", cell)

    def _module_cell(self, name: str, descriptions: Mapping[str, str]) -> Text:
        """``name — description`` of one roster member, both through the display renderer.

        Module-author text is data (F-9): the §6.8 renderer masks it and
        paints its markers instead of printing them. A missing description
        leaves the bare name (no dangling separator).
        """
        cell = self.masker(name)
        description = descriptions.get(name, "")
        if description:
            cell.append(" — ")
            cell.append_text(self.masker(description))
        return cell
