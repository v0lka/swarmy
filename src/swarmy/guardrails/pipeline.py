"""``GuardrailPipeline`` + ``GuardrailMiddleware``: the pre-tool-call gate (arch §6.5, T1.4.5).

AND-composition of three deterministic layers (spec §8.2, D11): a deny from
*any* layer denies the operation; allowing requires every layer to allow.
Evaluation order is fixed — layer 1 invariants → layer 2 engine rules →
layer 3 the module's own rules for its own tools — and the first denial
becomes the agent feedback, so reports are deterministic.

The LLM judge band (arch §6.7, P3.4/RD-2) is consulted **only after** layers
1-3 allowed the call (T3.4.1 spy-AC); it can flag a call for the record or
escalate it to HITL, never unblock a deterministic deny (D11), and no LLM
sits in the critical path of a denial (arch §17).

Violation semantics (spec §8.5): a blocked call is **not executed**. The
pipeline hands the ``GuardrailBlockedPayload`` to the wiring-provided sink —
the sink appends it to the journal *before* any bus fan-out (arch §5.3,
invariant 2) and the middleware returns a textual feedback (rule id, layer,
reason) to the agent instead of the tool result. Forced override is
operator-only via HITL.

``tool_args_digest`` routes the deterministic JSON serialization of the
arguments through the ``ContextProjector`` (T2.3.2, RD-4 closed): operator
secrets are masked and the §6.8 budget/normalization steps run before the
digest is stored, so the journal never carries a verbatim secret. The same
projection covers the deny feedback and the journaled ``reason``: invariant
reasons embed raw tool-argument URLs, and the deny ``ToolMessage`` bypasses
the post-tool-call ``ProjectorMiddleware`` (a deny short-circuits the
handler), so ``GuardrailMiddleware`` projects the feedback itself and the
sink payload's ``reason`` is projected exactly like the digest (arch §16.4,
§6.8; Issue #39). Argument trees above :data:`MAX_ARGS_SCAN_BYTES` are
denied before any rule regex scans them (F-10, CWE-1333).

Assembly (arch §6.5): each ``GuardrailMiddleware`` instance carries the full
layer set of its agent — subagent: invariants + engine + the module's own
rules; orchestrator: invariants + engine (``module_guardrails=None``).

L0 extension point (arch §2.1 table, §19.1): verified against the pinned
deepagents 0.7.41 stack — the hook is ``AgentMiddleware.awrap_tool_call``
(langchain 1.5.2) receiving a ``langgraph.prebuilt.tool_node.ToolCallRequest``
whose ``tool_call`` dict carries ``name``/``args``/``id``; returning a
``ToolMessage`` skips the handler, i.e. skips the tool. The synchronous
``wrap_tool_call`` is deliberately fail-closed: swarmy runs agents
asynchronously only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Final, NamedTuple, Protocol

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from pydantic import BaseModel, ConfigDict

from swarmy.events.models import GuardrailBlockedPayload
from swarmy.guardrails.engine_rules import default_engine_rules
from swarmy.guardrails.invariants import InvariantLayer, default_invariants
from swarmy.guardrails.models import (
    BlockedFeedback,
    GuardrailLayer,
    GuardrailRule,
    ModuleGuardrails,
    Verdict,
    feedback_text,
)
from swarmy.tools.projector import ContextProjector

if TYPE_CHECKING:
    import asyncio

    from langgraph.prebuilt.tool_node import ToolCallRequest
    from langgraph.types import Command

#: Payload sink invoked on a denial (arch §6.5): the wiring binds it to the
#: session journal + bus with journal-append *before* bus fan-out (§5.3).
#: ``None`` (tests, pure evaluation) skips violation recording.
BlockedSink = Callable[[GuardrailBlockedPayload], Awaitable[None]]


class JudgeBand(Protocol):
    """The judge-slot contract (arch §6.7, P3.4/RD-2).

    Implemented over :class:`~swarmy.guardrails.judge.LlmJudge` by the
    session wiring; consulted by :meth:`GuardrailPipeline.check_and_report`
    **only after** layers 1-3 allowed the call (T3.4.1 spy-AC) — the band
    journals its own notes and never unblocks a deterministic deny (D11).
    """

    def gate_for(self, tool_name: str) -> tuple[Verdict, BlockedFeedback | None] | None:
        """Standing class verdict for the tool (deny / pending escalation) or ``None``."""
        ...

    async def precall(
        self, tool_name: str, tool_args: Mapping[str, object], args_digest: str
    ) -> tuple[Verdict, BlockedFeedback | None] | None:
        """Judge one deterministically-allowed call.

        Returns ``None`` when the band does not apply to the tool (not
        judged); otherwise the ``(verdict, feedback)`` outcome.
        """
        ...

    def postcall(
        self, tool_name: str, result_text: str, args_digest: str
    ) -> asyncio.Task[None] | None:
        """Spawn the off-path post-call result screen (T3.4.2, #54 ↔ F-19).

        Called by the middleware **after** the tool executed, on its result
        text: a hit on an instruction-like pattern spawns the judge task
        (flag note or class-gate escalation off the execution path). The
        caller never awaits the returned task — post-call analysis never
        blocks or fails execution; ``None`` means "nothing suspicious" (or
        the band does not apply to the tool). ``args_digest`` is the §6.8
        projection the middleware computed for the executed call (Issue #49).
        """
        ...


#: Projector used when a pipeline is built without an explicit one (tests,
#: pure evaluation): default conservative budgets, built-in masking
#: detectors, no injected operator secrets (they arrive with the session
#: wiring, T3.1.1). Untrusted marking stays on — arguments may echo
#: target-derived content.
_DIGEST_PROJECTOR = ContextProjector()

#: Guardrail scan budget (F-10, CWE-1333): argument trees whose serialized
#: size exceeds this cap are denied by the pipeline itself *without* running
#: any rule regex over them. A model-authored multi-hundred-KB argument
#: shaped to a quadratic worst case could otherwise stall the regex of every
#: rule of every layer on every call — ReDoS pressure on the operator
#: workstation while no budget event explains the stall.
MAX_ARGS_SCAN_BYTES: Final[int] = 262_144

#: Argument keys that carry the request URL of an HTTP tool.
_URL_ARG_KEYS: frozenset[str] = frozenset({"url", "base_url"})

#: Argument keys that carry the request body of an HTTP tool.
_BODY_ARG_KEYS: frozenset[str] = frozenset({"body", "data", "json"})

#: Argument keys that carry request headers of an HTTP tool.
_HEADER_ARG_KEYS: frozenset[str] = frozenset({"headers"})


class EvaluationResult(BaseModel):
    """Outcome of a pipeline evaluation (arch §6.5).

    ``feedback`` is set exactly when the verdict is a denial.
    """

    model_config = ConfigDict(extra="forbid")

    verdict: Verdict
    feedback: BlockedFeedback | None = None


def tool_args_digest(
    tool_args: Mapping[str, object],
    projector: ContextProjector | None = None,
    *,
    mark_untrusted: bool | None = None,
) -> str:
    """Build the sanitized arguments digest of a call (arch §5.1, §6.8).

    The deterministic JSON serialization (stringified leaves, sorted keys)
    is routed through the ``ContextProjector`` (T2.3.2, RD-4 closed): secret
    masking runs *before* the digest enters the journal, so an operator
    secret echoed in the arguments can never surface verbatim in journal or
    model contexts. Serialization and projection are pure — the same
    arguments always produce the same digest.

    Args:
        tool_args: the call's arguments.
        projector: projector carrying the session's secret rules; ``None``
            uses the module default (built-in detectors, default budget).
        mark_untrusted: the §6.8 step-3 switch, forwarded to
            :meth:`ContextProjector.project`. ``None`` keeps the projector's
            own default (on — a model-bound digest is wrapped in the untrusted
            markers because arguments may echo target content). The one
            consumer that turns it off is the **operator-facing** HITL digest
            (``ApprovalQueue`` sanitizer): the approval card parses the digest
            back into its ``Edit`` form, and the §6.8 wrapper is a
            model-context containment device the TUI display layer applies on
            its own — masking, budget and normalization still run.

    Returns:
        The projected digest string.
    """
    try:
        raw = json.dumps(tool_args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(tool_args)
    active = projector if projector is not None else _DIGEST_PROJECTOR
    return active.project(raw, mark_untrusted=mark_untrusted)


def blocked_feedback_text(feedback: BlockedFeedback) -> str:
    """Render the agent-facing textual feedback of a deny (spec §8.5).

    Delegates to the canonical renderer of :mod:`swarmy.guardrails.models`
    (single wording source shared with ``GuardrailBlocked.agent_text``).

    Args:
        feedback: the structured denial.

    Returns:
        The feedback text returned to the agent in place of the tool result.
    """
    return feedback_text(feedback)


def _string_leaves(value: object) -> Iterator[str]:
    """Yield every string leaf of an (untrusted) argument tree."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _string_leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _string_leaves(item)


def _values_under(tool_args: Mapping[str, object], keys: frozenset[str]) -> list[str]:
    """String leaves of the arguments stored under ``keys``, at any depth.

    Depth-aware (issue 35 of the race review): a declarative
    ``url_matches``/``header_matches`` rule scoped to ``http_race`` must see
    the per-element fields nested under the group's ``requests`` list — the
    top-level read alone leaves such rules silently inert on exactly the
    tool that writes attacker-influenced bytes to the target.
    """
    found: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, Mapping):
            for key, item in node.items():
                if key in keys:
                    found.extend(_string_leaves(item))
                else:
                    _walk(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(tool_args)
    return found


def _serialized_size(value: object) -> int:
    """UTF-8 byte size of the JSON serialization of one argument value.

    Deliberately the raw size, not a projected digest: ``body_size_above``
    predicates must measure the call the guardrails judge (the pre-tool-call
    gate sees raw arguments; projection is a model-bound concern, arch §6.8).
    """
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return len(repr(value).encode("utf-8"))


def _scan_units(tool_args: Mapping[str, object]) -> list[object]:
    """The F-10 scan units of an argument tree (issue 57 of the race review).

    A top-level list value's elements are independent units — an
    ``http_race`` group element, a ``diff_group_responses`` baseline
    envelope: the design bounds bodies *per element* (``max_body_bytes``),
    so the scan cap measures the largest unit, not the group aggregate
    (which silently divided the per-element budget by n and refused the
    module's own documented playbooks up front).
    """
    units: list[object] = []
    for value in tool_args.values():
        if isinstance(value, (list, tuple)):
            units.extend(value)
        else:
            units.append(value)
    return units


def _scan_size(tool_args: Mapping[str, object]) -> int:
    """Serialized size of the largest scan unit of the arguments (F-10)."""
    return max((_serialized_size(unit) for unit in _scan_units(tool_args)), default=0)


def _body_size(tool_args: Mapping[str, object]) -> int:
    """Serialized byte size of the largest body-shaped argument (arch §6.6).

    Depth-aware like :func:`_values_under` (issue 35): for a synchronized
    burst the largest *element* body is the measured unit, matching the
    per-element ``max_body_bytes`` bound the design states.
    """
    sizes = [0]

    def _walk(node: object) -> None:
        if isinstance(node, Mapping):
            for key, item in node.items():
                if key in _BODY_ARG_KEYS:
                    sizes.append(_leaf_size(item))
                else:
                    _walk(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(tool_args)
    return max(sizes)


def _leaf_size(value: object) -> int:
    """Byte size of one body-shaped value (string/bytes/scalar)."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    return _serialized_size(value)


def _regex_hits(pattern: re.Pattern[str], values: Iterable[str]) -> bool:
    """True when the pattern matches any of the values (disjunction)."""
    return any(pattern.search(value) is not None for value in values)


class _CompiledRule(NamedTuple):
    """A rule with its regex predicates compiled once (fail-fast at build)."""

    rule: GuardrailRule
    any_param_re: re.Pattern[str] | None
    url_re: re.Pattern[str] | None
    header_re: re.Pattern[str] | None

    @classmethod
    def compile(cls, rule: GuardrailRule) -> _CompiledRule:
        """Compile the rule's regexes; a bad pattern raises immediately.

        Raises:
            re.error: when a predicate is not a valid Python regex (module
                rules are pre-validated by ``dsl.py``; engine rules are code).
        """

        def _one(pattern: str | None) -> re.Pattern[str] | None:
            return re.compile(pattern) if pattern is not None else None

        condition = rule.condition
        return cls(
            rule=rule,
            any_param_re=_one(condition.any_param_matches),
            url_re=_one(condition.url_matches),
            header_re=_one(condition.header_matches),
        )


def evaluate_rule(compiled: _CompiledRule, tool_name: str, tool_args: Mapping[str, object]) -> bool:
    """Evaluate one compiled rule against a tool call (arch §6.6).

    Conjunction across predicates: the rule fires only when *every* set
    predicate holds (``any_param_matches`` is a regex whose internal
    alternation is the disjunction, spec §8.3).

    Args:
        compiled: the rule with precompiled regexes.
        tool_name: name of the tool being called.
        tool_args: arguments of the call.

    Returns:
        ``True`` when the rule denies the call.
    """
    rule = compiled.rule
    if tool_name not in rule.applies_to:
        return False
    condition = rule.condition
    if condition.tool_in is not None and tool_name not in condition.tool_in:
        return False
    if compiled.any_param_re is not None and not _regex_hits(
        compiled.any_param_re, _string_leaves(tool_args)
    ):
        return False
    if compiled.url_re is not None and not _regex_hits(
        compiled.url_re, _values_under(tool_args, _URL_ARG_KEYS)
    ):
        return False
    if compiled.header_re is not None and not _regex_hits(
        compiled.header_re, _values_under(tool_args, _HEADER_ARG_KEYS)
    ):
        return False
    if condition.body_size_above is not None and _body_size(tool_args) <= condition.body_size_above:
        return False
    return True


def _first_denial(
    rules: Sequence[_CompiledRule],
    layer: GuardrailLayer,
    tool_name: str,
    tool_args: Mapping[str, object],
) -> BlockedFeedback | None:
    """Feedback of the first denying rule of one layer (deterministic order)."""
    for compiled in rules:
        if evaluate_rule(compiled, tool_name, tool_args):
            return BlockedFeedback(
                rule_id=compiled.rule.id, layer=layer, reason=compiled.rule.message
            )
    return None


class GuardrailPipeline:
    """Three-layer AND-composition evaluator (arch §6.5, spec §8.2).

    A deny of any layer denies; allow requires all layers (D11). The judge
    slot is reserved for P3.4 (RD-2) and empty in v0.1.
    """

    __slots__ = (
        "_engine_enabled",
        "_engine_rules",
        "_invariants",
        "_judge_band",
        "_module_rules",
        "_projector",
        "_sink",
    )

    def __init__(
        self,
        *,
        invariants: InvariantLayer | None = None,
        engine_rules: Sequence[GuardrailRule] | None = None,
        engine_rules_enabled: bool = True,
        module_guardrails: ModuleGuardrails | None = None,
        blocked_sink: BlockedSink | None = None,
        projector: ContextProjector | None = None,
        judge_band: JudgeBand | None = None,
    ) -> None:
        """Assemble the layer set of one agent (arch §6.5).

        Defaults build the canonical stacks: the platform invariant layer,
        the shipped engine rules (disableable) and — for subagents — the
        module's own ``guardrails.yaml`` rules; the orchestrator passes
        ``module_guardrails=None``.

        Args:
            invariants: the layer-1 set (defaults to
                :func:`~swarmy.guardrails.invariants.default_invariants`).
            engine_rules: the layer-2 set (defaults to
                :func:`~swarmy.guardrails.engine_rules.default_engine_rules`).
            engine_rules_enabled: the whole-set disable flag (config key
                ``guardrails.engine_rules`` is read only from T3.1.1).
            module_guardrails: the agent's own module rules (layer 3) —
                ``None`` for the orchestrator.
            blocked_sink: violation recorder (journal-before-bus, arch §5.3);
                ``None`` skips recording (pure evaluation).
            projector: the session projector supplying secret rules for
                ``tool_args_digest`` (arch §6.8, T2.3.2); ``None`` uses the
                module default until the session wiring lands (T3.1.1).
            judge_band: the LLM-judge band (arch §6.7, P3.4/RD-2) consulted
                only after layers 1-3 allowed the call; ``None`` keeps the
                reserved slot empty (deterministic-only pipeline).
        """
        layer = invariants if invariants is not None else InvariantLayer(default_invariants())
        rules = default_engine_rules() if engine_rules is None else engine_rules
        self._invariants = layer
        self._engine_enabled = engine_rules_enabled
        self._engine_rules = (
            tuple(_CompiledRule.compile(rule) for rule in rules) if engine_rules_enabled else ()
        )
        self._module_rules = tuple(
            _CompiledRule.compile(rule)
            for rule in (module_guardrails.rules if module_guardrails is not None else ())
        )
        self._sink = blocked_sink
        self._projector = projector if projector is not None else _DIGEST_PROJECTOR
        self._judge_band = judge_band

    def evaluate(self, tool_name: str, tool_args: Mapping[str, object]) -> EvaluationResult:
        """Evaluate the call against layers 1→2→3 (no side effects).

        Args:
            tool_name: name of the tool being called.
            tool_args: arguments of the call.

        Returns:
            ``Verdict.ALLOW`` or ``Verdict.BLOCK`` with the denying layer's
            feedback (judge verdicts arrive with P3.4, RD-2). Arguments
            whose largest scan unit exceeds :data:`MAX_ARGS_SCAN_BYTES` are
            denied by the scan-size cap (``invariant:args-scan-size-cap``)
            before any rule regex runs over them (F-10); list-shaped
            arguments are measured per element (issue 57).
        """
        size = _scan_size(tool_args)
        if size > MAX_ARGS_SCAN_BYTES:  # F-10: cap the regex scan surface
            return EvaluationResult(
                verdict=Verdict.BLOCK,
                feedback=BlockedFeedback(
                    rule_id="invariant:args-scan-size-cap",
                    layer="invariant",
                    reason=(
                        f"the largest element of the tool arguments exceeds the "
                        f"guardrail scan budget ({size} > {MAX_ARGS_SCAN_BYTES} bytes); "
                        "the call is denied without rule evaluation — shrink the "
                        "request bodies or split the call"
                    ),
                ),
            )
        feedback = self._invariants.evaluate(tool_name, tool_args)  # layer 1
        if feedback is None and self._engine_enabled:  # layer 2
            feedback = _first_denial(self._engine_rules, "engine", tool_name, tool_args)
        if feedback is None:  # layer 3: the module's rules for its own tools
            feedback = _first_denial(self._module_rules, "module", tool_name, tool_args)
        if feedback is not None:
            return EvaluationResult(verdict=Verdict.BLOCK, feedback=feedback)
        return EvaluationResult(verdict=Verdict.ALLOW)

    async def check_and_report(
        self, tool_name: str, tool_args: Mapping[str, object]
    ) -> EvaluationResult:
        """Evaluate, and on a deny record the violation via the sink.

        Flow: layers 1-3 (deterministic, AND-composition) — a deterministic
        deny is recorded via the sink and never reaches the judge (T3.4.1
        spy-AC, D11). When the layers allow and a judge band is installed,
        the band produces the final verdict: its outcomes (flag notes,
        escalations) are journaled by the band's own sink, so this method
        does *not* pass them through ``blocked_sink`` again.

        The sink (session wiring) appends ``GuardrailBlocked`` to the journal
        *before* the bus fan-out (arch §5.3 invariant 2); the call itself is
        never executed on a deny/escalation (spec §8.5).

        Args:
            tool_name: name of the tool being called.
            tool_args: arguments of the call.

        Returns:
            The evaluation result the middleware acts on.
        """
        result = self.evaluate(tool_name, tool_args)
        deterministic_deny = result.verdict is Verdict.BLOCK
        if not deterministic_deny and self._judge_band is not None:
            standing = self._judge_band.gate_for(tool_name)
            if standing is not None:
                result = EvaluationResult(verdict=standing[0], feedback=standing[1])
            else:
                outcome = await self._judge_band.precall(
                    tool_name, tool_args, tool_args_digest(tool_args, self._projector)
                )
                if outcome is not None:
                    verdict, feedback = outcome
                    result = EvaluationResult(verdict=verdict, feedback=feedback)
        if deterministic_deny and result.feedback is not None and self._sink is not None:
            await self._sink(
                GuardrailBlockedPayload(
                    tool_name=tool_name,
                    rule_id=result.feedback.rule_id,
                    layer=result.feedback.layer,
                    # The reason embeds raw tool-argument URLs (invariant
                    # scope denials quote the URL verbatim): it is projected
                    # exactly like tool_args_digest so the journal row never
                    # carries an unmasked secret (arch §5.5, §12.3; Issue #39).
                    reason=self._projector.project(result.feedback.reason),
                    tool_args_digest=tool_args_digest(tool_args, self._projector),
                )
            )
        return result

    def spawn_postcall(
        self, tool_name: str, tool_args: Mapping[str, object], result_text: str
    ) -> None:
        """Fire-and-forget the post-call judge screen (T3.4.2, #54 ↔ F-19).

        Invoked by the middleware after a tool **executed**, with its §6.8-
        projected result text. Computes the call's ``tool_args_digest`` here
        (Issue #49 — judge-band rows carry the same projected digest as the
        deterministic rows) and hands everything to the band, which never
        blocks the caller: this method swallows any synchronous failure of
        the screen itself (a broken screen must not turn an executed,
        allowed call into an error) and returns without awaiting the spawned
        task.
        """
        if self._judge_band is None:
            return
        try:
            self._judge_band.postcall(
                tool_name, result_text, tool_args_digest(tool_args, self._projector)
            )
        except Exception:  # pragma: no cover - defensive: screen never breaks execution
            return


def _tool_message_text(message: ToolMessage) -> str:
    """Extract the screenable text of a tool result (string or content blocks)."""
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


class GuardrailMiddleware(AgentMiddleware):
    """L0 pre-tool-call middleware wrapping the pipeline (arch §6.5).

    Built on the documented deepagents/langchain middleware extension point
    (pinned sources, arch §19.1): ``AgentMiddleware.awrap_tool_call`` with a
    ``ToolCallRequest``; returning a ``ToolMessage`` without calling the
    handler skips the tool — exactly the violation semantics of spec §8.5.
    """

    __slots__ = ("_pipeline", "_projector")

    def __init__(
        self, pipeline: GuardrailPipeline, projector: ContextProjector | None = None
    ) -> None:
        """Bind the pipeline and the projector sanitizing the deny feedback.

        Args:
            pipeline: the pipeline carrying this agent's full layer set.
            projector: the session projector (§6.8) applied to the deny
                feedback text before it becomes the ``ToolMessage`` content —
                a deny short-circuits the handler, so the inner
                ``ProjectorMiddleware`` never sees the feedback, while
                invariant reasons embed raw tool-argument URLs (arch §16.4,
                Issue #39). ``None`` uses the module default (conservative
                budgets, built-in masking detectors).
        """
        self._pipeline = pipeline
        self._projector = projector if projector is not None else _DIGEST_PROJECTOR

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[object]]],
    ) -> ToolMessage | Command[object]:
        """Gate one tool call; on a deny return feedback instead of executing.

        Args:
            request: the L0 tool-call request (``tool_call``: name/args/id).
            handler: the L0 continuation that would execute the tool.

        Returns:
            The tool result when allowed, otherwise the guardrail feedback
            message addressed to the agent (spec §8.5).
        """
        tool_call = request.tool_call
        tool_name = str(tool_call.get("name", ""))
        raw_args = tool_call.get("args", {})
        tool_args: Mapping[str, object] = raw_args if isinstance(raw_args, Mapping) else {}
        result = await self._pipeline.check_and_report(tool_name, tool_args)
        if result.verdict in (Verdict.BLOCK, Verdict.ESCALATE_HITL) and result.feedback is not None:
            return ToolMessage(
                # Projected here, not by the inner ProjectorMiddleware: the
                # deny returns before the handler runs, so the post-tool-call
                # hook never sees this message (Issue #39, arch §16.4).
                content=self._projector.project(blocked_feedback_text(result.feedback)),
                tool_call_id=str(tool_call.get("id", "")),
            )
        outcome = await handler(request)
        if isinstance(outcome, ToolMessage):
            # T3.4.2 / #54 ↔ F-19: the executed result goes through the
            # post-call judge screen off the execution path (fire-and-forget;
            # the screen never alters the already-executed call's outcome).
            self._pipeline.spawn_postcall(tool_name, tool_args, _tool_message_text(outcome))
        return outcome

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[object]],
    ) -> ToolMessage | Command[object]:
        """Fail closed: the synchronous hook is never the guardrail path.

        swarmy runs agents asynchronously only (aiosqlite, Textual, async
        engine); a synchronous execution path would silently bypass the
        async pipeline, so it is rejected instead of being left ungated.

        Args:
            request: the L0 tool-call request.
            handler: the L0 continuation.

        Raises:
            RuntimeError: always — guards against an ungated sync path.
        """
        raise RuntimeError(
            "GuardrailMiddleware enforces awrap_tool_call only; swarmy agents "
            "run asynchronously (a synchronous tool path would bypass the "
            "guardrail pipeline)"
        )


__all__ = [
    "MAX_ARGS_SCAN_BYTES",
    "BlockedSink",
    "EvaluationResult",
    "GuardrailMiddleware",
    "GuardrailPipeline",
    "JudgeBand",
    "blocked_feedback_text",
    "evaluate_rule",
    "tool_args_digest",
]
