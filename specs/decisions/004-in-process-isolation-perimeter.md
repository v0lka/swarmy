# ADR-004: subagents run in-process, isolated by the tool perimeter instead of OS sandboxing

## Status

Accepted

## Context

Subagent module code is operator-installed, potentially third-party, and is driven by LLM decisions against a live target. The security question is what a module's Python code could do outside the platform's control: bypass scope and limits with direct network calls, touch the journal or memory directly, or spawn processes. OS-level isolation (containers, per-module processes, proxies) would protect against this more strongly — but the platform principles pull the other way: P1/P4 demand a lightweight, locally runnable tool (Docker sandboxing is explicitly out of scope for v0.1, spec §1.4), and the L0 harness composes subagents as in-graph dicts whose delegation surface is `task()`, not IPC. Canon: spec.md §13 D4/D31/D34, architecture.md §8.3.

## Decision

Modules run **in-process**, and isolation is enforced by the platform tool perimeter — deterministic, load-time and structural controls:

- **Import discipline**: module code is imported under generated `sys.modules` names (never `sys.path`); `swarmy.modules.*` never imports `swarmy.core.engine` (enforced by `tests/unit/test_architecture.py`).
- **AST deny-list scan at load** (D31): module `tools/**/*.py` and `skills/**/*.py` are statically scanned; imports of `socket`, `urllib`, `http.client`, `httpx`, `aiohttp`, `requests`, `subprocess` and the call shapes `os.system`, `os.popen`, `asyncio.open_connection`, `asyncio.start_server` are collected as load problems — a module that could reach the network or spawn processes directly never loads.
- **Object-level denial**: modules never receive the bus, journal, `MemoryStore`, HTTP client or engine objects — only the platform toolset (`memory_*`, `http_*`, `emit_event`, `session_info`, `update_finding_status`, and `http_race` only via the manifest `platform_tools` opt-in). Delegation happens only through the orchestrator's L0 `task()`.
- **Runtime perimeter**: every network call to the target goes through `SwarmyHttpClient`/`RaceBurstSender` after `GuardrailPipeline` approval (checked pre-connect); the `invariant:platform-http` guardrail denies network-bearing arguments that do not name a platform tool; an undeclared module-tool risk class defaults to `destructive` — the most gated class (D34).

This is a trust decision documented in `SECURITY.md`: installing a module is a code-execution decision; the perimeter is deterministic control over the sanctioned paths, not a sandbox guarantee against determined evasion. See [module-platform.md](../contracts/module-platform.md).

## Consequences

**Positive**

- Zero deployment footprint: no container runtime, no process supervision, no proxy to operate — the tool runs locally on every CI platform (windows/macos/linux, amd64/arm64).
- Enforcement is code and tests, not policy: the AST scan, the import gate and the guardrail invariants are deterministic and continuously tested; adding a module stays a folder drop.
- In-process tool calls are cheap (no IPC serialization), and the middleware stack (guardrails, projection) wraps every call uniformly for platform and module tools alike.

**Negative**

- No memory-safety boundary: a module that evades the static scan (e.g., dynamically constructed imports) runs with the process's privileges — the deny-list is best-effort against careless authors, not a defense against malicious ones; the operator's vetting of module sources is the actual control (the SECURITY.md threat model).
- No fault isolation: a module tool that hangs stalls its delegation (the platform owns timeouts only on its own contour); one that corrupts process state takes the whole session down. `ToolErrorFeedbackMiddleware` converts tool-body exceptions into model feedback, not into process survival.
- The deny-list needs maintenance as evasion patterns and common libraries evolve; inverting it into an allowlist (`swarmy.*` + vetted stdlib) was rejected as too heavy for module authors in v0.1 (D31) and remains a seam if the contract expands.

## Alternatives Considered

- **A Docker sandbox per module (or per subagent).** Rejected: against P1/P4 — a container runtime is heavy infrastructure for a local pentest tool, breaks the no-daemon portability posture (the CI matrix includes Windows, where containers are a burden), and Docker execution sandboxing is explicitly out of scope for v0.1; an *optional* sandbox stays a roadmap item rather than a baseline dependency (D4).
- **Separate processes per module (IPC).** Rejected: the security gain without a container is marginal (module code still runs with the operator's OS privileges), while the cost is real — every tool call becomes cross-process (guardrail evaluation, projection and registry state serialized through IPC), process lifecycle and supervision complexity lands on the operator, and the L0 delegation surface (`task()` over in-graph subagents) would have to be re-implemented as custom transport, forking the harness seam [ADR-001](001-deepagents-harness-pin.md) keeps minimal.
- **A local network proxy interposing all egress (scope enforcement in the proxy).** Rejected: it protects only the network dimension — not direct store/journal access, since the same modules still run in-process; it adds a component to install and operate (P4); it duplicates controls the platform already owns deterministically at a single point (the client contour + pre-connect guardrails + limiter); and external proxy integration (Burp/mitm) is deliberately a post-MVP item rather than a built-in dependency.
