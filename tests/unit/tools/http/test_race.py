"""Unit tests of the synchronized burst contour (``tools/http/race.py``, AD-15).

A hand-rolled asyncio TCP server (plain HTTP) records, per connection, when
the first and the last bytes of one request arrived — the direct proof of the
technique: the server must see the incomplete request during warm-up and the
withheld last byte only after the release barrier.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

import pytest

from swarmy.guardrails.invariants import InvariantLayer, session_invariants
from swarmy.guardrails.models import GuardrailBlocked, RiskClass
from swarmy.guardrails.pipeline import GuardrailPipeline
from swarmy.memory.models import Evidence, EvidenceKind
from swarmy.tools.http.models import RaceBurstRecord, RaceRequest
from swarmy.tools.http.race import (
    STABILIZATION_PAUSE_S,
    RaceBurstError,
    RaceBurstSender,
    make_race_tool,
)
from swarmy.tools.limits import MAX_BURST_GROUPS_PER_SESSION, ResourceLimiter, ResourceLimits
from swarmy.tools.projector import ContextProjector
from swarmy.tools.scope import ScopeEntries, ScopeRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from swarmy.events.models import (
        GuardrailBlockedPayload,
        OutboundSecretWarnPayload,
        RaceBurstExecutedPayload,
    )
    from swarmy.memory.models import HopRecord
    from swarmy.tools.http.client import HostPin, HostResolver, SecretValues

pytestmark = pytest.mark.unit


class _Arrival(NamedTuple):
    """Server-side observation of one request's bytes."""

    first_ts: float
    last_ts: float
    data: bytes


class _RawServer:
    """Minimal asyncio TCP server accepting one request per connection."""

    def __init__(self) -> None:
        self.arrivals: list[_Arrival] = []
        self.connections = 0
        self._server: asyncio.AbstractServer | None = None
        self.port = 0
        self.respond = True
        #: Response body every element receives (tests swap it to echo secrets).
        self.response_body: bytes = b"ok"
        #: Peer address of every accepted connection (the DNS-pin tests assert
        #: the sender connected to the *resolved* address, not the URL name).
        self.peers: list[str] = []
        #: Verbatim wire bytes served instead of the built response (issue 12:
        #: the raw parser tests — chunked, close-delimited, hostile framing).
        self.raw_response: bytes | None = None
        #: A genuinely silent target: read the request, then write and close
        #: nothing until teardown (issue 51: the read-timeout arm, not EOF).
        self.silent: bool = False
        self._release = asyncio.Event()

    async def start(self) -> None:
        """Bind an OS-assigned loopback port and start accepting."""
        self._server = await asyncio.start_server(self._handle, host="127.0.0.1", port=0)
        sockets = self._server.sockets or ()
        self.port = sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop accepting, release the silent handlers, close the socket."""
        self._release.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def url(self, path: str = "/probe") -> str:
        """Absolute URL of ``path`` on this server."""
        return f"http://127.0.0.1:{self.port}{path}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        loop = asyncio.get_running_loop()
        self.connections += 1
        peer = writer.get_extra_info("peername")
        if isinstance(peer, tuple) and peer:
            self.peers.append(str(peer[0]))
        data = b""
        first_ts = last_ts = loop.time()
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            now = loop.time()
            if not data:
                first_ts = now
            last_ts = now
            data += chunk
            if _request_complete(data):
                break
        self.arrivals.append(_Arrival(first_ts=first_ts, last_ts=last_ts, data=data))
        if self.silent:
            # The case the read timeout exists for: the peer accepts, reads
            # the request and then goes silent (no FIN, no byte) until the
            # fixture teardown releases it (issue 51).
            await self._release.wait()
            writer.close()
            return
        if self.raw_response is not None:
            writer.write(self.raw_response)
        elif self.respond:
            body = self.response_body
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            with contextlib.suppress(ConnectionError, OSError):
                await writer.drain()
        writer.close()


def _request_complete(data: bytes) -> bool:
    """Whether ``data`` holds a complete request (head + declared body)."""
    marker = data.find(b"\r\n\r\n")
    if marker == -1:
        return False
    head = data[:marker].decode("iso-8859-1")
    length = 0
    for line in head.split("\r\n")[1:]:
        name, _sep, value = line.partition(":")
        if name.strip().lower() == "content-length" and value.strip().isdigit():
            length = int(value.strip())
    return len(data) - (marker + 4) >= length


class RecordingEvents:
    """Records the burst contour's journal payloads."""

    def __init__(self) -> None:
        self.blocked: list[GuardrailBlockedPayload] = []
        self.warns: list[OutboundSecretWarnPayload] = []
        self.bursts: list[RaceBurstExecutedPayload] = []

    async def guardrail_blocked(self, payload: GuardrailBlockedPayload) -> None:
        self.blocked.append(payload)

    async def outbound_secret_warn(self, payload: OutboundSecretWarnPayload) -> None:
        self.warns.append(payload)

    async def race_burst_executed(self, payload: RaceBurstExecutedPayload) -> None:
        self.bursts.append(payload)


class RecordingEvidence:
    """Recording double of the ``EvidenceSink`` protocol."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self._next = 0

    async def record(
        self,
        *,
        request_head: bytes,
        request_body: bytes,
        tool: str,
        correlation_id: str,
        request_id: str,
        include_response: bool,
        response_head: bytes,
        response_body: bytes,
        response_truncated: bool = False,
        response_dropped_bytes: int | None = None,
        hops: Sequence[HopRecord] = (),
    ) -> Evidence:
        self.calls.append(
            {
                "request_head": request_head,
                "request_body": request_body,
                "tool": tool,
                "request_id": request_id,
                "include_response": include_response,
                "response_head": response_head,
                "response_body": response_body,
                "response_truncated": response_truncated,
                "response_dropped_bytes": response_dropped_bytes,
            }
        )
        self._next += 1
        return Evidence(
            id=self._next,
            kind=EvidenceKind.HTTP_REQUEST_RESPONSE,
            session_paths=[f"evidence/{request_id}/request.txt"],
            metadata={},
            created_at=datetime.now(UTC),
        )


def _limits(**overrides: float | int) -> ResourceLimits:
    values: dict[str, float | int] = {
        "rate_limit": 5000.0,
        "max_concurrent_requests": 8,
        "max_body_bytes": 4096,
        "max_redirect_depth": 5,
        "total_request_budget": 100,
        "connect_timeout_s": 1.0,
        "read_timeout_s": 1.0,
    }
    values.update(overrides)
    return ResourceLimits(**values)


def _sender(
    port: int,
    *,
    limits: ResourceLimits | None = None,
    events: RecordingEvents | None = None,
    evidence: RecordingEvidence | None = None,
    scope: ScopeRegistry | None = None,
    secrets: SecretValues | None = None,
    host_resolver: HostResolver | None = None,
    host_pin: HostPin | None = None,
) -> tuple[RaceBurstSender, RecordingEvents, RecordingEvidence, ResourceLimiter]:
    effective_limits = limits or _limits()
    limiter = ResourceLimiter(effective_limits)
    effective_scope = scope or ScopeRegistry(
        ScopeEntries(ip_subnets=["127.0.0.1/32"], ports=[port], schemes=["http"])
    )
    pipeline = GuardrailPipeline(
        invariants=InvariantLayer(session_invariants(effective_scope, limiter))
    )
    events = events or RecordingEvents()
    evidence = evidence or RecordingEvidence()
    sender = RaceBurstSender(
        scope=effective_scope,
        limiter=limiter,
        pipeline=pipeline,
        projector=ContextProjector(),
        secrets=secrets if secrets is not None else _NoSecrets(),
        evidence=evidence,
        events=events,
        host_resolver=host_resolver,
        host_pin=host_pin,
    )
    return sender, events, evidence, limiter


class _NoSecrets:
    """Empty ``SecretValues`` implementation."""

    def secret_values(self) -> dict[str, str]:
        return {}


class _StaticSecrets:
    """``SecretValues`` double carrying known values (issue 55 test seam)."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def secret_values(self) -> dict[str, str]:
        return dict(self._values)


class _ScriptedResolver:
    """Structural ``HostResolver`` with scripted resolutions (F-11, issue 50)."""

    def __init__(self, resolutions: dict[str, tuple[str, ...]]) -> None:
        self._resolutions = resolutions
        self.calls: list[str] = []

    def rebind(self, host: str, addresses: tuple[str, ...]) -> None:
        """Swap the resolution of ``host`` mid-test (the rebinding event)."""
        self._resolutions[host] = addresses

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return the scripted addresses of ``host`` (empty = unresolvable)."""
        self.calls.append(host)
        return self._resolutions.get(host, ())


class _HangingResolver:
    """A resolver that never returns (the resolution-timeout arm)."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        await asyncio.sleep(30)
        return ()  # pragma: no cover - the wait_for timeout fires first


@pytest.fixture
async def server() -> AsyncIterator[_RawServer]:
    raw = _RawServer()
    await raw.start()
    yield raw
    await raw.stop()


def _group(server: _RawServer, count: int, *, method: str = "GET") -> list[RaceRequest]:
    return [
        RaceRequest(method=method, url=server.url(f"/probe?i={index}"), body=None)
        for index in range(count)
    ]


def _named_group(port: int, count: int) -> list[RaceRequest]:
    """A group whose URL host is a name only the stub resolver resolves."""
    return [
        RaceRequest(method="GET", url=f"http://app.example.com:{port}/probe?i={index}")
        for index in range(count)
    ]


def _named_scope(port: int, *subnets: str) -> ScopeRegistry:
    """Scope allowing ``app.example.com`` on ``port`` with the given subnets."""
    return ScopeRegistry(
        ScopeEntries(
            domains=["example.com"],
            ip_subnets=list(subnets),
            ports=[port],
            schemes=["http"],
        )
    )


async def test_burst_withholds_the_last_byte_until_the_release(server: _RawServer) -> None:
    """The server sees incomplete requests during warm-up; releases cluster."""
    sender, events, _evidence, _limiter = _sender(server.port)
    record = await sender.execute(_group(server, 3), evidence=False)

    assert isinstance(record, RaceBurstRecord)
    assert record.n == 3
    assert record.technique == "last-byte"
    assert len(server.arrivals) == 3
    firsts = [item.first_ts for item in server.arrivals]
    lasts = [item.last_ts for item in server.arrivals]
    # Every connection received its head bytes before ANY last byte arrived:
    # the withheld final byte is what makes the burst synchronized.
    assert max(firsts) < min(lasts)
    assert min(lasts) - max(firsts) >= STABILIZATION_PAUSE_S * 0.5
    assert max(lasts) - min(lasts) < 0.5
    assert record.release_jitter_ms < 500
    assert [item.status for item in record.requests] == [200, 200, 200]
    assert len(events.bursts) == 1
    assert events.bursts[0].n == 3
    assert events.bursts[0].technique == "last-byte"
    assert events.bursts[0].statuses == [200, 200, 200]


async def test_burst_records_evidence_per_request(server: _RawServer) -> None:
    """Each element produces its own evidence unit (RC-14)."""
    sender, _events, evidence, _limiter = _sender(server.port)
    record = await sender.execute(_group(server, 2, method="POST"), evidence=True)
    assert len(evidence.calls) == 2
    assert all(call["tool"] == "http_race" for call in evidence.calls)
    assert all(call["include_response"] for call in evidence.calls)
    assert all(item.evidence_id is not None for item in record.requests)
    assert b"Connection: close" in evidence.calls[0]["request_head"]  # type: ignore[operator]


async def test_per_request_delay_orders_the_releases(server: _RawServer) -> None:
    """A positive per-element delay lands its release after the others (C3)."""
    sender, _events, _evidence, _limiter = _sender(server.port)
    await sender.execute(_group(server, 2), delays_ms=[0, 200], evidence=False)
    lasts = sorted(item.last_ts for item in server.arrivals)
    assert lasts[1] - lasts[0] >= 0.15


async def test_out_of_scope_element_denies_before_any_connection(server: _RawServer) -> None:
    """The pipeline scope invariant denies the group pre-connect (invariant 1)."""
    sender, events, _evidence, _limiter = _sender(server.port)
    group = _group(server, 2)
    # Same host, different (non-allowlisted) port: the scope invariant denies.
    group[1] = RaceRequest(method="GET", url="http://127.0.0.1:1/x")
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(group, evidence=False)
    assert excinfo.value.feedback.rule_id.startswith("invariant:")
    assert server.connections == 0
    assert events.blocked
    assert events.bursts == []


async def test_denied_element_digest_is_masked_not_empty(server: _RawServer) -> None:
    """Issue 6: the deny digest mirrors the client's masked-args contour.

    Every ``GuardrailBlocked`` the burst journals must carry the masked
    digest of the denied element's arguments — the F-16 audit contour the
    four HTTP tools already keep — so an audit can correlate the deny with
    what was attempted instead of meeting the empty string. A known secret
    value inside the denied element's headers must never reach the journal
    verbatim: mask-then-digest, exactly like the client.
    """
    sender, events, _evidence, _limiter = _sender(
        server.port, secrets=_StaticSecrets({"session_key": "s3cr3t-value"})
    )
    group = _group(server, 2)
    group[1] = RaceRequest(
        method="GET",
        url="http://127.0.0.1:1/x",  # same host, non-allowlisted port → scope deny
        headers={"Authorization": "Bearer s3cr3t-value"},
    )
    with pytest.raises(GuardrailBlocked):
        await sender.execute(group, evidence=False)
    (blocked,) = events.blocked
    assert blocked.tool_name == "http_race"
    assert blocked.tool_args_digest, "the journaled deny must carry an args digest (issue 6)"
    assert "s3cr3t-value" not in blocked.tool_args_digest
    assert "<masked:session_key>" in blocked.tool_args_digest


async def test_group_requires_two_requests(server: _RawServer) -> None:
    """A one-request group is a typed argument error."""
    sender, _events, _evidence, _limiter = _sender(server.port)
    with pytest.raises(RaceBurstError):
        await sender.execute(_group(server, 1), evidence=False)


async def test_group_cannot_exceed_session_concurrency(server: _RawServer) -> None:
    """A group above ``max_concurrent_requests`` is refused (invariant 7)."""
    sender, _events, _evidence, _limiter = _sender(
        server.port, limits=_limits(max_concurrent_requests=3)
    )
    with pytest.raises(RaceBurstError):
        await sender.execute(_group(server, 4), evidence=False)


async def test_group_must_share_one_host(server: _RawServer) -> None:
    """Two hosts in one group are refused (one resolution, one rate slot)."""
    sender, _events, _evidence, _limiter = _sender(server.port)
    group = _group(server, 2)
    group[1] = RaceRequest(method="GET", url=server.url("/other").replace("127.0.0.1", "localhost"))
    with pytest.raises(RaceBurstError):
        await sender.execute(group, evidence=False)


async def test_delay_list_length_is_validated(server: _RawServer) -> None:
    """A delay list not matching the group size is a typed error."""
    sender, _events, _evidence, _limiter = _sender(server.port)
    with pytest.raises(RaceBurstError):
        await sender.execute(_group(server, 2), delays_ms=[0], evidence=False)


async def test_warm_up_failure_refuses_the_whole_group(server: _RawServer) -> None:
    """An unreachable target fails the group pre-release and journals the deny."""
    sender, events, _evidence, limiter = _sender(server.port)
    await server.stop()
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(_group(server, 2), evidence=False)
    assert excinfo.value.feedback.rule_id == "invariant:transport"
    assert events.blocked
    assert events.blocked[0].rule_id == "invariant:transport"
    assert limiter.budget_used == 0  # refunded: nothing flew
    assert limiter.burst_groups_used == 0


async def test_warm_up_connect_timeout_refuses_the_group_with_a_typed_error() -> None:
    """A stalled connect is a typed refusal, not a park or an OSError (issue 23).

    ``192.0.2.1`` is RFC 5737 TEST-NET-1 — documentation-only space no
    network routes, so the connect either stalls (the ``timeout`` arm) or
    is refused by the stack (the OSError arm); both surface as the same
    ``invariant:transport`` deny with the group refunded and journaled.
    The connect deadline bounds the wait (no retry against further
    addresses).
    """
    scope = ScopeRegistry(ScopeEntries(ip_subnets=["192.0.2.0/24"], ports=[80], schemes=["http"]))
    sender, events, _evidence, limiter = _sender(
        80, scope=scope, limits=_limits(connect_timeout_s=0.2)
    )
    group = [
        RaceRequest(method="GET", url=f"http://192.0.2.1/probe?i={index}") for index in range(2)
    ]
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(group, evidence=False)
    assert excinfo.value.feedback.rule_id == "invariant:transport"
    assert "warm-up of element 0 failed" in excinfo.value.feedback.reason
    assert events.blocked
    assert events.blocked[0].rule_id == "invariant:transport"
    assert limiter.budget_used == 0
    assert limiter.burst_groups_used == 0


async def test_per_request_delay_is_capped_at_the_session_scale(server: _RawServer) -> None:
    """A delay above ``MAX_RELEASE_DELAY_MS`` is a typed argument error (issue 5).

    One LLM-authored value cannot park the group's permits, budget and rate
    slot for hours: the cap is validated before any connection is opened.
    """
    sender, events, _evidence, limiter = _sender(server.port)
    with pytest.raises(RaceBurstError, match="per_request_delay_ms values must be <= 5000"):
        await sender.execute(_group(server, 2), delays_ms=[0, 6_000], evidence=False)
    assert server.connections == 0
    assert events.bursts == []
    assert limiter.budget_used == 0
    # The LLM-facing surface renders the same cap as plain feedback (the
    # remedy is "fix the arguments", never an operator override).
    tools = make_race_tool(sender)
    text = await tools["http_race"](
        _group(server, 2), per_request_delay_ms=[0, 6_000], evidence=False
    )
    assert text.startswith("Error:")
    assert "must be <= 5000" in text


async def test_peer_close_before_response_head_marks_element_failed(server: _RawServer) -> None:
    """A peer FIN before the response head yields the EOF arm, not a crash.

    Issue 51: the fixture closes the socket after reading the request, so
    this test proves the *EOF* arm — the parser's
    ``RaceBurstError("connection closed before a complete response head")``
    surfaced as a structured element failure (the read-timeout arm has its
    own test below).
    """
    server.respond = False
    sender, events, _evidence, _limiter = _sender(server.port, limits=_limits(read_timeout_s=0.2))
    record = await sender.execute(_group(server, 2), evidence=False)
    assert len(record.requests) == 2
    assert all(item.status is None for item in record.requests)
    assert all(item.error for item in record.requests)
    assert all(
        "connection closed before a complete response head" in item.error
        for item in record.requests
    )
    assert len(events.bursts) == 1
    assert events.bursts[0].statuses == [None, None]


async def test_silent_target_hits_the_read_timeout_arm(server: _RawServer) -> None:
    """A target that never answers fails on the read deadline (issue 51).

    ``silent`` keeps the connection open without writing a byte, so the
    parser can neither complete nor see EOF: only the
    ``asyncio.wait_for(read, read_timeout_s)`` deadline ends the element —
    as ``(TimeoutError)``, with the deadline visible in ``elapsed_ms``.
    """
    server.silent = True
    sender, events, _evidence, _limiter = _sender(server.port, limits=_limits(read_timeout_s=0.25))
    record = await sender.execute(_group(server, 2), evidence=False)
    assert len(record.requests) == 2
    assert all(item.status is None for item in record.requests)
    assert all("(TimeoutError)" in item.error for item in record.requests)
    assert all(item.elapsed_ms >= 250 for item in record.requests)
    assert all(item.body_bytes == 0 for item in record.requests)
    assert len(events.bursts) == 1
    assert events.bursts[0].statuses == [None, None]


# ---- raw response parsing: chunked, close-delimited, body cap (issue 12) ----


async def _raw_burst(server: _RawServer, raw: bytes) -> RaceBurstRecord:
    """Run a two-element group whose responses are the verbatim ``raw`` bytes."""
    server.raw_response = raw
    sender, _events, _evidence, _limiter = _sender(server.port)
    return await sender.execute(_group(server, 2), evidence=False)


def _chunked_head() -> bytes:
    """A chunked response head (the parser reads framing from the body)."""
    return b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"


async def test_chunked_response_parses_the_decoded_body(server: _RawServer) -> None:
    """Chunked framing decodes to the exact body (extensions tolerated)."""
    record = await _raw_burst(
        server,
        _chunked_head() + b"5\r\nhello\r\n" + b"6;ext=1\r\n world\r\n" + b"0\r\n\r\n",
    )
    assert [item.status for item in record.requests] == [200, 200]
    for item in record.requests:
        assert "hello world" in item.body_preview
        assert item.body_bytes == 11
        assert item.error is None
        assert item.body_truncated is False


async def test_chunked_eof_before_terminator_flags_a_short_body(server: _RawServer) -> None:
    """EOF before the terminating zero chunk is an incomplete body (issue 13)."""
    record = await _raw_burst(server, _chunked_head() + b"5\r\nhello\r\n")
    for item in record.requests:
        assert item.status == 200
        assert "hello" in item.body_preview
        assert item.body_bytes == 5
        assert "short body: 5 of ?" in (item.error or "")
        assert item.body_truncated is True


async def test_chunked_eof_mid_chunk_flags_a_short_body(server: _RawServer) -> None:
    """EOF inside a chunk's data keeps the partial bytes, flagged short."""
    record = await _raw_burst(server, _chunked_head() + b"a\r\nhello")
    for item in record.requests:
        assert item.body_bytes == 5  # 5 of the 10 declared chunk bytes
        assert "short body: 5 of ?" in (item.error or "")
        assert item.body_truncated is True


async def test_malformed_chunk_size_is_a_typed_element_failure(server: _RawServer) -> None:
    """A chunk-size token outside the RFC 9110 grammar fails the element.

    Issue 20: ``int(x, 16)`` silently accepts signed/underscored tokens;
    the grammar check must reject them before the framing desyncs.
    """
    for token in (b"5x", b"-5", b"0x5", b"1_0"):
        record = await _raw_burst(server, _chunked_head() + token + b"\r\nhello\r\n0\r\n\r\n")
        for item in record.requests:
            assert item.status is None
            assert f"malformed chunk size {token!r}" in (item.error or "")


async def test_chunk_size_line_without_crlf_hits_the_reader_cap(server: _RawServer) -> None:
    """A size line streaming without CRLF is refused at the cap (issue 2).

    The size-line accumulator is bounded by ``_MAX_CHUNK_LINE_BYTES``: a
    hostile target streaming framing-less bytes never grows it.
    """
    record = await _raw_burst(server, _chunked_head() + b"A" * 2000)
    for item in record.requests:
        assert item.status is None
        assert "chunk-size line exceeded the reader cap" in (item.error or "")


async def test_huge_declared_chunk_is_cut_at_the_body_budget(server: _RawServer) -> None:
    """A chunk larger than the session budget is never materialized (issue 2).

    The declared chunk size (1 MiB) exceeds ``max_body_bytes`` (512 B): the
    reader stops at the budget, marks the body truncated and never
    allocates the attacker-chosen size.
    """
    server.raw_response = _chunked_head() + b"100000\r\n" + b"B" * 2048
    sender, _events, evidence, _limiter = _sender(server.port, limits=_limits(max_body_bytes=512))
    record = await sender.execute(_group(server, 2), evidence=True)
    for item in record.requests:
        assert item.status == 200
        assert item.body_bytes == 512
        assert item.error is None
        assert item.body_truncated is True
        assert "truncated at the session body limit of 512 bytes" in item.body_preview
    # A chunked stream declares no total: the dropped count stays ``None``
    # (issue 45 — honest "unknown", never a fabricated number).
    assert len(evidence.calls) == 2
    for call in evidence.calls:
        assert call["response_dropped_bytes"] is None
        assert call["response_truncated"] is True


async def test_close_delimited_response_reads_until_eof(server: _RawServer) -> None:
    """A response without framing reads its body to EOF (complete)."""
    record = await _raw_burst(
        server, b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nclose-delimited body"
    )
    for item in record.requests:
        assert item.status == 200
        assert "close-delimited body" in item.body_preview
        assert item.body_bytes == len(b"close-delimited body")
        assert item.error is None
        assert item.body_truncated is False


async def test_close_delimited_body_is_capped_at_the_budget(server: _RawServer) -> None:
    """A close-delimited stream is cut at ``max_body_bytes`` and flagged."""
    server.raw_response = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"C" * 2048
    sender, _events, _evidence, _limiter = _sender(server.port, limits=_limits(max_body_bytes=512))
    record = await sender.execute(_group(server, 2), evidence=False)
    for item in record.requests:
        assert item.body_bytes == 512
        assert item.error is None
        assert item.body_truncated is True
        assert "truncated at the session body limit of 512 bytes" in item.body_preview


async def test_content_length_over_the_budget_is_cut_with_the_note(server: _RawServer) -> None:
    """A declared length beyond the budget yields the truncation note.

    The evidence row records the exact dropped-byte count (issue 45: for a
    declared length the remainder is knowable — ``declared - kept``).
    """
    server.raw_response = b"HTTP/1.1 200 OK\r\nContent-Length: 2048\r\n\r\n" + b"D" * 2048
    sender, _events, evidence, _limiter = _sender(server.port, limits=_limits(max_body_bytes=512))
    record = await sender.execute(_group(server, 2), evidence=True)
    for item in record.requests:
        assert item.status == 200
        assert item.body_bytes == 512
        assert item.error is None
        assert item.body_truncated is True
        assert "truncated at the session body limit of 512 bytes" in item.body_preview
    assert len(evidence.calls) == 2
    for call in evidence.calls:
        assert call["response_dropped_bytes"] == 2048 - 512
        assert call["response_truncated"] is True


async def test_content_length_short_body_is_flagged(server: _RawServer) -> None:
    """EOF mid-body leaves the actual byte count, never the declared one.

    Issue 13: the record must not pass a truncated response off as
    complete — ``body_bytes`` is what arrived, and the error says so.
    """
    record = await _raw_burst(server, b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"S" * 10)
    for item in record.requests:
        assert item.status == 200
        assert item.body_bytes == 10
        assert "short body: 10 of 100 declared bytes" in (item.error or "")
        assert item.body_truncated is True


async def test_informational_head_is_skipped_for_the_final_response(server: _RawServer) -> None:
    """A ``103 Early Hints`` head is discarded; the final head is recorded."""
    record = await _raw_burst(
        server,
        b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>\r\n\r\n"
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
    )
    for item in record.requests:
        assert item.status == 200
        assert item.body_bytes == 2
        assert "ok" in item.body_preview
        assert item.error is None


async def test_http_race_tool_returns_the_record_json(server: _RawServer) -> None:
    """The LLM-facing tool serializes the burst record."""
    sender, _events, _evidence, _limiter = _sender(server.port)
    tools = make_race_tool(sender)
    payload = json.loads(await tools["http_race"](_group(server, 2), evidence=False))
    assert payload["n"] == 2
    assert payload["technique"] == "last-byte"
    statuses = [item["status"] for item in payload["requests"]]
    assert statuses == [200, 200]


async def test_http_race_tool_returns_feedback_for_a_refused_group(server: _RawServer) -> None:
    """A typed refusal becomes feedback text, never a raised exception.

    Issue 44: a group-size *validation* failure is plain argument feedback
    (fix the arguments — no operator override exists for it), while a
    limiter refusal keeps the guardrail wording.
    """
    sender, _events, _evidence, _limiter = _sender(server.port)
    tools = make_race_tool(sender)
    text = await tools["http_race"](_group(server, 1), evidence=False)
    assert text.startswith("Error:")
    assert "fix the arguments and retry" in text
    assert "a burst group must hold 2..30 requests, got 1" in text


async def test_http_race_tool_journals_limiter_refusals(server: _RawServer) -> None:
    """Issue 7: an ``acquire_burst`` refusal is journaled before feedback."""
    sender, events, _evidence, limiter = _sender(server.port)
    for _ in range(MAX_BURST_GROUPS_PER_SESSION):
        limiter._burst_groups_used += 1
    tools = make_race_tool(sender)
    text = await tools["http_race"](_group(server, 2), evidence=False)
    assert "blocked by the invariant guardrail layer" in text
    assert "burst-group cap" in text
    assert events.blocked, "the refusal must be journaled"
    assert events.blocked[-1].rule_id == "invariant:burst-groups"
    assert events.blocked[-1].tool_args_digest, "the journaled refusal carries a digest"


def test_http_race_declares_the_verify_risk_class() -> None:
    """AD-7: the burst tool declares ``verify`` explicitly (never inferred)."""
    sender = RaceBurstSender(
        scope=ScopeRegistry(ScopeEntries(domains=["example.com"])),
        limiter=ResourceLimiter(_limits()),
        pipeline=GuardrailPipeline(),
        projector=ContextProjector(),
        secrets=_NoSecrets(),
        evidence=RecordingEvidence(),
        events=RecordingEvents(),
    )
    tool = make_race_tool(sender)["http_race"]
    assert getattr(tool, "swarmy_risk_class") is RiskClass.VERIFY  # noqa: B009


# ---- DNS-rebinding guard on the burst egress path (issue 50) ----


async def test_resolved_ip_outside_subnets_blocks_the_burst(server: _RawServer) -> None:
    """An allowlisted name resolving outside ``ip_subnets`` denies the burst.

    The scope matched the *name*, but the address the stub resolver returns
    belongs to nobody's allowlist — the group dies pre-connect under
    ``invariant: host-pin`` (CWE-350), journaled like every deny.
    """
    resolver = _ScriptedResolver({"app.example.com": ("198.51.100.9",)})
    sender, events, _evidence, limiter = _sender(
        server.port,
        scope=_named_scope(server.port, "203.0.113.0/24"),
        host_resolver=resolver,
    )
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(_named_group(server.port, 2), evidence=False)
    assert excinfo.value.feedback.rule_id == "invariant:host-pin"
    assert "198.51.100.9" in excinfo.value.feedback.reason
    assert "203.0.113.0/24" in excinfo.value.feedback.reason
    assert resolver.calls == ["app.example.com"]
    assert server.connections == 0  # denied before the connect: no byte was sent
    assert events.blocked
    assert events.blocked[0].rule_id == "invariant:host-pin"
    assert events.bursts == []
    assert limiter.budget_used == 0


async def test_resolver_timeout_denies_the_burst(
    server: _RawServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung resolver denies the burst fail-closed (never skips the guard)."""
    monkeypatch.setattr("swarmy.tools.http.race._RESOLVE_TIMEOUT_S", 0.05)
    sender, events, _evidence, limiter = _sender(
        server.port,
        scope=_named_scope(server.port, "127.0.0.1/32"),
        host_resolver=_HangingResolver(),
    )
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(_named_group(server.port, 2), evidence=False)
    assert excinfo.value.feedback.rule_id == "invariant:host-pin"
    assert "DNS resolution" in excinfo.value.feedback.reason
    assert server.connections == 0
    assert events.blocked
    assert events.blocked[0].rule_id == "invariant:host-pin"
    assert limiter.budget_used == 0


async def test_first_resolution_is_pinned_and_burst_rebinding_denied(
    server: _RawServer,
) -> None:
    """A name that stops resolving to its pinned address denies the burst.

    The first successful resolution pins the address for the session (the
    pin table is shared with the client); a swapped record set — the
    rebinding attack — denies the second group pre-connect.
    """
    resolver = _ScriptedResolver({"app.example.com": ("127.0.0.1",)})
    sender, events, _evidence, _limiter = _sender(
        server.port,
        # both addresses in-subnet: only the pin can deny the second burst
        scope=_named_scope(server.port, "127.0.0.1/32", "198.51.100.0/24"),
        host_resolver=resolver,
    )
    record = await sender.execute(_named_group(server.port, 2), evidence=False)
    assert [item.status for item in record.requests] == [200, 200]
    assert server.connections == 2  # the pinned first burst went through
    # mid-session rebinding: the allowlisted name now answers elsewhere
    resolver.rebind("app.example.com", ("198.51.100.9",))
    with pytest.raises(GuardrailBlocked) as excinfo:
        await sender.execute(_named_group(server.port, 2), evidence=False)
    assert excinfo.value.feedback.rule_id == "invariant:host-pin"
    assert "127.0.0.1" in excinfo.value.feedback.reason  # the pinned address
    assert "198.51.100.9" in excinfo.value.feedback.reason  # the rebound answer
    assert server.connections == 2  # the rebound group never opened a socket
    assert events.blocked
    assert events.blocked[-1].rule_id == "invariant:host-pin"


async def test_burst_connects_to_the_resolved_pinned_address(server: _RawServer) -> None:
    """The happy path pins ``resolved[0]`` and connects to the resolved IP.

    The URL host is a name only the stub resolver resolves, so a successful
    burst proves the connections targeted the resolver's address; the peer
    the server saw is that address, and a later rebind off it denies.
    """
    resolver = _ScriptedResolver({"app.example.com": ("127.0.0.1",)})
    sender, _events, _evidence, _limiter = _sender(
        server.port,
        scope=_named_scope(server.port, "127.0.0.1/32"),
        host_resolver=resolver,
    )
    record = await sender.execute(_named_group(server.port, 3), evidence=False)
    assert [item.status for item in record.requests] == [200, 200, 200]
    assert server.peers == ["127.0.0.1", "127.0.0.1", "127.0.0.1"]
    assert resolver.calls == ["app.example.com"]
    # the pin recorded resolved[0]: resolving away from it now denies
    resolver.rebind("app.example.com", ("127.0.0.2",))
    with pytest.raises(GuardrailBlocked):
        await sender.execute(_named_group(server.port, 2), evidence=False)


# ---- outbound-secret hygiene + preview masking on the burst path (issue 55) ----


async def test_outbound_secret_hygiene_warns_and_masks_previews(server: _RawServer) -> None:
    """One warn payload carries every element location; previews mask the secret.

    The hygiene scan covers per-element headers, bodies and query values; the
    response preview replaces every occurrence of the secret value with the
    canonical masked reference (invariant 4: no verbatim secret reaches the
    model-bound preview).
    """
    server.response_body = b"the response echoes s3cr3t-value back"
    sender, events, _evidence, _limiter = _sender(
        server.port, secrets=_StaticSecrets({"session_key": "s3cr3t-value"})
    )
    group = [
        RaceRequest(
            method="GET",
            url=server.url("/probe?i=0"),
            headers={"authorization": "Bearer s3cr3t-value"},
        ),
        RaceRequest(method="POST", url=server.url("/probe?i=1"), body="carry s3cr3t-value"),
    ]
    record = await sender.execute(group, evidence=False)
    assert len(events.warns) == 1
    warn = events.warns[0]
    # One entry per hit, parallel lists — the client payload's shape.
    assert warn.secret_names == ["session_key", "session_key"]
    assert "element:0:header:authorization" in warn.locations
    assert "element:1:body" in warn.locations
    for outcome in record.requests:
        assert "s3cr3t-value" not in outcome.body_preview
        assert "<masked:session_key>" in outcome.body_preview


async def test_burst_without_secret_hits_emits_no_warn(server: _RawServer) -> None:
    """No secret occurrence in the group means no warn row (never noisy)."""
    sender, events, _evidence, _limiter = _sender(
        server.port, secrets=_StaticSecrets({"session_key": "s3cr3t-value"})
    )
    record = await sender.execute(_group(server, 2), evidence=False)
    assert events.warns == []
    assert [item.status for item in record.requests] == [200, 200]


async def test_outbound_secret_in_query_is_reported_with_its_param_name(
    server: _RawServer,
) -> None:
    """Issue 55: the hygiene scan's third channel — query names and values.

    The query branch reports the parameter name (value *and* name hits are
    both leaks — a secret embedded in a parameter name is just as exposed).
    """
    sender, events, _evidence, _limiter = _sender(
        server.port, secrets=_StaticSecrets({"session_key": "s3cr3t-value"})
    )
    group = [
        RaceRequest(method="GET", url=server.url("/probe"), query={"token": "s3cr3t-value"}),
        RaceRequest(method="GET", url=server.url("/probe"), query={"s3cr3t-value": "1"}),
    ]
    await sender.execute(group, evidence=False)
    (warn,) = events.warns
    assert "element:0:query:token" in warn.locations
    assert "element:1:query:s3cr3t-value" in warn.locations


# ---- interrupted-burst accounting and audit (issue 4) ----


async def test_interrupted_release_still_journals_the_burst(server: _RawServer) -> None:
    """A burst cancelled inside the release barrier is charged and audited.

    Entering the barrier spends the group — the budget is not refunded
    (element 0's withheld byte already flew) — and the ``RaceBurstExecuted``
    row is journaled with honest "outcome unknown" statuses instead of
    leaving a burst that hit the target without a journal trace.
    """
    sender, events, _evidence, limiter = _sender(server.port)
    task = asyncio.create_task(
        sender.execute(_group(server, 2), delays_ms=[0, 600], evidence=False)
    )
    # Inside the release barrier: element 0 released, element 1 still sleeping.
    await asyncio.sleep(STABILIZATION_PAUSE_S + 0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert limiter.budget_used == 2  # entered the barrier: fully charged
    assert limiter.burst_groups_used == 1
    assert len(events.bursts) == 1
    assert events.bursts[0].n == 2
    assert events.bursts[0].statuses == [None, None]  # reads never ran
    assert events.bursts[0].delays_ms == [0, 600]
    assert events.bursts[0].evidence_ids == [None, None]


async def test_interrupted_stabilization_pause_refunds_the_group(server: _RawServer) -> None:
    """A burst cancelled before the barrier is refunded and not audited.

    No withheld byte left the client while the pause was interrupted, so
    the limiter state is restored in full (Acquire semantics, scaled) and
    no audit row claims a burst that never flew.
    """
    parked = await asyncio.start_server(lambda _r, _w: None, host="127.0.0.1", port=0)
    parked_port = (parked.sockets or ())[0].getsockname()[1]
    try:
        scope = ScopeRegistry(
            ScopeEntries(ip_subnets=["127.0.0.1/32"], ports=[parked_port], schemes=["http"])
        )
        sender, events, _evidence, limiter = _sender(parked_port, scope=scope)
        group = [
            RaceRequest(method="GET", url=f"http://127.0.0.1:{parked_port}/probe?i={index}")
            for index in range(2)
        ]
        task = asyncio.create_task(sender.execute(group, evidence=False))
        # The parked server accepts but never reads: warm-up's drain blocks,
        # so the cancel lands before the release barrier exists.
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert limiter.budget_used == 0
        assert limiter.burst_groups_used == 0
        assert events.bursts == []
    finally:
        parked.close()
