"""Attack Trees panel: interactive render of AttackNode/AttackEdge (T4.4.1, t644).

Data comes from the snapshot cache (``TuiState.attack_nodes`` /
``attack_edges`` plus the severities of the findings they link) — RD-9: the
panel is accepted on fixture data. The forest is one Textual ``Tree``: the
roots are the unreferenced nodes and every typed edge (``requires`` /
``enables`` / ``leads_to``) hangs its target under its source; a cycle or a
diamond ends in a marker leaf (Issue #15).

Interaction (arch §10.1, userguide §6.6):

* ``space`` toggles the node under the cursor — a priority binding on the
  panel, because the console's type-anywhere router would otherwise type the
  printable ``space`` into the chat draft (and move the focus there);
  ``enter`` on a precondition/goal node toggles it too, so a branch opens
  without leaving the home row;
* ``enter`` on a node linked to a finding (a click on its label is the same
  activation) posts :class:`TabSwitchRequested` for the Findings tab and
  :class:`~swarmy.tui.panels.findings.FindingCardRequested` for that finding
  — the node → finding-card transition. A node without a finding never
  switches tabs.

Cursor movement is **not** an activation: Textual posts ``NodeSelected`` on
every cursor move as well as on ``enter``, so the old selection handler
opened a card whenever the operator merely arrowed onto a finding node.
:class:`AttackTree` therefore emits its own :class:`AttackTree.NodeActivated`
from ``action_select_cursor`` — the one action the key and the label click
share.

The worker repaints the panels on every batch (Issue #33): an unchanged
snapshot rebuilds nothing, and a changed one keeps the operator's expanded
branches and cursor (by attack-node id) instead of folding the forest under
them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, TypeAlias

from rich.markup import escape
from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.reactive import var
from textual.widgets import Tree

from swarmy.tui.panels.findings import FindingCardRequested
from swarmy.tui.theme import CRITICAL, WARNING, severity_style

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import ClassVar

    from textual.app import ComposeResult
    from textual.widgets.tree import TreeNode

    from swarmy.memory.models import AttackEdge, AttackNode, Severity
    from swarmy.tui.state import SessionView, TuiState

    #: The snapshot the forest was built from: nodes, edges, finding severities.
    _SnapshotKey: TypeAlias = tuple[
        tuple[AttackNode, ...], tuple[AttackEdge, ...], tuple[tuple[int, Severity], ...]
    ]

#: Data carried by every tree node: (kind, finding_ref, title).
TreePayload: TypeAlias = tuple[str, int | None, str]

#: The tab a finding node opens: the Findings panel's tab id (``TAB_IDS``).
FINDINGS_TAB_ID: Final[str] = "panel-findings"

_KIND_MARK: Final[dict[str, str]] = {
    "precondition": "[dim]precondition[/]",
    "finding": f"[{WARNING}]finding[/]",
    "goal": f"[bold {CRITICAL}]goal[/]",
}


def linked_finding(payload: TreePayload | None) -> int | None:
    """The finding a node's payload refers to, or ``None`` (nothing to open)."""
    if payload is None:
        return None
    kind, finding_ref, _title = payload
    return finding_ref if kind == "finding" else None


class TabSwitchRequested(Message):
    """A panel asked the app to show one tab (an id of ``TAB_IDS``)."""

    def __init__(self, tab_id: str) -> None:
        """Carry the target tab id up to the app."""
        super().__init__()
        self.tab_id = tab_id


class AttackTree(Tree[TreePayload]):
    """The forest widget: ``enter`` / a label click *activates* the cursor node.

    Textual routes both the key and the label click through
    ``action_select_cursor``, while cursor moves go through ``select_node``
    (which posts ``NodeSelected`` as well) — so the activation message is
    posted from that action alone and arrowing through the tree activates
    nothing. ``auto_expand`` is off: a finding node opens its card without
    the branch folding under it; any other node toggles on ``enter`` exactly
    as it does on ``space``.
    """

    class NodeActivated(Message):
        """The operator activated the node under the cursor (``enter`` / label click)."""

        def __init__(self, node: TreeNode[TreePayload]) -> None:
            self.node: TreeNode[TreePayload] = node
            super().__init__()

    auto_expand = var(False)

    def action_select_cursor(self) -> None:
        """Activate the cursor node; a node without a finding toggles instead."""
        node = self.cursor_node
        if node is None:
            return
        super().action_select_cursor()  # Textual's own NodeSelected stays served
        self.post_message(self.NodeActivated(node))
        if linked_finding(node.data) is None:
            self.action_toggle_node()


class TreesPanel(Vertical):
    """One Textual tree over the attack-graph forest (roots = unreferenced nodes)."""

    BORDER_TITLE = "Attack Trees (enter: finding card / expand · space: toggle)"

    # ``priority``: the console's type-anywhere ``on_key`` would route the
    # printable ``space`` into the chat draft (and move the focus there) while
    # the tree's own non-priority toggle still fired — the same guard as the
    # findings panel's ``v``: only widgets inside this panel ever hit it.
    BINDINGS: ClassVar[list] = [
        Binding("space", "toggle_node", "Toggle", key_display="space", priority=True)
    ]

    def __init__(self, widget_id: str, masker: Callable[[str], Text]) -> None:
        """Start with an empty forest (rebuilt on refresh)."""
        super().__init__(id=widget_id)
        self.masker = masker
        self._by_id: dict[int, AttackNode] = {}
        #: Severity of every finding the snapshot carries, by finding id.
        self._severities: dict[int, Severity] = {}
        #: The snapshot the forest was last built from (an equal one rebuilds nothing).
        self._rendered: _SnapshotKey | None = None
        #: Textual node id → attack node id (cursor/expansion survive a rebuild).
        self._ids: dict[int, int] = {}
        #: The branch of every attack node, by attack node id (cursor restore).
        self._branches: dict[int, TreeNode[TreePayload]] = {}

    def compose(self) -> ComposeResult:
        """The forest tree widget."""
        tree = AttackTree("attack trees", id="attack-tree")
        tree.show_root = False
        yield tree

    @property
    def tree_widget(self) -> AttackTree:
        """The forest tree."""
        return self.query_one("#attack-tree", AttackTree)

    # ---- interactions ----

    def action_toggle_node(self) -> None:
        """``space``: toggle the branch under the tree's cursor (the panel-level binding)."""
        self.tree_widget.action_toggle_node()

    def on_attack_tree_node_activated(self, event: AttackTree.NodeActivated) -> None:
        """``enter`` on a finding node: show Findings and open that finding's card.

        Both requests go up as messages so the app owns the tab and the raw
        card (the findings panel serves the same transition from its rows).
        """
        finding_ref = linked_finding(event.node.data)
        if finding_ref is None:
            return
        self.post_message(TabSwitchRequested(FINDINGS_TAB_ID))
        self.post_message(FindingCardRequested(finding_ref))

    # ---- rendering ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Rebuild the forest from the snapshot cache unless it is unchanged.

        Node labels are projected (secrets masked, §6.8 markers kept for the
        TUI renderer); the finding severities color the tags.
        """
        del view  # the snapshot cache is already pulled; facade unused here
        severities = {finding.id: finding.severity for finding in state.findings}
        key: _SnapshotKey = (
            tuple(state.attack_nodes),
            tuple(state.attack_edges),
            tuple(sorted(severities.items())),
        )
        if key == self._rendered:
            return
        self._rendered = key
        self._severities = severities
        self._rebuild(state.attack_nodes, state.attack_edges)

    def _rebuild(self, nodes: list[AttackNode], edges: list[AttackEdge]) -> None:
        """Rebuild the forest, keeping the operator's expanded branches and cursor."""
        self._by_id = {node.id: node for node in nodes}
        children: dict[int, list[AttackEdge]] = {}
        referenced: set[int] = set()
        for edge in edges:
            children.setdefault(edge.src, []).append(edge)
            referenced.add(edge.dst)
        tree = self.tree_widget
        cursor_id = self._cursor_attack_id(tree)
        expanded = self._expanded_ids(tree)
        known = set(self._ids.values())
        self._ids = {}
        self._branches = {}
        tree.clear()
        for root in (node for node in nodes if node.id not in referenced):
            # A root the operator collapsed stays collapsed; a new one opens.
            branch = tree.root.add(
                self._label(root),
                data=self._payload(root),
                expand=root.id in expanded or root.id not in known,
            )
            self._register(branch, root.id, real=True)
            self._attach_children(branch, root.id, children, {root.id}, {root.id}, expanded)
        self._restore_cursor(tree, cursor_id)

    def _attach_children(
        self,
        branch: TreeNode[TreePayload],
        node_id: int,
        children: dict[int, list[AttackEdge]],
        visited: set[int],
        path: set[int],
        expanded: set[int],
    ) -> None:
        """Attach the typed edges leaving ``node_id`` (requires/enables/leads_to).

        ``visited`` bounds the walk (a node renders at most once per root);
        ``path`` is the current ancestor chain. Attack edges are LLM-authored
        and the store imposes no acyclicity constraint, so a back-edge into
        ``path`` is a cycle and a cross-branch repeat is a diamond — both are
        rendered as marker leaves instead of descending again (Issue #15:
        unguarded recursion used to end in ``RecursionError`` on every
        refresh). ``expanded`` re-opens the branches the operator had open.
        """
        for edge in children.get(node_id, ()):
            target = self._by_id.get(edge.dst)
            if target is None:  # pragma: no cover - store guarantees both rows
                continue
            kind = escape(edge.kind)
            if target.id in path:
                marker = branch.add_leaf(
                    f"[dim]{kind} → cycle: node #{target.id}[/]", data=self._payload(target)
                )
                self._register(marker, target.id, real=False)
                continue
            if target.id in visited:
                marker = branch.add_leaf(
                    f"[dim]{kind} → repeat: see node #{target.id} above[/]",
                    data=self._payload(target),
                )
                self._register(marker, target.id, real=False)
                continue
            visited.add(target.id)
            path.add(target.id)
            label = Text.from_markup(f"[dim]{kind}[/] → ")
            label.append(self._label(target))
            if children.get(target.id):
                child = branch.add(label, data=self._payload(target), expand=target.id in expanded)
            else:  # a childless node is a leaf: no toggle icon, nothing to expand
                child = branch.add_leaf(label, data=self._payload(target))
            self._register(child, target.id, real=True)
            self._attach_children(child, target.id, children, visited, path, expanded)
            path.discard(target.id)

    def _register(self, branch: TreeNode[TreePayload], attack_id: int, *, real: bool) -> None:
        """Remember which attack node a tree node shows (markers point at theirs too)."""
        self._ids[branch.id] = attack_id
        if real:
            self._branches[attack_id] = branch

    def _cursor_attack_id(self, tree: AttackTree) -> int | None:
        """The attack node under the cursor, if any (``None`` before the first build)."""
        node = tree.cursor_node
        return self._ids.get(node.id) if node is not None else None

    def _expanded_ids(self, tree: AttackTree) -> set[int]:
        """The attack nodes whose branches are expanded right now."""
        expanded: set[int] = set()
        stack = list(tree.root.children)
        while stack:
            branch = stack.pop()
            attack_id = self._ids.get(branch.id)
            if attack_id is not None and branch.is_expanded:
                expanded.add(attack_id)
            stack.extend(branch.children)
        return expanded

    def _restore_cursor(self, tree: AttackTree, cursor_id: int | None) -> None:
        """Land the cursor back on its attack node after a rebuild (when it still exists)."""
        if cursor_id is None or cursor_id not in self._branches:
            return
        _ = tree.last_line  # lays the fresh nodes out, so each one knows its line
        tree.move_cursor(self._branches[cursor_id])

    @staticmethod
    def _payload(node: AttackNode) -> TreePayload:
        """Tree-node data: (kind, finding_ref, title) for the activation handler."""
        return (node.kind, node.finding_ref, node.title)

    def _label(self, node: AttackNode) -> Text:
        """One node label: the kind tag (a finding's in its severity color), then the title.

        Only the tag is markup — bounded enum values and theme colors. The
        title is target/agent data: it goes through the §6.8 masker as a
        ``Text`` (secrets masked, untrusted markers kept for the TUI
        renderer) and is never parsed as markup (F-13).
        """
        label = Text.from_markup(f"{self._tag(node)} ")
        label.append(self.masker(node.title))
        return label

    def _tag(self, node: AttackNode) -> str:
        """The leading kind tag; a linked finding shows its severity in the traffic-light color."""
        if node.kind == "finding" and node.finding_ref is not None:
            severity = self._severities.get(node.finding_ref)
            if severity is not None:
                return f"[{severity_style(severity)}]{severity.value}[/]"
        return _KIND_MARK.get(node.kind, escape(node.kind))
