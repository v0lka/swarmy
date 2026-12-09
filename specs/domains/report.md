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

Constants and sort orders (pinned by `TestReportContent`,
`tests/unit/report/test_generator.py`): `DRAFT_MARK` = "**DRAFT — requires
pentester review before any use.**"; `SEVERITY_ORDER` = critical, high,
medium, low, info; findings sort = status rank (verified, candidate,
rejected) then severity then id. The view models (full fields in
`src/swarmy/report/generator.py`): `FindingView` (one finding row;
`endpoint_label` = `"METHOD path (host)"` when `endpoint_ref` set;
`evidence` refs `{evidence_id, kind, path}` session-relative),
`EndpointView` (appendix row; parameters rendered `"name(query),
name(body)"` — pipe-free), `AttackTreeView` (one connected component of
the node graph: `root_id`, text `lines`, the `mermaid` block),
`ReportData` (everything the template renders: target, scope, statistics,
findings, endpoints, trees, totals).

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

Enforced by `TestReportContent`, `TestReportEscaping`,
`TestMermaidSubset` and `TestGenerateReportTool`
(`tests/unit/report/test_generator.py`) plus the integration scenarios
(`tests/integration/report/`).

Report structure (the template's section order): header (Target, Scope allowlist, Period) → **Summary** (totals table: endpoints recorded, findings total/verified, attack-tree components, journal events + per-type counts) → **Findings** (one `### [SEVERITY] title (status)` block per finding, sorted as above, with metadata line, CVSS vector, endpoint, description, numbered reproduction steps, evidence links) → **Attack trees** (per component: the text chain, then the mermaid block) → **Appendix: researched endpoints** (the endpoint table).

## Invariants

- Deterministic: no LLM, no network — the same memory state always renders the same markdown — enforced by `TestNoLlmNoNetwork`.
- The first line of every generated report is the draft mark; the report is a verification aid, never a deliverable before pentester review — enforced by `TestReportContent`.
- `swarmy.report` reads memory strictly read-only and never opens the journal — the statistics cross the boundary as the injected `ReportStatistics` value.
- RD-7: `swarmy.core` never imports `swarmy.report` — the composition root (`cli.py`, L2) injects `make_generate_report_tool` through the `ReportToolFactory` protocol; a session built without the factory (tests, library use) simply has no `generate_report` tool — enforced by the import rules (`tests/unit/test_architecture.py`).
- `generate_report` declares no risk class: the registry's `passive` default applies — the tool is never HITL-gated under any profile — enforced by `tests/unit/tools/test_registry.py` and `TestGenerateReportTool`.
- Every target/LLM-derived string rendered into the report is `_report_safe`-escaped **in the view models** (the template interpolates only report-safe text plus structural tokens); evidence paths stay verbatim (session-generated, not target-derived) — enforced by `TestReportEscaping`.
- `_report_safe` escaping: `&` `<` `>` become HTML entities; `|` `` ` `` `[` are backslash-escaped (table pipes, code spans, link brackets lose their markdown structure); a line starting with `#` or `!` gets a leading backslash (no headings/images can be forged) — enforced by `TestReportEscaping`.
- The mermaid subset: `graph TD` only, double-quoted node labels, `-->` / `-->|label|` edges; node labels are sanitized to `[A-Za-z0-9 .,:;!?%&*+_/ -]` (no `<`/`>` — the raw-HTML vector in loose renderers), quotes become apostrophes, length capped at 120; a plain-text rendering of every tree precedes the mermaid block — enforced by `TestMermaidSubset`.
- Findings order is total and stable: verification status rank, then severity (critical first), then id — enforced by `TestReportContent`.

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
