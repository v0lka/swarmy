"""The agent strip above the chat: one chip per transcript source (arch §10.1).

:class:`AgentStrip` mirrors :meth:`TuiState.agent_chips` — the orchestrator,
then every delegation of the session in ``TaskRequested`` order, numbered per
subagent type (``crawler #1``, ``crawler #2``) — as clickable ``Static``
chips: a green ``●`` on a live delegation, a muted ``○ … ✓`` / ``✗`` on a
finished one, a ⏸ badge while an approval is pending for a running
delegation (best effort), and the short id/description as the tooltip. The
strip rebuilds its chips only when the chip set changes (a delegation appears
or vanishes); status and selection changes update the existing widgets in
place. A click posts :class:`AgentSelected`; ``ctrl+t`` / ``ctrl+shift+t``
cycle the chips from anywhere and ``left`` / ``right`` while the strip has
the focus (the app owns the selection — the strip never mutates the state).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from rich.markup import escape
from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal
from textual.message import Message
from textual.widgets import Static

from swarmy.tui.state import ORCHESTRATOR, AgentChip

if TYPE_CHECKING:
    from textual import events
    from textual.app import ComposeResult

    from swarmy.tui.state import TuiState


class AgentSelected(Message):
    """The operator picked a chip (bubbles from the strip to the app)."""

    def __init__(self, agent: str, delegation: str = "") -> None:
        """Name the subagent type and the exact delegation (``""``: the orchestrator)."""
        self.agent = agent
        self.delegation = delegation
        super().__init__()


def chip_markup(chip: AgentChip) -> str:
    """The chip's rich markup: the status dot, the label, the outcome/pending badge.

    Live delegations carry a green ``●`` (``$success``); finished ones are
    muted through the chip's own color, with a hollow ``○`` and ``✓`` (or a
    red ``✗`` for a failure); a running delegation with a pending approval
    wears ``⏸`` (``$warning``). Theme variables, never literals (tui/theme).
    """
    label = escape(chip.label)
    if chip.key == ORCHESTRATOR or chip.status == "running":
        text = f"[$success]●[/] {label}"
    elif chip.status == "failed":
        text = f"○ {label} [$error]✗[/]"
    else:
        text = f"○ {label} ✓"
    if chip.pending:
        text += " [$warning]⏸[/]"
    return text


class AgentChipView(Static):
    """One chip of the agent strip: a click posts :class:`AgentSelected`."""

    def __init__(self, chip: AgentChip, *, selected: bool) -> None:
        """Render ``chip``; ``selected`` lights the chip up."""
        super().__init__(chip_markup(chip), classes="agent-chip", markup=True)
        self.chip = chip
        # A Rich ``Text`` is never parsed as console markup: the tooltip
        # carries the orchestrator's ``task(description=…)`` — target-influenced
        # text — and a ``[/]`` in it would crash the tooltip Static (arch §6.8).
        self.tooltip = Text(chip.tooltip)
        self.set_selected(selected)

    @property
    def chip_key(self) -> str:
        """The chip's identity in ``TuiState`` (``orchestrator`` / correlation id)."""
        return self.chip.key

    @property
    def agent(self) -> str:
        """The chip's subagent type (``orchestrator`` on the orchestrator chip)."""
        return self.chip.subagent

    @property
    def label(self) -> str:
        """The chip's label as displayed (``crawler #1``)."""
        return self.chip.label

    def update_chip(self, chip: AgentChip, *, selected: bool) -> None:
        """Refresh the chip's status/tooltip/selection in place (no DOM churn)."""
        self.chip = chip
        self.update(chip_markup(chip))
        self.tooltip = Text(chip.tooltip)
        self.set_selected(selected)

    def set_selected(self, selected: bool) -> None:
        """Toggle the chip's selected look (no DOM churn: classes only)."""
        (self.add_class if selected else self.remove_class)("-selected")

    def on_click(self, event: events.Click) -> None:
        """A click selects the agent (mouse: chips)."""
        event.stop()
        delegation = "" if self.chip.key == ORCHESTRATOR else self.chip.key
        self.post_message(AgentSelected(self.chip.subagent, delegation))


class AgentStrip(Horizontal, can_focus=True):
    """The agent strip above the chat: one chip per transcript source.

    The orchestrator first, then one chip per delegation in ``TaskRequested``
    order (:meth:`TuiState.agent_chips`). The chip set is rebuilt only when
    it changes — a delegation appears or vanishes — and every other refresh
    (a completion, an approval, a selection) updates the existing widgets in
    place, so a chip under the mouse never loses its hover. ``left`` /
    ``right`` cycle the inspected agent while the strip has the focus
    (``ctrl+t`` anywhere).
    """

    BINDINGS: ClassVar[list] = [
        Binding("left", "app.previous_agent", "Previous agent", show=False),
        Binding("right", "app.next_agent", "Next agent", show=False),
    ]

    def __init__(self) -> None:
        """Start with no chips (the first refresh mounts them)."""
        super().__init__(id="agent-ribbon")
        self._keys: tuple[str, ...] = ()
        self._chips: list[AgentChipView] = []

    def compose(self) -> ComposeResult:
        """The fixed label; the chips are mounted by :meth:`refresh_agents`."""
        yield Static("inspect:", classes="agent-ribbon-label", markup=False)

    @property
    def chips(self) -> tuple[AgentChipView, ...]:
        """The chip widgets in strip order."""
        return tuple(self._chips)

    def refresh_agents(self, state: TuiState) -> None:
        """Mirror the state's chips and the selected one (classes/text only if unchanged)."""
        chips = state.agent_chips()
        # ``selected_chip`` rebuilds the chip list (three passes over the feed)
        # on every call: resolve it once per repaint, never once per chip.
        selected = state.selected_chip()
        selected_key = selected.key if selected is not None else None
        keys = tuple(chip.key for chip in chips)
        if keys != self._keys:
            self._keys = keys
            self.remove_children(AgentChipView)
            self._chips = [AgentChipView(chip, selected=chip.key == selected_key) for chip in chips]
            if self._chips:
                self.mount_all(self._chips)
            return
        for widget, chip in zip(self._chips, chips, strict=True):
            widget.update_chip(chip, selected=chip.key == selected_key)
