"""Unit tests of the start screen: the logo animation, the menu, the picker, the guide,
and the existing-session dialog (D49)."""

from __future__ import annotations

import io
import random
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rich.console import Console
from tests.helpers.textual import wait_until
from textual.css.query import NoMatches
from textual.widgets import Button, Input, MarkdownViewer, OptionList, Static

from swarmy.tui.welcome import (
    _BASE_RED,
    ConfigPickerScreen,
    ExistingSessionApp,
    ExistingSessionChoice,
    ExistingSessionScreen,
    LogoWidget,
    SwarmyHome,
    UserGuideScreen,
    WelcomeError,
    _YamlDirectoryTree,
    ask_existing_session,
    load_logo_text,
    logo_path,
    userguide_path,
)

if TYPE_CHECKING:
    from rich.text import Text

pytestmark = [
    pytest.mark.unit,
    # Textual's DirectoryTree schedules an async path watcher on construction;
    # a picker closed before it runs leaves the coroutine un-awaited (harmless).
    pytest.mark.filterwarnings(
        "ignore:coroutine 'DirectoryTree.watch_path' was never awaited:RuntimeWarning"
    ),
]


def _static_text(widget: Static) -> str:
    """The plain text a Static renders (the harness wraps it in a RichVisual)."""
    visual = widget.render()
    console = Console(width=200, file=io.StringIO(), legacy_windows=False)
    console.print(getattr(visual, "_renderable", visual))  # type: ignore[arg-type]
    return str(console.file.getvalue())


def _span_colors(text: Text) -> list[tuple[int, int, int]]:
    """The truecolor of every span of a rendered frame."""
    colors: list[tuple[int, int, int]] = []
    for span in text.spans:
        assert span.style is not None
        assert span.style.color is not None
        triplet = span.style.color.triplet
        colors.append((triplet.red, triplet.green, triplet.blue))
    return colors


# ---------------------------------------------------------------------------
# Harness waits: the state a pushed screen is polled for (no fixed sleeps, arch §15.1)
# ---------------------------------------------------------------------------


def _guide_is_rendered(app: SwarmyHome) -> bool:
    """The guide is the active screen and its document finished rendering: the viewer's
    table of contents is set only once the last block has mounted."""
    screen = app.screen
    if not isinstance(screen, UserGuideScreen):
        return False
    try:
        viewer = screen.query_one("#guide-viewer", MarkdownViewer)
    except NoMatches:  # the screen is pushed, its viewer is not mounted yet
        return False
    return bool(viewer.table_of_contents.table_of_contents)


def _picker_is_up(app: SwarmyHome) -> bool:
    """The config picker is the active screen and its path input is mounted."""
    screen = app.screen
    return isinstance(screen, ConfigPickerScreen) and bool(screen.query("#picker-path"))


def _picker_tree_is_loaded(app: SwarmyHome) -> bool:
    """The picker is up and its directory tree has read the start directory."""
    if not _picker_is_up(app):
        return False
    tree = app.screen.query_one("#picker-tree", _YamlDirectoryTree)
    return len(tree.root.children) > 0


def _menu_is_back(app: SwarmyHome) -> bool:
    """A pushed screen was dismissed: no dialog is on top of the start screen."""
    return not isinstance(app.screen, UserGuideScreen | ConfigPickerScreen)


def _dialog_returned(app: ExistingSessionApp, expected: ExistingSessionChoice) -> bool:
    """The existing-session dialog dismissed with ``expected``."""
    return app.return_value is expected


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def test_logo_and_userguide_resources_are_found() -> None:
    """Both start-screen resources resolve in the checkout layout."""
    logo = logo_path()
    guide = userguide_path()
    assert logo is not None
    assert logo.is_file()
    assert guide is not None
    assert guide.is_file()
    assert load_logo_text().startswith("  sSSs")
    assert guide.read_text(encoding="utf-8").startswith("# swarmy — user guide")


def test_missing_logo_is_a_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broken installation reports a WelcomeError instead of a traceback."""
    monkeypatch.setattr("swarmy.tui.welcome.logo_path", lambda: None)
    with pytest.raises(WelcomeError):
        load_logo_text()


# ---------------------------------------------------------------------------
# The logo animation
# ---------------------------------------------------------------------------


def test_render_reproduces_the_logo_when_every_glyph_is_home() -> None:
    """With no movers the frame is exactly resources/logo.ascii (padded to its width)."""
    widget = LogoWidget(load_logo_text(), rng=random.Random(1))
    widget._return_home()
    rendered = widget.render()
    assert rendered.plain.splitlines() == [line.ljust(widget._width) for line in widget._lines]


def test_every_glyph_flickers_in_a_shade_of_red_within_ten_percent() -> None:
    """All non-space glyphs get their own color, each within ±10 % of the base red."""
    widget = LogoWidget(load_logo_text(), rng=random.Random(2))
    rendered = widget.render()
    assert len(rendered.spans) == widget.glyph_count
    colors = _span_colors(rendered)
    assert len(set(colors)) > 1  # the flicker is visible
    for red, green, blue in colors:
        for channel, base in zip((red, green, blue), _BASE_RED, strict=True):
            assert round(base * 0.9) - 1 <= channel <= round(base * 1.1) + 1


def test_exactly_a_twentieth_of_the_glyphs_move_one_cell() -> None:
    """The moving set is a random twentieth, inside the grid, on empty cells, without collisions."""
    widget = LogoWidget(load_logo_text(), rng=random.Random(3))
    moved = [glyph for glyph in widget._glyphs if glyph.offset is not None]
    assert len(moved) == len(widget._glyphs) // 20
    homes = {(glyph.row, glyph.col) for glyph in widget._glyphs}
    targets = [
        (glyph.row + glyph.offset[0], glyph.col + glyph.offset[1])  # type: ignore[index]
        for glyph in moved
    ]
    assert len(set(targets)) == len(targets)
    for row, col in targets:
        assert 0 <= row < len(widget._lines)
        assert 0 <= col < widget._width
        assert (row, col) not in homes


def test_movers_return_home_at_the_start_of_the_next_frame() -> None:
    """The return half of the movement: a moved glyph is home before the next move."""
    widget = LogoWidget(load_logo_text(), rng=random.Random(4))
    assert any(glyph.offset is not None for glyph in widget._glyphs)
    widget._return_home()
    assert all(glyph.offset is None for glyph in widget._glyphs)


def test_shades_change_from_frame_to_frame() -> None:
    """The flicker re-rolls every glyph's shade on each frame."""
    widget = LogoWidget(load_logo_text(), rng=random.Random(5))
    before = [id(glyph.shade) for glyph in widget._glyphs]
    widget._advance_frame()
    after = [id(glyph.shade) for glyph in widget._glyphs]
    assert before != after


# ---------------------------------------------------------------------------
# The home menu
# ---------------------------------------------------------------------------


async def test_home_shows_the_logo_and_the_three_menu_items() -> None:
    """The start screen composes the animated logo and exactly three options."""
    app = SwarmyHome(start_dir=Path("/tmp"))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#home-logo", LogoWidget).glyph_count > 0
        menu = app.query_one("#home-menu", OptionList)
        assert [option.prompt for option in menu.options] == [
            "1  New scan",
            "2  Help",
            "3  Exit",
        ]
        assert menu.highlighted == 0


async def test_home_exit_item_returns_none() -> None:
    """``3`` exits the start screen without a config."""
    app = SwarmyHome(start_dir=Path("/tmp"))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("3")
        await pilot.pause()  # the exit runs in the key handler; this drains its message
        assert app.return_value is None


async def test_home_help_item_opens_the_full_screen_guide() -> None:
    """``2`` pushes the user guide; ``escape`` returns to the menu."""
    app = SwarmyHome(start_dir=Path("/tmp"))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await wait_until(pilot, partial(_guide_is_rendered, app), what="the guide rendered")
        assert isinstance(app.screen, UserGuideScreen)
        viewer = app.screen.query_one("#guide-viewer", MarkdownViewer)
        assert list(viewer.query("MarkdownBlock"))
        viewer.focus()
        await pilot.press("pagedown")

        def the_page_scrolled() -> bool:
            return viewer.scroll_target_y > 0

        await wait_until(pilot, the_page_scrolled, what="the guide scrolled down")
        await pilot.press("escape")
        await wait_until(pilot, partial(_menu_is_back, app), what="the menu came back")
        assert not isinstance(app.screen, UserGuideScreen)


async def test_home_new_scan_item_opens_the_picker_and_cancel_returns() -> None:
    """``1`` pushes the config picker; ``escape`` returns to the menu."""
    app = SwarmyHome(start_dir=Path("/tmp"))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("1")
        await wait_until(pilot, partial(_picker_is_up, app), what="the picker opened")
        assert isinstance(app.screen, ConfigPickerScreen)
        await pilot.press("escape")
        await wait_until(pilot, partial(_menu_is_back, app), what="the menu came back")
        assert not isinstance(app.screen, ConfigPickerScreen)


# ---------------------------------------------------------------------------
# The config picker
# ---------------------------------------------------------------------------


def test_yaml_directory_tree_keeps_directories_and_yaml_only(tmp_path: Path) -> None:
    """The picker filter hides everything but directories and *.yaml / *.yml."""
    tree = _YamlDirectoryTree(tmp_path)
    yaml_file = tmp_path / "a.yaml"
    yml_file = tmp_path / "b.yml"
    txt_file = tmp_path / "c.txt"
    subdirectory = tmp_path / "sub"
    for path in (yaml_file, yml_file, txt_file):
        path.write_text("x", encoding="utf-8")
    subdirectory.mkdir()
    assert list(tree.filter_paths([yaml_file, yml_file, txt_file, subdirectory])) == [
        yaml_file,
        yml_file,
        subdirectory,
    ]


async def test_picker_accepts_a_yaml_config_from_the_input(tmp_path: Path) -> None:
    """A typed path + enter dismisses the picker with the resolved config path."""
    config = tmp_path / "session.yaml"
    config.write_text("target:\n  base_url: 'http://127.0.0.1:9/'\n", encoding="utf-8")
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("1")
        await wait_until(pilot, partial(_picker_is_up, app), what="the picker opened")
        assert isinstance(app.screen, ConfigPickerScreen)
        path_input = app.screen.query_one("#picker-path", Input)
        path_input.focus()
        path_input.value = str(config)
        await pilot.press("enter")

        def the_config_was_chosen() -> bool:
            return app.return_value == config.resolve()

        await wait_until(pilot, the_config_was_chosen, what="the typed config was chosen")
        assert app.return_value == config.resolve()


async def test_picker_rejects_a_non_yaml_file(tmp_path: Path) -> None:
    """A .txt path keeps the dialog open and explains the problem inline."""
    bad = tmp_path / "notes.txt"
    bad.write_text("not a config", encoding="utf-8")
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("1")
        await wait_until(pilot, partial(_picker_is_up, app), what="the picker opened")
        screen = app.screen
        assert isinstance(screen, ConfigPickerScreen)
        path_input = screen.query_one("#picker-path", Input)
        path_input.focus()
        path_input.value = str(bad)
        await pilot.press("enter")

        def the_rejection_is_explained() -> bool:
            return "not a YAML file" in _static_text(screen.query_one("#picker-error", Static))

        await wait_until(pilot, the_rejection_is_explained, what="the error line explained it")
        assert isinstance(app.screen, ConfigPickerScreen)
        assert "not a YAML file" in _static_text(screen.query_one("#picker-error", Static))


async def test_picker_selects_a_file_from_the_tree(tmp_path: Path) -> None:
    """``enter`` on a YAML file in the tree confirms it without the input."""
    config = tmp_path / "session.yaml"
    config.write_text("target:\n  base_url: 'http://127.0.0.1:9/'\n", encoding="utf-8")
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("1")
        await wait_until(pilot, partial(_picker_tree_is_loaded, app), what="the picker tree loaded")
        assert isinstance(app.screen, ConfigPickerScreen)
        tree = app.screen.query_one("#picker-tree", _YamlDirectoryTree)
        tree.focus()
        await pilot.press("down")
        await pilot.press("enter")

        def the_config_was_chosen() -> bool:
            return app.return_value == config.resolve()

        await wait_until(pilot, the_config_was_chosen, what="the tree choice was confirmed")
        assert app.return_value == config.resolve()


# ---------------------------------------------------------------------------
# The existing-session dialog (D49)
# ---------------------------------------------------------------------------

_ARCHIVE: Path = Path("/tmp/swarmy-session-20260102-030405")


def _dialog_app() -> ExistingSessionApp:
    """The dialog app over a sample folder; the archive is a timestamped sibling."""
    return ExistingSessionApp(session_dir=Path("/tmp/swarmy-session"), archive=_ARCHIVE)


async def test_existing_session_dialog_names_the_folder_and_the_archive() -> None:
    """The dialog shows the title, the folder, both choices and where anew moves it."""
    async with _dialog_app().run_test(size=(90, 24)) as pilot:
        await pilot.pause()
        screen = pilot.app.screen
        assert isinstance(screen, ExistingSessionScreen)
        assert "Session already exists" in _static_text(screen.query_one("#exists-title", Static))
        assert "swarmy-session" in _static_text(screen.query_one("#exists-path", Static))
        note = _static_text(screen.query_one("#exists-note", Static))
        assert _ARCHIVE.name in note
        assert "nothing is deleted" in note
        assert [button.label for button in screen.query(Button)] == [
            "Continue existing session",
            "Start session anew",
        ]
        # the framed dialog is centered and narrower than the screen (the App CSS applies)
        assert screen.query_one("#exists-box").size.width < 90
        assert screen.query_one("#exists-box").region.x > 0


async def test_existing_session_dialog_keys_choose_resume_anew_or_cancel() -> None:
    """``1`` continues, ``2`` starts anew, ``enter`` presses the focused button, ``escape`` / ``ctrl+q`` cancel."""
    for key, expected in (
        ("1", ExistingSessionChoice.RESUME),
        ("2", ExistingSessionChoice.ANEW),
        ("enter", ExistingSessionChoice.RESUME),  # the focused "Continue" button
        ("escape", None),
        ("ctrl+q", None),
    ):
        app = _dialog_app()
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            await pilot.press(key)
            if expected is None:  # cancel: the exit leaves nothing to observe but itself
                await pilot.pause()
            else:
                await wait_until(pilot, partial(_dialog_returned, app, expected), what=key)
            assert app.return_value is expected, key


async def test_existing_session_dialog_buttons_take_the_focus_and_enter() -> None:
    """The focus starts on "Continue"; ``tab`` reaches "Start anew"; ``enter`` presses it."""
    app = _dialog_app()
    async with app.run_test(size=(90, 24)) as pilot:
        await pilot.pause()
        resume = app.screen.query_one("#exists-resume", Button)
        anew = app.screen.query_one("#exists-anew", Button)
        assert app.focused is resume
        await pilot.press("tab")
        await pilot.pause()  # the focus moves in the key handler; this drains the repaint
        assert app.focused is anew
        await pilot.press("enter")
        await wait_until(
            pilot,
            partial(_dialog_returned, app, ExistingSessionChoice.ANEW),
            what="the Start anew button chose anew",
        )
        assert app.return_value is ExistingSessionChoice.ANEW


async def test_ask_existing_session_runs_the_dialog_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper runs :class:`ExistingSessionApp` with the folder and the archive."""
    seen: list[tuple[Path, Path]] = []

    async def fake_run_async(self: ExistingSessionApp) -> ExistingSessionChoice | None:
        seen.append((self._session_dir, self._archive))
        return ExistingSessionChoice.RESUME

    monkeypatch.setattr(ExistingSessionApp, "run_async", fake_run_async)
    choice = await ask_existing_session(Path("/tmp/swarmy-session"), archive=_ARCHIVE)
    assert choice is ExistingSessionChoice.RESUME
    assert seen == [(Path("/tmp/swarmy-session"), _ARCHIVE)]
