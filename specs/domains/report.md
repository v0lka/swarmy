# Report

## Purpose

The deterministic markdown session report: a read-only consumer of the session memory (findings, endpoints, attack trees) rendered through jinja2 into `<session-dir>/report.md`. No LLM and no network participate anywhere — the orchestrator's `generate_report` platform tool merely triggers the render.

## Key Files

- `src/swarmy/report/generator.py` — `ReportGenerator`, the view models, `_report_safe`, `make_generate_report_tool`.
- `src/swarmy/report/templates/report.md.j2` — the bundled jinja2 template.
- `src/swarmy/core/session.py` — the `ReportToolFactory` protocol (RD-7), the `_build_orchestrator_tools` injection, the journal-derived statistics provider.
- `src/swarmy/cli.py` — the composition root that supplies `make_generate_report_tool` to the session (core never imports `swarmy.report`).
- `src/swarmy/memory/models.py` — `ReportStatistics` (the leaf DTO crossing the core/report boundary).

## Core Types

```python
DRAFT_MARK: Final[str] = "**DRAFT — requires pentester review before any use.**"
SEVERITY_ORDER: Final[tuple[Severity, ...]] = (
    Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW, Severity.INFO,
)
_STATUS_RANK = {verified: 0, candidate: 1, rejected: 2}   # findings sort key part 1

class FindingView(BaseModel):        # report row of one finding
    finding_id, type, status, severity, cvss_vector, title, description,
    reproduction: list[str], created_by,
    endpoint_label: str | None,      # "METHOD path (host)" when endpoint_ref set
    evidence: list[EvidenceRef]      # {evidence_id, kind, path} — session-relative

class EndpointView(BaseModel):       # appendix table row
    endpoint_id, method, path, host, research_status, out_of_scope,
    parameters: str                  # "name(query), name(body)" — pipe-free

class AttackTreeView(BaseModel):     # one connected component of the node graph
    root_id: int
    lines: list[str]                # text rendering (the fallback)
    mermaid: list[str]              # the mermaid subset block

class ReportData(BaseModel):         # everything the template renders
    target_base_url, scope_entries: list[str], statistics: ReportStatistics,
    findings: list[FindingView], endpoints: list[EndpointView],
    trees: list[AttackTreeView],
    findings_total, verified_total, endpoints_total, nodes_total: int
```

`ReportStatistics` (defined in the memory leaf so neither core nor report imports the other): `events_total`, `events_by_type`, `period_start` / `period_end` (UTC ISO timestamps of the journal span; `"n/a"` when empty) — computed by the session wiring from the journal tail (10 000 rows), never by this package.

## Flow

```
orchestrator calls generate_report()        # zero-argument platform tool
  └─ ReportGenerator(store).generate(base_url, scope_labels, statistics())
       ├─ _sorted_findings      every finding, sorted (status rank, then
       │                         severity order, then id — stable)
       ├─ _finding_view         endpoint label resolved through the store,
       │                         evidence rows resolved to session-relative
       │                         paths (session_paths[0] per evidence id)
       ├─ _endpoint_view        parameters rendered "name(location), …"
       ├─ _tree_views           attack-node graph: weakly connected
       │                         components (union-find over the typed
       │                         edges), ordered by smallest node id;
       │                         isolated nodes are single-node components
       ├─ template render       jinja2 (autoescape=False — the text is
       │                         report-safe already; trim_blocks,
       │                         lstrip_blocks, keep_trailing_newline)
       └─ return DRAFT_MARK + "\n" + markdown
  └─ write <session-dir>/report.md (UTF-8)
  └─ "report written to <path> (<n> bytes)"      # the tool's result text
```

Report structure (the template's section order): header (Target, Scope allowlist, Period) → **Summary** (totals table: endpoints recorded, findings total/verified, attack-tree components, journal events + per-type counts) → **Findings** (one `### [SEVERITY] title (status)` block per finding, sorted as above, with metadata line, CVSS vector, endpoint, description, numbered reproduction steps, evidence links) → **Attack trees** (per component: the text chain, then the mermaid block) → **Appendix: researched endpoints** (the endpoint table).

## Invariants

- Deterministic: no LLM, no network — the same memory state always renders the same markdown.
- The first line of every generated report is the draft mark; the report is a verification aid, never a deliverable before pentester review.
- `swarmy.report` reads memory strictly read-only and never opens the journal — the statistics cross the boundary as the injected `ReportStatistics` value.
- RD-7: `swarmy.core` never imports `swarmy.report` — the composition root (`cli.py`, L2) injects `make_generate_report_tool` through the `ReportToolFactory` protocol; a session built without the factory (tests, library use) simply has no `generate_report` tool.
- `generate_report` declares no risk class: the registry's `passive` default applies — the tool is never HITL-gated under any profile.
- Every target/LLM-derived string rendered into the report is `_report_safe`-escaped **in the view models** (the template interpolates only report-safe text plus structural tokens); evidence paths stay verbatim (session-generated, not target-derived).
- `_report_safe` escaping: `&` `<` `>` become HTML entities; `|` `` ` `` `[` are backslash-escaped (table pipes, code spans, link brackets lose their markdown structure); a line starting with `#` or `!` gets a leading backslash (no headings/images can be forged).
- The mermaid subset: `graph TD` only, double-quoted node labels, `-->` / `-->|label|` edges; node labels are sanitized to `[A-Za-z0-9 .,:;!?%&*+_/ -]` (no `<`/`>` — the raw-HTML vector in loose renderers), quotes become apostrophes, length capped at 120; a plain-text rendering of every tree precedes the mermaid block.
- Findings order is total and stable: verification status rank, then severity (critical first), then id.

## Configuration

None — the template is bundled package data (`report/templates/report.md.j2`, loaded via `importlib.resources`); the `template_text` constructor parameter is a test seam, not a config surface. Scope labels arrive pre-rendered from the session wiring (`domain=…`, `ip_subnet=…`, `port=…`, `scheme=…`).

## Extension Points

- A new report section or column: edit `report/templates/report.md.j2` and the corresponding view model — the generator's queries and the escaping contract stay as they are.
- The tool is not extensible by design: it is a platform tool with a fixed zero-argument signature; rendering changes are template/view changes.

## Related Specs

- [memory.md](memory.md) — the read model (findings, endpoints, attack nodes/edges, evidence) the generator queries.
- [events.md](events.md) — the journal the statistics summarize.
- [session/README.md](session/README.md) — the composition root injecting the report tool factory.
- [../architecture/layers.md](../architecture/layers.md) — the core/report import boundary (RD-7, arch §2.5).
- [context-projection.md](context-projection.md) — the digest discipline upstream of every `*_digest` the memory carries.
