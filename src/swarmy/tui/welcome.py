"""The start screen of the console: the animated logo and the three-item menu.

``swarmy`` without arguments opens this screen (the CLI no longer prints its
help there — ``--help`` is the only way to get the argparse reference). It is a
small Textual application of its own, run **before** the console: the menu
either exits (the process ends) or returns the chosen session-config path to
the CLI, which resolves it fail-fast exactly like ``swarmy <config>`` and then
opens :class:`swarmy.tui.app.SwarmyTui`. Keeping the config resolution in the
CLI keeps :mod:`swarmy.tui` inside its import boundary (arch §2.5: the TUI
never imports ``core.config``).

Three surfaces:

* :class:`LogoWidget` — ``resources/logo.ascii`` rendered as a per-glyph Rich
  ``Text``. A 5 fps timer re-rolls every glyph's shade of red within ±10 % of
  the base red and moves a random twentieth of the glyphs one cell in a random
  direction; a glyph that moved returns home on the next tick, and a fresh
  twentieth moves instead — the "swarm of particles" effect.
* :class:`ConfigPickerScreen` — the "new scan" dialog: a ``DirectoryTree``
  filtered to directories and ``*.yaml``/``*.yml`` files plus a path input.
* :class:`UserGuideScreen` — the "help" item: ``docs/userguide.md`` rendered
  full screen by Textual's ``MarkdownViewer``, in the console's palette.

One more pre-console dialog belongs to the same family (D49): when a fresh
start finds a session database already in the session folder, the CLI runs
:class:`ExistingSessionApp` — the modal :class:`ExistingSessionScreen` asking
whether to continue the existing session or start anew — before anything is
composed. Like the start screen it is a separate Textual app driven by the
CLI, so :mod:`swarmy.tui` keeps importing nothing from ``core``.

Resources are resolved in both packaging layouts (the same two-layout rule as
``core.skills`` / ``modules.loader``): the installed package
(``<site-packages>/swarmy/resources``, ``swarmy/docs``) first, then the
editable/src-layout checkout (``<repo>/resources``, ``<repo>/docs`` — the
package root being ``<repo>/src/swarmy``). A missing resource is a typed
:class:`WelcomeError`, reported by the CLI without a traceback.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final

from rich.color import Color
from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import CenterMiddle, Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import (
    Button,
    DirectoryTree,
    Input,
    MarkdownViewer,
    OptionList,
    Static,
)
from textual.widgets.option_list import Option

from swarmy.tui.theme import register_swarmy_theme

if TYPE_CHECKING:
    from collections.abc import Iterable

    from textual.timer import Timer

__all__ = [
    "ConfigPickerScreen",
    "ExistingSessionApp",
    "ExistingSessionChoice",
    "ExistingSessionScreen",
    "LogoWidget",
    "SwarmyHome",
    "UserGuideScreen",
    "WelcomeError",
    "ask_existing_session",
    "load_logo_text",
    "load_userguide_text",
    "logo_path",
    "userguide_path",
]


# ---------------------------------------------------------------------------
# Resources: the logo and the user guide, in either packaging layout
# ---------------------------------------------------------------------------

_PACKAGE_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
_CHECKOUT_ROOT: Final[Path] = _PACKAGE_ROOT.parent.parent


class WelcomeError(RuntimeError):
    """A start-screen resource (the logo or the user guide) is missing or unreadable."""


def _resource(*parts: str) -> Path | None:
    """Resolve a resource in the installed package first, then in the checkout."""
    packaged = _PACKAGE_ROOT.joinpath(*parts)
    if packaged.is_file():
        return packaged
    checkout = _CHECKOUT_ROOT.joinpath(*parts)
    if checkout.is_file():
        return checkout
    return None


def logo_path() -> Path | None:
    """The path of ``resources/logo.ascii`` in either packaging layout."""
    return _resource("resources", "logo.ascii")


def userguide_path() -> Path | None:
    """The path of ``docs/userguide.md`` in either packaging layout."""
    return _resource("docs", "userguide.md")


def load_logo_text() -> str:
    """Read the ASCII logo; a missing or unreadable file is a :class:`WelcomeError`."""
    path = logo_path()
    if path is None:
        raise WelcomeError("logo resource not found: resources/logo.ascii")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WelcomeError(f"logo resource {path} is unreadable: {exc}") from exc


def load_userguide_text() -> str:
    """Read the user guide; a missing or unreadable file is a :class:`WelcomeError`."""
    path = userguide_path()
    if path is None:
        raise WelcomeError("user guide not found: docs/userguide.md")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WelcomeError(f"user guide {path} is unreadable: {exc}") from exc


# ---------------------------------------------------------------------------
# The animated logo
# ---------------------------------------------------------------------------

#: The base red of the logo. Every glyph's shade is this colour multiplied by
#: a factor in ``[0.9, 1.1]`` (the required ±10 %), rounded per channel.
_BASE_RED: Final[tuple[int, int, int]] = (224, 32, 32)

#: The cached ±10 % shades: 21 factors from 0.90 to 1.10 in steps of 0.01.
_SHADES: Final[tuple[Style, ...]] = tuple(
    Style(color=Color.from_rgb(*(round(channel * factor) for channel in _BASE_RED)))
    for factor in (0.90 + 0.01 * step for step in range(21))
)

#: The four one-cell directions a glyph may move in.
_DELTAS: Final[tuple[tuple[int, int], ...]] = ((-1, 0), (1, 0), (0, -1), (0, 1))

#: The animation frame rate (seconds per frame): 5 fps.
LOGO_FRAME_SECONDS: Final[float] = 0.2


@dataclass
class _Glyph:
    """One non-space character of the logo: its home cell and its animation state."""

    row: int
    col: int
    char: str
    shade: Style = _SHADES[10]
    offset: tuple[int, int] | None = None


class LogoWidget(Widget):
    """The ASCII logo as a swarm of red glyphs.

    The render is rebuilt from the glyph table on every tick: the moved glyphs
    are drawn at their offset cells (which were empty in the base grid — a
    glyph never overwrites another one), everything else stays home. The
    widget is sized by its content (``width: auto; height: auto``), so the
    ``CenterMiddle`` container centers the whole block on the screen.
    """

    DEFAULT_CSS = """
    LogoWidget {
        width: auto;
        height: auto;
        padding: 0 1;
    }
    """

    def __init__(
        self,
        text: str,
        *,
        rng: random.Random | None = None,
        id: str | None = None,
    ) -> None:
        """Build the glyph table from ``text`` and paint the first frame.

        ``rng`` is injectable so the animation is deterministic in tests; the
        production widget uses a fresh ``random.Random``.
        """
        super().__init__(id=id)
        self._lines: Final[list[str]] = text.rstrip("\n").splitlines() or [""]
        self._width: Final[int] = max((len(line) for line in self._lines), default=0)
        self._glyphs: Final[list[_Glyph]] = [
            _Glyph(row=row, col=col, char=char)
            for row, line in enumerate(self._lines)
            for col, char in enumerate(line)
            if char != " "
        ]
        self._rng = rng if rng is not None else random.Random()
        self._timer: Timer | None = None
        self._advance_frame()

    def on_mount(self) -> None:
        """Start the animation timer; it repaints the logo five times a second."""
        self._timer = self.set_interval(LOGO_FRAME_SECONDS, self._tick)

    def on_unmount(self) -> None:
        """Stop the timer with the widget."""
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick(self) -> None:
        """Advance one frame and schedule a repaint."""
        self._advance_frame()
        self.refresh()

    def _return_home(self) -> None:
        """Send every moved glyph back to its home cell (the start of each frame)."""
        for glyph in self._glyphs:
            glyph.offset = None

    def _advance_frame(self) -> None:
        """Re-roll every shade and move exactly a twentieth of the glyphs one cell.

        The previous movers return home first (``offset = None``), then the
        glyphs are visited in a random order until ``len(glyphs) // 20`` of
        them have moved. A glyph takes the first of the four shuffled
        directions whose target cell exists and is empty — both in the base
        grid (a glyph never sits on another glyph's home) and among the
        movers of this frame (no two movers share a cell). The dense logo
        leaves some glyphs boxed in on all four sides; visiting in random
        order and stopping at the quota keeps the moving set a random twentieth
        of the whole logo rather than a twentieth of the first candidates.
        """
        for glyph in self._glyphs:
            glyph.shade = self._rng.choice(_SHADES)
        self._return_home()
        homes = {(glyph.row, glyph.col) for glyph in self._glyphs}
        taken: set[tuple[int, int]] = set()
        moved = 0
        quota = max(1, len(self._glyphs) // 20)
        for glyph in self._rng.sample(self._glyphs, k=len(self._glyphs)):
            if moved >= quota:
                break
            for delta in self._rng.sample(_DELTAS, k=len(_DELTAS)):
                target = (glyph.row + delta[0], glyph.col + delta[1])
                if (
                    0 <= target[0] < len(self._lines)
                    and 0 <= target[1] < self._width
                    and target not in homes
                    and target not in taken
                ):
                    glyph.offset = delta
                    taken.add(target)
                    moved += 1
                    break

    def render(self) -> Text:
        """The current frame: every glyph in its (home or offset) cell, in its shade."""
        grid: list[list[str]] = [[" "] * self._width for _ in self._lines]
        styles: dict[tuple[int, int], Style] = {}
        for glyph in self._glyphs:
            delta = glyph.offset or (0, 0)
            row, col = glyph.row + delta[0], glyph.col + delta[1]
            grid[row][col] = glyph.char
            styles[(row, col)] = glyph.shade
        text = Text(no_wrap=True)
        for row_index, row in enumerate(grid):
            if row_index:
                text.append("\n")
            for col_index, char in enumerate(row):
                if char == " ":
                    text.append(" ")
                else:
                    text.append(char, style=styles[(row_index, col_index)])
        return text

    @property
    def glyph_count(self) -> int:
        """The number of non-space glyphs (the animation moves a twentieth of them)."""
        return len(self._glyphs)


# ---------------------------------------------------------------------------
# The home menu
# ---------------------------------------------------------------------------

_HOME_CSS: Final[str] = """
Screen {
    background: $background;
}
#home-main {
    width: 1fr;
    height: 1fr;
}
#home-logo {
    margin-bottom: 1;
}
#home-menu {
    width: auto;
    height: auto;
    border: round $border;
    padding: 0 1;
    background: $surface;
}
#home-menu .option-list--option {
    padding: 0 2;
}
#home-menu .option-list--option-highlighted {
    background: $panel-lighten-2;
    color: $title;
    text-style: bold;
}
#home-hint {
    dock: bottom;
    height: 1;
    padding: 0 1;
    background: $panel;
    color: $text-muted;
}
"""


class SwarmyHome(App[Path | None]):
    """The start screen: the animated logo over the three-item menu.

    Returns the chosen session-config path from :meth:`App.run_async`, or
    ``None`` when the operator exits (the "Exit" item or ``ctrl+q``). The
    menu also answers the digit keys, so ``1`` / ``2`` / ``3`` work without
    moving the highlight first.
    """

    CSS = _HOME_CSS

    #: The menu takes the initial focus: ↑/↓ and enter work at once.
    AUTO_FOCUS: ClassVar[str | None] = "#home-menu"

    BINDINGS: ClassVar[list] = [
        Binding("1", "choose(0)", "New scan", show=False, priority=True),
        Binding("2", "choose(1)", "Help", show=False, priority=True),
        Binding("3", "choose(2)", "Exit", show=False, priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(self, *, start_dir: Path | None = None) -> None:
        """Bind the directory the config picker opens in (the cwd by default)."""
        super().__init__()
        register_swarmy_theme(self)
        self.start_dir = start_dir if start_dir is not None else Path.cwd()

    def compose(self) -> ComposeResult:
        """The centered logo + menu and the key-hint footer."""
        with CenterMiddle(id="home-main"):
            yield LogoWidget(load_logo_text(), id="home-logo")
            yield OptionList(
                Option("1  New scan", id="new-scan"),
                Option("2  Help", id="help"),
                Option("3  Exit", id="exit"),
                id="home-menu",
            )
        yield Static(
            "↑/↓ select · enter open · 1 new scan · 2 help · 3 exit · ctrl+q quit",
            id="home-hint",
            markup=False,
        )

    def on_mount(self) -> None:
        """Highlight the first menu item (the option list starts unhighlighted)."""
        self.query_one("#home-menu", OptionList).highlighted = 0

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """``enter`` on the menu runs the highlighted item."""
        event.stop()
        assert event.option.id is not None
        self._choose({"new-scan": 0, "help": 1, "exit": 2}[event.option.id])

    def action_choose(self, index: int) -> None:
        """The digit bindings (``1``/``2``/``3``) run their menu item directly."""
        self._choose(index)

    def _choose(self, index: int) -> None:
        """Run one menu item: new scan → the picker, help → the guide, exit → done."""
        if index == 0:
            self.push_screen(
                ConfigPickerScreen(start_dir=self.start_dir),
                self._config_chosen,
            )
        elif index == 1:
            try:
                guide = load_userguide_text()
            except WelcomeError as exc:
                self.notify(str(exc), title="User guide", severity="error")
                return
            self.push_screen(UserGuideScreen(markdown=guide))
        else:
            self.exit(None)

    def _config_chosen(self, path: Path | None) -> None:
        """The picker's result: a path starts the scan, ``None`` returns to the menu."""
        if path is not None:
            self.exit(path)


# ---------------------------------------------------------------------------
# The config picker dialog
# ---------------------------------------------------------------------------

#: The extensions the picker accepts (the session config is YAML).
_YAML_SUFFIXES: Final[frozenset[str]] = frozenset({".yaml", ".yml"})

_PICKER_CSS: Final[str] = """
ConfigPickerScreen {
    align: center middle;
}
#picker-box {
    width: 84;
    height: 80%;
    max-width: 100%;
    max-height: 100%;
    border: round $border;
    padding: 0 1;
    background: $surface;
}
#picker-title {
    height: 1;
    padding: 0 1;
    color: $title;
    text-style: bold;
}
#picker-path {
    margin: 0 0 1 0;
}
#picker-tree {
    height: 1fr;
    border: round $border;
}
#picker-buttons {
    height: auto;
    margin-top: 1;
    align-horizontal: right;
}
#picker-error {
    height: 1;
    padding: 0 1;
    color: $critical;
}
#picker-hint {
    height: 1;
    padding: 0 1;
    color: $text-muted;
}
"""


class _YamlDirectoryTree(DirectoryTree):
    """A directory tree that shows directories and YAML files only."""

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        """Keep directories and ``*.yaml`` / ``*.yml`` files; hide everything else."""
        for path in paths:
            if path.is_dir() or path.suffix.lower() in _YAML_SUFFIXES:
                yield path


class ConfigPickerScreen(ModalScreen[Path | None]):
    """The "new scan" dialog: choose the session configuration file.

    The tree lists directories and YAML files; selecting a file (click or
    ``enter``) confirms it at once. A path typed into the input is confirmed
    with ``enter`` or the ``Select`` button, after the same validation. A
    missing file, a directory or a non-YAML suffix is reported inline (the
    dialog stays open); ``escape`` / ``Cancel`` returns ``None``.
    """

    CSS = _PICKER_CSS

    #: The tree takes the focus: ↑/↓ browse it at once; ``tab`` reaches the path input.
    AUTO_FOCUS: ClassVar[str | None] = "#picker-tree"

    BINDINGS: ClassVar[list] = [
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
    ]

    def __init__(self, *, start_dir: Path | None = None) -> None:
        """Open the tree at ``start_dir`` (the cwd by default; home if it is gone)."""
        super().__init__()
        root = start_dir if start_dir is not None else Path.cwd()
        self._root = root if root.is_dir() else Path.home()

    def compose(self) -> ComposeResult:
        """One framed dialog: title, path input, tree, buttons, error line, hint."""
        with Vertical(id="picker-box"):
            yield Static("Select a session configuration", id="picker-title", markup=False)
            yield Input(placeholder="path/to/session.yaml", id="picker-path")
            yield _YamlDirectoryTree(self._root, id="picker-tree")
            with Horizontal(id="picker-buttons"):
                yield Button("Select", id="picker-select", variant="primary")
                yield Button("Cancel", id="picker-cancel")
            yield Static("", id="picker-error", markup=False)
            yield Static(
                "↑/↓ navigate · enter choose a file · tab path input · esc cancel",
                id="picker-hint",
                markup=False,
            )

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        """A file chosen in the tree: mirror it into the input and confirm."""
        event.stop()
        self.query_one("#picker-path", Input).value = str(event.path)
        self._confirm(event.path)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """``enter`` in the path input confirms the typed path."""
        event.stop()
        value = event.value.strip()
        self._confirm(Path(value).expanduser() if value else None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """The dialog buttons: Select confirms the input (or the tree selection)."""
        event.stop()
        if event.button.id == "picker-cancel":
            self.dismiss(None)
            return
        value = self.query_one("#picker-path", Input).value.strip()
        self._confirm(Path(value).expanduser() if value else self._tree_selection())

    def action_cancel(self) -> None:
        """``escape`` closes the dialog without a choice."""
        self.dismiss(None)

    def _tree_selection(self) -> Path | None:
        """The file under the tree cursor, when the cursor is on a YAML file."""
        tree = self.query_one("#picker-tree", DirectoryTree)
        node = tree.cursor_node
        if node is None or node.data is None:
            return None
        path: Path = node.data.path
        return path if path.is_file() and path.suffix.lower() in _YAML_SUFFIXES else None

    def _confirm(self, path: Path | None) -> None:
        """Validate the chosen path and dismiss with it, or explain why not."""
        if path is None:
            self._error("enter a path or choose a file")
            return
        candidate = path.expanduser()
        if not candidate.is_file():
            self._error(f"not a file: {candidate}")
            return
        if candidate.suffix.lower() not in _YAML_SUFFIXES:
            self._error(f"not a YAML file: {candidate}")
            return
        self.dismiss(candidate.resolve())

    def _error(self, message: str) -> None:
        """Show one validation problem on the dialog's error line."""
        self.query_one("#picker-error", Static).update(message)


# ---------------------------------------------------------------------------
# The existing-session dialog (D49)
# ---------------------------------------------------------------------------


class ExistingSessionChoice(StrEnum):
    """The operator's answer to the existing-session dialog."""

    RESUME = "resume"
    ANEW = "anew"


_EXISTING_CSS: Final[str] = """
ExistingSessionScreen {
    align: center middle;
}
#exists-box {
    width: 76;
    height: auto;
    max-width: 100%;
    border: round $border;
    padding: 0 1;
    background: $surface;
}
#exists-title {
    height: 1;
    padding: 0 1;
    color: $title;
    text-style: bold;
}
#exists-path {
    padding: 0 1;
    color: $text-muted;
}
#exists-body {
    padding: 0 1;
}
#exists-buttons {
    height: auto;
    margin-top: 1;
    align-horizontal: center;
}
#exists-note {
    padding: 0 1;
    color: $text-muted;
}
#exists-hint {
    height: 1;
    padding: 0 1;
    color: $text-muted;
}
"""


class ExistingSessionScreen(ModalScreen[ExistingSessionChoice | None]):
    """The "session already exists" decision: continue it, or start anew (D49).

    ``1`` / the primary button continues the existing session — the
    ``--resume`` path, no goal auto-start; ``2`` / the warning button starts a
    new session in the same folder after the CLI has moved the old one to
    ``archive``; ``escape`` / ``ctrl+q`` cancels — nothing is opened and
    nothing on disk changes. The answer reaches :meth:`App.run_async` through
    ``app.exit``: the screen is the app's only screen, so there is nothing to
    dismiss to.

    The stylesheet lives on :class:`ExistingSessionApp`: Textual loads a
    screen's own CSS only when it is pushed, not when it is the app's default
    screen, so the screen carries none.
    """

    #: "Continue" takes the focus: ``enter`` resumes at once; ``tab`` reaches "Start anew".
    AUTO_FOCUS: ClassVar[str | None] = "#exists-resume"

    BINDINGS: ClassVar[list] = [
        Binding("1", "resume", "Continue", show=False, priority=True),
        Binding("2", "anew", "Start anew", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("ctrl+q", "cancel", "Cancel", show=False, priority=True),
    ]

    def __init__(self, *, session_dir: Path, archive: Path) -> None:
        """Bind the folder in question and where "start anew" moves it."""
        super().__init__()
        self._session_dir = session_dir
        self._archive = archive

    def compose(self) -> ComposeResult:
        """One framed dialog: title, folder, the two buttons, the archive note, the hint."""
        with Vertical(id="exists-box"):
            yield Static("Session already exists", id="exists-title", markup=False)
            yield Static(f"session folder: {self._session_dir}", id="exists-path", markup=False)
            yield Static(
                "This folder already contains a session (memory.sqlite). "
                "Continue it where it left off, or start a new session in its place.",
                id="exists-body",
                markup=False,
            )
            with Horizontal(id="exists-buttons"):
                yield Button("Continue existing session", id="exists-resume", variant="primary")
                yield Button("Start session anew", id="exists-anew", variant="warning")
            yield Static(
                f"Start anew moves the existing folder to {self._archive.name} "
                "— nothing is deleted.",
                id="exists-note",
                markup=False,
            )
            yield Static(
                "enter choose · tab switch · 1 continue · 2 start anew · esc cancel",
                id="exists-hint",
                markup=False,
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """The dialog buttons: Continue resumes, Start anew replaces."""
        event.stop()
        if event.button.id == "exists-resume":
            self._choose(ExistingSessionChoice.RESUME)
        elif event.button.id == "exists-anew":
            self._choose(ExistingSessionChoice.ANEW)

    def action_resume(self) -> None:
        """``1``: continue the existing session."""
        self._choose(ExistingSessionChoice.RESUME)

    def action_anew(self) -> None:
        """``2``: start a new session in the same folder."""
        self._choose(ExistingSessionChoice.ANEW)

    def action_cancel(self) -> None:
        """``escape`` / ``ctrl+q``: do nothing."""
        self._choose(None)

    def _choose(self, choice: ExistingSessionChoice | None) -> None:
        """End the one-screen app with the operator's answer."""
        self.app.exit(choice)


class ExistingSessionApp(App[ExistingSessionChoice | None]):
    """The existing-session dialog as a one-screen app (D49).

    The modal screen is the app's default screen: the dialog is on the first
    frame, over the plain background, without a push from an empty screen.
    :meth:`run_async` returns the :class:`ExistingSessionChoice`, or ``None``
    when the operator cancelled.
    """

    CSS = _EXISTING_CSS

    def __init__(self, *, session_dir: Path, archive: Path) -> None:
        """Bind the folder in question and the archive destination."""
        super().__init__()
        register_swarmy_theme(self)
        self._session_dir = session_dir
        self._archive = archive

    def get_default_screen(self) -> ExistingSessionScreen:
        """The dialog is the app's only screen."""
        return ExistingSessionScreen(session_dir=self._session_dir, archive=self._archive)


async def ask_existing_session(session_dir: Path, *, archive: Path) -> ExistingSessionChoice | None:
    """Ask the operator what to do with an existing session folder (D49).

    ``archive`` is where "start anew" will move the folder; the dialog names
    it so the operator knows nothing is deleted. ``None`` means cancelled.
    """
    return await ExistingSessionApp(session_dir=session_dir, archive=archive).run_async()


# ---------------------------------------------------------------------------
# The full-screen user guide
# ---------------------------------------------------------------------------

_GUIDE_CSS: Final[str] = """
UserGuideScreen {
    background: $background;
}
#guide-header {
    height: 1;
    padding: 0 1;
    background: $panel;
    color: $title;
    text-style: bold;
}
#guide-footer {
    height: 1;
    padding: 0 1;
    background: $panel;
    color: $text-muted;
}
#guide-viewer {
    height: 1fr;
    background: $background;
}
UserGuideScreen Markdown {
    background: $background;
}
UserGuideScreen MarkdownH1 {
    color: $title;
    background: $panel;
    text-style: bold;
}
UserGuideScreen MarkdownH2 {
    color: $title;
    background: transparent;
    text-style: bold;
}
UserGuideScreen MarkdownH3 {
    color: $title;
    text-style: bold;
}
UserGuideScreen MarkdownH4, UserGuideScreen MarkdownH5, UserGuideScreen MarkdownH6 {
    color: $text;
    text-style: bold;
}
UserGuideScreen MarkdownBlockQuote {
    background: $surface;
    border-left: outer $title 50%;
}
UserGuideScreen MarkdownFence {
    background: $surface;
    border: round $border;
}
"""


class UserGuideScreen(Screen[None]):
    """The user guide, full screen, rendered from ``docs/userguide.md``.

    A plain ``Screen`` (not a modal): it covers the whole application like the
    console's own screens. ``escape`` / ``q`` returns to the start menu; the
    viewer is focusable so the arrow and paging keys scroll the document.
    """

    CSS = _GUIDE_CSS

    BINDINGS: ClassVar[list] = [
        Binding("escape", "close", "Close", show=False, priority=True),
        Binding("q", "close", "Close", show=False, priority=True),
    ]

    #: The document takes the focus so ↑/↓ and pgup/pgdn scroll it.
    AUTO_FOCUS: ClassVar[str | None] = "#guide-viewer"

    def __init__(self, *, markdown: str) -> None:
        """Bind the already-read guide text (the caller reports a missing resource)."""
        super().__init__()
        self._markdown = markdown

    def compose(self) -> ComposeResult:
        """The app-style header, the document and the key-hint footer."""
        yield Static("SWARMY — user guide", id="guide-header", markup=False)
        viewer = MarkdownViewer(self._markdown, show_table_of_contents=False, id="guide-viewer")
        viewer.can_focus = True
        yield viewer
        yield Static("↑/↓ scroll · pgup/pgdn page · esc back", id="guide-footer", markup=False)

    def action_close(self) -> None:
        """``escape`` / ``q``: back to the start menu."""
        self.app.pop_screen()
