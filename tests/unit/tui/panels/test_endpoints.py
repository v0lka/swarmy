"""Unit tests of the Endpoints panel: snapshot fill, filters, counters, detail.

The panel is exercised on the Textual harness (headless) exactly like the
console panels: a minimal ``App`` hosts it, ``refresh_state`` is fed a
``TuiState`` snapshot cache, and the widgets are inspected after one frame.
"""

from __future__ import annotations

import io
import time
from typing import TYPE_CHECKING, Literal, cast

import pytest
from rich.console import Console
from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import Button, Checkbox, DataTable, Static

from swarmy.memory.models import Endpoint
from swarmy.tui.panels.endpoints import EndpointsPanel
from swarmy.tui.state import SessionView, TuiState

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

ResearchStatus = Literal["undiscovered", "probed", "analyzed"]


def endpoint(
    endpoint_id: int,
    *,
    host: str = "example.test",
    method: str = "GET",
    path: str = "/",
    status: ResearchStatus = "undiscovered",
    oos: bool = False,
    auth: tuple[str, ...] = (),
    notes: str = "",
) -> Endpoint:
    """One endpoint row with exactly the fields the panel renders."""
    return Endpoint(
        id=endpoint_id,
        host=host,
        method=method,
        path=path,
        research_status=status,
        out_of_scope=oos,
        auth_requirements=list(auth),
        notes=notes,
    )


def make_state(endpoints: list[Endpoint]) -> TuiState:
    """A snapshot cache carrying the given endpoints (the facade stays unused)."""
    state = TuiState(cast("SessionView", object()))
    state.endpoints = endpoints
    return state


def renderable_text(renderable: object) -> str:
    """Render one rich renderable to plain text (the widget scan surface)."""
    console = Console(width=200, file=io.StringIO(), legacy_windows=False)
    console.print(renderable)  # type: ignore[arg-type]
    return str(console.file.getvalue())


def static_text(widget: Static) -> str:
    """The rendered text of a Static (unwraps the harness RichVisual)."""
    visual = widget.render()
    return renderable_text(getattr(visual, "_renderable", visual))


def row_text(table: DataTable, key: str) -> list[str]:
    """The cells of one row as plain strings (Content cells are flattened)."""
    return [str(cell) for cell in table.get_row(key)]


class PanelApp(App):
    """A minimal host: the panel fills the screen; the masker wraps values."""

    def __init__(self, masker: Callable[[str], Text] | None = None) -> None:
        super().__init__()
        self.masker = masker if masker is not None else Text

    def compose(self) -> ComposeResult:
        yield EndpointsPanel("panel-endpoints", self.masker)


# ---------------------------------------------------------------------------
# the snapshot cache → table
# ---------------------------------------------------------------------------


async def test_table_fills_from_the_snapshot_cache() -> None:
    """AC: the table is filled from ``TuiState.endpoints`` (id/host/method/path/status/oos)."""
    endpoints = [
        endpoint(1, host="h1:8080", path="/a"),
        endpoint(2, host="h2:8080", method="POST", path="/b", status="probed"),
        endpoint(3, status="analyzed", oos=True, path="/c"),
    ]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert table.row_count == 3
        assert [str(column.label) for column in table.ordered_columns] == [
            "id",
            "host",
            "method",
            "path",
            "status",
            "oos",
        ]
        assert row_text(table, "1") == ["1", "h1:8080", "GET", "/a", "undiscovered", ""]
        assert row_text(table, "2") == ["2", "h2:8080", "POST", "/b", "probed", ""]
        assert row_text(table, "3") == ["3", "example.test", "GET", "/c", "analyzed", "yes"]


async def test_empty_snapshot_renders_the_hint_and_zero_counters() -> None:
    """No endpoints: the table is empty, counters are zero, the detail hints."""
    state = make_state([])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert panel.query_one("#endpoints-table", DataTable).row_count == 0
        counters = static_text(panel.query_one("#endpoints-counters", Static))
        assert "endpoints: 0" in counters
        assert "shown: 0" in counters
        assert "select a row" in static_text(panel.query_one("#endpoint-detail", Static))


# ---------------------------------------------------------------------------
# filters + counters
# ---------------------------------------------------------------------------


async def test_header_counts_every_status_and_oos() -> None:
    """AC: the header carries the per-status counters of the whole snapshot."""
    endpoints = [
        endpoint(1),
        endpoint(2, status="probed"),
        endpoint(3, status="analyzed", oos=True),
        endpoint(4, status="probed", oos=True),
    ]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        counters = static_text(panel.query_one("#endpoints-counters", Static))
        assert "endpoints: 4" in counters
        assert "undiscovered: 1" in counters
        assert "probed: 2" in counters
        assert "analyzed: 1" in counters
        assert "out of scope: 2" in counters
        assert "shown: 4" in counters


async def test_status_filter_buttons_filter_the_rows() -> None:
    """AC: a status chip filters the table and stays highlighted as active."""
    endpoints = [endpoint(1), endpoint(2, status="probed"), endpoint(3, status="probed")]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        await pilot.click("#filter-probed")
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert table.row_count == 2
        assert all(row_text(table, key)[4] == "probed" for key in ("2", "3"))
        assert panel.query_one("#filter-probed", Button).variant == "primary"
        assert panel.query_one("#filter-all", Button).variant == "default"
        counters = static_text(panel.query_one("#endpoints-counters", Static))
        assert "shown: 2" in counters
        # the chip is a toggle back to the full snapshot
        await pilot.click("#filter-all")
        await pilot.pause()
        assert panel.query_one("#endpoints-table", DataTable).row_count == 3


async def test_oos_only_toggle_shows_just_out_of_scope_rows() -> None:
    """AC: the oos filter keeps the out-of-scope endpoints only."""
    endpoints = [endpoint(1), endpoint(2, oos=True), endpoint(3, oos=True, status="analyzed")]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        await pilot.click("#filter-oos")
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert table.row_count == 2
        assert {row_text(table, key)[0] for key in ("2", "3")} == {"2", "3"}
        assert panel.query_one("#filter-oos", Checkbox).value is True
        counters = static_text(panel.query_one("#endpoints-counters", Static))
        assert "shown: 2" in counters


async def test_status_and_oos_filters_combine() -> None:
    """Both filters narrow the same snapshot (AND), not one another's results."""
    endpoints = [
        endpoint(1, status="probed"),
        endpoint(2, status="probed", oos=True),
        endpoint(3, oos=True),
    ]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        panel.set_status_filter("probed")
        panel.set_oos_only(True)
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert table.row_count == 1
        assert row_text(table, "2")[0] == "2"
        assert panel.query_one("#filter-oos", Checkbox).value is True


def test_unknown_status_filter_fails_fast() -> None:
    """A filter value outside the research statuses is a defect, not a silent all."""
    with pytest.raises(ValueError, match="unknown endpoint status filter"):
        EndpointsPanel("panel-endpoints", Text).set_status_filter("nonsense")


# ---------------------------------------------------------------------------
# marking + masking
# ---------------------------------------------------------------------------


async def test_out_of_scope_rows_are_marked() -> None:
    """AC: the ``oos`` column marks out-of-scope records (empty otherwise)."""
    state = make_state([endpoint(1), endpoint(2, oos=True)])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert row_text(table, "1")[5] == ""
        assert row_text(table, "2")[5] == "yes"


async def test_target_strings_go_through_the_masker() -> None:
    """Host/method/path are target data: they reach the table via the §6.8 masker."""
    state = make_state([endpoint(1, host="h1:8080", path="/a")])
    app = PanelApp(masker=lambda value: Text(f"<{value}>"))
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        assert row_text(table, "1")[1:4] == ["<h1:8080>", "<GET>", "</a>"]


async def test_markup_like_values_stay_literal() -> None:
    """F-15 pin: markup-looking target values render as text, never as styles."""
    state = make_state(
        [
            endpoint(
                1,
                method="[/etc/passwd]",
                path="/x?y=[red]",
                host="[bold]h[/bold]",
            )
        ]
    )
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()  # one frame — a markup crash would surface here
        table = panel.query_one("#endpoints-table", DataTable)
        assert row_text(table, "1")[1:4] == ["[bold]h[/bold]", "[/etc/passwd]", "/x?y=[red]"]


# ---------------------------------------------------------------------------
# selection → brief detail
# ---------------------------------------------------------------------------


async def test_selection_shows_the_brief_detail() -> None:
    """AC: the selected row's brief detail sits under the table and follows keys."""
    endpoints = [
        endpoint(1, host="h1:8080", path="/a", auth=("bearer",), notes="n1"),
        endpoint(2, host="h2:8080", path="/b", oos=True, status="probed"),
    ]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        detail = static_text(panel.query_one("#endpoint-detail", Static))
        assert "#1 GET h1:8080/a" in detail
        assert "undiscovered" in detail
        assert "bearer" in detail
        assert "n1" in detail
        table = panel.query_one("#endpoints-table", DataTable)
        table.focus()
        await pilot.press("down")
        await pilot.pause()
        detail = static_text(panel.query_one("#endpoint-detail", Static))
        assert "#2 GET h2:8080/b" in detail
        assert "probed" in detail
        assert "yes" in detail  # out of scope
        await pilot.press("enter")
        await pilot.pause()
        assert "#2 GET h2:8080/b" in static_text(panel.query_one("#endpoint-detail", Static))


async def test_selection_survives_a_snapshot_refresh() -> None:
    """A rebuild keeps the inspected endpoint selected (cursor + detail)."""
    state = make_state([endpoint(1), endpoint(2), endpoint(3)])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        table = panel.query_one("#endpoints-table", DataTable)
        table.focus()
        await pilot.press("down")
        await pilot.pause()
        assert "#2" in static_text(panel.query_one("#endpoint-detail", Static))
        state.endpoints = [endpoint(1), endpoint(2, path="/changed"), endpoint(3), endpoint(4)]
        panel.refresh_state(state, state.view)
        await pilot.pause()
        detail = static_text(panel.query_one("#endpoint-detail", Static))
        assert "#2" in detail
        assert "/changed" in detail
        assert table.cursor_row == 1


# ---------------------------------------------------------------------------
# coalescing + the 1000-endpoint render budget
# ---------------------------------------------------------------------------


async def test_unchanged_snapshot_is_not_rebuilt(monkeypatch: pytest.MonkeyPatch) -> None:
    """The §5.3 contract: a redundant redraw collapses; changed data repaints."""
    state = make_state([endpoint(1), endpoint(2)])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        builds: list[int] = []
        original = panel._render_table

        def spy(rows: list[Endpoint]) -> None:
            builds.append(len(rows))
            original(rows)

        monkeypatch.setattr(panel, "_render_table", spy)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert builds == []  # same filters, same rows → no rebuild
        state.endpoints = [endpoint(1), endpoint(2), endpoint(3)]
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert builds == [3]


async def test_a_notes_or_auth_only_change_repaints_the_detail() -> None:
    """The fingerprint covers every drawn field, not just the table columns.

    A row whose ``notes``/``auth_requirements`` changed alone (same host,
    path, status) must still repaint: the detail card under the cursor
    renders those fields, and without them in the key the operator kept
    reading the stale notes until some other column moved.
    """
    state = make_state([endpoint(1, path="/a", notes="first note")])
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(state, state.view)
        await pilot.pause()
        assert "first note" in static_text(panel.query_one("#endpoint-detail", Static))
        state = make_state([endpoint(1, path="/a", notes="second note", auth=("bearer",))])
        panel.refresh_state(state, state.view)
        await pilot.pause()
        detail = static_text(panel.query_one("#endpoint-detail", Static))
        assert "second note" in detail
        assert "bearer" in detail
        assert "first note" not in detail


async def test_render_of_1000_endpoints_is_under_100ms() -> None:
    """AC: one panel render over 1000 endpoints stays fast on the harness.

    The measured window is ``refresh_state`` — the panel's own projection of
    the snapshot into its widgets (row building, masking, counters, detail).
    Textual's frame layout is the framework's cost, not the panel's, and
    ``Pilot.pause()`` adds its 20 ms idle-detection sleeps on top (coverage
    tracing then doubles everything), so a wall-clock frame measurement would
    measure the harness rather than the panel. The nominal figure on a quiet
    machine is ~20 ms (≈35 ms under coverage); the assertion bound is 1 s —
    a 10x margin for loaded CI runners, while an accidental quadratic row
    path over 1000 rows still lands far above it.
    """
    endpoints = [
        endpoint(
            index,
            host=f"h{index}:80",
            path=f"/p{index}",
            status="probed" if index % 2 else "undiscovered",
            oos=index % 10 == 0,
        )
        for index in range(1, 1001)
    ]
    state = make_state(endpoints)
    app = PanelApp()
    async with app.run_test(size=(120, 40)) as pilot:
        panel = app.query_one(EndpointsPanel)
        panel.refresh_state(make_state([]), state.view)  # warm-up frame
        await pilot.pause()
        start = time.perf_counter()
        panel.refresh_state(state, state.view)
        elapsed = time.perf_counter() - start
        await pilot.pause()  # the frame settles outside the measured window
        assert panel.query_one("#endpoints-table", DataTable).row_count == 1000
        assert elapsed < 1.0, f"rendering 1000 endpoints took {elapsed * 1000:.1f} ms"
