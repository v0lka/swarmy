"""t642 — Findings: severity-sorted colored rows, the raw card, the evidence viewer.

Unit tests of the pure pieces (ordering, the tab label, the raw evidence
reader) plus harness tests on a REAL composed session: ``enter`` on a row
opens the card with the finding's own values and evidence paths, ``v`` opens
the read-only raw viewer (``escape`` closes, ``left``/``right`` switch files),
the message the Attack Trees panel posts parks the cursor on that finding,
the cursor survives the periodic rebuild, and the tab label counts the rows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from rich.text import Text
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import make_session, static_text
from textual.app import App
from textual.widgets import DataTable, Static, Tabs, TextArea

from swarmy.core.config import SecretsConfig
from swarmy.memory.models import (
    EndpointDraft,
    EvidenceDraft,
    Finding,
    FindingDraft,
    FindingStatus,
    Severity,
)
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ChatInput
from swarmy.tui.panels import findings as findings_module
from swarmy.tui.panels.findings import (
    EVIDENCE_VIEW_MAX_BYTES,
    EvidenceText,
    EvidenceViewer,
    FindingCardRequested,
    FindingsPanel,
    display_text,
    read_evidence,
    sorted_findings,
    tab_label,
)
from swarmy.tui.panels.trees import TreesPanel
from swarmy.tui.theme import CRITICAL, GOOD, register_swarmy_theme

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from textual.app import ComposeResult

    from swarmy.core.session import Session

pytestmark = pytest.mark.unit

SECRET_VALUE = "op-secret-123"  # the harness's operator secret value


def _finding(finding_id: int, severity: Severity, title: str = "t") -> Finding:
    """A stored-shape Finding (what ``SessionView.finding`` returns)."""
    return Finding(
        id=finding_id,
        type="xss",
        status=FindingStatus.CANDIDATE,
        severity=severity,
        title=title,
        description="d",
        created_by="test",
        created_at=datetime.now(UTC),
    )


async def _seed_finding(
    session: Session,
    *,
    severity: Severity = Severity.HIGH,
    title: str = "reflected XSS",
    description: str = "the q parameter reflects EVIL_XSS_PAYLOAD unescaped",
    files: Mapping[str, bytes] | None = None,
    endpoint_ref: int | None = None,
    cvss_vector: str | None = None,
) -> Finding:
    """One finding with optional raw evidence files under ``evidence/ev-1/``."""
    memory = session.memory
    assert memory is not None
    refs: list[int] = []
    if files:
        unit = session.session_dir / "evidence" / "ev-1"
        unit.mkdir(parents=True, exist_ok=True)
        paths = []
        for name, body in files.items():
            (unit / name).write_bytes(body)
            paths.append(f"evidence/ev-1/{name}")
        evidence = await memory.add_evidence(
            EvidenceDraft(
                kind="http_request_response",
                session_paths=paths,
                metadata={"ts": "now", "tool": "test", "correlation_id": ""},
            )
        )
        refs.append(evidence.id)
    return await memory.save_finding(
        FindingDraft(
            type="xss",
            severity=severity,
            cvss_vector=cvss_vector,
            endpoint_ref=endpoint_ref,
            title=title,
            description=description,
            reproduction=["GET /q?q=EVIL_XSS_PAYLOAD"],
            evidence_refs=refs,
            created_by="test",
        )
    )


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------


def test_sorted_findings_orders_by_severity_then_id() -> None:
    """The traffic light first (critical → info), the id breaks the ties."""
    rows = [
        _finding(1, Severity.LOW),
        _finding(2, Severity.CRITICAL),
        _finding(3, Severity.HIGH),
        _finding(4, Severity.CRITICAL),
    ]
    assert [finding.id for finding in sorted_findings(rows)] == [2, 4, 3, 1]
    assert sorted_findings([]) == []


def test_tab_label_counts_only_when_there_are_findings() -> None:
    """``Findings`` bare at zero — no ``(0)`` noise on the strip."""
    assert tab_label(0) == "Findings"
    assert tab_label(1) == "Findings (1)"
    assert tab_label(12) == "Findings (12)"


def test_display_text_keeps_raw_bytes_visible_and_the_terminal_safe() -> None:
    """CRLF/CR → LF; C0/C1 controls become pictures — an ESC is shown, never sent."""
    raw = "GET / HTTP/1.1\r\nX: a\x1b[31m\x00b\x7f\x9bc\rD\n\te".encode()
    assert display_text(raw) == "GET / HTTP/1.1\nX: a␛[31m␀b␡?c\nD\n\te"
    assert display_text(b"\xff") == "\ufffd"  # undecodable → U+FFFD, nothing hidden


def test_read_evidence_is_raw_unmasked_and_unprojected(tmp_path: Path) -> None:
    """Evidence is byte-exact by design (D21): the operator's secret in the file stays."""
    path = tmp_path / "request.txt"
    body = f"Authorization: Bearer {SECRET_VALUE}\r\n\r\nEVIL_XSS_PAYLOAD".encode()
    path.write_bytes(body)
    content = read_evidence(path)
    assert content.error == ""
    assert (content.size, content.shown) == (len(body), len(body))
    assert content.text == f"Authorization: Bearer {SECRET_VALUE}\n\nEVIL_XSS_PAYLOAD"


def test_read_evidence_cuts_the_view_with_an_explicit_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beyond the view cap the text names what was cut and how big the file is."""
    path = tmp_path / "big.txt"
    path.write_bytes(b"0123456789abcdef")
    monkeypatch.setattr(findings_module, "EVIDENCE_VIEW_MAX_BYTES", 6)
    content = read_evidence(path)
    assert content.text == (
        "012345\n\n[view truncated: showing the first 6 of 16 bytes"
        " — open the file itself for the rest]"
    )
    assert (content.size, content.shown) == (16, 6)
    assert EVIDENCE_VIEW_MAX_BYTES == 1 << 20  # the default view cap: 1 MiB


def test_read_evidence_reports_an_unreadable_file_instead_of_raising(tmp_path: Path) -> None:
    """A missing file (or a directory) is a message in the viewer, not a crash."""
    missing = read_evidence(tmp_path / "missing.txt")
    assert (missing.text, missing.size, missing.shown) == ("", 0, 0)
    assert missing.error.startswith("cannot read evidence file")
    assert read_evidence(tmp_path).error.startswith("cannot read evidence file")


def test_evidence_viewer_needs_a_path_and_clamps_the_index() -> None:
    """The viewer refuses an empty list and clamps the requested start index."""
    with pytest.raises(ValueError, match="at least one path"):
        EvidenceViewer([])
    viewer = EvidenceViewer(["a", "b"], index=9)
    assert (viewer.index, viewer.path) == (1, "b")
    assert EvidenceViewer(["a"], index=-3).index == 0


# ---------------------------------------------------------------------------
# The panel on a real session (harness)
# ---------------------------------------------------------------------------


async def test_rows_are_severity_sorted_with_colored_severity_and_the_tab_counts(
    tmp_path: Path,
) -> None:
    """AC: rows colored by severity, sorted; the title is literal; the tab counts."""
    session = await make_session(tmp_path)
    memory = session.memory
    assert memory is not None
    await memory.upsert_endpoint(EndpointDraft(host="h", method="GET", path="/a"))
    low = await _seed_finding(session, severity=Severity.LOW, title="low one")
    critical = await _seed_finding(session, severity=Severity.CRITICAL, title="[/etc/passwd] read")
    high = await _seed_finding(session, severity=Severity.HIGH, title="high one")
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await pilot.press(
            "3"
        )  # the Findings tab first: only a shown panel renders (dirty-tab model)
        panel = app.query_one("#panel-findings", FindingsPanel)
        table = panel.query_one("#finding-table", DataTable)
        keys = [key.value for key in table.rows]
        assert keys == [str(critical.id), str(high.id), str(low.id)]  # severity, then id
        cells = {key.value: table.get_row(key) for key in table.rows}
        severity_cell = cells[str(critical.id)][2]
        assert isinstance(severity_cell, Text)
        assert severity_cell.plain == "critical"
        assert severity_cell.style == CRITICAL  # the theme's traffic light
        assert cells[str(low.id)][2].style == GOOD
        # the title is a literal Text: a markup-looking title never injects styles
        title_cell = cells[str(critical.id)][4]
        assert isinstance(title_cell, Text)
        assert title_cell.plain == "[/etc/passwd] read"
        # D46(3): the endpoint map is its own tab — nothing of it renders here
        assert not panel.query("#endpoint-table")
        assert not panel.query("#endpoints-table")
        # the tab label carries the count
        assert app.query_one("#tabs", Tabs).get_tab("panel-findings").label_text == "Findings (3)"
        # one click on ANY row opens its card at once (no second click needed)
        await pilot.click("#finding-table", offset=(3, 3))  # header line, then rows 0..2
        await pilot.pause()
        assert table.cursor_row == 2
        card = static_text(panel.query_one("#finding-card", Static))
        assert "low one" in card
        # the header and a repeat click on the same row change nothing
        await pilot.click("#finding-table", offset=(3, 0))  # the header
        await pilot.click("#finding-table", offset=(3, 3))  # the row already under the cursor
        await pilot.pause()
        assert table.cursor_row == 2
        assert "low one" in static_text(panel.query_one("#finding-card", Static))
        # a redundant repaint with unchanged rows does not rebuild the table
        # (the worker repaints on every bus batch; the fingerprint coalesces)
        table = panel.query_one("#finding-table", DataTable)
        before = list(table.rows)
        app.refresh_panels()
        await pilot.pause()
        assert list(table.rows) == before
        assert panel.selected_finding is not None
        assert panel.selected_finding.title == "low one"
        # the endpoint map lives on its own tab (D46(3)) and still counts the row
        app.select_tab("panel-endpoints")
        await wait_until(
            pilot,
            lambda: app.query_one("#endpoints-table", DataTable).row_count == 1,
            what="the Endpoints tab rendered the published endpoint",
        )
        assert app.query_one("#endpoints-table", DataTable).row_count == 1
    await session.close()


async def test_enter_opens_the_card_and_v_shows_the_raw_evidence_file(tmp_path: Path) -> None:
    """AC: enter → card with the finding's values + evidence paths; v → raw viewer; esc closes."""
    session = await make_session(
        tmp_path, secrets=SecretsConfig(auth_headers={"X-Token": SECRET_VALUE})
    )
    request = f"GET /q?q=EVIL_XSS_PAYLOAD HTTP/1.1\r\nX-Token: {SECRET_VALUE}\r\n\r\n".encode()
    response = b"HTTP/1.1 200 OK\r\n\r\n<html>EVIL_XSS_PAYLOAD</html>\r\n"
    memory = session.memory
    assert memory is not None
    endpoint = await memory.upsert_endpoint(EndpointDraft(host="h", method="GET", path="/q"))
    cvss = "AV:N/AC:L/Au:N/C:P/I:P/A:N"
    finding = await _seed_finding(
        session,
        files={"request.txt": request, "response.txt": response},
        description=f"reflects EVIL_XSS_PAYLOAD via token {SECRET_VALUE}",
        endpoint_ref=endpoint.id,
        cvss_vector=cvss,
    )
    request_path = session.session_dir / "evidence" / "ev-1" / "request.txt"
    response_path = request_path.with_name("response.txt")
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.press("3")  # the Findings tab: the digit focuses its table
        await pilot.press("enter")  # the only row → its card
        await pilot.pause()
        panel = app.query_one("#panel-findings", FindingsPanel)
        assert panel.selected_finding is not None
        assert panel.selected_finding.id == finding.id
        assert panel.query_one("#finding-card-box").size.height >= 2  # the card has its space
        card = static_text(panel.query_one("#finding-card", Static))
        assert "reflected XSS" in card
        assert "EVIL_XSS_PAYLOAD" in card  # the finding's own values (raw, arch §6.8)
        assert "GET /q?q=EVIL_XSS_PAYLOAD" in card  # the reproduction step
        assert f"#{endpoint.id}" in card  # the structured endpoint reference
        assert cvss in card
        assert str(request_path) in card  # the evidence paths
        assert str(response_path) in card
        # operator secrets stay masked on every surface — the raw card included
        assert "<masked:X-Token>" in card
        assert SECRET_VALUE not in card
        # v: the read-only raw viewer — evidence is byte-exact by design, unmasked
        await pilot.press("v")
        await pilot.pause()
        viewer = app.screen
        assert isinstance(viewer, EvidenceViewer)
        area = viewer.query_one("#evidence-text", TextArea)
        assert area.read_only is True
        assert area.text == f"GET /q?q=EVIL_XSS_PAYLOAD HTTP/1.1\nX-Token: {SECRET_VALUE}\n\n"
        title = static_text(viewer.query_one("#evidence-title", Static)).replace("\n", "")
        assert title.startswith("evidence 1/2 — ")
        assert str(request_path) in title
        assert "shown unmasked" in static_text(viewer.query_one("#evidence-meta", Static))
        assert app.focused is area  # scroll/selection keys land on the text
        chat_draft = app.query_one("#chat-input", ChatInput).text
        assert chat_draft == ""  # the key never doubled into the chat draft
        # escape closes the viewer
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, EvidenceViewer)
        assert len(app.screen_stack) == 1
    await session.close()


async def test_viewer_arrows_switch_between_the_finding_s_evidence_files(tmp_path: Path) -> None:
    """AC: the viewer moves between the finding's files (clamped at the ends)."""
    session = await make_session(tmp_path)
    finding = await _seed_finding(
        session, files={"request.txt": b"REQ\n", "response.txt": b"RESP\r\n"}
    )
    unit = session.session_dir / "evidence" / "ev-1"
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        app.query_one("#panel-trees", TreesPanel).post_message(FindingCardRequested(finding.id))
        await pilot.pause()
        await pilot.press("v")  # the app focused the finding table for the card
        await pilot.pause()
        viewer = app.screen
        assert isinstance(viewer, EvidenceViewer)
        assert viewer.path == str(unit / "request.txt")
        assert viewer.query_one("#evidence-text", TextArea).text == "REQ\n"
        await pilot.press("right")
        await pilot.pause()
        assert viewer.path == str(unit / "response.txt")
        assert viewer.query_one("#evidence-text", TextArea).text == "RESP\n"
        assert "evidence 2/2" in static_text(viewer.query_one("#evidence-title", Static))
        await pilot.press("right")  # clamped on the last file
        await pilot.pause()
        assert viewer.index == 1
        await pilot.press("left")
        await pilot.pause()
        assert viewer.index == 0
        assert viewer.query_one("#evidence-text", TextArea).text == "REQ\n"
        await pilot.press("left")  # clamped on the first file
        await pilot.pause()
        assert viewer.index == 0
    await session.close()


async def test_v_without_a_card_or_evidence_only_notifies_and_the_tab_count_is_live(
    tmp_path: Path,
) -> None:
    """``v`` needs a card with files; the tab label starts bare and follows the rows."""
    session = await make_session(tmp_path)
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        tab = app.query_one("#tabs", Tabs).get_tab("panel-findings")
        assert tab.label_text == "Findings"  # nothing recorded yet
        await pilot.press("3")
        await pilot.press("v")  # no card open
        await pilot.pause()
        assert len(app.screen_stack) == 1
        # a finding without evidence files, seeded live like the platform would
        finding = await _seed_finding(session)
        await app.state.refresh()  # the snapshot re-pull the worker would do
        app.refresh_panels()
        await wait_until(
            pilot,
            lambda: tab.label_text == "Findings (1)",
            what="the tab label counted the published finding",
        )
        assert tab.label_text == "Findings (1)"
        await pilot.press("enter")
        await pilot.pause()
        card = static_text(app.query_one("#finding-card", Static))
        assert finding.title in card
        assert "GET /q?q=EVIL_XSS_PAYLOAD" in card  # the step is there...
        assert card.count("none recorded") == 1  # ...the evidence list is not
        await pilot.press("v")  # the card has no evidence files: a notice, not a modal
        await pilot.pause()
        assert len(app.screen_stack) == 1
    await session.close()


async def test_card_request_parks_the_cursor_and_the_card_follows_the_row(tmp_path: Path) -> None:
    """AC (t644): the tree's message opens that finding's card on its own row.

    The cursor keeps its finding across the periodic table rebuild, and the
    card re-renders from the fresh row (status changes show up).
    """
    session = await make_session(tmp_path)
    low = await _seed_finding(session, severity=Severity.LOW, title="low one")
    high = await _seed_finding(session, severity=Severity.HIGH, title="high one")
    app = SwarmyTui(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        await pilot.press(
            "3"
        )  # the Findings tab first: only a shown panel renders (dirty-tab model)
        panel = app.query_one("#panel-findings", FindingsPanel)
        table = panel.query_one("#finding-table", DataTable)
        assert [key.value for key in table.rows] == [str(high.id), str(low.id)]
        # the Attack Trees panel posts exactly this message for a finding node
        app.query_one("#panel-trees", TreesPanel).post_message(FindingCardRequested(low.id))
        await wait_until(
            pilot,
            lambda: (
                app.state.active_tab == "panel-findings"
                and panel.selected_finding is not None
                and panel.selected_finding.id == low.id
                and table.cursor_row == 1
            ),
            what="the finding card request opened the Findings tab",
        )
        assert app.state.active_tab == "panel-findings"  # the Findings tab is shown
        assert panel.selected_finding is not None
        assert panel.selected_finding.id == low.id
        assert table.cursor_row == 1  # parked on the low finding's row (second by severity)
        assert "low one" in static_text(panel.query_one("#finding-card", Static))
        # the cursor survives the rebuild; the card follows the fresh row
        memory = session.memory
        assert memory is not None
        await memory.update_finding_status(low.id, FindingStatus.VERIFIED)
        await app.state.refresh()  # the worker's snapshot re-pull before a panel pass
        app.refresh_panels()
        await pilot.pause()
        assert table.cursor_row == 1
        assert panel.selected_finding is not None
        assert panel.selected_finding.status == FindingStatus.VERIFIED
        assert "verified" in static_text(panel.query_one("#finding-card", Static))
        # a snapshot that no longer carries the selected row keeps the last card
        panel.refresh_state(SimpleNamespace(endpoints=[], findings=[high]), None)
        assert panel.selected_finding is not None
        assert panel.selected_finding.id == low.id
        assert "low one" in static_text(panel.query_one("#finding-card", Static))
    await session.close()


class _BareApp(App[None]):
    """No tab strip: the panel must refresh without its counter target.

    The swarmy theme is registered the way ``SwarmyTui`` does it — the
    viewer's stylesheet consumes the theme's ``$variables``.
    """

    def __init__(self) -> None:
        super().__init__()
        register_swarmy_theme(self)

    def compose(self) -> ComposeResult:
        yield FindingsPanel("panel-findings", Text.from_markup)


async def test_panel_without_a_tab_strip_refreshes_and_opens_cards() -> None:
    """The tab counter is best-effort: a missing strip is not an error."""
    app = _BareApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        panel = app.query_one(FindingsPanel)
        empty = SimpleNamespace(endpoints=[], findings=[])
        panel.refresh_state(empty, None)
        assert "select a finding row" in static_text(panel.query_one("#finding-card", Static))
        panel.show_card(_finding(7, Severity.MEDIUM, "mid one"), ["/nope/request.txt"])
        assert "mid one" in static_text(panel.query_one("#finding-card", Static))
        assert "/nope/request.txt" in static_text(panel.query_one("#finding-card", Static))
        assert panel.query_one("#finding-table", DataTable).row_count == 0
        # ``v`` on that card: the file does not exist — the viewer says so, esc closes
        panel.focus()
        await pilot.press("v")
        await pilot.pause()
        viewer = app.screen
        assert isinstance(viewer, EvidenceViewer)
        assert viewer.path == "/nope/request.txt"
        assert static_text(viewer.query_one("#evidence-title", Static)).startswith(
            "evidence 1/1 — /nope/request.txt"
        )
        assert static_text(viewer.query_one("#evidence-meta", Static)).startswith(
            "raw evidence · cannot read evidence file"
        )
        assert viewer.query_one("#evidence-text", TextArea).text.startswith(
            "[cannot read evidence file"
        )
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, EvidenceViewer)


async def test_unchanged_rows_are_not_rebuilt_but_a_changed_row_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The §5.3 contract on the findings table: same rows → no clear()/add_row pass.

    The worker repaints on every bus batch; before the fingerprint the table
    was cleared and refilled each time — a cell re-measure per row per batch
    while nothing had changed.
    """
    app = _BareApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        panel = app.query_one(FindingsPanel)
        table = panel.query_one("#finding-table", DataTable)
        state = SimpleNamespace(findings=[_finding(1, Severity.LOW, "low one")])
        panel.refresh_state(state, None)
        await pilot.pause()
        assert table.row_count == 1
        clears: list[int] = []
        original = table.clear

        def spy() -> None:
            clears.append(1)
            original()

        monkeypatch.setattr(table, "clear", spy)
        panel.refresh_state(state, None)  # the same rows again
        assert clears == []  # no rebuild
        state.findings = [_finding(1, Severity.LOW, "low one"), _finding(2, Severity.HIGH, "hi")]
        panel.refresh_state(state, None)
        assert clears == [1]  # one rebuild for the changed snapshot
        assert table.row_count == 2


def test_viewer_meta_names_the_cut_and_the_error() -> None:
    """The provenance line: sizes, the explicit view cut, the read error."""
    full = EvidenceViewer._meta(EvidenceText("x", 20, 20))
    assert full == "raw · untrusted target traffic · shown unmasked (§6.8) · 20 bytes"
    cut = EvidenceViewer._meta(EvidenceText("x", 20, 5))
    assert cut == full + " · view cut at 5 bytes"
    assert EvidenceViewer._meta(EvidenceText("", 0, 0, error="boom")) == "raw evidence · boom"
