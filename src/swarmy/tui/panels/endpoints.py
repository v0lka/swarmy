"""Endpoints panel: the target's endpoint map with status/oos filters.

A pure projection of the ``TuiState`` snapshot cache (``state.endpoints``):
the panel never queries the facade, so a re-render costs no I/O and collapses
to a no-op when neither the filters nor the cached rows changed (the §5.3
coalescing contract — only redundant redraws are dropped). Target-derived
strings (host, method, path, auth, notes) pass through the §6.8 masker like
every other surface; the ``oos`` column marks out-of-scope records.

The header counters show the status distribution of the **whole** snapshot
(``undiscovered/probed/analyzed`` + out-of-scope), while the table shows the
filtered rows and ``shown:`` says how many. The selected row's brief detail
sits under the table and follows the cursor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from rich.table import Table as RichTable
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.widgets import Button, Checkbox, DataTable, Static

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.text import Text
    from textual.app import ComposeResult

    from swarmy.memory.models import Endpoint
    from swarmy.tui.state import SessionView, TuiState

#: The status chips of the filter strip: ``all`` plus every research status.
_STATUS_FILTERS: Final[tuple[tuple[str, str], ...]] = (
    ("all", "All"),
    ("undiscovered", "Undiscovered"),
    ("probed", "Probed"),
    ("analyzed", "Analyzed"),
)

#: The research statuses of ``Endpoint`` — the counter keys of the header.
_RESEARCH_STATUSES: Final[tuple[str, ...]] = ("undiscovered", "probed", "analyzed")

#: The filter value that disables status filtering.
_ALL: Final[str] = "all"

#: Table columns in order (roadmap: id, host, method, path, status, oos).
_COLUMNS: Final[tuple[str, ...]] = ("id", "host", "method", "path", "status", "oos")

#: The detail card before the operator selects a row.
_DETAIL_HINT: Final[str] = "select a row to see its detail"


class EndpointsPanel(Vertical):
    """The endpoint table with status/oos filters, counters and a detail card."""

    BORDER_TITLE = "Endpoints"

    #: Layout only — colors come from the shared theme; the panel stays a
    #: self-contained drop-in for the tab strip (arch §10.1).
    DEFAULT_CSS = """
    EndpointsPanel {
        height: 1fr;
    }
    #endpoints-counters {
        height: 1;
    }
    #endpoints-filters {
        height: auto;
    }
    #endpoints-table {
        height: 1fr;
    }
    #endpoint-detail {
        dock: bottom;
        height: auto;
        max-height: 8;
    }
    """

    def __init__(self, widget_id: str, masker: Callable[[str], Text]) -> None:
        """Bind the grid cell id and the §6.8 display renderer."""
        super().__init__(id=widget_id)
        self.masker = masker
        self.status_filter: str = _ALL
        self.oos_only: bool = False
        self.selected: Endpoint | None = None
        self._endpoints: list[Endpoint] = []
        self._rendered: tuple[object, ...] | None = None

    def compose(self) -> ComposeResult:
        """Counters, the filter strip, the table, and the detail card."""
        yield Static("", id="endpoints-counters", markup=False)
        with Horizontal(id="endpoints-filters"):
            for value, label in _STATUS_FILTERS:
                yield Button(label, id=f"filter-{value}", compact=True)
            yield Checkbox("out of scope only", id="filter-oos")
        yield DataTable(id="endpoints-table", cursor_type="row", zebra_stripes=True)
        yield Static(_DETAIL_HINT, id="endpoint-detail", markup=False)

    def on_mount(self) -> None:
        """One-time column setup."""
        self.query_one("#endpoints-table", DataTable).add_columns(*_COLUMNS)

    # ---- the snapshot cache ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Re-render from the snapshot cache; the facade stays unused."""
        del view  # snapshots only; the panel never queries the session
        self._endpoints = list(state.endpoints)
        self._repaint()

    # ---- filters ----

    def set_status_filter(self, status: str) -> None:
        """Apply a status filter (``all`` or a research status) and re-render."""
        if status != _ALL and status not in _RESEARCH_STATUSES:
            raise ValueError(f"unknown endpoint status filter: {status!r}")
        self.status_filter = status
        self._repaint()

    def set_oos_only(self, oos_only: bool) -> None:
        """Show only out-of-scope endpoints (``True``) or all of them."""
        self.oos_only = oos_only
        checkbox = self.query_one("#filter-oos", Checkbox)
        if checkbox.value != oos_only:
            checkbox.value = oos_only  # posts Changed — the handler re-renders
        self._repaint()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """A status chip: apply the filter and re-render from the cache."""
        button_id = event.button.id or ""
        if button_id.startswith("filter-") and button_id != "filter-oos":
            self.set_status_filter(button_id.removeprefix("filter-"))

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """The out-of-scope-only toggle."""
        if event.checkbox.id == "filter-oos":
            self.oos_only = event.value
            self._repaint()

    # ---- selection ----

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """The cursor moved: the detail follows the highlighted row."""
        if event.data_table.id == "endpoints-table":
            self._select_row_key(event.row_key.value)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Enter (or a click) on a row: the detail shows that endpoint."""
        if event.data_table.id == "endpoints-table":
            self._select_row_key(event.row_key.value)

    # ---- rendering ----

    def _filtered(self) -> list[Endpoint]:
        """The cached endpoints that pass the status and oos filters."""
        rows = self._endpoints
        if self.status_filter != _ALL:
            rows = [endpoint for endpoint in rows if endpoint.research_status == self.status_filter]
        if self.oos_only:
            rows = [endpoint for endpoint in rows if endpoint.out_of_scope]
        return rows

    def _fingerprint(self) -> tuple[object, ...]:
        """Everything a re-render depends on: the filters and the cached rows.

        Every field a repaint draws is part of the key — the table columns
        and the detail card's ``auth_requirements`` / ``notes``: a row whose
        notes changed alone must still repaint the detail under the cursor.
        """
        return (
            self.status_filter,
            self.oos_only,
            tuple(
                (
                    endpoint.id,
                    endpoint.host,
                    endpoint.method,
                    endpoint.path,
                    endpoint.research_status,
                    endpoint.out_of_scope,
                    tuple(endpoint.auth_requirements),
                    endpoint.notes,
                )
                for endpoint in self._endpoints
            ),
        )

    def _repaint(self) -> None:
        """Repaint when the filters or the cached snapshot changed (coalescing)."""
        fingerprint = self._fingerprint()
        if fingerprint == self._rendered:
            return
        self._rendered = fingerprint
        rows = self._filtered()
        self._render_filters()
        self._render_counters(rows)
        self._render_table(rows)
        self._sync_selection(rows)

    def _render_filters(self) -> None:
        """Highlight the active status chip."""
        for value, _label in _STATUS_FILTERS:
            button = self.query_one(f"#filter-{value}", Button)
            button.variant = "primary" if value == self.status_filter else "default"

    def _render_counters(self, rows: list[Endpoint]) -> None:
        """The status distribution of the whole snapshot plus the shown count."""
        counts = dict.fromkeys(_RESEARCH_STATUSES, 0)
        out_of_scope = 0
        for endpoint in self._endpoints:
            counts[endpoint.research_status] += 1
            out_of_scope += int(endpoint.out_of_scope)
        summary = " • ".join(f"{status}: {counts[status]}" for status in _RESEARCH_STATUSES)
        self.query_one("#endpoints-counters", Static).update(
            f"endpoints: {len(self._endpoints)} • {summary} • "
            f"out of scope: {out_of_scope} • shown: {len(rows)}"
        )

    def _render_table(self, rows: list[Endpoint]) -> None:
        """Fill the table (target data through the §6.8 masker, oos marked).

        Cells are ``Content`` on purpose: DataTable measures every cell of a
        new row on its idle pass, and ``Content`` measures ~3x faster than
        ``Text`` — that is what keeps a 1000-endpoint refresh inside the
        frame budget (and it never parses markup, so F-15 stays pinned).
        """
        table = self.query_one("#endpoints-table", DataTable)
        table.clear()
        console = self.app.console
        for endpoint in rows:
            table.add_row(
                Content(str(endpoint.id)),
                Content.from_rich_text(self.masker(endpoint.host), console=console),
                Content.from_rich_text(self.masker(endpoint.method), console=console),
                Content.from_rich_text(self.masker(endpoint.path), console=console),
                Content(endpoint.research_status),
                Content("yes" if endpoint.out_of_scope else ""),
                key=str(endpoint.id),
            )

    def _sync_selection(self, rows: list[Endpoint]) -> None:
        """Keep the selected row selected across a rebuild, else pick the first."""
        table = self.query_one("#endpoints-table", DataTable)
        if not rows:
            self.selected = None
            self._render_detail()
            return
        index = 0
        selected = self.selected
        if selected is not None:
            for candidate, endpoint in enumerate(rows):
                if endpoint.id == selected.id:
                    index = candidate
                    break
            else:
                self.selected = None
        if self.selected is None:
            self.selected = rows[index]
        if table.cursor_row != index:  # avoid a redundant scroll/layout pass
            table.move_cursor(row=index, animate=False)
        self._render_detail()

    def _select_row_key(self, row_key: str | None) -> None:
        """Select the endpoint behind one table row key (cursor or enter)."""
        if row_key is None:
            return
        try:
            endpoint_id = int(row_key)
        except ValueError:
            return
        for endpoint in self._endpoints:
            if endpoint.id == endpoint_id:
                self.selected = endpoint
                self._render_detail()
                return

    def _render_detail(self) -> None:
        """The brief detail card of the selected endpoint."""
        detail = self.query_one("#endpoint-detail", Static)
        endpoint = self.selected
        if endpoint is None:
            detail.update(_DETAIL_HINT)
            return
        table = RichTable(show_header=False, show_edge=False, padding=(0, 1))
        table.add_row(
            "[bold]endpoint[/]",
            self.masker(f"#{endpoint.id} {endpoint.method} {endpoint.host}{endpoint.path}"),
        )
        table.add_row("[bold]status[/]", endpoint.research_status)
        table.add_row("[bold]out of scope[/]", "yes" if endpoint.out_of_scope else "no")
        if endpoint.auth_requirements:
            table.add_row("[bold]auth[/]", self.masker(", ".join(endpoint.auth_requirements)))
        if endpoint.notes:
            table.add_row("[bold]notes[/]", self.masker(endpoint.notes))
        detail.update(table)
