"""Operator console: Textual application, SessionView facade, panels (arch §10).

The console's design tokens (the netprobe palette, the ``swarmy-dark``
theme and the finding-severity traffic light) live in :mod:`swarmy.tui.theme`
and are re-exported here for callers that only need the tokens.
"""

from swarmy.tui.theme import (
    SEVERITY_COLORS,
    SWARMY_DARK,
    THEME_NAME,
    register_swarmy_theme,
    severity_style,
)

__all__ = [
    "SEVERITY_COLORS",
    "SWARMY_DARK",
    "THEME_NAME",
    "register_swarmy_theme",
    "severity_style",
]
