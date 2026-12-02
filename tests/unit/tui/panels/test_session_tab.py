"""t647 — the Session tab: the facade's summary as one read-only table.

Two levels. The panel itself runs on a minimal Textual host fed a
``TuiState`` snapshot cache and a facade stub carrying a ``SessionSummary``:
every field on screen, module names and descriptions through the §6.8
display renderer, markup in operator fields escaped, the uptime at second
resolution and the change-only repaint. The tab-level behaviour runs on the
REAL console through the Textual harness: the strip carries the tab last
with the label "Session", digit ``8`` and ``ctrl+right`` open it, the help
modal names it, the footers say ``1-8`` and a configured operator secret
never reaches the panel.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from rich.console import Console
from rich.text import Text
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import make_session, static_text, status_text
from textual.app import App
from textual.widgets import ContentSwitcher, Static, Tab, Tabs

from swarmy.core.config import SecretsConfig
from swarmy.tui.app import SwarmyTui
from swarmy.tui.help import KEYS, TAB_LABELS, HelpModal, help_text, sections
from swarmy.tui.panels.session import SessionPanel
from swarmy.tui.state import RIGHT_TAB_IDS, TAB_IDS, SessionSummary, SessionView, TuiState

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rich.table import Table as RichTable
    from textual.app import ComposeResult

pytestmark = pytest.mark.unit

SESSION_TAB_ID = "panel-session"
SECRET_VALUE = "op-secret-123"
GENERALIST_DESCRIPTION = "Fallback for anything outside the specialists' scope."
FIXTURE_DESCRIPTION = "Fixture module."


def summary(**overrides: object) -> SessionSummary:
    """A full summary with two scope entries and two described modules."""
    return SessionSummary(
        target="http://127.0.0.1:9/",
        scope=("ip_subnet=127.0.0.1/32", "scheme=http"),
        profile="normal",
        mode="interactive",
        model="default",
        modules=("generalist", "probe_mod"),
        module_descriptions={
            "generalist": GENERALIST_DESCRIPTION,
            "probe_mod": FIXTURE_DESCRIPTION,
        },
        session_dir="/tmp/s",
        uptime_s=7.9,
        budget_used=3,
        budget_total=1000,
        requests_in_flight=1,
    ).model_copy(update=overrides)


class SummaryStub:
    """A facade stand-in: ``session_summary()`` answers the current payload."""

    def __init__(self, payload: SessionSummary) -> None:
        self.payload = payload
        self.calls = 0

    def session_summary(self) -> SessionSummary:
        self.calls += 1
        return self.payload


def make_view(payload: SessionSummary) -> tuple[SessionView, SummaryStub]:
    """A facade stub over ``payload`` (the panel reads nothing else from it)."""
    stub = SummaryStub(payload)
    return cast("SessionView", SimpleNamespace(session_summary=stub.session_summary)), stub


def make_state(event_count: int = 42) -> TuiState:
    """A snapshot cache carrying only the event counter the panel reads."""
    state = TuiState(cast("SessionView", object()))
    state.event_count = event_count
    return state


class RecordingRenderer:
    """The §6.8 display renderer stand-in: records every text it projects."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, text: str) -> Text:
        self.seen.append(text)
        return Text(f"<masked> {text}")


class PanelHost(App[None]):
    """A minimal host: the panel alone (no session, no strip)."""

    def __init__(self, render_text: Callable[[str], Text] | None = None) -> None:
        super().__init__()
        self.render_text = render_text or Text.from_markup

    def compose(self) -> ComposeResult:
        yield SessionPanel(SESSION_TAB_ID, self.render_text)


def renderable_text(renderable: object, width: int = 200) -> str:
    """Render one rich renderable to plain text (the widget scan surface)."""
    console = Console(width=width, file=io.StringIO(), legacy_windows=False)
    console.print(renderable)  # type: ignore[arg-type]
    return str(console.file.getvalue())


def panel_text(app: App[None]) -> str:
    """The rendered summary table of the panel."""
    return static_text(app.query_one("#session-summary", Static))


def panel_table(app: App[None]) -> RichTable:
    """The Rich table the Static currently holds."""
    visual = app.query_one("#session-summary", Static).render()
    return cast("RichTable", getattr(visual, "_renderable", visual))


def _focused_id(app: SwarmyTui) -> str | None:
    focused = app.focused
    return (focused.id or type(focused).__name__) if focused is not None else None


def _tabs(app: SwarmyTui) -> list[str]:
    """The tab ids of the strip, in order."""
    return [tab.id or "" for tab in app.query_one("#tabs", Tabs).query(Tab)]


# ---------------------------------------------------------------------------
# The registry: the strip's last tab, its label, its help section
# ---------------------------------------------------------------------------


def test_session_is_the_last_tab_of_the_strip_with_its_label() -> None:
    """AC: the eighth tab of ``TAB_IDS`` (last of the right-hand strip)."""
    assert len(TAB_IDS) == 8
    assert TAB_IDS[-1] == SESSION_TAB_ID
    assert RIGHT_TAB_IDS[-1] == SESSION_TAB_ID
    assert TAB_LABELS[SESSION_TAB_ID] == "Session"


def test_session_section_is_read_only_and_the_global_keys_say_1_to_8() -> None:
    """The help registry: a ``—`` section of its own, ``1 … 8`` in the global one."""
    rows = KEYS[SESSION_TAB_ID]
    assert [key for key, _action in rows] == ["—"]
    assert "read-only" in rows[0][1]
    assert [title for title, _rows in sections(SESSION_TAB_ID)] == [
        "global",
        "chat",
        "tabs",
        "Session — active tab",
    ]
    plain = help_text(SESSION_TAB_ID).plain
    assert "Session — active tab" in plain
    assert "1 … 8" in plain
    assert "no keys of its own" in plain


def test_digit_8_is_bound_to_the_session_tab() -> None:
    """``8`` is the eighth global digit binding; its action names the tab."""
    binding = next(binding for binding in SwarmyTui.BINDINGS if binding.key == "8")
    assert binding.action == "panel(8)"


# ---------------------------------------------------------------------------
# The panel on a minimal host: every field, masking, escaping, change-only
# ---------------------------------------------------------------------------


async def test_panel_renders_every_summary_field() -> None:
    """AC: all fields of the summary on screen (scope and roster one row each)."""
    view, stub = make_view(summary())
    host = PanelHost()
    async with host.run_test(size=(120, 40)) as pilot:
        panel = host.query_one(SessionPanel)
        panel.refresh_state(make_state(42), view)
        await pilot.pause()
        text = panel_text(host)
        for expected in (
            "target",
            "http://127.0.0.1:9/",
            "scope",
            "ip_subnet=127.0.0.1/32",
            "scheme=http",
            "profile",
            "normal",
            "mode",
            "interactive",
            "model",
            "default",
            "modules",
            "generalist",
            GENERALIST_DESCRIPTION,
            "probe_mod",
            FIXTURE_DESCRIPTION,
            "session dir",
            "/tmp/s",
            "uptime",
            "00:00:07",  # 7.9 s, floored to the second the table displays
            "events",
            "42",
            "budget",
            "3 / 1000 requests",
            "in flight",
            "1",
        ):
            assert expected in text, expected
        # one row per field, per scope entry and per module: 13 rows
        assert panel_table(host).row_count == 13
        assert stub.calls == 1  # the summary is read once per refresh
        assert "no session data yet" not in text


async def test_module_names_and_descriptions_go_through_the_display_renderer() -> None:
    """AC: module-author text is projected (masked) — names and descriptions alike."""
    renderer = RecordingRenderer()
    view, _stub = make_view(summary())
    host = PanelHost(renderer)
    async with host.run_test(size=(120, 40)):
        host.query_one(SessionPanel).refresh_state(make_state(0), view)
        assert renderer.seen == [
            "generalist",
            GENERALIST_DESCRIPTION,
            "probe_mod",
            FIXTURE_DESCRIPTION,
        ]
        text = panel_text(host)
        assert "<masked> generalist" in text
        assert "<masked> " + FIXTURE_DESCRIPTION in text


async def test_markup_is_never_parsed_in_any_cell() -> None:
    """F-15 pin: a bracket in a module description or the target renders literally."""
    poisoned = summary(
        target="http://x.test/[bold]target[/]",
        modules=("probe_mod",),
        module_descriptions={"probe_mod": "[bold]evil[/] description"},
    )
    view, _stub = make_view(poisoned)
    host = PanelHost(Text)  # a literal renderer (what the facade's display yields)
    async with host.run_test(size=(120, 40)):
        host.query_one(SessionPanel).refresh_state(make_state(0), view)
        text = panel_text(host)
        assert "[bold]target[/]" in text
        assert "[bold]evil[/] description" in text


async def test_empty_scope_and_roster_show_a_dash() -> None:
    """An empty scope or roster is an explicit ``—`` row, never a blank."""
    view, _stub = make_view(summary(scope=(), modules=(), module_descriptions={}))
    host = PanelHost()
    async with host.run_test(size=(120, 40)):
        host.query_one(SessionPanel).refresh_state(make_state(0), view)
        table = panel_table(host)
        labels = [str(cell) for cell in table.columns[0].cells]
        assert labels.count("scope") == 1
        assert labels.count("modules") == 1
        assert table.row_count == 11  # 13 minus one scope entry and one module
        text = panel_text(host)
        assert text.count("—") == 2


async def test_a_module_without_a_description_shows_its_name_alone() -> None:
    """A missing description leaves the bare name (no dangling separator)."""
    view, _stub = make_view(summary(module_descriptions={}))
    host = PanelHost()
    async with host.run_test(size=(120, 40)):
        host.query_one(SessionPanel).refresh_state(make_state(0), view)
        text = panel_text(host)
        assert "generalist" in text
        assert "probe_mod" in text
        assert " — " not in text


async def test_unchanged_summary_does_not_rebuild_the_table() -> None:
    """AC: refresh only on change — same second, same numbers: nothing repaints."""
    payload = summary(uptime_s=7.9)
    view, stub = make_view(payload)
    state = make_state(42)
    host = PanelHost()
    async with host.run_test(size=(120, 40)):
        panel = host.query_one(SessionPanel)
        panel.refresh_state(state, view)
        widget = host.query_one("#session-summary", Static)
        updates = {"n": 0}
        original = widget.update

        def counting_update(content: object = "") -> None:
            updates["n"] += 1
            original(content)  # type: ignore[arg-type]

        widget.update = counting_update  # type: ignore[method-assign]
        # the same summary again: the facade is asked, the table is not rebuilt
        panel.refresh_state(state, view)
        assert updates["n"] == 0
        # a refresh within the same displayed second changes nothing on screen
        stub.payload = payload.model_copy(update={"uptime_s": 7.2})
        panel.refresh_state(state, view)
        assert updates["n"] == 0
        # the next second, a new event, a spent budget: each repaints once
        stub.payload = payload.model_copy(update={"uptime_s": 8.0})
        panel.refresh_state(state, view)
        assert updates["n"] == 1
        panel.refresh_state(make_state(43), view)
        assert updates["n"] == 2
        stub.payload = payload.model_copy(update={"uptime_s": 8.0, "budget_used": 4})
        panel.refresh_state(make_state(43), view)
        assert updates["n"] == 3
        assert stub.calls == 6  # the facade is consulted on every refresh, cheaply


# ---------------------------------------------------------------------------
# The tab on the real console: digit 8, ctrl+right, the facade, the help, secrets
# ---------------------------------------------------------------------------


async def test_facade_summary_carries_the_descriptions_of_every_module(tmp_path: Path) -> None:
    """AC: ``session_summary()`` names the roster and describes each of its members."""
    session = await make_session(tmp_path)
    try:
        summary_ = SessionView(session).session_summary()
        assert summary_.modules  # the shipped modules + the fixture + the generalist
        assert set(summary_.module_descriptions) == set(summary_.modules)
        assert summary_.module_descriptions["probe_mod"] == "Fixture module for the harness."
        assert summary_.module_descriptions["generalist"]
        assert summary_.module_descriptions["crawler"]
        assert summary_.target == "http://127.0.0.1:9/"
        assert summary_.scope == ("ip_subnet=127.0.0.1/32", "scheme=http")
        assert (summary_.profile, summary_.mode, summary_.model) == (
            "normal",
            "interactive",
            "default",
        )
        assert summary_.session_dir == str(session.session_dir)
        assert summary_.budget_total > 0
        assert summary_.requests_in_flight == 0
    finally:
        await session.close()


async def test_digit_8_opens_the_session_tab_in_the_wide_layout(tmp_path: Path) -> None:
    """AC: ``8`` shows the Session tab in the right block; the strip names it last."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await wait_until(
                pilot, lambda: app.state.layout_mode == "wide", what="the wide layout applied"
            )
            assert app.state.layout_mode == "wide"
            assert _tabs(app)[-1] == SESSION_TAB_ID
            assert [tab.label_text for tab in app.query_one("#tabs", Tabs).query(Tab)][
                -1
            ] == "Session"
            await pilot.press("8")
            await pilot.pause()
            assert app.state.right_tab == SESSION_TAB_ID
            assert app.query_one("#tabs", Tabs).active == SESSION_TAB_ID
            assert app.query_one("#switcher", ContentSwitcher).current == SESSION_TAB_ID
            assert app._is_shown(app.query_one("#panel-session"))
            text = panel_text(app)
            for expected in (
                "http://127.0.0.1:9/",
                "ip_subnet=127.0.0.1/32",
                "scheme=http",
                "normal",
                "interactive",
                "default",
                "probe_mod",
                "Fixture module for the harness.",
                "generalist",
                "crawler",
                str(session.session_dir),
                "uptime",
                "events",
                "budget",
            ):
                assert expected in text, expected
            # the tab has no focus target of its own: the typing focus stays put
            assert _focused_id(app) == "chat-log"
            assert "1-8 tabs" in static_text(app.query_one("#footer"))
            assert "keys 1-8" in status_text(app)
    finally:
        await session.close()


async def test_digit_8_opens_the_session_tab_in_the_stacked_layout(tmp_path: Path) -> None:
    """AC: stacked: ``8`` swaps the chat column for the right block showing the tab."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:
            await wait_until(
                pilot, lambda: app.state.layout_mode == "narrow", what="the stacked layout applied"
            )
            assert app.state.layout_mode == "narrow"
            assert _tabs(app) == list(TAB_IDS)
            await pilot.press("8")
            await pilot.pause()
            assert app.state.active_tab == SESSION_TAB_ID
            assert app.query_one("#tabs", Tabs).active == SESSION_TAB_ID
            assert app.query_one("#switcher", ContentSwitcher).current == SESSION_TAB_ID
            assert not app._is_shown(app.query_one("#chat-column"))
            assert app._is_shown(app.query_one("#right-block"))
            assert app._is_shown(app.query_one("#panel-session"))
            # the hidden transcript's focus moves to the strip (no panel target)
            assert _focused_id(app) == "tabs"
            assert "1-8 tabs" in static_text(app.query_one("#footer"))
    finally:
        await session.close()


async def test_ctrl_right_reaches_the_session_tab_and_wraps_past_it(tmp_path: Path) -> None:
    """AC: ``ctrl+right`` from Approvals opens Session; from Session it wraps to Activity."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("7")
            await pilot.pause()
            assert app.state.right_tab == "panel-approvals"
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert app.state.right_tab == SESSION_TAB_ID
            assert app.query_one("#switcher", ContentSwitcher).current == SESSION_TAB_ID
            await pilot.press("ctrl+right")
            await pilot.pause()
            assert app.state.right_tab == "panel-activity"
            await pilot.press("ctrl+left")
            await pilot.pause()
            assert app.state.right_tab == SESSION_TAB_ID
    finally:
        await session.close()


async def test_help_modal_names_the_session_tab_as_active(tmp_path: Path) -> None:
    """AC: ``f1`` over the Session tab shows its read-only section and ``1 … 8``."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("8")
            await pilot.pause()
            await pilot.press("f1")
            await pilot.pause()
            modal = app.screen_stack[-1]
            assert isinstance(modal, HelpModal)
            body = static_text(modal.query_one("#help-body", Static))
            assert "Session — active tab" in body
            assert "no keys of its own" in body
            assert "1 … 8" in body
            assert "Approvals — active tab" not in body
    finally:
        await session.close()


async def test_a_configured_secret_never_reaches_the_session_tab(tmp_path: Path) -> None:
    """AC: no secrets — ``secrets.yaml`` values are not part of the summary projection."""
    session = await make_session(
        tmp_path, secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE})
    )
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("8")
            await pilot.pause()
            assert SECRET_VALUE not in panel_text(app)
            assert SECRET_VALUE not in app.view.session_summary().model_dump_json()
    finally:
        await session.close()
