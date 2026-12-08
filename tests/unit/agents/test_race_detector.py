"""Unit tests of the built-in ``race-detector`` module (arch §8.7, AD-15).

Contract: the module loads through the real ``ModuleLoader`` with exactly its
one passive tool, the ``FindingCandidate`` event, the ``http_race`` opt-in and
its add-only gate. Behavior: ``diff_group_responses`` differentiates a burst
against its baseline and never raises on malformed input.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from tests.helpers.module_tools import load_tool_file

from swarmy.guardrails.models import RiskClass
from swarmy.modules.loader import ModuleLoader
from swarmy.tools.registry import risk_class_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from swarmy.modules.registry import ModuleRegistry

pytestmark = pytest.mark.unit


def _stub_platform_toolset(
    module_name: str,
    declared_events: frozenset[str],
    declared_platform_tools: frozenset[str] = frozenset(),
) -> dict[str, Callable[..., object]]:
    """The production platform tool names (the loader reads names only)."""

    def stub(**kwargs: object) -> str:
        return "{}"

    toolset: dict[str, Callable[..., object]] = dict.fromkeys(("http_get", "http_post", "http_put", "http_delete", "memory_search", "memory_get", "memory_upsert_endpoint", "memory_save_finding", "memory_link_attack_node", "memory_add_fact", "memory_add_note", "update_finding_status", "session_info"), stub)
    if declared_events:
        toolset["emit_event"] = stub
    for tool_name in declared_platform_tools:
        toolset[tool_name] = stub
    return toolset


@pytest.fixture(scope="module")
def registry() -> ModuleRegistry:
    """The built-in modules loaded through the real loader."""
    return ModuleLoader(strictness="normal", platform_toolset_factory=_stub_platform_toolset).load()


def _module(registry: ModuleRegistry) -> object:
    return registry.get("race-detector")


class TestRaceDetectorContract:
    """AC: the module satisfies the subagent contract and the opt-in wiring."""

    def test_structure_tools_events_and_gates(self, registry: ModuleRegistry) -> None:
        module = registry.get("race-detector")
        assert module.source == "builtin"
        # No ``events`` block (issue 32): the module emits nothing by hand —
        # ``FindingCandidate`` is published by ``memory_save_finding`` and
        # ``RaceBurstExecuted`` by the platform; declaring either would hand
        # this module's LLM emit rights over a platform-owned row.
        assert module.manifest.events == []
        assert module.manifest.platform_tools == ["http_race"]
        assert set(module.tools) == {"diff_group_responses"}
        for tool_name, fn in module.tools.items():
            assert fn.__doc__, f"{tool_name} undocumented"
            assert fn.__doc__.strip(), f"{tool_name} undocumented"
            assert risk_class_of(fn) is RiskClass.PASSIVE, f"{tool_name} must be passive"

    def test_subagent_gates_the_burst_in_every_profile(self, registry: ModuleRegistry) -> None:
        gates = registry.get("race-detector").subagent["interrupt_on"]
        assert isinstance(gates, dict)
        assert gates.get("http_race") is True
        assert not any(gate for tool, gate in gates.items() if tool != "http_race")

    def test_manifest_description_is_within_the_cap(self, registry: ModuleRegistry) -> None:
        description = registry.get("race-detector").manifest.description
        assert 0 < len(description) <= 400
        assert "race" in description.lower()


def _diff() -> Callable[..., object]:
    module = load_tool_file("race-detector", "diff")
    return module.diff_group_responses


def _response(status: int, body: str = "ok", elapsed: int = 10) -> str:
    return json.dumps(
        {
            "status": status,
            "reason": "OK" if status < 400 else "Forbidden",
            "headers": {},
            "body_preview": body,
            "body_bytes": len(body),
            "elapsed_ms": elapsed,
            "redirects": [],
            "evidence_id": None,
            "request_id": "x",
        }
    )


def _burst(
    requests: list[dict[str, object]],
    *,
    completion_order: list[int] | None = None,
    jitter: int = 1,
) -> str:
    return json.dumps(
        {
            "technique": "last-byte",
            "n": len(requests),
            "host": "app.example.com",
            "release_jitter_ms": jitter,
            "completion_order": completion_order or list(range(len(requests))),
            "requests": requests,
        }
    )


def _outcome(status: int | None, body: str = "ok", elapsed: int = 10) -> dict[str, object]:
    return {
        "request_id": "r",
        "status": status,
        "reason": "OK",
        "headers": {},
        "body_preview": body,
        "body_bytes": len(body),
        "elapsed_ms": elapsed,
        "release_delay_ms": 0,
        "evidence_id": 1,
        "error": None if status is not None else "transport failure",
    }


async def test_identical_outcomes_produce_no_clues() -> None:
    """Nothing diverged: the verdict closes the hypothesis."""
    report = json.loads(
        await _diff()(
            baseline=[_response(403), _response(403)],
            burst=_burst([_outcome(403), _outcome(403)]),
        )
    )
    assert report["clues"] == []
    assert "no divergence" in report["verdict"]
    assert len(report["comparisons"]) == 2


async def test_extra_success_is_a_clue() -> None:
    """A 2xx where the baseline refused is the canonical overrun clue."""
    report = json.loads(
        await _diff()(
            baseline=[_response(200), _response(403), _response(403)],
            burst=_burst([_outcome(200), _outcome(200), _outcome(200)]),
        )
    )
    assert report["comparisons"][1]["status_changed"] is True
    assert any("status changed 403 -> 200" in clue for clue in report["clues"])
    assert "proceed to Prove" in report["verdict"]


async def test_body_divergence_reports_the_offset() -> None:
    """A body preview difference names the first differing byte."""
    report = json.loads(
        await _diff()(
            baseline=[_response(200, "balance=10")],
            burst=_burst([_outcome(200, "balance=20")]),
        )
    )
    comparison = report["comparisons"][0]
    assert comparison["body_changed"] is True
    assert comparison["body_first_diff_offset"] == len("balance=")
    assert any("body preview diverges" in clue for clue in report["clues"])


async def test_sequential_cadence_flags_session_locking() -> None:
    """Near-multiple elapsed times are reported as a session-locking clue."""
    report = json.loads(
        await _diff()(
            baseline=[_response(200, elapsed=10) for _ in range(3)],
            burst=_burst(
                [
                    _outcome(200, elapsed=10),
                    _outcome(200, elapsed=20),
                    _outcome(200, elapsed=30),
                ]
            ),
        )
    )
    assert report["timing"]["sequential_cadence"] is True
    assert any("session locking" in clue for clue in report["clues"])


async def test_out_of_order_completion_is_a_clue() -> None:
    """Responses completing out of group order prove genuine overlap."""
    report = json.loads(
        await _diff()(
            baseline=[_response(200), _response(200)],
            burst=_burst([_outcome(200), _outcome(200)], completion_order=[1, 0]),
        )
    )
    assert report["timing"]["completion_in_group_order"] is False
    assert any("out of group order" in clue for clue in report["clues"])


async def test_wide_jitter_is_flagged() -> None:
    """A loosely synchronized burst is flagged with the measured spread."""
    report = json.loads(
        await _diff()(
            baseline=[_response(200)],
            burst=_burst([_outcome(200)], jitter=250),
        )
    )
    assert any("release jitter 250 ms" in clue for clue in report["clues"])


async def test_malformed_burst_returns_a_typed_error() -> None:
    """A truncated burst envelope never crashes: it is reported with a hint."""
    report = json.loads(await _diff()(baseline=[_response(200)], burst='{"n": 2'))
    assert "error" in report
    assert "hint" in report


async def test_malformed_baseline_element_is_reported() -> None:
    """A bad baseline element becomes a warning + incomplete verdict, not a crash."""
    report = json.loads(
        await _diff()(baseline=["not json"], burst=_burst([_outcome(200)]))
    )
    assert report["comparisons"] == []
    # Issue 25: a parse error is input trouble, not a divergence clue — the
    # verdict must demand re-collection instead of promoting noise to Prove.
    assert any("baseline[0]" in warning for warning in report["warnings"])
    assert report["clues"] == []
    assert "input incomplete" in report["verdict"]


async def test_failed_element_carries_its_error() -> None:
    """A status-None burst element surfaces its transport error."""
    report = json.loads(
        await _diff()(baseline=[_response(200)], burst=_burst([_outcome(None)]))
    )
    assert report["comparisons"][0]["burst_error"]
    assert any("burst element failed" in clue for clue in report["clues"])
