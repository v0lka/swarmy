"""t644 — Attack Trees: a Tree over nodes/edges, severity color, enter → Findings + card.

Two levels. The panel itself runs on a minimal Textual host fed a
``TuiState`` snapshot cache (the forest build, the cycle/diamond markers,
the severity-colored tags, the masked titles, expansion, and the two
messages ``enter`` posts — plus the pin that cursor movement and nodes
without a finding never switch tabs). The tab-level behaviour runs on the
REAL console through the Textual harness: ``enter`` on a finding node
switches to Findings (stacked: the strip's tab; wide: the right block) and
opens that finding's card; ``enter`` on a precondition keeps the tab;
``space`` expands without the console's type-anywhere router stealing it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import count
from typing import TYPE_CHECKING, Literal, cast

import pytest
from rich.text import Text
from tests.helpers.textual import wait_until
from tests.unit.tui.test_app_harness import make_session, static_text
from textual.app import App, ComposeResult
from textual.widgets import DataTable, Static, Tabs

from swarmy.memory.models import (
    AttackEdge,
    AttackEdgeDraft,
    AttackNode,
    AttackNodeDraft,
    Finding,
    FindingDraft,
    FindingStatus,
    Severity,
)
from swarmy.tui.app import SwarmyTui
from swarmy.tui.chat import ChatInput
from swarmy.tui.panels.findings import FindingCardRequested, FindingsPanel
from swarmy.tui.panels.trees import (
    FINDINGS_TAB_ID,
    AttackTree,
    TabSwitchRequested,
    TreesPanel,
    linked_finding,
)
from swarmy.tui.state import TAB_IDS, SessionView, TuiState
from swarmy.tui.theme import CRITICAL, WARNING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widgets.tree import TreeNode

    from swarmy.core.session import Session
    from swarmy.tui.panels.trees import TreePayload

pytestmark = pytest.mark.unit

_NodeKind = Literal["precondition", "finding", "goal"]
_EdgeKind = Literal["requires", "enables", "leads_to"]

_edge_ids = count(1)


def node(
    node_id: int,
    kind: _NodeKind = "precondition",
    *,
    finding_ref: int | None = None,
    title: str,
) -> AttackNode:
    """One stored-shape attack node with exactly the fields the panel reads."""
    return AttackNode(id=node_id, kind=kind, finding_ref=finding_ref, title=title, description="")


def edge(src: int, dst: int, kind: _EdgeKind = "enables") -> AttackEdge:
    """One typed edge between two nodes (ids only need to be unique)."""
    return AttackEdge(id=next(_edge_ids), src=src, dst=dst, kind=kind)


def finding(finding_id: int, severity: Severity, title: str = "f") -> Finding:
    """One stored-shape finding (what the snapshot cache carries)."""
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


def state_with(
    *,
    nodes: list[AttackNode] | None = None,
    edges: list[AttackEdge] | None = None,
    findings: list[Finding] | None = None,
) -> TuiState:
    """A snapshot cache carrying the given forest (the facade stays unused)."""
    state = TuiState(cast("SessionView", object()))
    state.attack_nodes = list(nodes or ())
    state.attack_edges = list(edges or ())
    state.findings = list(findings or ())
    return state


def forest() -> tuple[list[AttackNode], list[AttackEdge]]:
    """precondition → finding(#7) → goal: the shape of the harness fixture."""
    nodes = [
        node(1, "precondition", title="login form reachable"),
        node(2, "finding", finding_ref=7, title="inject login"),
        node(3, "goal", title="dump users"),
    ]
    return nodes, [edge(1, 2, "enables"), edge(2, 3, "leads_to")]


class RecordingRenderer:
    """The §6.8 display renderer stand-in: records every title it projects."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, title: str) -> Text:
        self.seen.append(title)
        return Text(f"<masked> {title}")


class PanelHost(App[None]):
    """A minimal host for the panel alone (no session, no strip)."""

    def __init__(self, masker: Callable[[str], Text] | None = None) -> None:
        super().__init__()
        self.masker = masker or Text.from_markup
        self.requests: list[tuple[str, object]] = []

    def compose(self) -> ComposeResult:
        yield TreesPanel("panel-trees", self.masker)

    def on_tab_switch_requested(self, event: TabSwitchRequested) -> None:
        self.requests.append(("tab", event.tab_id))

    def on_finding_card_requested(self, event: FindingCardRequested) -> None:
        self.requests.append(("card", event.finding_id))


def panel(host: PanelHost) -> TreesPanel:
    """The panel under test."""
    return host.query_one(TreesPanel)


def tree_of(host: PanelHost) -> AttackTree:
    """The forest tree of the panel under test."""
    return panel(host).tree_widget


async def feed(
    host: PanelHost,
    *,
    nodes: list[AttackNode] | None = None,
    edges: list[AttackEdge] | None = None,
    findings: list[Finding] | None = None,
) -> None:
    """One refresh pass with the given snapshot (synchronous: the tree is rebuilt inline)."""
    panel(host).refresh_state(
        state_with(nodes=nodes, edges=edges, findings=findings), cast("SessionView", object())
    )


def walk(branch: TreeNode[TreePayload]) -> Iterator[TreeNode[TreePayload]]:
    """Every descendant of ``branch`` (depth first, children in display order)."""
    for child in branch.children:
        yield child
        yield from walk(child)


def by_title(tree: AttackTree, title: str) -> TreeNode[TreePayload]:
    """The tree node whose payload title is ``title``."""
    return next(
        branch for branch in walk(tree.root) if branch.data is not None and branch.data[2] == title
    )


def span_styles(label: Text) -> list[str]:
    """The style of every span of a label (the colors the tag carries)."""
    return [str(span.style) for span in label.spans]


async def park(tree: AttackTree, branch: TreeNode[TreePayload]) -> None:
    """Focus the tree and put the cursor on ``branch`` (what the operator arrows to)."""
    tree.focus()
    _ = tree.last_line
    tree.move_cursor(branch)


# ---------------------------------------------------------------------------
# Payload / constants
# ---------------------------------------------------------------------------


def test_the_target_tab_is_the_findings_tab() -> None:
    """The node → finding transition lands on the Findings panel's strip tab."""
    assert FINDINGS_TAB_ID == "panel-findings"
    assert FINDINGS_TAB_ID in TAB_IDS


def test_linked_finding_reads_the_payload() -> None:
    """Only a ``finding`` node with a reference names a finding to open."""
    assert linked_finding(("finding", 7, "t")) == 7
    assert linked_finding(("finding", None, "t")) is None  # a dangling finding node
    assert linked_finding(("goal", 7, "t")) is None
    assert linked_finding(None) is None


# ---------------------------------------------------------------------------
# The forest: nodes/edges → tree, severity color, masking, markers
# ---------------------------------------------------------------------------


async def test_forest_builds_from_nodes_and_edges_with_unreferenced_roots() -> None:
    """AC: the tree follows nodes+edges; roots are the unreferenced nodes, in edge order."""
    host = PanelHost()
    async with host.run_test():
        nodes, edges = forest()
        orphan = node(9, "goal", title="standalone")
        await feed(host, nodes=[*nodes, orphan], edges=edges)
        tree = tree_of(host)
        assert tree.show_root is False
        assert [branch.data[2] for branch in tree.root.children] == [
            "login form reachable",
            "standalone",
        ]
        root = tree.root.children[0]
        assert root.data == ("precondition", None, "login form reachable")
        assert root.is_expanded  # roots open by default
        child = root.children[0]
        assert child.data == ("finding", 7, "inject login")
        assert not child.is_expanded  # branches below start folded
        assert "enables →" in child.label.plain  # the typed edge rides the child
        goal = child.children[0]
        assert goal.data == ("goal", None, "dump users")
        assert "leads_to →" in goal.label.plain
        assert goal.allow_expand is False  # a childless node is a leaf: no toggle icon


async def test_an_empty_snapshot_renders_an_empty_forest() -> None:
    """No nodes: nothing under the hidden root, and no crash on the empty tree."""
    host = PanelHost()
    async with host.run_test() as pilot:
        await feed(host)
        assert len(tree_of(host).root.children) == 0
        tree_of(host).focus()
        await pilot.press("enter")  # nothing under the cursor
        await pilot.pause()
        assert host.requests == []


async def test_finding_nodes_wear_their_severity_color_and_other_nodes_their_mark() -> None:
    """AC: the tag of a linked finding is its severity in the traffic-light color."""
    host = PanelHost()
    async with host.run_test():
        nodes = [
            node(1, "finding", finding_ref=7, title="critical one"),
            node(2, "finding", finding_ref=8, title="high one"),
            node(3, "finding", finding_ref=None, title="dangling"),
            node(4, "finding", finding_ref=99, title="stale ref"),
            node(5, "precondition", title="pre"),
            node(6, "goal", title="goal"),
        ]
        await feed(
            host,
            nodes=nodes,
            findings=[finding(7, Severity.CRITICAL), finding(8, Severity.HIGH)],
        )
        labels = {branch.data[2]: branch.label for branch in tree_of(host).root.children}
        assert labels["critical one"].plain == "critical critical one"
        assert CRITICAL in span_styles(labels["critical one"])
        assert labels["high one"].plain == "high high one"
        assert WARNING in span_styles(labels["high one"])
        # without a resolvable finding the plain kind mark stays
        assert labels["dangling"].plain.startswith("finding ")
        assert labels["stale ref"].plain.startswith("finding ")
        assert labels["pre"].plain.startswith("precondition ")
        assert labels["goal"].plain.startswith("goal ")


async def test_titles_go_through_the_masker_and_are_never_parsed_as_markup() -> None:
    """F-15: the title is projected (secrets masked) and a markup-looking title is literal."""
    renderer = RecordingRenderer()
    host = PanelHost(renderer)
    async with host.run_test():
        await feed(host, nodes=[node(1, "precondition", title="[bold]evil[/]")])
        label = by_title(tree_of(host), "[bold]evil[/]").label
        assert label.plain == "precondition <masked> [bold]evil[/]"
        assert "bold" not in span_styles(label)  # never parsed as markup
        assert renderer.seen == ["[bold]evil[/]"]


async def test_cycles_and_diamonds_end_in_marker_leaves() -> None:
    """Issue #15: a back-edge and a cross-branch repeat become marker leaves, never recursion."""
    host = PanelHost()
    async with host.run_test():
        nodes = [
            node(1, "goal", title="G"),
            node(2, "precondition", title="A"),
            node(3, "precondition", title="B"),
            node(4, "precondition", title="D"),
            node(5, "precondition", title="E"),
        ]
        edges = [
            edge(1, 2, "enables"),  # G → A
            edge(1, 5, "enables"),  # G → E
            edge(2, 3, "leads_to"),  # A → B
            edge(3, 4, "requires"),  # B → D
            edge(4, 2, "enables"),  # D → A: the cycle
            edge(5, 3, "requires"),  # E → B: B already rendered under A: the diamond
        ]
        await feed(host, nodes=nodes, edges=edges)
        tree = tree_of(host)
        root = tree.root.children[0]
        assert root.data[2] == "G"
        branch_a, branch_e = root.children
        assert (branch_a.data[2], branch_e.data[2]) == ("A", "E")
        branch_b = branch_a.children[0]
        assert branch_b.data[2] == "B"
        branch_d = branch_b.children[0]
        assert branch_d.data[2] == "D"
        marker = branch_d.children[0]
        assert marker.data == ("precondition", None, "A")  # points at the cycle head
        assert "cycle: node #2" in marker.label.plain
        assert marker.allow_expand is False
        repeat = branch_e.children[0]
        assert repeat.data == ("precondition", None, "B")
        assert "repeat: see node #3" in repeat.label.plain
        # G, A, B, D, E and the two markers — no node rendered twice
        assert len(list(walk(tree.root))) == 7


# ---------------------------------------------------------------------------
# Interaction: enter on a finding node → Findings + the card; otherwise toggle
# ---------------------------------------------------------------------------


async def test_enter_on_a_finding_node_switches_to_findings_and_opens_the_card() -> None:
    """AC: enter names the finding of the node under the cursor — tab first, then the card."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges, findings=[finding(7, Severity.CRITICAL)])
        tree = tree_of(host)
        child = by_title(tree, "inject login")
        await park(tree, child)
        await pilot.press("space")  # an open finding branch…
        await pilot.pause()
        assert child.is_expanded
        await pilot.press("enter")
        await pilot.pause()
        assert host.requests == [("tab", "panel-findings"), ("card", 7)]
        assert child.is_expanded is True  # …is not folded under the operator


async def test_enter_on_a_marker_opens_the_finding_it_points_at() -> None:
    """A cycle marker carries its target's payload: enter opens that finding's card."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes = [
            node(1, "goal", title="G"),
            node(2, "finding", finding_ref=7, title="A"),
            node(3, "precondition", title="D"),
        ]
        await feed(
            host,
            nodes=nodes,
            edges=[edge(1, 2, "enables"), edge(2, 3, "leads_to"), edge(3, 2, "enables")],
            findings=[finding(7, Severity.HIGH)],
        )
        tree = tree_of(host)
        by_title(tree, "A").expand()
        by_title(tree, "D").expand()
        marker = by_title(tree, "D").children[0]
        assert "cycle" in marker.label.plain
        await park(tree, marker)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert host.requests == [("tab", "panel-findings"), ("card", 7)]


async def test_enter_on_a_node_without_a_finding_toggles_it_and_never_switches_tabs() -> None:
    """AC: a precondition/goal toggles on enter (or does nothing as a leaf); no tab, no card."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges, findings=[finding(7, Severity.CRITICAL)])
        tree = tree_of(host)
        root = tree.root.children[0]
        assert root.is_expanded
        await park(tree, root)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert root.is_expanded is False  # the branch folded: enter expands/collapses too
        assert host.requests == []
        await pilot.press("enter")  # and back open
        await pilot.pause()
        assert root.is_expanded is True
        goal = by_title(tree, "dump users")
        await park(tree, goal)
        await pilot.press("enter")  # a leaf without a finding: nothing at all
        await pilot.pause()
        assert host.requests == []
        assert goal.is_expanded is False


async def test_space_toggles_the_branch_under_the_cursor() -> None:
    """AC: expansion works through ``space`` — the panel's priority binding."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges)
        tree = tree_of(host)
        child = by_title(tree, "inject login")
        await park(tree, child)
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        assert child.is_expanded is True
        assert tree.cursor_node is child  # the cursor stays where it was
        await pilot.press("space")
        await pilot.pause()
        assert child.is_expanded is False


async def test_arrowing_onto_a_finding_node_activates_nothing() -> None:
    """The pin behind the rewrite: cursor movement is not an activation."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges, findings=[finding(7, Severity.CRITICAL)])
        tree = tree_of(host)
        await park(tree, tree.root.children[0])
        await pilot.pause()
        await pilot.press("down")  # onto the finding node
        await pilot.pause()
        assert tree.cursor_node is not None
        assert tree.cursor_node.data[2] == "inject login"
        await pilot.press("up")
        await pilot.press("down")
        await pilot.pause()
        assert host.requests == []


async def test_a_click_on_a_finding_label_activates_it() -> None:
    """A label click is the mouse form of ``enter`` (the same ``select_cursor`` action)."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges)
        tree = tree_of(host)
        await park(tree, by_title(tree, "inject login"))
        await pilot.pause()
        assert tree.cursor_line == 1
        await pilot.click(tree, offset=(8, 1))
        await pilot.pause()
        assert host.requests == [("tab", "panel-findings"), ("card", 7)]


# ---------------------------------------------------------------------------
# Live refreshes: unchanged → no rebuild; changed → expansion and cursor kept
# ---------------------------------------------------------------------------


async def test_an_unchanged_snapshot_rebuilds_nothing() -> None:
    """Issue #33 spirit: the worker's repeated refreshes leave a stable forest alone."""
    host = PanelHost()
    async with host.run_test():
        nodes, edges = forest()
        findings = [finding(7, Severity.CRITICAL)]
        await feed(host, nodes=nodes, edges=edges, findings=findings)
        tree = tree_of(host)
        clears = {"n": 0}
        original = tree.clear

        def counting_clear() -> AttackTree:
            clears["n"] += 1
            return original()

        tree.clear = counting_clear  # type: ignore[method-assign]
        for _ in range(3):
            await feed(host, nodes=nodes, edges=edges, findings=findings)
        assert clears["n"] == 0
        # a severity change alone repaints (the tag color follows the finding)
        await feed(host, nodes=nodes, edges=edges, findings=[finding(7, Severity.LOW)])
        assert clears["n"] == 1
        assert "low inject login" in by_title(tree_of(host), "inject login").label.plain


async def test_a_changed_snapshot_keeps_the_open_branches_and_the_cursor() -> None:
    """A rebuild follows the swarm without folding the tree under the operator."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, edges = forest()
        await feed(host, nodes=nodes, edges=edges)
        tree = tree_of(host)
        child = by_title(tree, "inject login")
        await park(tree, child)
        await pilot.press("space")  # open the finding branch
        await pilot.pause()
        assert child.is_expanded
        # a new root joins the forest: the old ones keep their state and the cursor
        grown = [*nodes, node(9, "goal", title="standalone")]
        await feed(host, nodes=grown, edges=edges)
        tree = tree_of(host)
        child = by_title(tree, "inject login")
        assert child.is_expanded is True
        assert tree.cursor_node is child
        assert [branch.is_expanded for branch in tree.root.children] == [True, True]
        # a root the operator folds stays folded across the next change
        tree.root.children[0].collapse()
        await pilot.pause()
        parked = tree.cursor_node  # Textual moves it to the line now under it
        assert parked is not None
        await feed(host, nodes=[*grown, node(10, "goal", title="another")], edges=edges)
        tree = tree_of(host)
        assert [branch.data[2] for branch in tree.root.children] == [
            "login form reachable",
            "standalone",
            "another",
        ]
        assert [branch.is_expanded for branch in tree.root.children] == [False, True, True]
        assert by_title(tree, "inject login").is_expanded is True  # the state under it is kept
        assert tree.cursor_node is not None
        assert tree.cursor_node.data == parked.data  # the cursor stayed on its node


async def test_a_cursor_on_a_vanished_node_is_simply_dropped() -> None:
    """The restored node may be gone after a rebuild: the forest still renders."""
    host = PanelHost()
    async with host.run_test() as pilot:
        nodes, _edges = forest()
        await feed(host, nodes=nodes, edges=[edge(1, 2, "enables")])
        tree = tree_of(host)
        await park(tree, by_title(tree, "inject login"))
        await pilot.pause()
        await feed(host, nodes=[nodes[0]], edges=[])
        assert [branch.data[2] for branch in tree_of(host).root.children] == [
            "login form reachable"
        ]


# ---------------------------------------------------------------------------
# The real console: enter on a finding node → the Findings tab with the card
# ---------------------------------------------------------------------------


async def _seed_forest(session: Session) -> int:
    """precondition → finding → goal written through the store; returns the finding id."""
    memory = session.memory
    assert memory is not None
    stored = await memory.save_finding(
        FindingDraft(
            type="sqli",
            severity=Severity.CRITICAL,
            title="SQLi in /login",
            description="payload ' OR 1=1 --",
            created_by="test",
        )
    )
    root = await memory.link_attack_node(
        AttackNodeDraft(kind="precondition", title="login form reachable")
    )
    finding_node = await memory.link_attack_node(
        AttackNodeDraft(kind="finding", finding_ref=stored.id, title="inject login"),
        edges=[AttackEdgeDraft(src=root.id, kind="enables")],
    )
    await memory.link_attack_node(
        AttackNodeDraft(kind="goal", title="dump users"),
        edges=[AttackEdgeDraft(src=finding_node.id, kind="leads_to")],
    )
    return stored.id


async def _open_trees(app: SwarmyTui, pilot: Pilot, title: str) -> AttackTree:
    """Show the Attack Trees tab with the forest rendered and the cursor on ``title``."""
    await app.state.refresh()
    app.refresh_panels()
    app.select_tab("panel-trees")

    def the_tab_shows_the_node() -> bool:
        # the activation renders the stale tab and the switcher shows it, both
        # synchronously; the forest must carry the node before the cursor parks
        panel = app.query_one("#panel-trees", TreesPanel)
        return panel.display and any(
            branch.data is not None and branch.data[2] == title
            for branch in walk(panel.tree_widget.root)
        )

    await wait_until(pilot, the_tab_shows_the_node, what="the Attack Trees tab shows the forest")
    tree = app.query_one("#panel-trees", TreesPanel).tree_widget
    await park(tree, by_title(tree, title))
    await pilot.pause()
    assert app.focused is tree
    return tree


async def test_enter_in_stacked_opens_the_findings_tab_with_the_card(tmp_path: Path) -> None:
    """AC: in the stacked layout enter switches the strip to Findings and opens the card."""
    session = await make_session(tmp_path)
    finding_id = await _seed_forest(session)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:

            def the_stacked_layout_applied() -> bool:
                return app.state.layout_mode == "narrow"

            await wait_until(pilot, the_stacked_layout_applied, what="the stacked layout applied")
            assert app.state.layout_mode == "narrow"
            tree = await _open_trees(app, pilot, "inject login")
            assert app.state.active_tab == "panel-trees"
            child = tree.root.children[0].children[0]
            await pilot.press("space")  # the type-anywhere router must not take it
            await pilot.pause()
            assert child.is_expanded is True
            assert app.focused is tree  # the focus stays on the tree, not the chat input
            assert app.query_one("#chat-input", ChatInput).text == ""
            await pilot.press("enter")
            findings = app.query_one("#panel-findings", FindingsPanel)

            def the_finding_card_opened_on_the_findings_tab() -> bool:
                # enter posts the card request; the app resolves the finding (async) first
                return (
                    app.state.active_tab == "panel-findings"
                    and findings.selected_finding is not None
                    and findings.selected_finding.id == finding_id
                    and "SQLi in /login" in static_text(findings.query_one("#finding-card", Static))
                )

            await wait_until(
                pilot,
                the_finding_card_opened_on_the_findings_tab,
                what="enter opened the finding card on the Findings tab",
            )
            assert app.state.active_tab == "panel-findings"
            assert app.query_one("#tabs", Tabs).active == "panel-findings"
            assert app.query_one("#switcher").current == "panel-findings"
            assert findings.selected_finding is not None
            assert findings.selected_finding.id == finding_id
            card = static_text(findings.query_one("#finding-card", Static))
            assert "SQLi in /login" in card
            assert app.focused is findings.query_one("#finding-table", DataTable)
            assert (
                app.query_one("#chat-input", ChatInput).text == ""
            )  # the key never typed anywhere
            assert child.is_expanded is True  # the branch the operator opened stays open
    finally:
        await session.close()


async def test_enter_in_wide_switches_the_right_block_to_findings(tmp_path: Path) -> None:
    """Wide: the chat column stays; the right block shows Findings with the card."""
    session = await make_session(tmp_path)
    finding_id = await _seed_forest(session)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(140, 40)) as pilot:

            def the_wide_layout_applied() -> bool:
                return app.state.layout_mode == "wide"

            await wait_until(pilot, the_wide_layout_applied, what="the wide layout applied")
            assert app.state.layout_mode == "wide"
            await _open_trees(app, pilot, "inject login")
            assert app.state.right_tab == "panel-trees"
            await pilot.press("enter")
            findings = app.query_one("#panel-findings", FindingsPanel)

            def the_finding_card_opened_in_the_right_block() -> bool:
                return (
                    app.state.right_tab == "panel-findings"
                    and findings.selected_finding is not None
                    and findings.selected_finding.id == finding_id
                    and "SQLi in /login" in static_text(findings.query_one("#finding-card", Static))
                )

            await wait_until(
                pilot,
                the_finding_card_opened_in_the_right_block,
                what="enter opened the finding card in the right block",
            )
            assert app.state.right_tab == "panel-findings"
            assert app.query_one("#switcher").current == "panel-findings"
            assert findings.selected_finding is not None
            assert findings.selected_finding.id == finding_id
            assert "SQLi in /login" in static_text(findings.query_one("#finding-card", Static))
    finally:
        await session.close()


async def test_enter_on_a_precondition_keeps_the_trees_tab(tmp_path: Path) -> None:
    """AC: a node without a finding never switches tabs — on the real console too."""
    session = await make_session(tmp_path)
    await _seed_forest(session)
    app = SwarmyTui(session)
    try:
        async with app.run_test(size=(99, 40)) as pilot:

            def the_stacked_layout_applied() -> bool:
                return app.state.layout_mode == "narrow"

            await wait_until(pilot, the_stacked_layout_applied, what="the stacked layout applied")
            tree = await _open_trees(app, pilot, "login form reachable")
            await pilot.press("enter")
            # nothing to wait for: the fold is synchronous and "never switches tabs"
            # is a negative — the harness idle wait drains the message chain a wrong
            # switch request would ride, before the assertions below check for it
            await pilot.pause()
            assert app.state.active_tab == "panel-trees"
            assert app.query_one("#tabs", Tabs).active == "panel-trees"
            assert tree.root.children[0].is_expanded is False  # it folded instead
            findings = app.query_one("#panel-findings", FindingsPanel)
            assert findings.selected_finding is None
            assert "select a finding row" in static_text(
                findings.query_one("#finding-card", Static)
            )
    finally:
        await session.close()
