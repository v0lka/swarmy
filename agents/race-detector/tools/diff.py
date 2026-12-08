"""Response differentiation of the built-in ``race-detector`` module (arch §8.7).

``diff_group_responses`` compares one synchronized ``http_race`` burst against
its sequential baseline and reports the divergences that constitute a race
clue (arch §8.7, AD-15): per-index status/body/byte deltas, timing statistics
(min/median/max, the session-locking cadence) and the completion order.

Pure local analysis — ``swarmy_risk_class = "passive"`` (AD-7), no network,
no storage (arch §8.5). The tool imports nothing from swarmy but
``RiskClass``: the two envelope shapes are validated by small local pydantic
models that ignore fields they do not consume, so a schema addition on the
platform side never breaks the analyzer.

Analysis hygiene (the race review): baseline indices stay aligned even when
an entry fails to parse (issue 11); a truncated body side never reports a
preview divergence (issue 18); timing statistics exclude transport-failure
rows and normalize out the configured per-element release delays (issues 19
and 36); the verdict is derived from *divergences* only, with input problems
reported as warnings and an explicit incomplete-input verdict (issue 25);
and input strings may carry the §6.8 untrusted markers the platform wraps
around every tool result — they are stripped before parsing (issue 39).
"""

from __future__ import annotations

import json
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from swarmy.guardrails.models import RiskClass

#: Minimum max/min elapsed ratio that marks a strictly sequential cadence.
_SEQUENTIAL_RATIO: Final[float] = 1.8

#: Tolerance of the near-multiple cadence test (each value within ±20% of
#: an integer multiple of the smallest observed elapsed time).
_CADENCE_TOLERANCE: Final[float] = 0.2

#: Release jitter above which the burst is reported as loosely synchronized
#: (measured after subtracting the configured delay spread — issue 19).
_JITTER_NOTE_MS: Final[int] = 100

#: The §6.8 untrusted wrapper the platform puts around every tool result the
#: model sees (issue 39): the model copies the envelopes it holds, so the
#: analyzer accepts both the bare and the wrapped form. The markers are part
#: of the platform contract visible to any consumer, restated here so the
#: module stays free of platform imports (arch §8.5).
_UNTRUSTED_BEGIN: Final[str] = "[untrusted-target-content begin]"
_UNTRUSTED_END: Final[str] = "[untrusted-target-content end]"

#: The truncation note both network contours append to a body cut at the
#: session limit (issue 18): a truncated side is not comparable for the
#: preview clue — identical content otherwise diverges by exactly this note.
_TRUNCATION_NOTE_MARK: Final[str] = "[truncated at the session body limit"


def _strip_untrusted_markers(text: str) -> str:
    """Strip the §6.8 untrusted wrapper (and its trailing spoof note).

    Accepts the bare JSON too: a string with no markers around it passes
    through unchanged, and a wrapped string yields the content between the
    platform's begin/end markers.
    """
    begin = text.find(_UNTRUSTED_BEGIN)
    if begin == -1:
        return text.strip()
    end = text.rfind(_UNTRUSTED_END)
    if end == -1 or end < begin:
        return text.strip()
    return text[begin + len(_UNTRUSTED_BEGIN) : end].strip()


def _is_truncated_preview(preview: str) -> bool:
    """Whether one body preview was cut at the session body limit."""
    return _TRUNCATION_NOTE_MARK in preview


class _Outcome(BaseModel):
    """One element of a burst result (subset the analyzer consumes)."""

    model_config = ConfigDict(extra="ignore")

    request_id: str = ""
    status: int | None = None
    reason: str = ""
    body_preview: str = ""
    body_bytes: int = 0
    elapsed_ms: int = 0
    release_delay_ms: int = 0
    evidence_id: int | None = None
    error: str | None = None
    body_truncated: bool = False


class _Burst(BaseModel):
    """The ``http_race`` result envelope (subset the analyzer consumes)."""

    model_config = ConfigDict(extra="ignore")

    technique: str = ""
    n: int = 0
    host: str = ""
    release_jitter_ms: int = 0
    completion_order: list[int] = Field(default_factory=list)
    requests: list[_Outcome] = Field(default_factory=list)


class _Response(BaseModel):
    """One sequential baseline response (subset the analyzer consumes)."""

    model_config = ConfigDict(extra="ignore")

    status: int | None = None
    reason: str = ""
    body_preview: str = ""
    body_bytes: int = 0
    elapsed_ms: int = 0
    evidence_id: int | None = None
    request_id: str = ""


class Comparison(BaseModel):
    """Baseline-vs-burst delta of one group index (tool result)."""

    model_config = ConfigDict(extra="forbid")

    index: int
    status_baseline: int | None
    status_burst: int | None
    status_changed: bool
    body_changed: bool
    body_comparable: bool
    body_first_diff_offset: int | None
    body_bytes_delta: int
    elapsed_baseline_ms: int
    elapsed_burst_ms: int
    burst_error: str | None


class TimingStats(BaseModel):
    """Timing view of the burst (tool result).

    ``rows_compared``/``rows_failed`` expose the measurement base (issue 36:
    time-to-failure is not target processing time, so failed rows are
    excluded from every statistic and the completion order); the cadence and
    spread are computed over delay-normalized elapsed times (issue 19: the
    configured ``per_request_delay_ms`` must not fabricate a session-locking
    cadence or a wide-jitter warning for the module's own delayed-burst
    playbook).
    """

    model_config = ConfigDict(extra="forbid")

    min_ms: int
    median_ms: int
    max_ms: int
    spread_ms: int
    sequential_cadence: bool
    completion_order: list[int]
    completion_in_group_order: bool
    rows_compared: int
    rows_failed: int


class DiffReport(BaseModel):
    """Full differentiation report of one burst (tool result).

    Field order matters (issue 43): ``verdict`` and ``clues`` serialize
    first so a context-budget cut of the report removes only the trailing
    per-index comparisons, never the decision the model acts on.
    ``warnings`` carries advisories and input problems that are *not*
    divergence clues.
    """

    model_config = ConfigDict(extra="forbid")

    verdict: str
    clues: list[str]
    warnings: list[str]
    timing: TimingStats
    technique: str
    n: int
    host: str
    release_jitter_ms: int
    comparisons: list[Comparison]


def _median(values: list[int]) -> int:
    """Integer median of a non-empty list (lower-middle for even counts)."""
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def _first_difference(left: str, right: str) -> int | None:
    """Offset of the first differing character, or ``None`` when equal."""
    for offset, (a, b) in enumerate(zip(left, right, strict=False)):
        if a != b:
            return offset
    if len(left) != len(right):
        return min(len(left), len(right))
    return None


def _sequential_cadence(elapsed: list[int]) -> bool:
    """Whether the elapsed times form a near-multiple cadence (locking clue)."""
    positive = [value for value in elapsed if value > 0]
    if len(positive) < 2:
        return False
    smallest = min(positive)
    largest = max(positive)
    if smallest == 0 or largest / smallest < _SEQUENTIAL_RATIO:
        return False
    for value in positive:
        multiple = round(value / smallest)
        if multiple < 1 or abs(value - multiple * smallest) > multiple * smallest * _CADENCE_TOLERANCE:
            return False
    return True


def _error_report(message: str, hint: str) -> str:
    """Render the typed error envelope of an unparsable input."""
    return json.dumps({"error": message, "hint": hint})


async def diff_group_responses(baseline: list[str], burst: str) -> str:
    """Differentiate a synchronized burst against its sequential baseline.

    Feed it the JSON envelopes you already hold: the ``http_get``/
    ``http_post`` results of the sequential baseline (one JSON string per
    call, in group order) and the ``http_race`` result envelope. A §6.8
    untrusted-marker wrapper around either (the platform marks every tool
    result) is stripped automatically. The baseline must be complete — one
    envelope per group element, in group order; an empty or short baseline
    returns the incomplete-input verdict instead of closing the hypothesis
    (never diff a burst without its baseline). It reports per-index
    status/body/byte deltas, the burst's timing statistics (over the
    successfully answered rows, delay-normalized) and the completion order,
    then lists the divergence clues in one line each. A clue is *any*
    divergence — it is the input to Prove, not a finding yet.

    Args:
        baseline: the sequential baseline envelopes (``ResponseRecord``
            JSON strings), in the same order as the burst group.
        burst: the ``http_race`` result envelope (``RaceBurstRecord`` JSON
            string). A truncated envelope (the context budget cut the tail)
            is reported as such — re-run a smaller group.

    Returns:
        JSON object ``{verdict, clues, warnings, timing, technique, n,
        host, release_jitter_ms, comparisons}``; ``comparisons`` carries one
        entry per index common to both sides, ``verdict`` says whether to
        proceed to Prove, close the hypothesis, or re-collect the input.
    """
    try:
        burst_record = _Burst.model_validate_json(_strip_untrusted_markers(burst))
    except ValueError:
        return _error_report(
            "the burst argument is not a complete http_race result envelope",
            "the envelope may have been truncated by the context budget — re-run "
            "the burst with a smaller group and pass the fresh result (the "
            "untrusted-content markers around it are stripped automatically)",
        )
    # One slot per baseline index (issue 11): a failed parse leaves ``None``
    # at its own index instead of shifting every later comparison onto the
    # wrong baseline entry.
    responses: list[_Response | None] = []
    parse_errors: list[str] = []
    for raw in baseline:
        try:
            responses.append(_Response.model_validate_json(_strip_untrusted_markers(raw)))
        except ValueError:
            responses.append(None)
            parse_errors.append(f"baseline[{len(responses) - 1}] is not a ResponseRecord envelope")

    if not baseline or len(baseline) != len(burst_record.requests):
        return _error_report(
            "baseline incomplete — collect the sequential baseline first "
            "(one envelope per group element, in group order)",
            f"the burst group holds {len(burst_record.requests)} elements; "
            f"{len(baseline)} baseline envelopes were passed. Run the same "
            "requests one at a time through http_get/http_post and pass their "
            "result envelopes as the baseline",
        )

    comparisons: list[Comparison] = []
    clues: list[str] = []
    warnings: list[str] = []
    for index, expected in enumerate(responses):
        actual = burst_record.requests[index]
        if expected is None:
            # Reported once via ``parse_errors`` below — the slot stays
            # ``None`` so every later index keeps its own baseline entry.
            continue
        baseline_truncated = _is_truncated_preview(expected.body_preview)
        burst_truncated = actual.body_truncated or _is_truncated_preview(actual.body_preview)
        comparable = not (baseline_truncated or burst_truncated)
        if not comparable:
            warnings.append(
                f"index {index}: body preview not comparable (a side was "
                "truncated at the session body limit; full bodies are in evidence)"
            )
        diff_offset = _first_difference(expected.body_preview, actual.body_preview) if comparable else None
        status_changed = expected.status != actual.status
        comparison = Comparison(
            index=index,
            status_baseline=expected.status,
            status_burst=actual.status,
            status_changed=status_changed,
            body_changed=diff_offset is not None,
            body_comparable=comparable,
            body_first_diff_offset=diff_offset,
            body_bytes_delta=actual.body_bytes - expected.body_bytes,
            elapsed_baseline_ms=expected.elapsed_ms,
            elapsed_burst_ms=actual.elapsed_ms,
            burst_error=actual.error,
        )
        comparisons.append(comparison)
        if status_changed:
            clues.append(
                f"index {index}: status changed {expected.status} -> {actual.status} "
                "(baseline vs burst)"
            )
        if diff_offset is not None:
            clues.append(
                f"index {index}: body preview diverges at offset {diff_offset} "
                f"(byte delta {comparison.body_bytes_delta})"
            )
        if actual.error is not None:
            clues.append(f"index {index}: burst element failed: {actual.error}")

    # Timing base (issues 19/36): only successfully answered rows measure
    # target processing time; each element's elapsed time is normalized by
    # its own configured release delay so the analyzer's own delayed-burst
    # playbook cannot fabricate a cadence.
    measured_indices = [
        index
        for index, item in enumerate(burst_record.requests)
        if item.status is not None and item.error is None
    ]
    rows_failed = len(burst_record.requests) - len(measured_indices)
    normalized = [burst_record.requests[index].elapsed_ms - burst_record.requests[index].release_delay_ms for index in measured_indices]
    declared_order = burst_record.completion_order or list(range(len(burst_record.requests)))
    order = [index for index in declared_order if index in set(measured_indices)]
    in_group_order = order == sorted(order)
    if normalized:
        timing = TimingStats(
            min_ms=min(normalized),
            median_ms=_median(normalized),
            max_ms=max(normalized),
            spread_ms=max(normalized) - min(normalized),
            sequential_cadence=_sequential_cadence(normalized),
            completion_order=order,
            completion_in_group_order=in_group_order,
            rows_compared=len(measured_indices),
            rows_failed=rows_failed,
        )
    else:
        timing = TimingStats(
            min_ms=0,
            median_ms=0,
            max_ms=0,
            spread_ms=0,
            sequential_cadence=False,
            completion_order=order,
            completion_in_group_order=in_group_order,
            rows_compared=0,
            rows_failed=rows_failed,
        )
    if rows_failed:
        warnings.append(
            f"{rows_failed} of {len(burst_record.requests)} burst rows failed — "
            "their timings are excluded from the cadence and completion statistics"
        )
    if timing.sequential_cadence:
        clues.append(
            "elapsed times form a near-multiple cadence — possible session locking; "
            "re-run as a multi-session group (a different <masked:secret-name> per "
            "element in its headers — the names come from the operator's brief; if "
            "no per-session secrets were defined, record the observation and ask "
            "the operator)"
        )
    if len(order) > 1 and not in_group_order:
        clues.append(
            "responses completed out of group order — genuine overlap of the requests"
        )
    delays = [item.release_delay_ms for item in burst_record.requests]
    delay_spread = (max(delays) - min(delays)) if delays else 0
    normalized_jitter = burst_record.release_jitter_ms - delay_spread
    if normalized_jitter > _JITTER_NOTE_MS:
        clues.append(
            f"release jitter {burst_record.release_jitter_ms} ms ({normalized_jitter} ms "
            "beyond the configured delay spread) is wide for last-byte sync; prefer "
            "repetitions over wide claims and record the measured spread"
        )
    warnings.extend(parse_errors)

    if clues:
        verdict_text = (
            "clue detected — proceed to Prove (minimize the group, reproduce, state-after check)"
        )
    elif parse_errors or any(response is None for response in responses):
        verdict_text = (
            "input incomplete — re-collect the unparsable baseline envelopes and re-run "
            "the diff before concluding anything"
        )
    else:
        verdict_text = (
            "no divergence between baseline and burst — close the hypothesis as no finding"
        )
    report = DiffReport(
        verdict=verdict_text,
        clues=clues,
        warnings=warnings,
        timing=timing,
        technique=burst_record.technique,
        n=burst_record.n,
        host=burst_record.host,
        release_jitter_ms=burst_record.release_jitter_ms,
        comparisons=comparisons,
    )
    return report.model_dump_json()


# AD-7: pure local analysis — passive, never HITL-gated.
diff_group_responses.swarmy_risk_class = RiskClass.PASSIVE

__all__ = ["diff_group_responses"]
