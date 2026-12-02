"""Design tokens of the operator console (arch §10): the netprobe palette.

The console borrows the look of the netprobe dashboard — the btop-inspired
palette of ``netprobe/src/tui/theme.rs``: a dark blue-gray background, muted
gray rounded borders carrying a cyan left-aligned title in the ``ping ───``
style, a bright cyan border on the focused panel, and the
excellent/good/warning/critical traffic light for quality and severity.

One set of tokens, three surfaces:

* **Python constants** (:data:`BORDER` … :data:`CRITICAL`,
  :data:`SEVERITY_COLORS`) for the Rich renderables the panels build;
* **the Textual theme** :data:`SWARMY_DARK` — :func:`register_swarmy_theme`
  registers it and makes it the active ``App.theme``; its ``variables`` feed
  the ``$variables`` of ``styles.tcss`` on top of the color system Textual
  derives from the same values (``$primary``, ``$success``, the shades);
* **the stylesheet** ``styles.tcss`` — the shared rules (panel borders and
  titles, focus, status bar) consume ``$variables`` only, never literals.

The §6.8 red background of untrusted spans is NOT a token: it is a Rich
style that :mod:`swarmy.tui.render` applies to the target-derived text
itself, so the design tokens can never restyle it away.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeVar

from textual.theme import Theme

from swarmy.memory.models import Severity

if TYPE_CHECKING:
    from collections.abc import Mapping

    from textual.app import App

#: The return type of the Textual application :func:`register_swarmy_theme`
#: is registering the theme on (the console returns ``None``, the start screen
#: returns the chosen config path).
_ReturnType = TypeVar("_ReturnType")

#: The theme name as registered on the app (the value of ``App.theme``).
THEME_NAME: Final[str] = "swarmy-dark"

# ---- palette: the values are those of netprobe/src/tui/theme.rs ----

BACKGROUND: Final[str] = "#262b36"
#: ``Theme.background`` — netprobe leaves it to the terminal (``Reset``).
SURFACE: Final[str] = "#2f3542"
#: ``Theme.surface`` — slightly lighter than the background (cards, inputs).
PANEL: Final[str] = "#38404f"
#: ``Theme.panel`` — lighter still (status bar, toolbars).
BORDER: Final[str] = "#646464"
#: ``Theme.border`` = ``Rgb(100, 100, 100)``.
TITLE: Final[str] = "#00aaff"
#: ``Theme.title`` = ``Rgb(0, 170, 255)``; also the theme ``primary``.
TEXT: Final[str] = "#ffffff"
#: ``Theme.text`` = ``White``.
MUTED: Final[str] = "#a9a9a9"
#: ``Theme.dimmed`` = ``DarkGray`` (Textual's ``darkgray``).
EXCELLENT: Final[str] = "#00ff00"
#: ``Theme.excellent`` = ``Rgb(0, 255, 0)``.
GOOD: Final[str] = "#aaff00"
#: ``Theme.good`` = ``Rgb(170, 255, 0)``.
WARNING: Final[str] = "#ffaa00"
#: ``Theme.warning`` = ``Rgb(255, 170, 0)``.
CRITICAL: Final[str] = "#ff0000"
#: ``Theme.critical`` = ``Rgb(255, 0, 0)``.
FOCUSED: Final[str] = "#00ffff"
#: ``Theme.focused_border`` = ``Rgb(0, 255, 255)``; also the theme ``accent``.
MEDIUM: Final[str] = "#ffff00"
#: swarmy's own rung between good and warning (netprobe has no ``medium``).

#: Finding severity → color, the traffic light of the finding tables/cards.
#: ``info`` is the excellent green *dimmed* — see :func:`severity_style`.
#: (netprobe paints its ``info`` blue because that field grades network
#: quality, not findings.)
SEVERITY_COLORS: Final[Mapping[Severity, str]] = MappingProxyType(
    {
        Severity.CRITICAL: CRITICAL,
        Severity.HIGH: WARNING,
        Severity.MEDIUM: MEDIUM,
        Severity.LOW: GOOD,
        Severity.INFO: EXCELLENT,
    }
)

#: The Rich style of the ``info`` severity: green, dimmed.
INFO_STYLE: Final[str] = f"dim {EXCELLENT}"


def severity_style(severity: Severity) -> str:
    """The Rich style of one finding :class:`Severity` (``info`` is dimmed)."""
    return INFO_STYLE if severity is Severity.INFO else SEVERITY_COLORS[severity]


#: Extra CSS variables (``$name`` in ``styles.tcss``). Textual derives the
#: rest from the theme fields (``$primary``, ``$success``, the shades); these
#: pin the two Textual defaults that differ from netprobe — ``border`` would
#: otherwise be ``$primary`` and ``text-muted`` a 60 % alpha of the
#: foreground — and export the netprobe/swarmy names Textual has no slot for.
CSS_VARIABLES: Final[dict[str, str]] = {
    "border": BORDER,
    "text-muted": MUTED,
    "title": TITLE,
    "focused": FOCUSED,
    "excellent": EXCELLENT,
    "good": GOOD,
    "medium": MEDIUM,
    "critical": CRITICAL,
    **{f"severity-{severity.value}": color for severity, color in SEVERITY_COLORS.items()},
}

#: The ``swarmy-dark`` theme: netprobe's palette on Textual's color system.
SWARMY_DARK: Final[Theme] = Theme(
    name=THEME_NAME,
    primary=TITLE,
    accent=FOCUSED,
    foreground=TEXT,
    background=BACKGROUND,
    surface=SURFACE,
    panel=PANEL,
    success=EXCELLENT,
    warning=WARNING,
    error=CRITICAL,
    dark=True,
    variables=CSS_VARIABLES,
)


def register_swarmy_theme(app: App[_ReturnType]) -> None:
    """Register :data:`SWARMY_DARK` on ``app`` and make it the active theme.

    Call it right after ``App.__init__``: the registration must precede the
    assignment because ``App.theme`` validates the name against the
    registered themes. Setting the theme re-parses the stylesheet with the
    new variables before the first frame, so ``CSS_PATH`` rules may use every
    ``$variable`` above from the start.
    """
    app.register_theme(SWARMY_DARK)
    app.theme = THEME_NAME


__all__ = [
    "BACKGROUND",
    "BORDER",
    "CRITICAL",
    "CSS_VARIABLES",
    "EXCELLENT",
    "FOCUSED",
    "GOOD",
    "INFO_STYLE",
    "MEDIUM",
    "MUTED",
    "PANEL",
    "SEVERITY_COLORS",
    "SURFACE",
    "SWARMY_DARK",
    "TEXT",
    "THEME_NAME",
    "TITLE",
    "WARNING",
    "register_swarmy_theme",
    "severity_style",
]
