# ADR-007: journal-first event fan-out over an append-only events table

## Status

Accepted

## Context

Events are the session's audit backbone (the journal is the declared primary observability source) and its reaction backbone (runtime policies, TUI updates, mid-session scope-contour updates subscribe to them). Two kinds of consumers with different needs: live subscribers want in-memory, low-latency delivery; resume/report/TUI replay want a durable, ordered, complete record. The guarantee that ties them together: anything a subscriber reacts to must already be durable — otherwise a crash between reaction and persistence leaves the audit trail contradicting what actually happened, and the swarm's security replays (scope marks, judge gates, approval queue) would depend on in-memory state. Canon: spec.md §13 D3/D27/D32, architecture.md §5.3–§5.4.

## Decision

An in-memory `EventBus` (one queue per subscriber) plus an append-only `events` table in `memory.sqlite` (D3), with **journal-first ordering** (hard invariant 2):

- Every event — from the agent `emit_event` tool or the platform emit contour — is created through `EventRegistry.create` (typed payload validation), then `journal.append` performs a single `INSERT` and **commits before returning** the envelope; only then does `bus.publish` fan out to the subscriber queues. The SQLite-assigned row id (taken from the INSERT cursor's `lastrowid`, not a follow-up query a concurrent INSERT could hijack) becomes the envelope id and the delivery order — every subscriber observes ascending ids.
- The table is append-only in storage, not just in discipline: the `events_no_update`/`events_no_delete` schema triggers reject any mutation.
- Emission is channeled: `source`/`source_detail` are bound by the emit factory (never agent-supplied), platform-only types are rejected for non-platform sources, and journal reads tolerate unknown types (`UnknownEventPayload`, D27) so an older build opens a newer session folder without crashing.
- Subscriber handler exceptions are isolated (logged under `swarmy.events`; delivery to that subscriber and all others continues) — a broken consumer cannot break the audit path.

See [events.md](../domains/events.md) for the envelope, registry and emit tool this decision governs.

## Consequences

**Positive**

- Durability before reaction: a crash anywhere after fan-out still leaves the complete record; resume replays the journal tail (`runtime.restore`) and reconstructs notifications and pending approvals from it.
- Deterministic ordering: the monotonic journal id is the delivery order, so replay and live delivery agree on sequence; `by_correlation` reads tie findings and events back to the delegation that produced them.
- Tamper-resistance at the storage level: the triggers make editing the journal a schema violation, which matters because the journal is the evidence of what the swarm did to the target.
- The audit property is structural, not conventional: the `JournalWriter.append` code path cannot publish first — the bus is reached only after the commit returns.

**Negative**

- Every event pays a synchronous disk write (INSERT + COMMIT) on the emit path before any subscriber is notified — latency on every mutation tool (each memory write publishes an event), and writes serialize through the single `events` connection.
- Single-process by design: the in-memory bus has no cross-process subscribers; anything needing multi-consumer distribution would require an external mechanism (deliberately out of scope — see the rejected broker).
- The journal grows monotonically for the session's lifetime (deliberate — it is the audit trail; reads are indexed and ranged, but v0.1 has no compaction story).

## Alternatives Considered

- **Direct synchronous dispatch only (a bare in-memory bus, no journal).** Rejected (D3: "bare in-memory — audit and resume are lost"): a restart forgets the mission's history, report generation has no source, the TUI cannot replay, and the platform's observability stance (the journal as the primary source) collapses; the security-relevant replays (scope marks, judge escalation gates) would also be impossible.
- **Fan-out first, persist asynchronously (journal-after-publish).** Rejected: it inverts the guarantee — subscribers would react to events a crash could then erase, so the live system and the durable record diverge precisely under failure, the moment the audit trail matters most; the anti-pattern is pinned explicitly ("journaling after fan-out … subscribers must always trail the journal").
- **An external message broker (Redis, Kafka, …).** Rejected (D3: "a broker — redundant locally"): the session is a single local process — a broker adds an operator-visible service to install, run and secure (P1/P4), would become a second storage engine for events (a forbidden invariant) or duplicate durability with its own persistence, expands the network and exfiltration surface, and breaks single-folder session portability ([ADR-002](002-single-file-sqlite-session-storage.md)). The bus + journal pair covers the local single-process case with zero additional infrastructure.
