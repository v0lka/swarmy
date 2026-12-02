"""Integration smoke of the start screen (tui/welcome.py): the menu, the guide, the picker.

The unit tests pin the animation and the widgets; these tests only exercise
the real composed application in the integration suite so its coverage gate
sees the start-screen code paths (the console itself is covered elsewhere).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from textual.css.query import NoMatches
from textual.widgets import Input, MarkdownViewer, OptionList

from swarmy.tui.welcome import ConfigPickerScreen, LogoWidget, SwarmyHome, UserGuideScreen
from tests.helpers.textual import wait_until

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings(
        "ignore:coroutine 'DirectoryTree.watch_path' was never awaited:RuntimeWarning"
    ),
]


async def test_start_screen_shows_the_logo_menu_and_the_guide(tmp_path: Path) -> None:
    """The start screen composes the animated logo and the three-item menu; help opens the guide."""
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#home-logo", LogoWidget).glyph_count > 0
        menu = app.query_one("#home-menu", OptionList)
        assert [option.prompt for option in menu.options] == [
            "1  New scan",
            "2  Help",
            "3  Exit",
        ]
        await pilot.press("2")

        def the_guide_rendered() -> bool:
            # the viewer's table of contents is set only once the last block has mounted
            screen = app.screen
            if not isinstance(screen, UserGuideScreen):
                return False
            try:
                viewer = screen.query_one("#guide-viewer", MarkdownViewer)
            except NoMatches:  # the screen is pushed, its viewer is not mounted yet
                return False
            return bool(viewer.table_of_contents.table_of_contents)

        await wait_until(pilot, the_guide_rendered, what="the guide rendered")
        assert isinstance(app.screen, UserGuideScreen)
        viewer = app.screen.query_one("#guide-viewer", MarkdownViewer)
        assert list(viewer.query("MarkdownBlock"))
        await pilot.press("escape")
        await pilot.pause()


async def test_start_screen_picker_returns_the_chosen_config(tmp_path: Path) -> None:
    """The new-scan dialog validates a YAML config and returns its path to the CLI."""
    config = tmp_path / "session.yaml"
    config.write_text("target:\n  base_url: 'http://127.0.0.1:9/'\n", encoding="utf-8")
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("1")

        def the_picker_is_up() -> bool:
            return isinstance(app.screen, ConfigPickerScreen) and bool(
                app.screen.query("#picker-path")
            )

        await wait_until(pilot, the_picker_is_up, what="the picker opened")
        path_input = app.screen.query_one("#picker-path", Input)
        path_input.focus()
        path_input.value = str(config)
        await pilot.press("enter")

        def the_config_was_chosen() -> bool:
            return app.return_value == config.resolve()

        await wait_until(pilot, the_config_was_chosen, what="the config was chosen")
        assert app.return_value == config.resolve()
