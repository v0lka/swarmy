"""Integration tests of the synchronized burst contour over the echo app (AD-15).

Part 1 exercises the real perimeter — scope, limiter, evidence recorder,
journal and bus — against the running echo server. Part 2 composes a real
session and asserts the opt-in wiring: ``http_race`` is registered and
gate-matrixed, issued only to the declaring module, never to the orchestrator,
and gated even under ``yolo`` by the module's add-only ``interrupt_on``
(the Issue #51 seam).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from langchain_core.messages import AIMessage

from swarmy.core.config import SecretsConfig, SessionConfig, TargetConfig
from swarmy.core.session import Session
from swarmy.events.models import (
    EventSource,
    GuardrailBlockedPayload,
    OutboundSecretWarnPayload,
    RaceBurstExecutedPayload,
)
from swarmy.guardrails.models import GuardrailBlocked, RiskClass
from swarmy.tools.http.evidence import EvidenceRecorder
from swarmy.tools.http.models import RaceRequest
from swarmy.tools.http.race import RACE_TOOL_NAME, RaceBurstSender
from swarmy.tools.limits import ResourceLimiter
from swarmy.tools.scope import ScopeEntries
from tests.helpers.fake_models import ScriptedChatModel, final_reply, task_call

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from swarmy.tools.http.client import SecretValues
    from swarmy.tools.limits import ResourceLimiter
    from tests.fixtures.echo_app.app import EchoServer

    from ..conftest import SessionEnv

pytestmark = pytest.mark.integration


class _EmptySecrets:
    """No operator secrets."""

    def secret_values(self) -> dict[str, str]:
        return {}


class _StaticSecrets:
    """One known operator-secret value (issue 55 test seam)."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def secret_values(self) -> dict[str, str]:
        return dict(self._values)


class _RaceJournalEvents:
    """Journal-first ``RaceBurstEvents`` over the real journal + bus."""

    def __init__(self, env: SessionEnv) -> None:
        self._writer = env.writer
        self._bus = env.bus

    async def guardrail_blocked(self, payload: GuardrailBlockedPayload) -> None:
        envelope = await self._writer.append(
            type="GuardrailBlocked",
            source=EventSource.PLATFORM,
            source_detail="http-race",
            correlation_id="",
            payload=payload,
        )
        await self._bus.publish(envelope)

    async def outbound_secret_warn(self, payload: OutboundSecretWarnPayload) -> None:
        # The warn is journaled like every deny row (issue 55: the leak
        # attempt's audit trail — ASI10 — must not live only in the agent's
        # private context).
        envelope = await self._writer.append(
            type="OutboundSecretWarn",
            source=EventSource.PLATFORM,
            source_detail="http-race",
            correlation_id="",
            payload=payload,
        )
        await self._bus.publish(envelope)

    async def race_burst_executed(self, payload: RaceBurstExecutedPayload) -> None:
        envelope = await self._writer.append(
            type="RaceBurstExecuted",
            source=EventSource.PLATFORM,
            source_detail="http-race",
            correlation_id="",
            payload=payload,
        )
        await self._bus.publish(envelope)


def _sender(
    env: SessionEnv, *, secrets: SecretValues | None = None
) -> tuple[RaceBurstSender, ResourceLimiter]:
    limiter = env.limiter
    recorder = EvidenceRecorder(
        evidence_dir=env.evidence_dir,
        store=env.store,
        max_body_bytes=limiter.limits.max_body_bytes,
    )
    sender = RaceBurstSender(
        scope=env.scope,
        limiter=limiter,
        pipeline=env.pipeline,
        projector=env.projector,
        secrets=secrets if secrets is not None else _EmptySecrets(),
        evidence=recorder,
        events=_RaceJournalEvents(env),
    )
    return sender, limiter


def _group(server: EchoServer, count: int) -> list[RaceRequest]:
    return [
        RaceRequest(
            method="POST",
            url=server.url("/body"),
            headers={"content-type": "text/plain"},
            body=f"probe-{index}",
        )
        for index in range(count)
    ]


async def test_burst_against_echo_app_records_evidence_and_audit(
    echo_server: EchoServer, session_env: SessionEnv
) -> None:
    """Every element runs, gets its own evidence unit, and one audit event lands."""
    sender, limiter = _sender(session_env)
    record = await sender.execute(_group(echo_server, 3))

    assert [item.status for item in record.requests] == [200, 200, 200]
    for index, item in enumerate(record.requests):
        # The preview is projected (untrusted marker, §6.8) — the payload is inside.
        assert f"probe-{index}" in item.body_preview
    assert all(item.evidence_id is not None for item in record.requests)
    assert len({item.evidence_id for item in record.requests}) == 3
    assert limiter.budget_used == 3
    assert limiter.requests_in_flight == 0

    # Per-request raw evidence on disk (D21: raw stays raw).
    unit_dirs = [path for path in session_env.evidence_dir.iterdir() if path.is_dir()]
    assert len(unit_dirs) == 3
    for unit in unit_dirs:
        assert (unit / "request.txt").is_file()
        assert (unit / "response.txt").is_file()

    # One platform audit event, journal-first (arch §5.3 invariant 2).
    events = await session_env.reader.by_type("RaceBurstExecuted")
    assert len(events) == 1
    envelope = events[0]
    assert envelope.source is EventSource.PLATFORM
    assert envelope.source_detail == "http-race"
    payload = envelope.payload
    assert isinstance(payload, RaceBurstExecutedPayload)
    assert payload.n == 3
    assert payload.technique == "last-byte"
    assert payload.statuses == [200, 200, 200]
    assert len(payload.evidence_ids) == 3


async def test_burst_denies_out_of_scope_before_the_target_sees_it(
    echo_server: EchoServer,
    spawn_echo_server: Callable[[], Awaitable[EchoServer]],
    session_env: SessionEnv,
) -> None:
    """A group element outside the allowlist never reaches the target."""
    other = await spawn_echo_server()
    sender, _limiter = _sender(session_env)
    group = _group(echo_server, 2)
    # Same host, non-allowlisted port: the scope invariant denies the group.
    group[1] = RaceRequest(method="POST", url=other.url("/body"), body="x")
    with pytest.raises(GuardrailBlocked):
        await sender.execute(group)
    assert other.log.count == 0


async def test_burst_secret_hygiene_warn_is_journaled_and_masked(
    echo_server: EchoServer, session_env: SessionEnv
) -> None:
    """Issue 55: the burst's outbound-secret warn lands in the real journal.

    An element carrying an operator-secret value in a header triggers the
    per-element hygiene scan: one ``OutboundSecretWarn`` row is appended
    (platform source, ``http-race`` detail) naming the element location, and
    the ``/echo`` endpoint's reflection of that header reaches the model
    only as the masked reference (invariant 4).
    """
    secret_value = "integ-secret-value"
    sender, _limiter = _sender(session_env, secrets=_StaticSecrets({"session_key": secret_value}))
    group = [
        RaceRequest(
            method="POST",
            url=echo_server.url("/echo"),
            headers={
                "content-type": "text/plain",
                "authorization": f"Bearer {secret_value}",
            },
            body="probe-0",
        ),
        RaceRequest(
            method="POST",
            url=echo_server.url("/echo"),
            headers={"content-type": "text/plain"},
            body="probe-1",
        ),
    ]
    record = await sender.execute(group)

    warns = await session_env.reader.by_type("OutboundSecretWarn")
    assert len(warns) == 1
    envelope = warns[0]
    assert envelope.source is EventSource.PLATFORM
    assert envelope.source_detail == "http-race"
    payload = envelope.payload
    assert isinstance(payload, OutboundSecretWarnPayload)
    assert payload.secret_names == ["session_key"]
    assert "element:0:header:authorization" in payload.locations

    # The reflection carried the secret back; the model-bound preview masks it.
    assert secret_value not in record.requests[0].body_preview
    assert "<masked:session_key>" in record.requests[0].body_preview
    assert secret_value not in record.requests[1].body_preview


# ---- session composition: opt-in issuance and gates ----


def _session_config(server: EchoServer, *, profile: str) -> SessionConfig:
    return SessionConfig(
        target=TargetConfig(base_url=server.url("/")),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], ports=[server.port], schemes=["http"]),
        profile=profile,  # type: ignore[arg-type]
    )


def _tool_names(tools: object) -> set[str]:
    return {getattr(fn, "__name__", "") for fn in tools}  # type: ignore[union-attr]


@pytest.mark.parametrize("profile", ["normal", "yolo"])
async def test_session_opts_the_burst_in_only_for_the_declaring_module(
    tmp_path: Path, echo_server: EchoServer, profile: str
) -> None:
    """``http_race`` is registered globally, issued opt-in, gated in every profile."""
    session = await Session.open(
        config=_session_config(echo_server, profile=profile),
        session_dir=tmp_path / f"session-{profile}",
        model=ScriptedChatModel(scripts={}, fallback_reply="done"),
    )
    try:
        # Registered globally with the verify class (the gate matrix is total).
        assert RACE_TOOL_NAME in session.tool_registry.names()
        assert session.tool_registry.entry(RACE_TOOL_NAME).risk_class is RiskClass.VERIFY
        # The orchestrator never receives it.
        assert RACE_TOOL_NAME not in _tool_names(session._orchestrator_tools)
        # Declaring module: in the toolset; gated in every profile (add-only).
        race = session.modules.get("race-detector")
        assert RACE_TOOL_NAME in _tool_names(race.subagent["tools"])
        assert race.subagent["interrupt_on"][RACE_TOOL_NAME] is True
        # Non-declaring modules do not receive it.
        for other in ("crawler", "xss-detector"):
            module = session.modules.get(other)
            assert RACE_TOOL_NAME not in _tool_names(module.subagent["tools"])
            assert RACE_TOOL_NAME not in module.subagent["interrupt_on"]
    finally:
        await session.close()


# ---- live module delegation: the L0 tool path, substitution, HITL (issue 12) ----


def _racer_module(agents: Path) -> Path:
    """Write the fixture module declaring the ``http_race`` opt-in + gate."""
    module_dir = agents / "racer"
    module_dir.mkdir(parents=True)
    (module_dir / "AGENT.md").write_text(
        "---\n"
        "name: racer\n"
        "description: Fires one synchronized multi-session burst (fixture).\n"
        "platform_tools:\n"
        "  - http_race\n"
        "interrupt_on:\n"
        "  http_race: true\n"
        "---\n"
        "You are racer: run the instructed `http_race` burst, then report.\n",
        encoding="utf-8",
    )
    return module_dir


def _race_call(call_id: str, port: int) -> dict[str, object]:
    """One ``http_race`` tool call: two elements, two secret references.

    The arguments are raw JSON exactly as a model authors them — the L0
    schema validation (dict → ``list[RaceRequest]``) is part of what this
    call exercises (the round-13 addendum of issue 12: no test drove the
    nested-model argument round-trip before).
    """
    return {
        "name": RACE_TOOL_NAME,
        "args": {
            "requests": [
                {
                    "method": "POST",
                    "url": f"http://127.0.0.1:{port}/echo",
                    "headers": {
                        "content-type": "text/plain",
                        "authorization": "Bearer <masked:session-a>",
                    },
                    "body": "probe-0",
                },
                {
                    "method": "POST",
                    "url": f"http://127.0.0.1:{port}/echo",
                    "headers": {
                        "content-type": "text/plain",
                        "x-session": "<masked:session-b>",
                    },
                    "body": "probe-1",
                },
            ]
        },
        "id": call_id,
        "type": "tool_call",
    }


def _delegation_config(agents: Path, server: EchoServer, *, profile: str) -> SessionConfig:
    """A session over the echo target with the ``racer`` fixture module."""
    return SessionConfig(
        target=TargetConfig(base_url=server.url("/")),
        scope=ScopeEntries(ip_subnets=["127.0.0.1/32"], ports=[server.port], schemes=["http"]),
        agents_dirs=[str(agents)],
        profile=profile,  # type: ignore[arg-type]
    )


_SECRETS = {"session-a": "alpha-secret-value", "session-b": "beta-secret-value"}


async def test_module_delegation_runs_the_burst_after_approval(
    tmp_path: Path, echo_server: EchoServer
) -> None:
    """Issue 12 (E8): the live module path end to end.

    The model's JSON arguments become ``list[RaceRequest]`` through L0
    schema validation; the operator approves the gated call; the
    substitution seam resolves one *different* ``<masked:secret-name>``
    per element (the multi-session playbook); the evidence carries the
    resolved values while the approval digest keeps the reference form;
    and the journal rows land through the **production**
    ``Session._race_events`` wiring (issue 54: not the test double).
    """
    agents = tmp_path / "agents"
    _racer_module(agents)
    model = ScriptedChatModel(
        scripts={
            "orchestrator": [
                task_call("fire the multi-session burst", "racer", "call-race"),
                final_reply("delegation finished"),
            ],
            "racer": [
                AIMessage(content="", tool_calls=[_race_call("race-1", echo_server.port)]),
                final_reply("burst finished"),
            ],
        },
        fallback_reply="done",
    )
    session = await Session.open(
        config=_delegation_config(agents, echo_server, profile="normal"),
        session_dir=tmp_path / "s",
        model=model,
        secrets=SecretsConfig(tokens=_SECRETS),
    )
    try:
        await session.runtime.run_step("fire the burst")
        (request,) = session.approvals.pending()
        assert request.tool == RACE_TOOL_NAME
        # The digest keeps the reference form: the operator audits *names*;
        # the resolved values exist only inside the tool boundary.
        digest = json.loads(request.args_digest)
        assert digest["requests"][0]["headers"]["authorization"] == ("Bearer <masked:session-a>")
        assert digest["requests"][1]["headers"]["x-session"] == "<masked:session-b>"
        assert "alpha-secret-value" not in request.args_digest
        assert "beta-secret-value" not in request.args_digest

        await session.runtime.submit_decision(request.request_id, "approve")

        # The production burst audit row (issue 54): the session wiring
        # journals it first (before any bus fan-out) with the burst stamp.
        bursts = await session.reader.by_type("RaceBurstExecuted")
        assert len(bursts) == 1
        envelope = bursts[0]
        assert envelope.source is EventSource.PLATFORM
        assert envelope.source_detail == "http-race"
        payload = envelope.payload
        assert isinstance(payload, RaceBurstExecutedPayload)
        assert payload.n == 2
        assert payload.statuses == [200, 200]
        assert len({*payload.evidence_ids}) == 2

        # The hygiene warn rides the real journal with the burst stamp.
        warns = await session.reader.by_type("OutboundSecretWarn")
        assert len(warns) == 1
        warn = warns[0]
        assert warn.source is EventSource.PLATFORM
        assert warn.source_detail == "http-race"
        warn_payload = warn.payload
        assert isinstance(warn_payload, OutboundSecretWarnPayload)
        assert "element:0:header:authorization" in warn_payload.locations
        assert "element:1:header:x-session" in warn_payload.locations

        # Raw evidence carries the resolved values (D21: raw stays raw).
        evidence_root = session.session_dir / "evidence"
        units = [path for path in evidence_root.iterdir() if path.is_dir()]
        assert len(units) == 2
        request_wire = "\n".join(
            (unit / "request.txt").read_text(encoding="utf-8", errors="replace") for unit in units
        )
        assert "alpha-secret-value" in request_wire
        assert "beta-secret-value" in request_wire
        assert "<masked:session-a>" not in request_wire
        assert "<masked:session-b>" not in request_wire

        # The target actually saw both resolved sessions.
        assert echo_server.log.count == 2

        # What the model saw back: masked references, never raw values
        # (invariant 4 through the whole stack — the /echo endpoint
        # reflects the request headers into the response body).
        tool_texts = "\n".join(
            str(message.content)
            for messages in model.requests_for("racer")
            for message in messages
            if message.type == "tool"
        )
        assert "alpha-secret-value" not in tool_texts
        assert "beta-secret-value" not in tool_texts
        assert "<masked:session-a>" in tool_texts

        decisions = await session.reader.by_type("OperatorDecision")
        assert len(decisions) == 1
        assert decisions[0].payload.decision == "approve"  # type: ignore[union-attr]
        completed = await session.reader.by_type("TaskCompleted")
        assert len(completed) == 1
    finally:
        await session.close()


async def test_module_delegation_rejected_burst_never_reaches_the_target(
    tmp_path: Path, echo_server: EchoServer
) -> None:
    """Issue 12 (E8): the live reject flow of a gated ``http_race`` call.

    The module's add-only ``interrupt_on`` keeps the burst gated even under
    ``yolo`` (the issue 38 loader rule made load-time; this is the runtime
    proof): a rejected approval leaves no journal burst row, no warn, no
    evidence — and the target never sees a byte.
    """
    agents = tmp_path / "agents"
    _racer_module(agents)
    model = ScriptedChatModel(
        scripts={
            "orchestrator": [
                task_call("fire the burst", "racer", "call-race"),
                final_reply("delegation finished"),
            ],
            "racer": [
                AIMessage(content="", tool_calls=[_race_call("race-1", echo_server.port)]),
                final_reply("burst skipped after rejection"),
            ],
        },
        fallback_reply="done",
    )
    session = await Session.open(
        config=_delegation_config(agents, echo_server, profile="yolo"),
        session_dir=tmp_path / "s",
        model=model,
        secrets=SecretsConfig(tokens=_SECRETS),
    )
    try:
        await session.runtime.run_step("fire the burst")
        (request,) = session.approvals.pending()
        assert request.tool == RACE_TOOL_NAME

        await session.runtime.submit_decision(request.request_id, "reject")

        assert await session.reader.by_type("RaceBurstExecuted") == []
        assert await session.reader.by_type("OutboundSecretWarn") == []
        evidence_root = session.session_dir / "evidence"
        assert not evidence_root.exists() or not any(evidence_root.iterdir())
        assert echo_server.log.count == 0
        decisions = await session.reader.by_type("OperatorDecision")
        assert len(decisions) == 1
        assert decisions[0].payload.decision == "reject"  # type: ignore[union-attr]
        # The delegation itself still completes (the rejection is an answer,
        # not a crash) — the orchestrator's run continues to its end.
        completed = await session.reader.by_type("TaskCompleted")
        assert len(completed) == 1
    finally:
        await session.close()
