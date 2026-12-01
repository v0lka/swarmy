"""Progress & Plans panel: orchestrator todos + session statistics (T4.2.4).

Todos are the L0 state projection (``TuiState.absorb`` duck-types the step
result); the statistics reconcile memory + journal through the facade:
endpoints by research status, the explored-endpoints share as a progress
bar, findings by severity and the verified count, delegations, journal
events and the session uptime. Every number is derived from the snapshot
caches at render time — the panel keeps no counters of its own, so it cannot
drift from the rest of the console. When the orchestrator has not written
todos yet, the left column shows the **live delegation plan** from the
journal's ``TaskRequested``/``TaskCompleted`` pairs — the panel must never
look idle while the swarm works.

The module and the class carry the ``plan`` name; the DOM ids keep the
``plans`` spelling (``panel-plans`` is the tab id of arch §10.1 and
``#plans-todos``/``#plans-stats`` the two columns) so the tab strip, the
digit bindings and the stylesheet are untouched by the rename.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from rich.bar import Bar
from rich.markup import escape
from rich.table import Table as RichTable
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from swarmy.memory.models import FindingStatus, Severity
from swarmy.tui.state import hms_label
from swarmy.tui.theme import CRITICAL, GOOD, PANEL, WARNING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from textual.app import ComposeResult

    from swarmy.memory.models import Endpoint
    from swarmy.tui.state import DelegationItem, SessionView, TodoItem, TuiState

#: Research statuses that count as explored. The denominator of the share is
#: every endpoint in memory: out-of-scope records are listed in their own row
#: right above the bar (tools refuse to research them, arch §6.3), so the
#: operator can read why the bar stops short of full.
_EXPLORED_STATUSES: Final[frozenset[str]] = frozenset({"probed", "analyzed"})

#: Research statuses in progression order (the ``endpoints`` row).
_RESEARCH_ORDER: Final[tuple[str, ...]] = ("undiscovered", "probed", "analyzed")

#: Delegation statuses in the order the ``delegations`` row lists them.
_DELEGATION_ORDER: Final[tuple[str, ...]] = ("running", "completed", "failed")

#: Cells of the explored-endpoints bar: fixed so the table layout never moves
#: with the share, narrow enough for the right-hand column (arch §10.1).
BAR_WIDTH: Final[int] = 10

#: Status marks of the orchestrator todo list (L0 ``TodoListMiddleware``).
#: ``[x]`` is escaped: a bare ``[x]`` is a Rich markup tag and would vanish.
_STATUS_MARK: Final[dict[str, str]] = {
    "pending": "[dim][ ][/]",
    "in_progress": f"[{WARNING}][~][/]",
    "completed": f"[{GOOD}]\\[x][/]",
}

#: Marks of the live delegation rows (journal projection); a request without
#: a completion is running.
_DELEGATION_MARK: Final[dict[str, str]] = {
    "running": f"[{WARNING}]▶[/]",
    "completed": f"[{GOOD}]✓[/]",
    "failed": f"[{CRITICAL}]✗[/]",
}


def _joined_counts(counts: dict[str, int], order: tuple[str, ...]) -> str:
    """``key: n`` pairs of the non-zero counts in ``order`` (``—`` when empty)."""
    rendered = ", ".join(f"{key}: {counts[key]}" for key in order if counts.get(key))
    return rendered or "—"


def _explored(endpoints: Sequence[Endpoint]) -> tuple[int, int]:
    """``(explored, total)`` of the endpoint snapshot (``probed``/``analyzed``)."""
    explored = sum(1 for endpoint in endpoints if endpoint.research_status in _EXPLORED_STATUSES)
    return explored, len(endpoints)


def _share_label(explored: int, total: int) -> str:
    """``done/total (pct%)`` of the explored-endpoints share (``0/0 (0%)`` when empty)."""
    percent = round(100 * explored / total) if total else 0
    return f"{explored}/{total} ({percent}%)"


def _share_bar(explored: int, total: int) -> Bar:
    """The share as a fixed-width bar: theme-green fill on a panel-grey track.

    A share of zero still paints the track (``Bar`` renders a blank segment
    in its style), and an empty endpoint list yields an empty track of the
    same width — the bar never changes the table layout.
    """
    return Bar(max(total, 1), 0, explored, width=BAR_WIDTH, color=GOOD, bgcolor=PANEL)


class PlanPanel(Vertical):
    """Todos of the orchestrator on the left, session statistics on the right."""

    BORDER_TITLE = "Progress & Plans"

    def __init__(self, widget_id: str) -> None:
        """Bind the grid cell id (rendering reads the snapshot caches)."""
        super().__init__(id=widget_id)

    def compose(self) -> ComposeResult:
        """Two statics side by side: the todo column sized to its content (at
        most half the row), the statistics column taking the rest — the widths
        live in ``styles.tcss`` (``#plans-todos``/``#plans-stats``)."""
        with Horizontal(id="plans-row"):
            yield Static("no todos yet", id="plans-todos")
            yield Static("no data yet", id="plans-stats")

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Re-render the progress column and statistics from the snapshot caches.

        The uptime is the one figure ``TuiState`` does not cache: it is read
        through the facade from the same session clock the header shows.
        """
        todos = self.query_one("#plans-todos", Static)
        todos.update(self._progress_table(state))
        stats = self.query_one("#plans-stats", Static)
        stats.update(self._stats_table(state, view.uptime))

    @staticmethod
    def _progress_table(state: TuiState) -> RichTable:
        """Todos when the orchestrator wrote them; otherwise live delegations."""
        if state.todos:
            return PlanPanel._todos_table(state.todos)
        return PlanPanel._delegations_table(state.delegations())

    @staticmethod
    def _todos_table(todos: list[TodoItem]) -> RichTable:
        """The orchestrator todo list (L0 state projection) with status marks.

        ``todos`` is non-empty: :meth:`_progress_table` only gets here when
        the orchestrator wrote at least one todo.
        """
        table = RichTable(show_header=False, padding=(0, 1), title="todos")
        for todo in todos:
            table.add_row(_STATUS_MARK.get(todo.status, "[?]"), escape(todo.content))
        return table

    @staticmethod
    def _delegations_table(delegations: list[DelegationItem]) -> RichTable:
        """The live delegation plan (running/completed/failed) when no todos exist."""
        table = RichTable(show_header=False, padding=(0, 1), title="live delegations")
        if not delegations:
            table.add_row("[dim]no todos or delegations yet[/]")
            return table
        for item in delegations:
            table.add_row(
                _DELEGATION_MARK.get(item.status, _DELEGATION_MARK["running"]),
                escape(item.subagent),
                escape(item.status),
                item.correlation_id[:8],
            )
        return table

    @staticmethod
    def _stats_table(state: TuiState, uptime_s: float) -> RichTable:
        """Session statistics reconciled against the memory snapshots + journal."""
        table = RichTable(show_header=True, padding=(0, 1), title="session")
        table.add_column("metric")
        table.add_column("value", justify="right")

        by_status: dict[str, int] = {}
        for endpoint in state.endpoints:
            key = endpoint.research_status
            by_status[key] = by_status.get(key, 0) + 1
        table.add_row("endpoints", _joined_counts(by_status, _RESEARCH_ORDER))
        table.add_row(
            "endpoints out of scope", str(sum(1 for e in state.endpoints if e.out_of_scope))
        )

        explored, total = _explored(state.endpoints)
        # The share is the cell's second line on purpose: Rich wraps the metric
        # column on narrow terminals, and a line of its own never splits
        # ``done/total`` from the percent.
        table.add_row(
            f"endpoints explored\n{_share_label(explored, total)}", _share_bar(explored, total)
        )

        by_severity: dict[str, int] = {}
        verified = 0
        for finding in state.findings:
            key = finding.severity.value
            by_severity[key] = by_severity.get(key, 0) + 1
            if finding.status == FindingStatus.VERIFIED:
                verified += 1
        table.add_row(
            "findings", _joined_counts(by_severity, tuple(severity.value for severity in Severity))
        )
        table.add_row("findings verified", str(verified))

        delegations = state.delegations()
        counts = {
            status: sum(1 for item in delegations if item.status == status)
            for status in _DELEGATION_ORDER
        }
        table.add_row(
            "delegations", ", ".join(f"{status}: {counts[status]}" for status in _DELEGATION_ORDER)
        )
        table.add_row("journal events (session)", str(state.event_count))
        table.add_row("uptime", hms_label(uptime_s))
        return table
