"""HTTP request/response models of the platform client (arch §6.2, T2.2.1).

``RequestSpec`` is the single argument shape of :meth:`SwarmyHttpClient.
request` — every network call of the session enters the pipeline through it;
``ResponseRecord`` is what the agent receives back: structured metadata plus
``body_preview``, the *already sanitized* projection of arch §6.8 (the raw
bytes stay in the evidence files, D21).

The field sets are canonical (arch §6.2): the models carry exactly those
fields — nothing speculative (P4). Validation is strict (``extra="forbid"``):
an unknown key in an LLM-authored call is a fail-fast argument error, and a
method outside the six-verb Literal is a Pydantic ``ValidationError`` (the
engine rules deny ``TRACE``/``CONNECT`` anyway — the type system makes them
unrepresentable at the client boundary).
"""

from __future__ import annotations

import re
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

#: The six methods the platform client supports (arch §6.2). The four
#: *named* platform tools are GET/POST/PUT/DELETE (arch §6.1); HEAD and
#: PATCH stay client-reachable (redirect hops rewrite to HEAD/GET, module
#: tools may build specs directly).
HttpMethod = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]

#: Evidence depth of one call (arch §6.2): only the request side, or the
#: full request/response pair. Other evidence kinds are reserved, not
#: produced (D20).
EvidenceDepth = Literal["request", "request_response"]


class HopRecord(BaseModel):
    """Raw traffic exchanged on one manual redirect hop (arch §6.2, Issue #42).

    Byte-for-byte what the client put on the wire and read back on that hop —
    the request as rewritten by the redirect (``_hop_method``) and the
    response received before the next hop. Recorded under
    ``evidence/<request_id>/hop-<n>/`` so the stored evidence of a redirect
    chain covers every exchanged pair; the response body is already capped by
    the session reader (arch §6.4).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: 1-based hop number (``hop-1`` is the first exchange of the call).
    hop: int = Field(ge=1)
    request_head: bytes
    request_body: bytes
    response_head: bytes
    response_body: bytes
    response_truncated: bool = False
    response_dropped_bytes: int | None = None


class RequestSpec(BaseModel):
    """One outbound HTTP call of the platform client (arch §6.2).

    Secrets are passed **by name** from ``secrets.yaml`` through the session
    wiring — a raw credential must never be typed into tool arguments (arch
    §12.3). The spec itself carries no size field: the *client* denies a
    request body beyond the session ``max_body_bytes`` before the first hop
    (arch invariant 7, Issue #31), and the response side is capped by the
    client's reader at the same threshold.
    """

    model_config = ConfigDict(extra="forbid")

    method: HttpMethod
    url: HttpUrl
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    evidence: bool = True
    evidence_depth: EvidenceDepth = "request_response"


class ResponseRecord(BaseModel):
    """Result of one platform call, as returned to the agent (arch §6.2).

    ``body_preview`` is the sanitized projection (§6.8: byte budget, secret
    masking, untrusted markers, control-char normalization); the complete
    raw traffic lives in the evidence files linked via ``evidence_id``.
    ``request_id`` is the correlation id for ``memory_save_finding`` and the
    journal trail of the call.
    """

    model_config = ConfigDict(extra="forbid")

    status: int
    reason: str
    headers: dict[str, str]
    body_preview: str
    body_bytes: int
    elapsed_ms: int
    redirects: list[str]
    evidence_id: int | None = None
    request_id: str


#: Synchronized-burst delivery techniques of ``http_race`` (arch §6.2, AD-15).
#: v1 ships ``last-byte`` only; the Literal is the reserved seam for the HTTP/2
#: single-packet technique of a later version (RC-1).
RaceTechnique = Literal["last-byte"]

#: Wire-unsafe header content (issue 1 of the race review): CR/LF/NUL in a
#: name or value is request smuggling on the raw-socket burst path (h11
#: rejects the same fail-closed on the client path), and a name outside the
#: RFC 9110 token set cannot be serialized safely.
_HEADER_FORBIDDEN_CHARS: Final[frozenset[str]] = frozenset("\r\n\0")
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

#: A ``<masked:secret-name>`` reference (or its URL-percent-encoded form) in
#: an element URL: L0 URL normalization percent-encodes the reference before
#: any substitution seam can see it, so the channel is refused fail-fast
#: with a message naming the working channels (issue 16).
_URL_REFERENCE_RE: Final[re.Pattern[str]] = re.compile(r"(?i)(<masked:|%3cmasked:)")


class RaceRequest(BaseModel):
    """One element of an ``http_race`` group (arch §6.2 burst contour).

    Mirrors :class:`RequestSpec` minus the per-call ``evidence`` switches:
    evidence of every group element is recorded together (RC-14). Secrets
    are passed **by name** (``<masked:secret-name>`` references) exactly as
    on the ordinary HTTP tools — the substitution wrapper resolves them per
    element in the ``headers``/``query``/``body`` fields, so a multi-session
    group can carry different sessions. The ``url`` field carries no
    references: URL parsing percent-encodes them before the substitution
    seam runs, so a reference there is rejected fail-fast (a dangling
    reference must never leak to the target as a placeholder).

    Headers are wire-validated at the model boundary: CR/LF/NUL and
    non-token names are argument errors, visible in the LLM-facing schema
    errors (the raw-socket path has no h11 to reject them).
    """

    model_config = ConfigDict(extra="forbid")

    method: HttpMethod
    url: HttpUrl
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, str] = Field(default_factory=dict)
    body: str | None = None

    @field_validator("headers")
    @classmethod
    def _headers_wire_safe(
        cls, value: dict[str, str]
    ) -> dict[str, str]:
        """Reject header names/values the raw wire path cannot serialize."""
        for name, header_value in value.items():
            carries_control = any(
                char in name or char in header_value for char in _HEADER_FORBIDDEN_CHARS
            )
            if carries_control or _HEADER_NAME_RE.fullmatch(name) is None:
                raise ValueError(
                    f"header {name!r} is not wire-safe (CR/LF/NUL or a non-token "
                    "name) — the burst path serializes headers onto a raw socket"
                )
        return value

    @field_validator("url")
    @classmethod
    def _url_carries_no_reference(cls, value: HttpUrl) -> HttpUrl:
        """Reject ``<masked:...>`` references in the element URL."""
        if _URL_REFERENCE_RE.search(str(value)) is not None:
            raise ValueError(
                "a race element url must not carry a <masked:secret-name> "
                "reference (URL parsing percent-encodes it before the "
                "substitution seam); pass the secret by name through the "
                "element's headers, query or body fields"
            )
        return value


class RaceOutcomeRecord(BaseModel):
    """Per-request outcome inside a :class:`RaceBurstRecord` (arch §6.2).

    Mirrors :class:`ResponseRecord` minus redirects: a burst never follows
    a redirect (a ``Location`` header is data returned to the agent, RC-8).
    ``status`` is ``None`` only for a transport failure after the release;
    ``error`` then carries the structured reason (and also carries the
    short-body reason when the peer closed mid-body — a race symptom, not a
    healthy response). ``body_bytes`` is the number of bytes actually
    received, never a declared length the peer failed to deliver.
    ``body_truncated`` marks a preview cut at the session body limit (or an
    incomplete body) so a diff step can tell a cut from a genuine divergence.
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str
    status: int | None  # None on transport failure (error carries the reason)
    reason: str
    headers: dict[str, str]  # collapsed, repeated names comma-joined
    body_preview: str  # projected (§6.8) — raw bytes stay in evidence
    body_bytes: int  # bytes actually received (a declared length may exceed it)
    elapsed_ms: int  # release-barrier t0 → response complete
    release_delay_ms: int  # the configured per-request delay
    evidence_id: int | None = None
    error: str | None = None
    body_truncated: bool = False


class RaceBurstRecord(BaseModel):
    """The ``http_race`` tool result: per-request outcomes + group statistics.

    ``release_jitter_ms`` is the max-min of the actual last-byte write
    instants (the honest measure of how synchronized the burst was, RC-9);
    ``completion_order`` lists the request indices in response-completion
    order — a strictly sequential completion is the session-locking clue
    the module's diff tool interprets.
    """

    model_config = ConfigDict(extra="forbid")

    technique: RaceTechnique
    n: int
    host: str
    release_jitter_ms: int
    completion_order: list[int]
    requests: list[RaceOutcomeRecord]


__all__ = [
    "EvidenceDepth",
    "HopRecord",
    "HttpMethod",
    "RaceBurstRecord",
    "RaceOutcomeRecord",
    "RaceRequest",
    "RaceTechnique",
    "RequestSpec",
    "ResponseRecord",
]
