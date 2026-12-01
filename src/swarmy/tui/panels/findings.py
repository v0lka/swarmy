"""Findings panel: severity-colored finding table, raw finding card, evidence viewer (T4.2.3 / t642).

Since the console redesign (spec D46(3)) the former "Findings & Endpoints"
panel is two tabs: this one carries the findings only, the endpoint map lives
in its own tab (``panels/endpoints.py``). Data comes from the ``TuiState``
snapshot cache (``state.findings``), so a re-render costs no I/O and is
skipped entirely while the cached rows are unchanged (the §5.3 coalescing
contract — only redundant rebuilds are dropped).

The §6.8 boundary lives HERE by design (arch §6.8: "the TUI shows raw finding
values (for pentester verification) and masked ones — in event feeds/chat"):
the table and the card show the finding's own values from memory — no
digests — and the structured fields and evidence paths are rendered exactly
as stored. "Raw" never means "unmasked secrets": the free-text fields (title,
reproduction steps, description) still pass through the display projector
bound by the app (operator secrets masked, §6.8 untrusted markers rendered as
a red background) — the AGENTS.md security rule holds on every surface.

Rows are sorted by severity (critical first; the id breaks ties) and keep the
cursor's finding across refreshes. ``enter`` on a row (or a click) posts
:class:`FindingCardRequested`; the app resolves the raw finding + evidence
paths through the facade and hands them back via :meth:`FindingsPanel.show_card`
— the attack-trees panel requests the same message for its node → finding
transition (arch §10.1), and the card parks the cursor on that finding's row.
``v`` opens the card's evidence in :class:`EvidenceViewer`: a read-only modal
that reads the file from ``evidence/`` **unmasked** (SECURITY.md D21: evidence
is byte-exact by design and the pentester verifies against it; the header keeps
the raw/untrusted provenance visible), ``left``/``right`` move between the files
of the finding, ``escape`` closes. The tab label carries the finding count.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final, NamedTuple

from rich.console import Group
from rich.table import Column
from rich.table import Table as RichTable
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static, Tab, TextArea
from textual.widgets.data_table import RowDoesNotExist

from swarmy.memory.models import Severity
from swarmy.tui.theme import severity_style

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from textual import events
    from textual.app import ComposeResult

    from swarmy.memory.models import Finding
    from swarmy.tui.state import SessionView, TuiState

#: Sort rank of the severities: the enum's declaration order, most severe first.
_SEVERITY_RANK: Final[dict[Severity, int]] = {
    severity: rank for rank, severity in enumerate(Severity)
}

#: The bare label of the Findings tab (the app's right-hand strip entry).
TAB_LABEL: Final[str] = "Findings"

#: The viewer renders at most this many bytes of one file — evidence bodies
#: reach the session ``max_body_bytes`` (5 MiB by default), far more than a
#: terminal widget should be handed; the rest is named in an explicit note
#: and the path stays on screen for the operator's own editor.
EVIDENCE_VIEW_MAX_BYTES: Final[int] = 1 << 20

#: The card's hint while no finding is selected.
_CARD_HINT: Final[str] = "select a finding row (enter) to open the card"


def sorted_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Findings ordered by severity (critical first), the id breaking ties."""
    return sorted(findings, key=lambda finding: (_SEVERITY_RANK[finding.severity], finding.id))


def tab_label(count: int) -> str:
    """The Findings tab label with the finding count (the bare label when zero)."""
    return f"{TAB_LABEL} ({count})" if count > 0 else TAB_LABEL


def _control_pictures() -> dict[int, str]:
    """Code point → what the viewer draws instead of it.

    C0 controls become their control pictures (``␛`` for ESC, ``␀`` for NUL)
    except TAB and LF, which stay themselves; DEL gets ``␡``; the C1 range has
    no pictures and is drawn as ``?``. A terminal escape sequence inside a
    target response thus never reaches the terminal — it is *shown*.
    """
    pictures = {code: chr(0x2400 + code) for code in range(0x20) if code not in (0x09, 0x0A)}
    pictures[0x7F] = "\u2421"
    pictures.update(dict.fromkeys(range(0x80, 0xA0), "?"))
    return pictures


#: The translate table of :func:`display_text`.
_CONTROL_PICTURES: Final[dict[int, str]] = _control_pictures()


class EvidenceText(NamedTuple):
    """One evidence file as the viewer shows it: the text and the size facts."""

    text: str
    size: int  # bytes on disk
    shown: int  # bytes rendered (cut at EVIDENCE_VIEW_MAX_BYTES)
    error: str = ""  # why nothing was read ("" when the file was read)


def display_text(data: bytes) -> str:
    """Bytes → the text the viewer draws (UTF-8, CRLF → LF, controls as pictures).

    Undecodable bytes become U+FFFD — the viewer is a text window on raw
    bytes, not a decoder with opinions; ``\r\n``/``\r`` line ends are shown as
    ``\n`` (an HTTP evidence file is a CRLF document, the ``␍`` at every line
    end would be noise).
    """
    text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROL_PICTURES)


def read_evidence(path: str | Path) -> EvidenceText:
    """Read one evidence file RAW (no masking, no projector — arch §6.8 / D21).

    Only the first :data:`EVIDENCE_VIEW_MAX_BYTES` are read (the real size
    comes from the file itself); the rest is named in an explicit truncation
    note. An unreadable file yields an ``error`` instead of raising: the
    viewer shows the path and the reason, the console stays up.
    """
    try:
        with Path(path).open("rb") as handle:
            # Only the budget is read, never the whole file: evidence bodies
            # reach the session ``max_body_bytes`` (5 MiB by default) and the
            # viewer shows 1 MiB of them. The size comes from the open handle
            # (``fstat``), so the note names the file that was actually read.
            size = os.fstat(handle.fileno()).st_size
            shown = handle.read(EVIDENCE_VIEW_MAX_BYTES)
    except OSError as exc:
        return EvidenceText("", 0, 0, error=f"cannot read evidence file: {exc.strerror or exc}")
    text = display_text(shown)
    if len(shown) < size:
        text += (
            f"\n\n[view truncated: showing the first {len(shown)} of {size} bytes"
            " — open the file itself for the rest]"
        )
    return EvidenceText(text, size, len(shown))


def _cursor_key(table: DataTable) -> str | None:
    """The row key under the table cursor (``None`` on an empty table)."""
    row = table.cursor_row
    if not 0 <= row < table.row_count:
        return None
    return table.coordinate_to_cell_key(Coordinate(row, 0)).row_key.value


def _move_cursor_to(table: DataTable, key: str | None) -> None:
    """Park the cursor on the row with that key (no-op when the row is gone).

    ``animate=False``: a rebuild parks the cursor on the same row it was on,
    and a scroll animation for a row that did not move is a repaint per
    batch for nothing.
    """
    if key is None:
        return
    try:
        row = table.get_row_index(key)
    except RowDoesNotExist:
        return
    table.move_cursor(row=row, animate=False)


class FindingCardRequested(Message):
    """A row (or a tree node) asked for the raw card of one finding."""

    def __init__(self, finding_id: int) -> None:
        """Carry the requested finding id up to the app."""
        super().__init__()
        self.finding_id = finding_id


class EvidenceViewer(ModalScreen[None]):
    """Read-only viewer of one finding's raw evidence files (arch §10.1).

    ``escape`` closes it; ``left``/``right`` move between the files (clamped
    at the ends); the ``TextArea`` is read-only — selecting and copying
    (``ctrl+c``) is all the operator can do with the text. The bindings sit on
    the screen with ``priority`` so they beat the ``TextArea``'s own cursor
    bindings (Textual checks App → Screen first, then the focused widget up).
    """

    CSS = """
    EvidenceViewer { align: center middle; background: $background 60%; }
    #evidence-box { width: 92%; height: 92%; border: round $border; padding: 0 1; background: $surface; }
    #evidence-title { height: auto; color: $title; text-style: bold; }
    #evidence-meta { height: 1; color: $text-muted; }
    #evidence-text { height: 1fr; border: round $border; }
    #evidence-hint { dock: bottom; height: 1; color: $text-muted; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("escape", "dismiss", "Close", priority=True),
        Binding("left", "previous_file", "Previous file", priority=True),
        Binding("right", "next_file", "Next file", priority=True),
    ]

    def __init__(self, paths: Sequence[str], *, index: int = 0) -> None:
        """Bind the finding's evidence paths (absolute) and the one to open first."""
        super().__init__()
        if not paths:
            raise ValueError("an evidence viewer needs at least one path")
        self.paths = tuple(paths)
        self.index = min(max(index, 0), len(self.paths) - 1)

    def compose(self) -> ComposeResult:
        """Provenance header, the raw text, the key hint."""
        content = read_evidence(self.paths[self.index])
        with Vertical(id="evidence-box"):
            yield Static(self._title(), id="evidence-title", markup=False)
            yield Static(self._meta(content), id="evidence-meta", markup=False)
            yield TextArea(
                content.text if not content.error else f"[{content.error}]",
                id="evidence-text",
                read_only=True,
                soft_wrap=False,
                show_line_numbers=False,
            )
            yield Static("←/→ file · esc close · ctrl+c copy", id="evidence-hint", markup=False)

    def on_mount(self) -> None:
        """Give the text the focus (its scroll/selection keys); the screen keys stay live."""
        self.query_one("#evidence-text", TextArea).focus()

    @property
    def path(self) -> str:
        """The file on screen."""
        return self.paths[self.index]

    def action_previous_file(self) -> None:
        """``left``: the previous evidence file (stays on the first one)."""
        self.index = max(0, self.index - 1)
        self.show_file()

    def action_next_file(self) -> None:
        """``right``: the next evidence file (stays on the last one)."""
        self.index = min(len(self.paths) - 1, self.index + 1)
        self.show_file()

    def show_file(self) -> None:
        """Render the current file: path + provenance on top, the raw text below."""
        content = read_evidence(self.path)
        self.query_one("#evidence-title", Static).update(self._title())
        self.query_one("#evidence-meta", Static).update(self._meta(content))
        area = self.query_one("#evidence-text", TextArea)
        area.text = content.text if not content.error else f"[{content.error}]"
        area.move_cursor((0, 0))

    def _title(self) -> str:
        """The header: which file of the finding, and its absolute path."""
        return f"evidence {self.index + 1}/{len(self.paths)} — {self.path}"

    @staticmethod
    def _meta(content: EvidenceText) -> str:
        """The one-line provenance/size note under the title."""
        if content.error:
            return f"raw evidence · {content.error}"
        note = "raw · untrusted target traffic · shown unmasked (§6.8)"
        note += f" · {content.size} bytes"
        if content.shown < content.size:
            note += f" · view cut at {content.shown} bytes"
        return note


class FindingsTable(DataTable):
    """The finding table: one click on ANY row selects it (the card opens at once).

    Textual's DataTable posts ``RowSelected`` only for ``enter`` or a click on
    the row the cursor already sits on — a first click on another row merely
    moves the cursor. The operator clicked a finding on purpose, so the click
    selects it right away; the base handler still runs and parks the cursor.
    """

    def on_click(self, event: events.Click) -> None:
        """Post ``RowSelected`` for the clicked row (the base class moves the cursor)."""
        row_index = event.style.meta.get("row")
        if not isinstance(row_index, int) or not 0 <= row_index < self.row_count:
            return  # the header, or the empty space below the rows
        if row_index == self.cursor_coordinate.row:
            return  # already under the cursor: the base posts RowSelected itself
        row = self.ordered_rows[row_index]
        self.post_message(DataTable.RowSelected(self, row_index, row.key))


class FindingsPanel(Vertical):
    """The severity-colored finding table (sorted) over the scrollable raw card."""

    BORDER_TITLE = "Findings (enter: card · v: evidence)"

    # ``priority``: Textual runs the app's type-anywhere ``on_key`` and the
    # non-priority binding check for one and the same key event, so a plain
    # binding would open the viewer AND type ``v`` into the chat draft (which
    # then takes the focus). A priority binding is served before the key is
    # forwarded at all — only widgets inside this panel ever hit it.
    BINDINGS: ClassVar[list] = [
        Binding("v", "open_evidence", "Evidence", key_display="v", priority=True)
    ]

    def __init__(self, widget_id: str, masker: Callable[[str], Text]) -> None:
        """Start with no selected finding (the card renders a hint)."""
        super().__init__(id=widget_id)
        self.masker = masker
        self.selected_finding: Finding | None = None
        self.evidence_paths: list[str] = []
        self._rendered: tuple[object, ...] | None = None

    def compose(self) -> ComposeResult:
        """The finding table on top, the scrollable card docked below."""
        yield FindingsTable(id="finding-table", cursor_type="row")
        with VerticalScroll(id="finding-card-box"):
            yield Static(_CARD_HINT, id="finding-card", markup=False)

    def on_mount(self) -> None:
        """One-time column setup."""
        self.query_one("#finding-table", DataTable).add_columns(
            "id", "type", "severity", "status", "title"
        )

    # ---- interactions ----

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Request the raw card of the selected finding row (enter or click)."""
        if event.data_table.id == "finding-table" and event.row_key.value is not None:
            self.post_message(FindingCardRequested(int(event.row_key.value)))

    def action_open_evidence(self) -> None:
        """``v``: open the card's evidence files in the read-only raw viewer."""
        if self.selected_finding is None:
            self.notify(
                "open a finding card first (enter on a row)",
                title="Findings",
                severity="warning",
                markup=False,
            )
            return
        if not self.evidence_paths:
            self.notify(
                f"finding #{self.selected_finding.id} records no evidence files",
                title="Findings",
                severity="warning",
                markup=False,
            )
            return
        self.app.push_screen(EvidenceViewer(self.evidence_paths))

    def show_card(self, finding: Finding, evidence_paths: list[str]) -> None:
        """Render the raw card for one facade-resolved finding; park the cursor on its row."""
        self.selected_finding = finding
        self.evidence_paths = evidence_paths
        _move_cursor_to(self.query_one("#finding-table", DataTable), str(finding.id))
        self._render_card(finding)

    # ---- rendering ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Rebuild the table against fresh rows, re-render the card, count the tab.

        The table is rebuilt only when the cached findings changed (a
        fingerprint over every rendered column — the worker repaints on every
        bus batch, a ``clear()`` + ``add_row`` pass per batch re-measures every
        cell for nothing); the card and the tab label follow their own inputs.
        """
        del view  # the snapshot cache carries the rows; the facade is unused here
        self._render_findings(state.findings)
        self._refresh_card(state.findings)
        self._update_tab_label(len(state.findings))

    @staticmethod
    def _fingerprint(findings: Sequence[Finding]) -> tuple[object, ...]:
        """Everything a table rebuild depends on: the rendered columns of every row."""
        return tuple(
            (
                finding.id,
                finding.type.value,
                finding.severity.value,
                finding.status.value,
                finding.title,
            )
            for finding in sorted_findings(findings)
        )

    def _render_findings(self, findings: Sequence[Finding]) -> None:
        """Fill the finding table by severity; the severity cell carries its color."""
        fingerprint = self._fingerprint(findings)
        if fingerprint == self._rendered:
            return
        self._rendered = fingerprint
        table = self.query_one("#finding-table", DataTable)
        cursor = _cursor_key(table)
        table.clear()
        for finding in sorted_findings(findings):
            table.add_row(
                str(finding.id),
                finding.type.value,
                Text(finding.severity.value, style=severity_style(finding.severity)),
                finding.status.value,
                self.masker(finding.title),
                key=str(finding.id),
            )
        _move_cursor_to(table, cursor)

    def _refresh_card(self, findings: Sequence[Finding]) -> None:
        """The card follows the latest row of the selected finding (status/severity)."""
        selected = self.selected_finding
        if selected is None:
            return
        current = selected
        for finding in findings:
            if finding.id == selected.id:
                current = finding
                break
        self.selected_finding = current
        self._render_card(current)

    def _render_card(self, finding: Finding) -> None:
        """Render one finding: header, structured fields, steps, evidence paths.

        The hint lives in ``compose`` — once a card is opened it stays (the
        operator keeps the last finding on screen even if its row vanishes).
        """
        card = self.query_one("#finding-card", Static)
        card.update(Group(self._card_header(finding), self._card_table(finding)))

    def _card_header(self, finding: Finding) -> Text:
        """``#id title`` with the severity in its color (title projected, §6.4)."""
        header = Text()
        header.append(f"#{finding.id} ", style="bold")
        header.append(self.masker(finding.title))
        header.append(f"  {finding.severity.value}", style=severity_style(finding.severity))
        return header

    def _card_table(self, finding: Finding) -> RichTable:
        """The structured fields (as stored) and the projected free text."""
        table = RichTable(
            Column(overflow="fold"),
            Column(overflow="fold"),
            show_header=False,
            show_edge=False,
            padding=(0, 1),
        )
        table.add_row("[bold]status[/]", Text(finding.status.value))
        table.add_row("[bold]class[/]", Text(f"{finding.type.value} / {finding.severity.value}"))
        if finding.endpoint_ref is not None:
            table.add_row("[bold]endpoint[/]", Text(f"#{finding.endpoint_ref}"))
        if finding.cvss_vector:
            table.add_row("[bold]cvss[/]", Text(finding.cvss_vector))
        table.add_row(
            "[bold]created[/]",
            Text(f"{finding.created_by} · {finding.created_at:%Y-%m-%d %H:%M} UTC"),
        )
        table.add_row("[bold]description[/]", self.masker(finding.description))
        table.add_row("[bold]reproduction[/]", self._numbered(finding.reproduction))
        table.add_row(
            "[bold]evidence (v: raw)[/]", self._numbered(self.evidence_paths, literal=True)
        )
        return table

    def _numbered(self, items: Sequence[str], *, literal: bool = False) -> Text:
        """Numbered lines of ``items``; projected unless ``literal`` (paths)."""
        text = Text()
        if not items:
            text.append("none recorded", style="dim")
            return text
        for index, item in enumerate(items, start=1):
            if index > 1:
                text.append("\n")
            text.append(f"{index}. ", style="dim")
            text.append(Text(item) if literal else self.masker(item))
        return text

    def _update_tab_label(self, count: int) -> None:
        """Mirror the finding count in the tab label (``Findings (3)``; bare when zero).

        Only the label changes (class-free, no re-posting when it is already
        right) — the strip is re-laid out on every ``Relabelled`` message, and
        the panel refreshes on every state batch.
        """
        try:
            tab = self.app.query_one(f"#tabs Tab#{self.id}", Tab)
        except NoMatches:
            return
        label = tab_label(count)
        if tab.label_text != label:
            tab.label = label


__all__ = [
    "EVIDENCE_VIEW_MAX_BYTES",
    "TAB_LABEL",
    "EvidenceText",
    "EvidenceViewer",
    "FindingCardRequested",
    "FindingsPanel",
    "FindingsTable",
    "display_text",
    "read_evidence",
    "sorted_findings",
    "tab_label",
]
