"""The ``f1`` key reference modal (arch §10.1, roadmap t623; userguide §6.1).

:class:`HelpModal` is a ``ModalScreen`` over the console: the title
"swarmy — keys", the ``global`` / ``chat`` / ``tabs`` sections, the keys of
the ACTIVE tab (chosen when the modal opens) and an ``about`` block (version,
strictness profile, autonomy mode). ``f1`` and ``escape`` close it; every
other key is swallowed by the modal (:meth:`HelpModal.check_consume_key`),
so the console beneath does not react to a key meant for the reference —
``ctrl+q`` stays live, quitting works from anywhere.

The modal is a screen, not a pause. The session worker keeps folding bus
batches into ``TuiState`` and repainting the panels of the suspended screen,
so after the modal closes every event that arrived meanwhile is on screen —
and a HITL request that queued meanwhile can be decided right away.

:data:`KEYS` is the single source of the key table: one context name to its
``(key, action)`` rows. ``global``, ``chat`` and ``tabs`` are always shown;
the fourth section is ``KEYS[active_tab]`` — the tab the strip shows as
active when the modal opens. While Chat is the active tab the chat section
is that section (no table is shown twice).
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _distribution_version
from typing import TYPE_CHECKING, ClassVar, Final

from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import Static

from swarmy.tui.state import CHAT_TAB

if TYPE_CHECKING:
    from textual import events
    from textual.app import ComposeResult


def _installed_version() -> str:
    """The version of the installed ``swarmy`` distribution (the about block).

    Read from the package metadata rather than the root package: ``tui``
    imports nothing from ``swarmy`` beyond its allowlist (arch §2.5).
    """
    try:
        return _distribution_version("swarmy")
    except PackageNotFoundError:  # pragma: no cover - the console runs installed
        return "unknown"


#: Key to action per context (userguide §6.1): the three fixed sections plus
#: one entry per tab id (``swarmy.tui.state.TAB_IDS``), so the active tab's
#: section always resolves. The rows are rendered in this order.
KEYS: Final[dict[str, tuple[tuple[str, str], ...]]] = {
    "global": (
        ("f1", "this help (f1 / esc closes)"),
        ("ctrl+q", "quit (WAL checkpoint, session release)"),
        ("tab / shift+tab", "cycle focus: chat input → agents → tabs → panel"),
        ("ctrl+t / ctrl+shift+t", "next / previous agent chip (← / → on the strip)"),
        ("1 … 8", "the tabs in strip order (Chat only while stacked)"),
        ("any printable", "start a chat message from any focus"),
    ),
    "chat": (
        ("enter / shift+enter", "send (a selected chip: nudge it) / newline (ctrl+j)"),
        ("↑ / ↓ · esc", "draft edges: history · transcript: scroll · esc: leave"),
    ),
    "tabs": (("ctrl+← / ctrl+→", "previous / next tab (← / → while the strip is focused)"),),
    CHAT_TAB: (
        ("enter / shift+enter", "send (selected chip: nudge) / newline (ctrl+j)"),
        ("↑ / ↓", "first/last line: message history · else move the cursor"),
        ("esc", "leave the field (nudge mode: back to the orchestrator)"),
        ("↑ / ↓ (transcript)", "scroll the transcript"),
        ("ctrl+t / ctrl+shift+t", "next / previous agent chip (click a chip to inspect it)"),
    ),
    "panel-activity": (
        ("↑ / ↓", "move the delegation cursor"),
        (
            "tab",
            "reach the feed filter chips (enter presses one): all, http, task, guardrail, memory",
        ),
    ),
    "panel-findings": (
        ("↑ / ↓", "move the finding cursor"),
        ("enter", "open the raw finding card"),
        ("v", "open the card's evidence files in the raw viewer (esc closes)"),
    ),
    "panel-endpoints": (
        ("↑ / ↓", "move the endpoint cursor (the detail card follows)"),
        ("tab", "reach the filter chips (enter presses, space ticks): status, out of scope only"),
    ),
    "panel-trees": (
        ("↑ / ↓", "move the node cursor"),
        ("space", "collapse / expand the node"),
        ("enter", "open the finding card of a finding node"),
    ),
    "panel-plans": (("—", "no keys of its own: todos and statistics are read-only"),),
    "panel-approvals": (
        ("↑ / ↓", "move the request cursor"),
        ("enter", "open the request's HITL card (approve / edit / reject there)"),
    ),
    "panel-session": (("—", "no keys of its own: the session summary is read-only"),),
}

#: The strip's label of every tab (the title of the active tab's section).
TAB_LABELS: Final[dict[str, str]] = {
    CHAT_TAB: "Chat",
    "panel-activity": "Activity",
    "panel-findings": "Findings",
    "panel-endpoints": "Endpoints",
    "panel-trees": "Attack Trees",
    "panel-plans": "Plan",
    "panel-approvals": "Approvals",
    "panel-session": "Session",
}

#: Width of the key column of the table (the longest key fits with a margin).
_KEY_COLUMN: Final[int] = 16

#: The suffix of the active tab's section title.
_ACTIVE_SUFFIX: Final[str] = " — active tab"


def about_line(profile: str, mode: str) -> str:
    """The ``about`` block: version, strictness profile, autonomy mode."""
    return f"swarmy {_installed_version()} · profile {profile} · mode {mode}"


def sections(active_tab: str) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """The sections in display order: global, chat, tabs, the active tab's.

    While Chat is the active tab its rows (transcript, agent inspection)
    already are the chat section, so the table is not shown twice.
    """
    if active_tab == CHAT_TAB:
        return (
            ("global", KEYS["global"]),
            ("tabs", KEYS["tabs"]),
            (TAB_LABELS[CHAT_TAB] + _ACTIVE_SUFFIX, KEYS[CHAT_TAB]),
        )
    return (
        ("global", KEYS["global"]),
        ("chat", KEYS["chat"]),
        ("tabs", KEYS["tabs"]),
        (TAB_LABELS[active_tab] + _ACTIVE_SUFFIX, KEYS[active_tab]),
    )


def help_text(active_tab: str) -> Content:
    """The key table of :func:`sections` as one Textual content (a blank line between sections).

    Built as Textual content markup (``$title`` names the theme's title
    color, like every other color of the console); the registry's strings
    are escaped so a bracket in a row could never open a tag. No trailing
    newline: the table is sized to its rows (it fits a 23-row terminal).
    """
    parts: list[str] = []
    for index, (title, rows) in enumerate(sections(active_tab)):
        if index:
            parts.append("\n")
        parts.append(f"[bold $title]{escape(title)}[/]\n")
        for key, action in rows:
            parts.append(f"[b]{escape(' ' + key.ljust(_KEY_COLUMN))}[/]{escape(action)}\n")
    return Content.from_markup("".join(parts).rstrip("\n"))


class HelpModal(ModalScreen[None]):
    """The ``f1`` key reference; ``f1`` / ``escape`` close it.

    Every other key is swallowed (:meth:`check_consume_key`): the console
    beneath keeps its state — the digit keys do not switch tabs behind the
    reference — except ``ctrl+q``, which quits from anywhere. The session
    itself never pauses: the worker and the panel repaints of the suspended
    screen go on, so nothing that arrived meanwhile is lost from view.

    The box is a ``VerticalScroll`` with a fixed width (a ``Content`` has no
    intrinsic width for ``auto``) and an auto height capped at the screen:
    the whole table fits a 23-row terminal, a shorter one scrolls it with
    ``↑``/``↓`` (the box takes the modal's auto focus for exactly that).
    """

    CSS = """
    HelpModal { align: center middle; }
    #help-box {
        width: 78;
        height: auto;
        max-height: 100%;
        border: round $border;
        padding: 0 1;
        background: $surface;
    }
    #help-title { text-style: bold; color: $title; }
    #help-about { color: $text-muted; }
    """

    #: The scroll box takes the focus so the arrow keys scroll an overflowing table.
    AUTO_FOCUS: ClassVar[str | None] = "#help-box"

    BINDINGS: ClassVar[list] = [
        Binding("f1", "dismiss", "Close", show=False, priority=True),
        Binding("escape", "dismiss", "Close", show=False, priority=True),
    ]

    #: The keys that reach the console beneath: the two that close the modal
    #: (its own bindings are never filtered) and quit, which works everywhere.
    PASSTHROUGH_KEYS: ClassVar[frozenset[str]] = frozenset({"f1", "escape", "ctrl+q"})

    def __init__(self, *, active_tab: str, profile: str, mode: str) -> None:
        """Bind the active tab (its section), the profile and the mode (about)."""
        super().__init__()
        self.active_tab = active_tab
        self.profile = profile
        self.mode = mode

    def compose(self) -> ComposeResult:
        """One framed box: title, about and the key table."""
        with VerticalScroll(id="help-box"):
            yield Static("swarmy — keys", id="help-title", markup=False)
            yield Static(about_line(self.profile, self.mode), id="help-about", markup=False)
            yield Static(help_text(self.active_tab), id="help-body")

    def check_consume_key(self, key: str, character: str | None) -> bool:
        """Swallow every key but the close keys and ``ctrl+q``.

        Textual drops the App's bindings of a consumed key from the modal's
        binding chain, so a digit typed over the reference does not switch
        the tab beneath it (the same mechanism ``Input`` uses for text).
        """
        del character
        return key not in self.PASSTHROUGH_KEYS

    def on_key(self, event: events.Key) -> None:
        """The modal handles its keys itself; nothing bubbles to the console."""
        event.stop()
