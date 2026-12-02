"""Integration smoke of the start screen (tui/welcome.py): the menu, the guide, the picker.

The unit tests pin the animation and the widgets; these tests only exercise
the real composed application in the integration suite so its coverage gate
sees the start-screen code paths (the console itself is covered elsewhere).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from textual.widgets import Input, MarkdownViewer, OptionList

from swarmy.tui.welcome import LogoWidget, SwarmyHome, UserGuideScreen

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
        await pilot.pause(0.3)
        assert app.query_one("#home-logo", LogoWidget).glyph_count > 0
        menu = app.query_one("#home-menu", OptionList)
        assert [option.prompt for option in menu.options] == [
            "1  New scan",
            "2  Help",
            "3  Exit",
        ]
        await pilot.press("2")
        await pilot.pause(2.0)
        assert isinstance(app.screen, UserGuideScreen)
        viewer = app.screen.query_one("#guide-viewer", MarkdownViewer)
        assert list(viewer.query("MarkdownBlock"))
        await pilot.press("escape")
        await pilot.pause(0.2)


async def test_start_screen_picker_returns_the_chosen_config(tmp_path: Path) -> None:
    """The new-scan dialog validates a YAML config and returns its path to the CLI."""
    config = tmp_path / "session.yaml"
    config.write_text("target:\n  base_url: 'http://127.0.0.1:9/'\n", encoding="utf-8")
    app = SwarmyHome(start_dir=tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.2)
        await pilot.press("1")
        await pilot.pause(0.6)
        path_input = app.screen.query_one("#picker-path", Input)
        path_input.focus()
        path_input.value = str(config)
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert app.return_value == config.resolve()
