"""``RaceBurstSender`` + the ``http_race`` platform tool (arch §6.2, AD-15).

A synchronized burst of HTTP/1.1 requests over N pre-established connections
(``last-byte`` sync, RC-1): every request is written minus its final byte,
the sender waits a stabilization pause, then releases all withheld bytes as
close to simultaneously as the event loop allows. This is the one sanctioned
way to produce request *overlap* in a swarm whose limiter otherwise enforces
strict per-host spacing (invariant 7; the bounded exception is E2).

The sender is a sibling of :class:`~swarmy.tools.http.client.SwarmyHttpClient`
and shares its injection style (arch §2.5: protocols, guardrails *models*
only, no ``swarmy.core`` imports). It runs the same pre-connect order —
guardrail pipeline (scope allowlist included) → body cap → outbound hygiene
→ limiter → connect — and never follows redirects: a ``Location`` header is
data for the agent (RC-8). Raw traffic of every element is recorded through
the shared ``EvidenceSink`` (RC-14); the envelope carries projected previews
only (invariant 4).

The tool wrapper is registered with ``owner="platform"`` / ``source=
"builtin"`` and the declarative ``verify`` risk class (AD-7, RC-2); the
session wiring opts a module in through the ``platform_tools`` manifest key
(AD-15, RC-4).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import socket
import uuid
from base64 import b64encode
from time import monotonic
from typing import TYPE_CHECKING, Final, Literal, Protocol

import httpx

from swarmy.events.models import (
    GuardrailBlockedPayload,
    OutboundSecretWarnPayload,
    RaceBurstExecutedPayload,
)
from swarmy.guardrails.invariants import INVARIANT_PREFIX
from swarmy.guardrails.models import (
    BlockedFeedback,
    GuardrailBlocked,
    RiskClass,
    Verdict,
    feedback_text,
)
from swarmy.tools.http.client import HostPin, HostResolver, masked_args_digest
from swarmy.tools.http.models import (
    RaceBurstRecord,
    RaceOutcomeRecord,
    RaceRequest,
)
from swarmy.tools.limits import (
    MAX_BURST_REQUESTS,
    MIN_BURST_REQUESTS,
    BudgetExhausted,
    BurstRefused,
)
from swarmy.tools.projector import mask_reference
from swarmy.tools.registry import BUILTIN_SOURCE, PLATFORM_OWNER, ToolRegistry, ToolSpec

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from swarmy.guardrails.pipeline import GuardrailPipeline
    from swarmy.tools.http.client import EvidenceSink, SecretValues
    from swarmy.tools.limits import ResourceLimiter
    from swarmy.tools.projector import ContextProjector
    from swarmy.tools.scope import ScopeRegistry

#: Platform tool name of the burst (arch §6.1/§6.2, AD-15).
RACE_TOOL_NAME: Final[str] = "http_race"

#: Stabilization pause between warm-up and release (RC-13). A constant, not
#: an LLM-facing argument: the pause is what lets every connection's bytes
#: reach the server's socket buffers before the gate opens.
STABILIZATION_PAUSE_S: Final[float] = 0.3

#: Upper bound of one LLM-authored per-element release delay (issue 5 of
#: the race review): the delay parks the group's semaphore permits, budget
#: and rate slot while it sleeps, so it is config-bounded like every other
#: wait of the contour (RC-13 style, ~50x the C3 worked example of 90 ms).
MAX_RELEASE_DELAY_MS: Final[int] = 5_000

#: Per-element body preview budget class (arch §6.8). Deliberately its own
#: class, not ``http_preview``: an n-element envelope carries n previews, so
#: sizing the envelope budget (``race_result``) at n_max x this budget keeps
#: the aggregate result parseable for the module's diff step (issue 46).
_PREVIEW_TOOL_CLASS: Final[str] = "race_preview"

#: Rule id of a burst that failed before any byte was released (arch §6.2).
TRANSPORT_RULE_ID: Final[str] = f"{INVARIANT_PREFIX}transport"

#: Upper bound of a response head the burst reader accepts, further capped
#: by the session ``max_body_bytes`` (disdoc E1 step 7: a hostile or broken
#: target must not feed an unbounded head into memory, and a session with a
#: tight body budget must not receive a more permissive head read).
_MAX_HEAD_BYTES: Final[int] = 65_536

#: Upper bound of one chunked size line (issues 2/20): a valid chunk-size
#: line is a handful of bytes, so a longer accumulator without CRLF is a
#: hostile or broken target — refused before memory grows.
_MAX_CHUNK_LINE_BYTES: Final[int] = 1_024

#: Upper bound of a hostname resolution (mirrors the client's fail-closed
#: rebinding guard).
_RESOLVE_TIMEOUT_S: Final[float] = 10.0

#: Header wire grammar (issue 1): names must be RFC 9110 tokens and neither
#: names nor values may carry CR/LF/NUL — the raw-socket path validates what
#: h11 would reject fail-closed on the client path (request smuggling).
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HEADER_FORBIDDEN_CHARS: Final[frozenset[str]] = frozenset("\r\n\0")

#: ASCII-decimal token grammar (issues 14/67): ``str.isdigit()`` accepts
#: Unicode digits ``int()`` rejects (``"²"``) and CPython's ``int()`` has a
#: 4300-digit limit, so both parses go through one bounded helper.
_DIGITS_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{1,18}$")

#: Chunk-size token grammar (issue 20): RFC 9110 §7.1 allows one hex token
#: without sign or underscores — ``int(x, 16)`` accepts both and would
#: silently desync the framing.
_HEX_TOKEN_RE: Final[re.Pattern[bytes]] = re.compile(rb"^[0-9A-Fa-f]{1,16}$")

#: Response status-line grammar (issue 67): ``HTTP/x.y SP NNN`` — a port
#: speaking another protocol must surface as a structured element failure,
#: never a successful ``status: 0``.
_STATUS_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^HTTP/\d(?:\.\d)? (\d{3})(?: .*)?$")

#: Framing headers the sender owns outright (RC-8/issue 21/issue 22): body
#: framing, connection lifetime — and the two negotiation headers whose
#: semantics the raw path does not implement (it never decodes
#: ``Content-Encoding`` and never acts on ``Expect``).
_OWNED_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "accept-encoding",
        "expect",
    }
)

#: Truncation note mirrored from the ordinary client (issue 18): the burst
#: preview must carry the same "cut at the session body limit" signal so the
#: model — and the module's diff step — can tell a cut body from a short one.
_LIMIT_NOTE: Final[str] = "[truncated at the session body limit of {limit} bytes; full content in evidence]"
_SHORT_BODY_NOTE: Final[str] = "[truncated: connection closed mid-body — {kept} of {declared} declared bytes received]"

_HeaderPairs = list[tuple[str, str]]


class RaceBurstEvents(Protocol):
    """Wiring-provided journal-first publisher of the burst contour.

    A superset of ``HttpClientEvents`` (the deny/warn contour is shared) plus
    the burst audit event. Implementers append to the journal *before* any
    bus fan-out (arch §5.3 invariant 2); tests inject recording doubles.
    """

    async def guardrail_blocked(self, payload: GuardrailBlockedPayload) -> None:
        """Publish one ``GuardrailBlocked`` event (pre-connect denies)."""
        ...

    async def outbound_secret_warn(self, payload: OutboundSecretWarnPayload) -> None:
        """Publish the non-blocking outbound-secret warn (arch §6.2)."""
        ...

    async def race_burst_executed(self, payload: RaceBurstExecutedPayload) -> None:
        """Publish the platform-side burst audit event (arch §5.5, E7)."""
        ...


class RaceBurstError(Exception):
    """A typed burst failure the ``http_race`` wrapper renders as feedback.

    Never raised across the tool boundary: :func:`_run` converts it (and
    :class:`~swarmy.tools.limits.BurstRefused` / ``BudgetExhausted``) into
    agent-facing text (spec §8.5).
    """


def _is_ip_literal(host: str) -> bool:
    """True when ``host`` parses as an IPv4/IPv6 address literal."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _wire_parts(
    request: RaceRequest,
    url: httpx.URL,
) -> tuple[bytes, bytes, bytes, bytes]:
    """Serialize one request into its wire pieces.

    Returns:
        ``(head, body, last_byte, body_bytes)`` — ``head`` is the request
        head ending with one CRLF after the last header (the evidence form;
        the recorder appends the blank line), ``last_byte`` is the byte the
        release barrier withholds (the body's final byte, or the final LF of
        the head's terminating blank line when there is no body).

    Raises:
        RaceBurstError: when a header name or value fails the wire grammar
            (CR/LF/NUL, non-token name) — the raw-socket path must reject
            what h11 rejects fail-closed on the client path (issue 1:
            request smuggling inside one group element).
    """
    for name, value in request.headers.items():
        carries_control = any(char in name or char in value for char in _HEADER_FORBIDDEN_CHARS)
        if carries_control or _HEADER_NAME_RE.fullmatch(name) is None:
            raise RaceBurstError(
                f"header {name!r} is not wire-safe (CR/LF/NUL or a non-token name); "
                "fix the header and retry"
            )
    netloc = url.netloc.decode("ascii")
    lines = [f"{request.method} {url.raw_path.decode('ascii')} HTTP/1.1"]
    lines.append(f"Host: {netloc}")
    has_authorization = any(name.lower() == "authorization" for name in request.headers)
    for name, value in request.headers.items():
        if name.lower() in _OWNED_HEADERS:
            continue
        lines.append(f"{name}: {value}")
    body = request.body.encode("utf-8") if request.body is not None else b""
    if body or request.method in ("POST", "PUT", "PATCH"):
        lines.append(f"Content-Length: {len(body)}")
    if url.userinfo and not has_authorization:
        # httpx synthesizes `Authorization: Basic …` from URL userinfo on the
        # ordinary path; the raw sender reproduces it so a `user:pass@host`
        # element is authenticated exactly like its `http_get` baseline
        # (issue 66). A caller-supplied Authorization header still wins.
        userinfo = url.userinfo.decode("utf-8", errors="replace")
        lines.append(f"Authorization: Basic {b64encode(userinfo.encode('utf-8')).decode('ascii')}")
    lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n").encode("utf-8", errors="replace")
    if body:
        return head, body, body[-1:], body
    return head, b"", b"\n", b""


def _parse_ascii_int(token: str | None) -> int | None:
    """Parse an ASCII-decimal token, or ``None`` when it is not one.

    ``str.isdigit()`` accepts Unicode digits that ``int()`` rejects and
    CPython limits ``int()`` to 4300 digits, so both status-line and
    ``Content-Length`` parses go through this bounded grammar (issues 14
    and 67).
    """
    if token is None or _DIGITS_RE.fullmatch(token) is None:
        return None
    return int(token)


def _parse_head(raw: bytes) -> tuple[int, str, _HeaderPairs]:
    """Parse a raw response head into ``(status, reason, header pairs)``.

    Raises:
        RaceBurstError: when the status line is not ``HTTP/x.y SP NNN`` —
            an in-scope port speaking another protocol must surface as a
            structured element failure, never a successful ``status: 0``
            (issue 67), and the digit parse stays inside the ASCII-decimal
            grammar (issue 14: ``str.isdigit()`` accepts ``int()`` rejects).
    """
    text = raw.decode("iso-8859-1")
    lines = text.split("\r\n")
    status_line = lines[0] if lines else ""
    match = _STATUS_LINE_RE.fullmatch(status_line)
    if match is None:
        raise RaceBurstError(
            f"malformed status line {status_line!r}; the element did not speak HTTP"
        )
    status = int(match.group(1))
    reason = status_line.partition(" ")[2].strip()
    headers: _HeaderPairs = []
    for line in lines[1:]:
        if not line:
            continue
        name, _sep, value = line.partition(":")
        headers.append((name.strip(), value.strip()))
    return status, reason, headers


def _collapsed(headers: _HeaderPairs) -> dict[str, str]:
    """``dict`` view of header pairs; repeated names are comma-joined."""
    collapsed: dict[str, str] = {}
    for name, value in headers:
        collapsed[name] = f"{collapsed[name]}, {value}" if name in collapsed else value
    return collapsed


def _header_value(headers: _HeaderPairs, name: str) -> str | None:
    """First value of a header (case-insensitive)."""
    lowered = name.lower()
    for key, value in headers:
        if key.lower() == lowered:
            return value
    return None


class RaceBurstSender:
    """Executes one synchronized ``http_race`` group (arch §6.2, AD-15).

    One instance per session, sharing the client's perimeter instances
    (scope, limiter, pipeline, projector, secrets, evidence sink, events,
    DNS pin/resolver) — the session wiring builds both together.
    """

    __slots__ = (
        "_correlation",
        "_events",
        "_evidence",
        "_host_pin",
        "_limiter",
        "_pipeline",
        "_projector",
        "_resolver",
        "_scope",
        "_secret_values",
    )

    def __init__(
        self,
        *,
        scope: ScopeRegistry,
        limiter: ResourceLimiter,
        pipeline: GuardrailPipeline,
        projector: ContextProjector,
        secrets: SecretValues,
        evidence: EvidenceSink,
        events: RaceBurstEvents,
        host_resolver: HostResolver | None = None,
        host_pin: HostPin | None = None,
        correlation_provider: Callable[[], str] | None = None,
    ) -> None:
        """Inject the session perimeter (mirrors ``SwarmyHttpClient``).

        Args:
            scope: the session allowlist (checked per element, pre-connect).
            limiter: the session-global limiter; bursts acquire through
                ``acquire_burst`` (one rate slot per group).
            pipeline: the guardrail pipeline evaluated per element.
            projector: the §6.8 sanitizer producing ``body_preview``.
            secrets: operator secrets for the outbound-hygiene detector.
            evidence: the recorder receiving per-request raw traffic.
            events: the journal-first publisher of the burst contour.
            host_resolver: DNS-rebinding guard resolver; ``None`` disables
                the resolution half (test seam, as on the client).
            host_pin: the session pin table shared with ``SwarmyHttpClient``.
            correlation_provider: session correlation id source; defaults "".
        """
        self._scope = scope
        self._limiter = limiter
        self._pipeline = pipeline
        self._projector = projector
        self._secret_values: dict[str, str] = dict(secrets.secret_values())
        self._evidence = evidence
        self._events = events
        self._resolver = host_resolver
        self._host_pin = host_pin if host_pin is not None else HostPin()
        self._correlation: Callable[[], str] = (
            correlation_provider if correlation_provider is not None else (lambda: "")
        )

    # ---- public entry point ----

    async def execute(
        self,
        group: list[RaceRequest],
        delays_ms: list[int] | None = None,
        *,
        evidence: bool = True,
    ) -> RaceBurstRecord:
        """Run one synchronized burst group and return its record.

        Args:
            group: the group elements (``2 ≤ n ≤ 30``, one scheme+host).
            delays_ms: optional per-request delay before its own release
                (multi-endpoint window alignment, C3); ``None`` releases all
                together.
            evidence: record the raw request/response of every element.

        Returns:
            The :class:`RaceBurstRecord` (per-request outcomes + statistics).

        Raises:
            RaceBurstError: on a validation failure (typed argument error).
            GuardrailBlocked: when the pipeline, scope, limiter or warm-up
                denies the group before any byte was released.
        """
        urls = self._validate(group, delays_ms)
        host = urls[0].host or ""
        scheme = urls[0].scheme
        delays = list(delays_ms) if delays_ms is not None else [0] * len(group)

        # Pre-flight per request (mirror SwarmyHttpClient order): pipeline
        # (scope allowlist + operator rules) → body cap.
        for index, request in enumerate(group):
            await self._preflight(index, request)
        await self._hygiene(group)

        # DNS-rebinding guard: resolve once, verify every address against the
        # scope subnets, consult/update the shared pin (arch §6.2/§6.3).
        connect_ip, addresses = await self._resolve_for_burst(host)

        methods = {request.method for request in group}
        method = methods.pop() if len(methods) == 1 else "BURST"
        outcomes: dict[int, _Outcome] = {}
        interrupted: BaseException | None = None
        async with self._limiter.acquire_burst(host, method, len(group)) as lease:
            connections: list[_Connection] = []
            release_instants: list[float] = []
            barrier_entered = False
            try:
                connections = await self._warm_up(
                    group, urls, scheme, host, connect_ip, addresses
                )
                await asyncio.sleep(STABILIZATION_PAUSE_S)
                # Entering the release barrier spends the group (issue 4):
                # elements start writing their withheld bytes right after
                # this point, so a later interruption must not refund the
                # budget (the RC-3 post-burst spacing also starts here).
                lease.mark_released()
                barrier_entered = True
                release_instants = await self._release(connections, delays)
            except BaseException as exc:
                # Every phase before the reads owns its socket cleanup
                # (issue 41: warm-up, the stabilization pause, the release).
                for connection in connections:
                    connection.close()
                if not barrier_entered:
                    raise
                # A burst that entered the release barrier is still audited
                # below (issue 4): some or all withheld bytes may already
                # have flown, so ``RaceBurstExecuted`` must be journaled
                # with the outcomes collected so far before the interruption
                # propagates — a burst that hit the target never leaves the
                # journal silent.
                interrupted = exc
            if interrupted is None:
                try:
                    outcomes = await self._read_all(
                        connections, release_instants, delays, evidence, outcomes
                    )
                except BaseException as exc:
                    interrupted = exc
        # An interrupted burst whose bytes (partly) flew is still audited
        # (issue 4): the platform journals ``RaceBurstExecuted`` for every
        # burst that entered the release barrier, with the outcomes that
        # completed before the interruption.
        record = self._build_record(group, host, release_instants, outcomes)
        try:
            await self._events.race_burst_executed(
                RaceBurstExecutedPayload(
                    n=record.n,
                    technique=record.technique,
                    host=record.host,
                    release_jitter_ms=record.release_jitter_ms,
                    delays_ms=delays,
                    # One entry per request in group order even for an
                    # interrupted burst: un-read elements report ``None``
                    # (the platform's honest "outcome unknown").
                    statuses=self._burst_statuses(group, outcomes),
                    evidence_ids=self._burst_evidence_ids(group, outcomes),
                )
            )
        except BaseException:
            if interrupted is None:
                raise
        if interrupted is not None:
            raise interrupted
        return record

    def _build_record(
        self,
        group: Sequence[RaceRequest],
        host: str,
        release_instants: Sequence[float],
        outcomes: Mapping[int, _Outcome],
    ) -> RaceBurstRecord:
        """Assemble the burst record (full, or partial under interruption)."""
        ordered = [outcomes[index] for index in sorted(outcomes)]
        jitter = int((max(release_instants) - min(release_instants)) * 1000) if release_instants else 0
        return RaceBurstRecord(
            technique="last-byte",
            n=len(group),
            host=host,
            release_jitter_ms=jitter,
            completion_order=[item.completion_index for item in sorted(ordered, key=lambda o: o.finished_at)],
            requests=[item.record for item in ordered],
        )

    def _burst_statuses(
        self, group: Sequence[RaceRequest], outcomes: Mapping[int, _Outcome]
    ) -> list[int | None]:
        """Per-request statuses in group order (``None`` = outcome unknown)."""
        statuses: list[int | None] = [None] * len(group)
        for outcome in outcomes.values():
            statuses[outcome.index] = outcome.record.status
        return statuses

    def _burst_evidence_ids(
        self, group: Sequence[RaceRequest], outcomes: Mapping[int, _Outcome]
    ) -> list[int | None]:
        """Per-request evidence ids in group order (``None`` = not recorded)."""
        evidence_ids: list[int | None] = [None] * len(group)
        for outcome in outcomes.values():
            evidence_ids[outcome.index] = outcome.record.evidence_id
        return evidence_ids

    # ---- validation and pre-flight ----

    def _validate(
        self, group: Sequence[RaceRequest], delays_ms: list[int] | None
    ) -> list[httpx.URL]:
        """Validate group bounds, single-host discipline, headers and delays."""
        count = len(group)
        if count < MIN_BURST_REQUESTS or count > MAX_BURST_REQUESTS:
            raise RaceBurstError(
                f"a burst group must hold {MIN_BURST_REQUESTS}..{MAX_BURST_REQUESTS} "
                f"requests, got {count}"
            )
        if count > self._limiter.limits.max_concurrent_requests:
            raise RaceBurstError(
                f"a burst group of {count} exceeds the session max_concurrent_requests "
                f"({self._limiter.limits.max_concurrent_requests}); shrink the group"
            )
        for index, request in enumerate(group):
            for name, value in request.headers.items():
                carries_control = any(
                    char in name or char in value for char in _HEADER_FORBIDDEN_CHARS
                )
                if carries_control or _HEADER_NAME_RE.fullmatch(name) is None:
                    raise RaceBurstError(
                        f"element {index}: header {name!r} is not wire-safe (CR/LF/NUL "
                        "or a non-token name) — the group was refused before any "
                        "connection was opened"
                    )
        urls = [httpx.URL(str(item.url)).copy_merge_params(dict(item.query)) for item in group]
        hosts = {(url.scheme, url.host) for url in urls}
        if len(hosts) != 1:
            raise RaceBurstError(
                "every element of a burst group must target the same scheme and host "
                f"(one DNS resolution, one rate slot); got {sorted(hosts)}"
            )
        if delays_ms is not None:
            if len(delays_ms) != count:
                raise RaceBurstError(
                    f"per_request_delay_ms must carry one value per element ({count}), "
                    f"got {len(delays_ms)}"
                )
            if any(delay < 0 for delay in delays_ms):
                raise RaceBurstError("per_request_delay_ms values must be >= 0")
            if any(delay > MAX_RELEASE_DELAY_MS for delay in delays_ms):
                raise RaceBurstError(
                    f"per_request_delay_ms values must be <= {MAX_RELEASE_DELAY_MS} "
                    "(the delay parks the group's permits, budget and rate slot while "
                    "it sleeps); shrink the delay"
                )
        return urls

    async def _preflight(self, index: int, request: RaceRequest) -> None:
        """Run the pipeline and the body cap for one element (pre-connect)."""
        args = self._element_args(request)
        result = self._pipeline.evaluate(RACE_TOOL_NAME, args)
        if result.verdict is Verdict.BLOCK and result.feedback is not None:
            feedback = result.feedback.model_copy(
                update={
                    "reason": f"element {index}: {result.feedback.reason} "
                    "(no byte of the group was sent)"
                }
            )
            await self._publish_blocked(feedback, args)
            raise GuardrailBlocked(feedback)
        limits = self._limiter.limits
        body_len = len(request.body.encode("utf-8")) if request.body is not None else 0
        if body_len > limits.max_body_bytes:
            feedback = BlockedFeedback(
                rule_id=f"{INVARIANT_PREFIX}limits",
                layer="invariant",
                reason=(
                    f"element {index}: request body of {body_len} bytes exceeds the "
                    f"session max_body_bytes ({limits.max_body_bytes}); no byte of the "
                    "group was sent"
                ),
            )
            await self._publish_blocked(feedback, args)
            raise GuardrailBlocked(feedback)

    @staticmethod
    def _element_args(request: RaceRequest) -> dict[str, object]:
        """Flat, http-shaped arguments of one element (pipeline parity)."""
        return {
            "method": request.method,
            "url": str(request.url),
            "headers": dict(request.headers),
            "query": dict(request.query),
            "body": request.body,
        }

    async def _hygiene(self, group: Sequence[RaceRequest]) -> None:
        """Scan every element for operator secrets; warn (never block)."""
        hits: list[tuple[str, str, str]] = []
        for index, request in enumerate(group):
            for secret_name, value in self._secret_values.items():
                if not value:
                    continue
                locations = [
                    f"element:{index}:header:{name.lower()}"
                    for name, header in request.headers.items()
                    if value in header
                ]
                if request.body and value in request.body:
                    locations.append(f"element:{index}:body")
                for param_name, param_value in request.query.items():
                    if value in param_value or value in param_name:
                        locations.append(f"element:{index}:query:{param_name.lower()}")
                if locations:
                    hits.append((secret_name, value, "; ".join(locations)))
        if hits:
            # The warn is journaled (invariant 2) before the release below;
            # it never blocks the call (arch §6.2).
            await self._events.outbound_secret_warn(
                OutboundSecretWarnPayload(
                    tool_name=RACE_TOOL_NAME,
                    request_id=uuid.uuid4().hex,
                    secret_names=[name for name, _v, _l in hits],
                    locations=[location for _n, _v, location in hits],
                )
            )

    # ---- DNS-rebinding guard ----

    async def _resolve_for_burst(self, host: str) -> tuple[str | None, tuple[str, ...]]:
        """Resolve the burst host once and verify it against the scope/pin.

        Returns:
            ``(connect_ip, addresses)`` — the address the connections must
            target (``None`` = let the OS resolve) and the verified list.

        Raises:
            GuardrailBlocked: on a resolution timeout, an out-of-subnet
                address or a broken pin (fail closed, arch §6.3).
        """
        if self._resolver is None:  # guard disabled (test seam)
            return None, ()
        if not host or _is_ip_literal(host):
            return host or None, ()
        host_args: dict[str, object] = {"host": host}
        try:
            resolved = await asyncio.wait_for(
                self._resolver.resolve(host), timeout=_RESOLVE_TIMEOUT_S
            )
        except TimeoutError:
            feedback = BlockedFeedback(
                rule_id=f"{INVARIANT_PREFIX}host-pin",
                layer="invariant",
                reason=(
                    f"DNS resolution of {host} exceeded {_RESOLVE_TIMEOUT_S:.0f}s: the "
                    "rebinding guard could not verify the address the burst would target; "
                    "no connection was opened"
                ),
            )
            await self._publish_blocked(feedback, host_args)
            raise GuardrailBlocked(feedback) from None
        except (OSError, UnicodeError):
            return None, ()
        if not resolved:
            return None, ()
        for address in resolved:
            subnet_reason = self._scope.resolved_ip_denial_reason(address)
            if subnet_reason is not None:
                feedback = BlockedFeedback(
                    rule_id=f"{INVARIANT_PREFIX}host-pin",
                    layer="invariant",
                    reason=(
                        f"{host} resolved to {address}, which is outside the session "
                        f"scope: {subnet_reason} The burst was not attempted."
                    ),
                )
                await self._publish_blocked(feedback, host_args)
                raise GuardrailBlocked(feedback)
        rebind_reason = self._host_pin.rebind_reason(host, resolved)
        if rebind_reason is not None:
            feedback = BlockedFeedback(
                rule_id=f"{INVARIANT_PREFIX}host-pin", layer="invariant", reason=rebind_reason
            )
            await self._publish_blocked(feedback, host_args)
            raise GuardrailBlocked(feedback)
        return resolved[0], resolved

    # ---- connection warm-up / release / read ----

    async def _warm_up(
        self,
        group: Sequence[RaceRequest],
        urls: Sequence[httpx.URL],
        scheme: str,
        host: str,
        connect_ip: str | None,
        addresses: tuple[str, ...],
    ) -> list[_Connection]:
        """Open N connections and write every request minus its final byte."""
        connections: list[_Connection] = []
        # httpx's own context (certifi-backed) — the same trust anchors the
        # ordinary client verifies against (issue 59: an OS-store context
        # accepts/rejects different chains than httpx does).
        context = httpx.create_ssl_context() if scheme == "https" else None
        target = connect_ip if connect_ip is not None else host
        candidates = addresses or ((target,) if target else ())
        connect_timeout = self._limiter.limits.connect_timeout_s
        try:
            for index, (request, url) in enumerate(zip(group, urls, strict=True)):
                port = url.port or (443 if scheme == "https" else 80)
                reader: asyncio.StreamReader | None = None
                writer: asyncio.StreamWriter | None = None
                last_error: Exception | None = None
                for candidate in candidates or (None,):
                    try:
                        reader, writer = await asyncio.wait_for(
                            asyncio.open_connection(
                                host=candidate if candidate is not None else target,
                                port=port,
                                ssl=context,
                                server_hostname=host if context is not None else None,
                            ),
                            timeout=connect_timeout,
                        )
                        break
                    except TimeoutError:
                        # A stalled connect is not retried against the next
                        # address (mirrors the client's documented policy:
                        # "the target stalled, no further attempt is
                        # hammered" — issue 23); each extra attempt would
                        # park the group's permits for another timeout.
                        last_error = None
                        break
                    except OSError as error:
                        last_error = error
                        reader = writer = None
                        continue
                if writer is None or reader is None:
                    delivered = len(connections)
                    feedback = BlockedFeedback(
                        rule_id=TRANSPORT_RULE_ID,
                        layer="invariant",
                        reason=(
                            f"warm-up of element {index} failed before the release "
                            f"({type(last_error).__name__ if last_error else 'timeout'}); "
                            + (
                                f"requests of {delivered} earlier element(s) were "
                                "partially delivered (their withheld final bytes were "
                                "never released)"
                                if delivered
                                else "no byte of the group was sent"
                            )
                        ),
                    )
                    await self._publish_blocked(feedback, self._element_args(request))
                    raise GuardrailBlocked(feedback)
                _set_nodelay(writer)
                head, body, last_byte, body_bytes = _wire_parts(request, url)
                wire = head + b"\r\n" + body
                try:
                    # The write half shares the connect deadline (issue 40:
                    # an unbounded ``drain()`` would park the whole group,
                    # holding its permits, budget and rate slot).
                    writer.write(wire[:-1])
                    await asyncio.wait_for(writer.drain(), timeout=connect_timeout)
                except (OSError, TimeoutError) as error:
                    # A typed transport failure, not an escaping OSError
                    # (issue 24) — and the in-flight element's socket is
                    # closed here: it is not yet in ``connections``.
                    with contextlib.suppress(OSError, RuntimeError):
                        writer.close()
                    delivered = len(connections)
                    feedback = BlockedFeedback(
                        rule_id=TRANSPORT_RULE_ID,
                        layer="invariant",
                        reason=(
                            f"warm-up write of element {index} failed "
                            f"({type(error).__name__}); "
                            + (
                                f"requests of {delivered} earlier element(s) were "
                                "partially delivered (their withheld final bytes were "
                                "never released)"
                                if delivered
                                else "no byte of the group was sent"
                            )
                        ),
                    )
                    await self._publish_blocked(feedback, self._element_args(request))
                    raise GuardrailBlocked(feedback) from None
                connections.append(
                    _Connection(
                        index=index,
                        reader=reader,
                        writer=writer,
                        request_head=head,
                        body=body_bytes,
                        last_byte=last_byte,
                        request_id=uuid.uuid4().hex,
                    )
                )
        except BaseException:
            for connection in connections:
                connection.close()
            raise
        return connections

    async def _release(
        self, connections: Sequence[_Connection], delays: Sequence[int]
    ) -> list[float]:
        """Release every withheld last byte; return the actual write instants."""
        write_timeout = self._limiter.limits.connect_timeout_s

        async def release_one(connection: _Connection) -> float:
            delay = delays[connection.index] / 1000
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                connection.writer.write(connection.last_byte)
                instant = monotonic()
                # ``drain`` after the write only moves already-buffered
                # bytes; its deadline still bounds a slow-reading peer that
                # would otherwise park the group (issue 40), and its
                # post-write transport errors are deliberately suppressed —
                # the released byte is the measurement, not the drain.
                with contextlib.suppress(ConnectionError, OSError):
                    await asyncio.wait_for(
                        connection.writer.drain(), timeout=write_timeout
                    )
            except OSError as error:
                # The write itself failed (issue 24): a typed element
                # failure, never an escaping OSError.
                raise RaceBurstError(
                    f"release write of element {connection.index} failed "
                    f"({type(error).__name__})"
                ) from None
            return instant

        try:
            return list(
                await asyncio.gather(*(release_one(connection) for connection in connections))
            )
        except BaseException:
            for connection in connections:
                connection.close()
            raise

    async def _read_all(
        self,
        connections: Sequence[_Connection],
        release_instants: Sequence[float],
        delays: Sequence[int],
        evidence: bool,
        sink: dict[int, _Outcome],
    ) -> dict[int, _Outcome]:
        """Read every response concurrently; return outcomes keyed by index.

        Completed elements are recorded into ``sink`` as they finish so an
        interrupted gather (operator cancel, an unexpected failure in one
        element) still leaves the audit event with the real partial outcomes
        (issue 4). Cancellation and every raised child close their sockets
        before the exception propagates (issue 3).
        """
        t0 = min(release_instants) if release_instants else monotonic()

        async def read_one(connection: _Connection) -> _Outcome:
            outcome: _Outcome
            try:
                response = await asyncio.wait_for(
                    self._read_response(connection.reader),
                    timeout=self._limiter.limits.read_timeout_s,
                )
            except (TimeoutError, OSError, RaceBurstError) as error:
                connection.close()
                outcome = await self._outcome_failure(connection, t0, delays, error, evidence)
            else:
                finished = monotonic()
                connection.close()
                outcome = await self._outcome_success(connection, response, finished, t0, delays, evidence)
            sink[connection.index] = outcome
            return outcome

        try:
            results = await asyncio.gather(
                *(read_one(connection) for connection in connections),
                return_exceptions=True,
            )
        except BaseException:
            # The gather itself was cancelled: every socket still open is
            # closed before the cancellation propagates (issue 3).
            for connection in connections:
                connection.close()
            raise
        first_error: BaseException | None = None
        for result in results:
            if isinstance(result, BaseException):
                first_error = result
                break
        if first_error is not None:
            for connection in connections:
                connection.close()
            raise first_error
        return sink

    async def _read_response(self, reader: asyncio.StreamReader) -> _RawResponse:
        """Read one HTTP/1.1 response (head bounded, body capped).

        Informational ``1xx`` heads are skipped (a `103 Early Hints` head is
        never recorded as the final response — issue 22, mirroring h11; the
        terminal `101` is kept). A body that stops short of its declared
        length is flagged ``short`` instead of passing as complete (issue
        13 — a mid-response drop is a race symptom, not a healthy response).
        """
        head_cap = min(_MAX_HEAD_BYTES, self._limiter.limits.max_body_bytes)
        buffer = bytearray()
        while True:
            while b"\r\n\r\n" not in buffer:
                if len(buffer) > head_cap:
                    raise RaceBurstError("response head exceeded the reader cap")
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buffer.extend(chunk)
            marker = buffer.find(b"\r\n\r\n")
            if marker == -1:
                raise RaceBurstError("connection closed before a complete response head")
            head = bytes(buffer[: marker + 4])
            remainder = bytes(buffer[marker + 4 :])
            status, reason, headers = _parse_head(head)
            if not (100 <= status < 200 and status != 101):
                break
            # Informational response: discard the head, read the final one
            # under the same cap (mirrors h11's InformationalResponse skip).
            buffer = bytearray(remainder)
        declared_header = _header_value(headers, "content-length")
        if declared_header is not None and _parse_ascii_int(declared_header.strip()) is None:
            # A Content-Length outside the ASCII-decimal grammar is a broken
            # or hostile peer — fail the element instead of guessing framing
            # (issue 14: ``int()`` on such tokens raises uncaught).
            raise RaceBurstError(
                f"malformed content-length {declared_header!r} in the response head"
            )
        declared = (
            _parse_ascii_int(declared_header.strip()) if declared_header is not None else None
        )
        transfer = (_header_value(headers, "transfer-encoding") or "").lower()
        body = bytearray(remainder)
        truncated = False
        short = False
        if "chunked" in transfer:
            body, truncated, short = await _read_chunked(reader, body, self._limiter.limits.max_body_bytes)
        elif declared is not None:
            want = min(declared, self._limiter.limits.max_body_bytes)
            while len(body) < want:
                chunk = await reader.read(min(4096, want - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            # The peer closed before the bytes it declared arrived (issue
            # 13): an incomplete response, recorded as such — never a
            # healthy complete one.
            short = len(body) < want
            truncated = declared > self._limiter.limits.max_body_bytes
        else:
            # Close-delimited: EOF is the legitimate body terminator.
            while len(body) < self._limiter.limits.max_body_bytes:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) >= self._limiter.limits.max_body_bytes:
                truncated = True
        body = body[: self._limiter.limits.max_body_bytes]
        return _RawResponse(
            status=status,
            reason=reason,
            headers=headers,
            body=bytes(body),
            declared=declared,
            head=head,
            truncated=truncated,
            short=short,
        )

    # ---- evidence / projection / outcomes ----

    async def _record(
        self, connection: _Connection, response: _RawResponse | None, evidence: bool
    ) -> int | None:
        """Persist one element's raw traffic through the shared sink (RC-14)."""
        if not evidence:
            return None
        dropped: int | None = None
        if response is not None and response.declared is not None and response.declared > len(response.body):
            # Exact for a declared length (mirrors the client's
            # ``_dropped_response_bytes``); ``None`` for chunked/close
            # streams whose total is genuinely unknown (issue 45).
            dropped = response.declared - len(response.body)
        record = await self._evidence.record(
            request_head=connection.request_head,
            request_body=connection.body,
            tool=RACE_TOOL_NAME,
            correlation_id=self._correlation(),
            request_id=connection.request_id,
            include_response=response is not None,
            response_head=(response.head[:-2] if response is not None and response.head.endswith(b"\r\n\r\n") else b""),
            response_body=response.body if response is not None else b"",
            response_truncated=(response.truncated or response.short) if response is not None else False,
            response_dropped_bytes=dropped,
        )
        return record.id

    def _preview(self, content: bytes, note: str | None = None) -> str:
        """Sanitized preview of one element's body (invariant 4, D21).

        ``note`` mirrors the ordinary client's truncation markers (issue
        18): without it the model — and the module's diff step — cannot
        tell a genuinely short body from a budget cut, and identical
        content yields spurious divergence clues.
        """
        text = content.decode("utf-8", errors="replace")
        for secret_name, value in self._secret_values.items():
            if value and value in text:
                text = text.replace(value, mask_reference(secret_name))
        if note is not None:
            text = f"{text}\n{note}"
        return self._projector.project(text, tool_class=_PREVIEW_TOOL_CLASS)

    async def _outcome_success(
        self,
        connection: _Connection,
        response: _RawResponse,
        finished: float,
        t0: float,
        delays: Sequence[int],
        evidence: bool,
    ) -> _Outcome:
        """Build one element's outcome from a parsed response."""
        evidence_id = await self._record(connection, response, evidence)
        limit = self._limiter.limits.max_body_bytes
        if response.short:
            note: str | None = _SHORT_BODY_NOTE.format(
                kept=len(response.body), declared=response.declared
            )
            error: str | None = (
                f"short body: {len(response.body)} of "
                f"{response.declared if response.declared is not None else '?'} "
                "declared bytes received (connection closed before the complete "
                "response body)"
            )
        elif response.truncated:
            note = _LIMIT_NOTE.format(limit=limit)
            error = None
        else:
            note = None
            error = None
        record = RaceOutcomeRecord(
            request_id=connection.request_id,
            status=response.status,
            reason=response.reason,
            headers=_collapsed(response.headers),
            body_preview=self._preview(response.body, note),
            # The bytes actually received (issue 13): a declared length the
            # peer never delivered must not overstate the stored body.
            body_bytes=len(response.body),
            elapsed_ms=int((finished - t0) * 1000),
            release_delay_ms=delays[connection.index],
            evidence_id=evidence_id,
            error=error,
            body_truncated=response.truncated or response.short,
        )
        return _Outcome(index=connection.index, record=record, finished_at=finished)

    async def _outcome_failure(
        self,
        connection: _Connection,
        t0: float,
        delays: Sequence[int],
        error: BaseException,
        evidence: bool,
    ) -> _Outcome:
        """Build a transport-failure outcome (status None, structured error)."""
        evidence_id = await self._record(connection, None, evidence)
        detail = str(error) if isinstance(error, RaceBurstError) else type(error).__name__
        record = RaceOutcomeRecord(
            request_id=connection.request_id,
            status=None,
            reason="",
            headers={},
            body_preview="",
            body_bytes=0,
            elapsed_ms=int((monotonic() - t0) * 1000),
            release_delay_ms=delays[connection.index],
            evidence_id=evidence_id,
            error=(
                f"transport failure after the release ({detail}); "
                "no usable response was received"
            ),
        )
        return _Outcome(index=connection.index, record=record, finished_at=monotonic())

    # ---- blocking helpers ----

    async def journal_refusal(
        self,
        refused: Exception,
        group: Sequence[RaceRequest],
        delays_ms: list[int] | None,
    ) -> None:
        """Journal one limiter refusal as a ``GuardrailBlocked`` row (issue 7).

        The burst-group/burst-size/budget refusals of ``acquire_burst`` are
        the ``http_race`` counterpart of the ordinary tools' pre-connect
        ``invariant:limits`` denies: rendered as feedback *and* journaled,
        with the masked digest of the refused call's arguments — the operator
        watching the journal sees why the probing stopped.
        """
        args: dict[str, object] = {
            "requests": [item.model_dump(mode="json") for item in group],
            "technique": "last-byte",
            "per_request_delay_ms": delays_ms,
        }
        rule_id = getattr(refused, "rule_id", f"{INVARIANT_PREFIX}burst-refused")
        reason = getattr(refused, "reason", str(refused))
        await self._events.guardrail_blocked(
            GuardrailBlockedPayload(
                tool_name=RACE_TOOL_NAME,
                rule_id=rule_id,
                layer="invariant",
                reason=reason,
                tool_args_digest=masked_args_digest(
                    args, self._projector, self._secret_values
                ),
            )
        )

    async def _publish_blocked(
        self, feedback: BlockedFeedback, args: Mapping[str, object]
    ) -> None:
        """Append the ``GuardrailBlocked`` event through the wiring.

        The payload carries the masked digest of the denied call's arguments
        (issue 6: the same F-16 audit contour as the four HTTP tools —
        mask-then-digest over the element's arguments) and the *raw* reason
        (issue 26: the session adapter projects exactly once, client
        parity — a pre-projected reason would be double-marked and counted
        as spoof attempts).
        """
        await self._events.guardrail_blocked(
            GuardrailBlockedPayload(
                tool_name=RACE_TOOL_NAME,
                rule_id=feedback.rule_id,
                layer=feedback.layer,
                reason=feedback.reason,
                tool_args_digest=masked_args_digest(
                    args, self._projector, self._secret_values
                ),
            )
        )


class _Connection:
    """One warmed connection of a burst group."""

    __slots__ = ("body", "index", "last_byte", "reader", "request_head", "request_id", "writer")

    def __init__(
        self,
        *,
        index: int,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        request_head: bytes,
        body: bytes,
        last_byte: bytes,
        request_id: str,
    ) -> None:
        self.index = index
        self.reader = reader
        self.writer = writer
        self.request_head = request_head
        self.body = body
        self.last_byte = last_byte
        self.request_id = request_id

    def close(self) -> None:
        """Close the connection (idempotent, suppress transport errors)."""
        with contextlib.suppress(OSError, RuntimeError):
            self.writer.close()


class _Outcome:
    """Internal pairing of one outcome record with ordering data."""

    __slots__ = ("completion_index", "finished_at", "index", "record")

    def __init__(self, *, index: int, record: RaceOutcomeRecord, finished_at: float) -> None:
        self.index = index
        self.record = record
        self.finished_at = finished_at
        self.completion_index = index


class _RawResponse:
    """Parsed response of one burst element."""

    __slots__ = ("body", "declared", "head", "headers", "reason", "short", "status", "truncated")

    def __init__(
        self,
        *,
        status: int,
        reason: str,
        headers: _HeaderPairs,
        body: bytes,
        declared: int | None,
        head: bytes,
        truncated: bool,
        short: bool = False,
    ) -> None:
        self.status = status
        self.reason = reason
        self.headers = headers
        self.body = body
        self.declared = declared
        self.head = head
        self.truncated = truncated
        self.short = short


async def _read_chunked(
    reader: asyncio.StreamReader, initial: bytearray, limit: int
) -> tuple[bytearray, bool, bool]:
    """Decode a chunked body from ``initial`` and the reader, capped at ``limit``.

    Returns:
        ``(body, truncated, short)`` — ``truncated`` marks a cut at the
        session body limit, ``short`` an incomplete stream (EOF before the
        terminating zero-sized chunk — issue 13).

    Both accumulators are bounded (issue 2, the MUST-level memory-exhaustion
    defect): the size-line accumulator never exceeds
    :data:`_MAX_CHUNK_LINE_BYTES` (a valid line is a handful of bytes), and
    the data read stops once the body reaches ``limit`` — peak allocation is
    the session budget plus one read, never the attacker-chosen chunk size.
    The size token must match the RFC 9110 grammar (issue 20): ``int(x, 16)``
    silently accepts signed/underscored tokens and desyncs the framing.
    """
    buffer = bytearray(initial)
    body = bytearray()
    while True:
        while b"\r\n" not in buffer:
            if len(buffer) > _MAX_CHUNK_LINE_BYTES:
                # A hostile or broken target streaming a size line without
                # CRLF — refuse before the accumulator grows (issue 2).
                raise RaceBurstError("chunk-size line exceeded the reader cap")
            chunk = await reader.read(4096)
            if not chunk:
                return body, False, True
            buffer.extend(chunk)
        line, _sep, rest = bytes(buffer).partition(b"\r\n")
        buffer = bytearray(rest)
        token = line.split(b";", 1)[0].strip()
        if _HEX_TOKEN_RE.fullmatch(token) is None:
            raise RaceBurstError(f"malformed chunk size {token!r}")
        size = int(token, 16)
        if size == 0:
            return body, False, False
        if len(body) + size > limit:
            # The chunk cannot fit the remaining budget: read up to the
            # limit, drop the rest (issue 2) — the declared size is never
            # materialized.
            total_left = limit - len(body)
            while len(buffer) < total_left:
                chunk = await reader.read(min(4096, total_left - len(buffer)))
                if not chunk:
                    body.extend(buffer[:total_left])
                    return body, True, True
                buffer.extend(chunk)
            body.extend(buffer[:total_left])
            return body[:limit], True, False
        while len(buffer) < size + 2:
            chunk = await reader.read(min(4096, size + 2 - len(buffer)))
            if not chunk:
                # EOF mid-chunk: keep the partial data, flag the short body
                # (issue 13).
                body.extend(buffer[:size])
                return body, False, True
            buffer.extend(chunk)
        body.extend(buffer[:size])
        del buffer[: size + 2]
        if len(body) >= limit:
            return body[:limit], True, False


def _set_nodelay(writer: asyncio.StreamWriter) -> None:
    """Disable Nagle on the connection (a delayed released byte breaks the sync)."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


# ---- the LLM-facing tool ----


def make_race_tool(sender: RaceBurstSender) -> dict[str, Callable[..., object]]:
    """Build the ``http_race`` platform tool bound to ``sender`` (arch §6.1).

    Args:
        sender: the session's :class:`RaceBurstSender`.

    Returns:
        ``{"http_race": tool}`` — the function carries the AD-7
        ``swarmy_risk_class = verify`` declaration.
    """

    async def http_race(
        requests: list[RaceRequest],
        technique: Literal["last-byte"] = "last-byte",
        per_request_delay_ms: list[int] | None = None,
        evidence: bool = True,
    ) -> str:
        """Fire a synchronized group of requests and return every outcome.

        The group is delivered with HTTP/1.1 last-byte synchronization: all
        connections are established first, every request is written minus its
        final byte, and the withheld bytes are released together. Use it to
        test race conditions (limit overrun, rate-limit bypass, multi-endpoint
        and single-endpoint collisions) that plain sequential tools cannot
        reach. Redirects are NOT followed: a ``Location`` header is returned
        as data. Every element must target the same scheme and host, and the
        call requires operator approval (verify-class gate).

        Args:
            requests: the group elements (2..30, one scheme+host); each is
                ``{method, url, headers, query, body}``. Operator secrets are
                passed by name (``<masked:secret-name>``) in an element's
                ``headers``/``query``/``body`` fields — the URL field carries
                no references (URL parsing percent-encodes them; a reference
                in ``url`` is rejected). Different elements may carry
                different sessions. A ``user:pass@host`` element URL is
                authenticated like its ``http_get`` baseline (an
                ``Authorization: Basic`` header is synthesized unless the
                element supplies one); the burst speaks identity framing —
                a caller-supplied ``Accept-Encoding``/``Expect`` is not
                forwarded (compressed bodies are never decoded here).
            technique: the delivery technique; ``"last-byte"`` is the only v1
                value (the field reserves the HTTP/2 single-packet seam).
            per_request_delay_ms: optional per-element delay (0..5000 ms)
                before its own release, used to align the windows of
                multi-endpoint flows (e.g. delay the confirmation request).
            evidence: record the raw request/response of every element into
                the session evidence folder (default: yes — keep it on for
                findings).

        Returns:
            JSON object string of the burst record: ``technique``, ``n``,
            ``host``, ``release_jitter_ms`` (max-min of the actual release
            instants — the honesty measure of the burst), ``completion_order``
            (request indices in completion order) and ``requests`` — one
            projected outcome per element (``status``, ``reason``,
            ``headers``, ``body_preview``, ``body_bytes``, ``elapsed_ms``,
            ``release_delay_ms``, ``evidence_id``, ``request_id``, ``error``,
            ``body_truncated``). A blocked or refused group returns guardrail
            feedback text; a malformed group returns argument-error feedback.
        """
        del technique  # the Literal reserves the seam; v1 always last-byte
        try:
            record = await sender.execute(requests, per_request_delay_ms, evidence=evidence)
        except GuardrailBlocked as blocked:
            return blocked.agent_text
        except (BurstRefused, BudgetExhausted) as refused:
            # Limiter refusals are journaled like every other pre-connect
            # deny (issue 7): the operator's audit trail must record why the
            # probing stopped, not only the agent's private context.
            await sender.journal_refusal(refused, requests, per_request_delay_ms)
            return _refusal_feedback(refused)
        except RaceBurstError as error:
            # A typed argument error is plain feedback (issue 44): it is not
            # a guardrail deny and no operator override exists for it — the
            # remedy is "fix the arguments".
            return f"Error: {error}; fix the arguments and retry"
        return record.model_dump_json()

    setattr(http_race, "swarmy_risk_class", RiskClass.VERIFY)  # noqa: B010 - AD-7
    return {"http_race": http_race}


def _refusal_feedback(refused: Exception) -> str:
    """Render a typed burst refusal as agent feedback text (spec §8.5)."""
    rule_id = getattr(refused, "rule_id", f"{INVARIANT_PREFIX}burst-size")
    reason = getattr(refused, "reason", str(refused))
    return feedback_text(
        BlockedFeedback(rule_id=rule_id, layer="invariant", reason=reason)
    )


def register_race_tool(
    registry: ToolRegistry, sender: RaceBurstSender
) -> dict[str, Callable[..., object]]:
    """Register the ``http_race`` platform tool in ``registry`` (arch §6.1).

    Mirrors :func:`~swarmy.tools.http.tools.register_http_tools` for symmetry
    and tests; production wiring registers the session-bound tool through the
    composition step (the loader's deferred batch carries the other platform
    tools).

    Raises:
        ToolRegistryError: on a name collision (fail-fast at session start).
    """
    tools = make_race_tool(sender)
    registry.register_many(
        [
            ToolSpec(name=name, fn=fn, owner=PLATFORM_OWNER, source=BUILTIN_SOURCE)
            for name, fn in sorted(tools.items())
        ]
    )
    return tools


__all__ = [
    "RACE_TOOL_NAME",
    "STABILIZATION_PAUSE_S",
    "RaceBurstError",
    "RaceBurstEvents",
    "RaceBurstSender",
    "make_race_tool",
    "register_race_tool",
]
