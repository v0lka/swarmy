"""Swarm Activity panel: live journal feed, delegation table, approvals line (T4.2.2).

The feed shows the newest ``FEED_LINES`` envelopes of the state's feed
window, one line each: time, type (colored by its type group), source and a
digest of the payload. Every line passes through the §6.8 display masker
(secrets masked, untrusted markers painted red, never printed). Lines are
**appended incrementally**: a refresh folds only the envelopes newer than
the last one rendered, so the old lines are never rebuilt — one pass over
400 events writes 400 lines once. The filter chips narrow the feed by type
group (all/http/task/guardrail/memory) and rebuild the log once from the
panel's own line cache.

Below the feed: the ``task()`` delegation table keyed by ``correlation_id``
(``TaskRequested``/``TaskCompleted`` pairs, status colored) and the one-line
status of the approvals FIFO queue. Both re-render on change only.

Repainting itself is not the panel's decision: the dirty-tab model
(``TabState.stale`` in ``tui/state.py``, driven by ``app.refresh_panels``)
renders a panel only while its tab is shown and catches a hidden tab up in
one render on activation.
"""

from __future__ import annotations

from collections import deque
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, RichLog, Static

from swarmy.events.models import (
    AttackTreeUpdatedPayload,
    EndpointsDiscoveredPayload,
    EndpointUpdatedPayload,
    FindingCandidatePayload,
    FindingRejectedPayload,
    FindingVerifiedPayload,
    GuardrailBlockedPayload,
    OperatorDecisionPayload,
    OperatorMessagePayload,
    OutboundSecretWarnPayload,
    RaceBurstExecutedPayload,
    ScopeChangedPayload,
    SubagentNudgedPayload,
    TargetSetPayload,
    TaskCompletedPayload,
    TaskRequestedPayload,
)
from swarmy.tui.theme import CRITICAL, FOCUSED, GOOD, TITLE, WARNING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from textual.app import ComposeResult

    from swarmy.events.models import EventEnvelope
    from swarmy.tui.state import SessionView, TuiState

#: The feed window: the newest envelopes the panel keeps (userguide §6.3).
FEED_LINES: Final[int] = 400

#: Rich style bound of the log. A wrapped line takes several strips, so the
#: bound is a multiple of the window: it keeps a long session from growing
#: the widget without limit while normally holding the whole window.
_LOG_MAX_LINES: Final[int] = FEED_LINES * 4

#: The filter chips of the feed: (group, label). ``all`` shows every group,
#: the others one type group each (the operator group and module-defined
#: types are visible under ``all`` only).
_FEED_FILTERS: Final[tuple[tuple[str, str], ...]] = (
    ("all", "all"),
    ("http", "http"),
    ("task", "task"),
    ("guardrail", "guardrail"),
    ("memory", "memory"),
)
_FILTER_NAMES: Final[frozenset[str]] = frozenset(group for group, _label in _FEED_FILTERS)

#: The built-in taxonomy by type group: delegation lifecycle (task), the
#: guardrail denies and outbound-secret warnings (guardrail), the domain
#: writes that feed the memory snapshots (memory), the operator's own
#: journal entries (operator) and the network contour — the HTTP traffic
#: rows plus the platform's burst audit event ``RaceBurstExecuted``
#: (AD-15: it is the audit record of every synchronized burst and belongs
#: with the network rows it reconciles — issue 28 of the race review).
#: Module-defined ``Http*`` event types (the v0.1 taxonomy has none) land in
#: the ``http`` group; anything else is ``other`` — shown under ``all``,
#: uncolored.
_TYPE_GROUPS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "TaskRequested": "task",
        "TaskCompleted": "task",
        "SubagentNudged": "task",
        "GuardrailBlocked": "guardrail",
        "OutboundSecretWarn": "guardrail",
        "TargetSet": "memory",
        "ScopeChanged": "memory",
        "EndpointsDiscovered": "memory",
        "EndpointUpdated": "memory",
        "FindingCandidate": "memory",
        "FindingVerified": "memory",
        "FindingRejected": "memory",
        "AttackTreeUpdated": "memory",
        "OperatorMessage": "operator",
        "OperatorDecision": "operator",
        "RaceBurstExecuted": "http",
    }
)

#: The type color by group (theme tokens): http → primary, task → good,
#: guardrail → warning, memory → dim, operator → cyan (the theme's focused
#: cyan). Unknown groups render plain.
_GROUP_STYLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "http": TITLE,
        "task": GOOD,
        "guardrail": WARNING,
        "memory": "dim",
        "operator": FOCUSED,
    }
)

#: Delegation status colors (the traffic light of the Plans panel).
_STATUS_STYLES: Final[Mapping[str, str]] = MappingProxyType(
    {"completed": GOOD, "failed": CRITICAL, "running": WARNING}
)


def feed_group(event_type: str) -> str:
    """The type group of one event type name (see :data:`_TYPE_GROUPS`)."""
    group = _TYPE_GROUPS.get(event_type)
    if group is not None:
        return group
    return "http" if event_type[:4].lower() == "http" else "other"


def _digest(envelope: EventEnvelope) -> str:
    """A short human digest of one payload (raw; masking happens at render)."""
    payload = envelope.payload
    if isinstance(payload, (TaskRequestedPayload, TaskCompletedPayload)):
        return f"{payload.subagent} · {payload.status} · {payload.summary_digest}"
    if isinstance(payload, GuardrailBlockedPayload):
        return f"{payload.tool_name} blocked ({payload.layer}/{payload.rule_id}): {payload.reason}"
    if isinstance(payload, OutboundSecretWarnPayload):
        secrets = ", ".join(payload.secret_names)
        locations = ", ".join(payload.locations)
        return f"{payload.tool_name} carried operator secrets [{secrets}] in {locations}"
    if isinstance(payload, RaceBurstExecutedPayload):
        statuses = payload.statuses
        answered = sum(1 for status in statuses if status is not None)
        return (
            f"burst n={payload.n} · {payload.host} · {answered}/{len(statuses)} answered · "
            f"jitter {payload.release_jitter_ms} ms"
        )
    if isinstance(payload, OperatorMessagePayload):
        return payload.text_digest
    if isinstance(payload, OperatorDecisionPayload):
        edited = " (args edited)" if payload.edited_args_digest is not None else ""
        return f"{payload.decision} {payload.request_id}{edited}"
    if isinstance(payload, SubagentNudgedPayload):
        return f"{payload.subagent} nudged · {payload.nudge_digest}"
    if isinstance(payload, EndpointsDiscoveredPayload):
        return f"{len(payload.endpoints)} endpoints, {payload.out_of_scope_count} out of scope"
    if isinstance(payload, EndpointUpdatedPayload):
        return f"endpoint #{payload.endpoint_id}"
    if isinstance(payload, FindingCandidatePayload):
        endpoint = payload.endpoint_ref
        where = f" · endpoint #{endpoint}" if endpoint is not None else ""
        return f"#{payload.finding_id} {payload.finding_type.value}{where}"
    if isinstance(payload, (FindingVerifiedPayload, FindingRejectedPayload)):
        severity = f" {payload.severity.value}" if payload.severity is not None else ""
        reason = f" · {payload.reason}" if payload.reason else ""
        return f"#{payload.finding_id}{severity}{reason}"
    if isinstance(payload, AttackTreeUpdatedPayload):
        node = payload.node_id if payload.node_id is not None else "-"
        edge = payload.edge_id if payload.edge_id is not None else "-"
        return f"tree #{payload.tree_id} · {payload.op} node {node} edge {edge}"
    if isinstance(payload, TargetSetPayload):
        return f"target #{payload.target_id} · {payload.base_url}"
    if isinstance(payload, ScopeChangedPayload):
        return f"{len(payload.added)} scope entries added · {payload.operator_comment}"
    # Module-defined types: their own fields, compact JSON (the projector
    # bounds it like every other digest).
    return payload.model_dump_json()


class ActivityPanel(Vertical):
    """Live event feed + ``task()`` delegation overview + approvals status."""

    BORDER_TITLE = "Swarm Activity"

    #: Layout only — colors come from the shared theme; the panel stays a
    #: self-contained drop-in for the tab strip (arch §10.1).
    DEFAULT_CSS = """
    ActivityPanel {
        height: 1fr;
    }
    #activity-filters {
        height: auto;
    }
    #activity-log {
        height: 2fr;
    }
    #delegation-table {
        height: 1fr;
    }
    #approvals-status {
        dock: bottom;
        height: 1;
    }
    """

    def __init__(self, widget_id: str, masker: Callable[[str], Text]) -> None:
        """Bind the grid cell id and the §6.8 display renderer.

        ``masker`` is the display projection applied to every rendered
        digest: secrets never reach the feed and §6.8 markers are painted as
        a red background instead of printed.
        """
        super().__init__(id=widget_id)
        self.masker = masker
        self.filter: str = "all"
        # The rendered feed window, oldest first: (group, line). The log is
        # rebuilt from it when the filter changes; new envelopes append.
        self._lines: deque[tuple[str, Text]] = deque(maxlen=FEED_LINES)
        self._last_id: int | None = None  # the newest envelope id folded so far
        self._delegations: tuple[tuple[str, str, str, str], ...] | None = None
        self._status_key: tuple[int, str, str] | None = None

    def compose(self) -> ComposeResult:
        """Filter chips, the feed log, the delegation table, the queue status."""
        with Horizontal(id="activity-filters"):
            for group, label in _FEED_FILTERS:
                yield Button(label, id=f"filter-{group}", compact=True)
        yield RichLog(
            id="activity-log",
            markup=False,
            wrap=True,
            highlight=False,
            max_lines=_LOG_MAX_LINES,
        )
        yield DataTable(id="delegation-table", cursor_type="row")
        yield Static("", id="approvals-status", markup=False)

    def on_mount(self) -> None:
        """One-time column setup and the active chip of the default filter."""
        self.query_one("#delegation-table", DataTable).add_columns(
            "correlation", "subagent", "status", "summary"
        )
        self._paint_filter_chips()

    @property
    def log_widget(self) -> RichLog:
        """The feed log."""
        return self.query_one("#activity-log", RichLog)

    # ---- the snapshot cache ----

    def refresh_state(self, state: TuiState, view: SessionView) -> None:
        """Fold the new feed envelopes in, then the delegations and the queue (masked)."""
        del view  # masking goes through the panel masker; the facade is unused
        self._extend_feed(state)
        self._refresh_delegations(state)
        self._refresh_status(state)

    # ---- filters ----

    def set_filter(self, group: str) -> None:
        """Apply a type-group filter (``all`` or one of the chips) and rewrite the feed."""
        if group not in _FILTER_NAMES:
            raise ValueError(f"unknown feed filter: {group!r}")
        self.filter = group
        self._paint_filter_chips()
        self._rewrite_log()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """A filter chip: narrow the feed to its group (or back to all)."""
        button_id = event.button.id or ""
        if button_id.startswith("filter-"):
            self.set_filter(button_id.removeprefix("filter-"))

    def _paint_filter_chips(self) -> None:
        """Light the active chip (``primary``) and dim the others (``default``)."""
        for group, _label in _FEED_FILTERS:
            button = self.query_one(f"#filter-{group}", Button)
            button.variant = "primary" if group == self.filter else "default"

    def _matches(self, group: str) -> bool:
        """Whether a line of ``group`` passes the current filter."""
        return self.filter == "all" or group == self.filter

    # ---- the feed ----

    def _extend_feed(self, state: TuiState) -> None:
        """Append the envelopes newer than the last rendered one (one pass each).

        Nothing older is touched: a refresh with no new envelope writes
        nothing; with ten, exactly ten lines — the window is never rebuilt.
        """
        fresh = state.recent_feed(FEED_LINES)
        if self._last_id is not None:
            fresh = [envelope for envelope in fresh if envelope.id > self._last_id]
        if not fresh:
            return
        log = self.log_widget
        for envelope in fresh:
            group = feed_group(envelope.type)
            line = self._feed_line(envelope, group)
            self._lines.append((group, line))
            if self._matches(group):
                log.write(line)
        self._last_id = fresh[-1].id

    def _rewrite_log(self) -> None:
        """Rebuild the log from the line cache under the current filter (a filter change)."""
        log = self.log_widget
        log.clear()
        for group, line in self._lines:
            if self._matches(group):
                log.write(line)

    def _feed_line(self, envelope: EventEnvelope, group: str) -> Text:
        """One feed line: time, colored type, source, masked digest (literal text).

        Built from an unstyled ``Text`` with one span per token: a base style
        on the line itself would also dim the appended (untrusted-marked)
        digest, whose spans are copied verbatim by ``append_text``.
        """
        line = Text()
        line.append(envelope.ts.astimezone().strftime("%H:%M:%S"), style="dim")
        line.append(" ")
        line.append(envelope.type, style=_GROUP_STYLES.get(group, ""))
        line.append(" ")
        line.append(f"{envelope.source.value}/{envelope.source_detail}", style="dim")
        line.append(" ")
        line.append_text(self.masker(_digest(envelope)))
        return line

    # ---- delegations ----

    def _refresh_delegations(self, state: TuiState) -> None:
        """Mirror the journal's TaskRequested/TaskCompleted pairs by cid (on change only)."""
        requested: dict[str, tuple[str, str]] = {}
        completed: dict[str, TaskCompletedPayload] = {}
        for envelope in state.feed:
            payload = envelope.payload
            if isinstance(payload, TaskRequestedPayload):
                requested[payload.correlation_id] = (payload.subagent, payload.summary_digest)
            elif isinstance(payload, TaskCompletedPayload):
                completed[payload.correlation_id] = payload
        rows: list[tuple[str, str, str, str]] = []
        for cid, (subagent, summary) in requested.items():
            done = completed.get(cid)
            rows.append(
                (
                    cid,
                    subagent,
                    done.status if done is not None else "running",
                    done.summary_digest if done is not None else summary,
                )
            )
        rendered = tuple(rows)
        if rendered == self._delegations:
            return
        self._delegations = rendered
        table = self.query_one("#delegation-table", DataTable)
        table.clear()
        for cid, subagent, status, digest in rendered:
            table.add_row(
                cid[:8],
                Text(subagent),
                Text(status, style=_STATUS_STYLES.get(status, "")),
                self.masker(digest),
                key=cid,
            )

    # ---- the approvals queue ----

    def _refresh_status(self, state: TuiState) -> None:
        """One-line approvals queue status (FIFO length and head; arch §10.1)."""
        count = len(state.approvals)
        head = state.approvals[0] if state.approvals else None
        key = (count, head.tool if head else "", head.origin if head else "")
        if key == self._status_key:
            return
        self._status_key = key
        status = self.query_one("#approvals-status", Static)
        if head is None:
            status.update(Text("approvals queue: empty", style="dim"))
            return
        line = Text("approvals queue: ", style="dim")
        line.append(str(count), style=f"bold {WARNING}")
        line.append(" pending; head: ", style="dim")
        line.append_text(self.masker(f"{head.tool} ({head.origin})"))
        status.update(line)
