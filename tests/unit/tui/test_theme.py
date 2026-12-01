"""Design tokens of the console: the netprobe palette as the ``swarmy-dark`` theme.

The palette constants are pinned to ``netprobe/src/tui/theme.rs`` so the
console and the dashboard stay one visual family; the severity map must
cover every :class:`~swarmy.memory.models.Severity`; the theme must register
and become ``App.theme`` of the real console and feed every ``$variable`` of
the shared stylesheet (borders, titles, focus); and the §6.8 red background of
untrusted markers must survive the theming.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from textual.app import App, ComposeResult
from textual.color import Color
from textual.containers import Horizontal, Vertical
from textual.css.stylesheet import Stylesheet
from textual.geometry import Region
from textual.widgets import Input, Static

import swarmy.tui
from swarmy.memory.models import Severity
from swarmy.tui.app import SwarmyTui
from swarmy.tui.render import UNTRUSTED_STYLE, render_untrusted
from swarmy.tui.theme import (
    BACKGROUND,
    BORDER,
    CRITICAL,
    CSS_VARIABLES,
    EXCELLENT,
    FOCUSED,
    GOOD,
    INFO_STYLE,
    MEDIUM,
    MUTED,
    PANEL,
    SEVERITY_COLORS,
    SURFACE,
    SWARMY_DARK,
    TEXT,
    THEME_NAME,
    TITLE,
    WARNING,
    register_swarmy_theme,
    severity_style,
)

if TYPE_CHECKING:
    from swarmy.core.session import Session

pytestmark = pytest.mark.unit

STYLES_TCSS = Path(swarmy.tui.__file__).with_name("styles.tcss")
"""The shared stylesheet, resolved the way ``CSS_PATH`` resolves it for SwarmyTui."""


def _console() -> SwarmyTui:
    """A console instance over a stand-in session.

    ``SwarmyTui.__init__`` only binds the facade — ``SessionView`` stores the
    reference and nothing reads it before ``run_test`` — so a stand-in is
    enough to inspect the theme and the stylesheet the class wires up.
    """
    return SwarmyTui(cast("Session", SimpleNamespace()))


def _parsed_stylesheet(app: App[None]) -> Stylesheet:
    """``app.css_path`` parsed against ``app``'s theme variables."""
    stylesheet = Stylesheet(variables=app.get_css_variables())
    for path in app.css_path:
        stylesheet.add_source(path.read_text(encoding="utf-8"), str(path))
    stylesheet.parse()
    return stylesheet


class _Shell(App[None]):
    """A minimal console shell: the real stylesheet and theme, no session.

    Two panels holding one focusable child each reproduce the situation the
    focus rule is written for: the focus sits on an inner widget, the panel
    around it must light up.
    """

    CSS_PATH = STYLES_TCSS

    def __init__(self) -> None:
        super().__init__()
        register_swarmy_theme(self)

    def compose(self) -> ComposeResult:
        with Horizontal(id="panels"):
            with Vertical(id="panel-a", classes="panel"):
                yield Input(id="input-a")
            with Vertical(id="panel-b", classes="panel"):
                yield Input(id="input-b")
        yield Static("", id="status-bar")


# ---------------------------------------------------------------------------
# Palette: the netprobe values
# ---------------------------------------------------------------------------


def test_palette_constants_match_netprobe_theme_rs() -> None:
    """border/title/focused/excellent/good/warning/critical = netprobe's Rgb values."""
    assert BORDER == "#646464"  # Theme.border = Rgb(100, 100, 100)
    assert TITLE == "#00aaff"  # Theme.title = Rgb(0, 170, 255)
    assert TEXT == "#ffffff"  # Theme.text = White
    assert EXCELLENT == "#00ff00"  # Theme.excellent = Rgb(0, 255, 0)
    assert GOOD == "#aaff00"  # Theme.good = Rgb(170, 255, 0)
    assert WARNING == "#ffaa00"  # Theme.warning = Rgb(255, 170, 0)
    assert CRITICAL == "#ff0000"  # Theme.critical = Rgb(255, 0, 0)
    assert FOCUSED == "#00ffff"  # Theme.focused_border = Rgb(0, 255, 255)
    # netprobe's `dimmed` is ratatui's Color::DarkGray (the X11 "dark gray",
    # which Textual spells `darkgray`).
    assert Color.parse(MUTED) == Color.parse("darkgray")
    assert BACKGROUND == "#262b36"


def test_theme_carries_the_palette_and_is_dark() -> None:
    """Every Theme field is the matching constant; surface/panel lighten the background."""
    theme = SWARMY_DARK
    assert theme.name == THEME_NAME == "swarmy-dark"
    assert theme.dark is True
    assert theme.primary == TITLE
    assert theme.accent == FOCUSED
    assert theme.foreground == TEXT
    assert theme.background == BACKGROUND
    assert theme.success == EXCELLENT
    assert theme.warning == WARNING
    assert theme.error == CRITICAL
    assert theme.variables is CSS_VARIABLES
    background, surface, panel = (Color.parse(c) for c in (BACKGROUND, SURFACE, PANEL))
    assert background.hsl.l < surface.hsl.l < panel.hsl.l


# ---------------------------------------------------------------------------
# Severity map
# ---------------------------------------------------------------------------


def test_severity_map_covers_every_severity() -> None:
    """All five Severity values map; the ladder is red → orange → yellow → yellow-green → green."""
    assert set(SEVERITY_COLORS) == set(Severity)
    assert SEVERITY_COLORS[Severity.CRITICAL] == CRITICAL == "#ff0000"
    assert SEVERITY_COLORS[Severity.HIGH] == WARNING == "#ffaa00"
    assert SEVERITY_COLORS[Severity.MEDIUM] == MEDIUM == "#ffff00"
    assert SEVERITY_COLORS[Severity.LOW] == GOOD == "#aaff00"
    assert SEVERITY_COLORS[Severity.INFO] == EXCELLENT == "#00ff00"


def test_info_severity_is_dimmed_green_the_others_plain() -> None:
    """``info`` is the green *dimmed*; every other severity is its plain color."""
    assert severity_style(Severity.INFO) == INFO_STYLE == f"dim {EXCELLENT}"
    for severity in Severity:
        if severity is not Severity.INFO:
            assert severity_style(severity) == SEVERITY_COLORS[severity]


def test_css_variables_expose_the_tokens() -> None:
    """The $variables of styles.tcss: the two pinned Textual defaults + every token."""
    assert CSS_VARIABLES["border"] == BORDER
    assert CSS_VARIABLES["text-muted"] == MUTED
    assert CSS_VARIABLES["title"] == TITLE
    assert CSS_VARIABLES["focused"] == FOCUSED
    assert CSS_VARIABLES["excellent"] == EXCELLENT
    assert CSS_VARIABLES["good"] == GOOD
    assert CSS_VARIABLES["medium"] == MEDIUM
    assert CSS_VARIABLES["critical"] == CRITICAL
    assert {key for key in CSS_VARIABLES if key.startswith("severity-")} == {
        f"severity-{severity.value}" for severity in Severity
    }
    assert CSS_VARIABLES["severity-info"] == EXCELLENT
    assert CSS_VARIABLES["severity-critical"] == CRITICAL


# ---------------------------------------------------------------------------
# Registration: App.theme of the real console
# ---------------------------------------------------------------------------


def test_register_swarmy_theme_registers_and_activates() -> None:
    """On a bare App the helper registers the theme, activates it and feeds the variables."""

    class Bare(App[None]):
        pass

    app = Bare()
    assert app.get_theme(THEME_NAME) is None  # not one of Textual's built-ins
    register_swarmy_theme(app)
    assert app.theme == THEME_NAME
    assert app.get_theme(THEME_NAME) is SWARMY_DARK
    assert app.current_theme is SWARMY_DARK
    variables = app.get_css_variables()
    assert variables["border"] == BORDER
    assert variables["text-muted"] == MUTED
    assert variables["severity-critical"] == CRITICAL
    # the Textual color system derives its own names from the same tokens
    assert Color.parse(variables["primary"]) == Color.parse(TITLE)
    assert Color.parse(variables["accent"]) == Color.parse(FOCUSED)
    assert Color.parse(variables["success"]) == Color.parse(EXCELLENT)
    assert Color.parse(variables["background"]) == Color.parse(BACKGROUND)


def test_console_applies_the_theme_and_the_shared_stylesheet() -> None:
    """SwarmyTui comes up on swarmy-dark with styles.tcss as its CSS_PATH."""
    app = _console()
    assert SwarmyTui.CSS_PATH == "styles.tcss"
    assert app.css_path == [STYLES_TCSS]
    assert STYLES_TCSS.is_file()
    assert app.theme == THEME_NAME
    assert app.current_theme is SWARMY_DARK


# ---------------------------------------------------------------------------
# The stylesheet: tokens only, consumed as $variables
# ---------------------------------------------------------------------------


def test_stylesheet_has_no_color_literals() -> None:
    """Every color in styles.tcss is a $variable — the tokens stay single-sourced."""
    css = STYLES_TCSS.read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\s*;", css)


def test_stylesheet_rules_resolve_to_the_palette() -> None:
    """Panel chrome, focus and status bar resolve to the theme's variables."""
    app = _console()
    rules = {
        (rule.selectors, frozenset(rule.pseudo_classes)): rule.styles
        for rule in _parsed_stylesheet(app).rules
    }
    chrome = rules[(".panel", frozenset())]
    assert chrome.border.top == ("round", Color.parse(BORDER))
    assert chrome.border_title_align == "left"
    assert chrome.border_title_color == Color.parse(TITLE)
    assert chrome.border_title_style == "bold"
    focused = next(
        rule.styles
        for rule in _parsed_stylesheet(app).rules
        if "focus-within" in rule.pseudo_classes and ".panel" in str(rule.selectors)
    )
    assert focused.border.top == ("round", Color.parse(FOCUSED))
    status = rules[("#status-bar", frozenset())]
    assert status.background == Color.parse(app.get_css_variables()["panel-lighten-1"])


async def test_stylesheet_paints_borders_titles_and_focus() -> None:
    """On a running app: gray rounded borders, the "ping ───" title, cyan on focus-within.

    The focus sits on the Input INSIDE panel-b (as it does in the console:
    RichLog/DataTable/Input inside a panel) — the panel around it lights up,
    its sibling does not, and the grid container itself gets no border.
    """
    app = _Shell()
    async with app.run_test(size=(60, 12)) as pilot:
        panel_a = app.query_one("#panel-a", Vertical)
        panel_b = app.query_one("#panel-b", Vertical)
        container = app.query_one("#panels", Horizontal)
        await pilot.pause()
        assert container.styles.border.top[0] == ""  # only the panels are framed
        # Textual's AUTO_FOCUS="*" lands on the first Input, so panel-a is lit
        # from the start (the console's chat log gets the same treatment).
        assert app.focused is app.query_one("#input-a", Input)
        assert panel_a.styles.border.top == ("round", Color.parse(FOCUSED))
        assert panel_b.styles.border.top == ("round", Color.parse(BORDER))
        panel_a.border_title = "ping"
        await pilot.pause()
        assert panel_a.styles.border_title_color == Color.parse(TITLE)
        assert panel_a.styles.border_title_style.bold is True
        assert panel_a.styles.border_title_align == "left"
        top = panel_a.render_lines(Region(0, 0, panel_a.size.width, panel_a.size.height))[0]
        assert top.text.startswith("╭─ ping ─")  # the netprobe title manner
        app.query_one("#input-b", Input).focus()
        await pilot.pause()
        assert app.focused is app.query_one("#input-b", Input)
        assert panel_b.styles.border.top == ("round", Color.parse(FOCUSED))
        assert panel_a.styles.border.top == ("round", Color.parse(BORDER))  # and back to gray
        assert app.query_one("#status-bar", Static).styles.background == Color.parse(
            app.get_css_variables()["panel-lighten-1"]
        )


# ---------------------------------------------------------------------------
# §6.8: untrusted markers keep their red background
# ---------------------------------------------------------------------------


def test_untrusted_markers_keep_their_red_background() -> None:
    """§6.8 is not a theme token: target-derived spans stay red on the console theme."""
    assert UNTRUSTED_STYLE == "on dark_red"
    rendered = render_untrusted("safe<B>target</B>", "<B>", "</B>")
    assert rendered.plain == "safetarget"  # the markers themselves never print
    assert [span.style for span in rendered.spans] == [UNTRUSTED_STYLE]
    # red stays distinguishable from the console background it sits on
    assert Color.parse("darkred").rgb != Color.parse(BACKGROUND).rgb
