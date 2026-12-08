"""``RequestSpec``/``ResponseRecord`` conformance tests (arch §6.2, T2.2.1).

The field sets and defaults are canonical (roadmap AC: "модели
соответствуют arch §6.2"); an out-of-Literal method is a Pydantic
``ValidationError`` — the client boundary makes ``TRACE``/``CONNECT``
unrepresentable before any rule evaluation.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from swarmy.tools.http.models import HopRecord, RequestSpec, ResponseRecord

_SPEC_FIELDS = {"method", "url", "headers", "query", "body", "evidence", "evidence_depth"}
_RECORD_FIELDS = {
    "status",
    "reason",
    "headers",
    "body_preview",
    "body_bytes",
    "elapsed_ms",
    "redirects",
    "evidence_id",
    "request_id",
}


def test_request_spec_fields_match_arch_6_2() -> None:
    """The spec carries exactly the §6.2 fields with the §6.2 defaults."""
    assert set(RequestSpec.model_fields) == _SPEC_FIELDS
    spec = RequestSpec(method="GET", url="http://app.example.com/")
    assert spec.headers == {}
    assert spec.query == {}
    assert spec.body is None
    assert spec.evidence is True
    assert spec.evidence_depth == "request_response"


def test_response_record_fields_match_arch_6_2() -> None:
    """The record carries exactly the §6.2 fields; only evidence_id defaults."""
    assert set(ResponseRecord.model_fields) == _RECORD_FIELDS
    record = ResponseRecord(
        status=200,
        reason="OK",
        headers={"content-type": "text/plain"},
        body_preview="projected",
        body_bytes=9,
        elapsed_ms=12,
        redirects=["http://app.example.com/step2"],
        request_id="corr-1",
    )
    assert record.evidence_id is None
    assert record.headers == {"content-type": "text/plain"}
    assert record.redirects == ["http://app.example.com/step2"]


def test_invalid_method_is_validation_error() -> None:
    """A method outside the six-verb Literal is rejected by the model."""
    with pytest.raises(ValidationError) as excinfo:
        RequestSpec(method="TRACE", url="http://app.example.com/")
    assert "method" in str(excinfo.value)
    with pytest.raises(ValidationError):
        RequestSpec(method="CONNECT", url="http://app.example.com/")
    with pytest.raises(ValidationError):
        RequestSpec(method="BREW", url="http://app.example.com/")


def test_all_six_literal_methods_validate() -> None:
    """GET/HEAD/POST/PUT/PATCH/DELETE are all constructible."""
    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
        spec = RequestSpec(method=method, url="http://app.example.com/")
        assert spec.method == method


def test_invalid_url_is_validation_error() -> None:
    """A relative or garbage URL cannot enter the pipeline."""
    with pytest.raises(ValidationError):
        RequestSpec(method="GET", url="not-a-url")
    with pytest.raises(ValidationError):
        RequestSpec(method="GET", url="/relative/path")


def test_unknown_field_is_rejected() -> None:
    """Strict models: an unknown key is an argument error, not silent data."""
    with pytest.raises(ValidationError):
        RequestSpec.model_validate(
            {"method": "GET", "url": "http://app.example.com/", "timeout": 99}
        )


def test_invalid_evidence_depth_is_validation_error() -> None:
    """The depth Literal has exactly the D20-produced values."""
    with pytest.raises(ValidationError):
        RequestSpec(
            method="GET",
            url="http://app.example.com/",
            evidence_depth="har",  # type: ignore[arg-type]
        )


def test_hop_record_carries_raw_hop_traffic() -> None:
    """Issue #42: a hop record holds the raw exchanged pair (frozen, 1-based)."""
    hop = HopRecord(
        hop=1,
        request_head=b"GET /step2 HTTP/1.1\r\n",
        request_body=b"",
        response_head=b"HTTP/1.1 302 Found\r\n",
        response_body=b"",
    )
    assert hop.hop == 1
    assert hop.response_truncated is False
    assert hop.response_dropped_bytes is None
    with pytest.raises(ValidationError):
        HopRecord(
            hop=0,  # hop numbers are 1-based
            request_head=b"",
            request_body=b"",
            response_head=b"",
            response_body=b"",
        )
    with pytest.raises(ValidationError):
        hop.hop = 2  # frozen: raw traffic is immutable


def test_race_request_and_record_validation() -> None:
    """Race models are strict: unknown keys fail, group bounds are the engine's."""
    from swarmy.tools.http.models import RaceBurstRecord, RaceOutcomeRecord, RaceRequest

    request = RaceRequest(method="POST", url="http://app.example.com/coupon", body="code=1")
    assert request.method == "POST"
    assert request.headers == {}
    with pytest.raises(ValidationError):
        RaceRequest(method="GET", url="http://app.example.com/", body=None, unknown=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        RaceRequest(method="TRACE", url="http://app.example.com/")  # type: ignore[arg-type]

    outcome = RaceOutcomeRecord(
        request_id="r1",
        status=None,
        reason="",
        headers={},
        body_preview="",
        body_bytes=0,
        elapsed_ms=3,
        release_delay_ms=0,
        error="transport failure",
    )
    assert outcome.evidence_id is None
    record = RaceBurstRecord(
        technique="last-byte",
        n=1,
        host="app.example.com",
        release_jitter_ms=0,
        completion_order=[0],
        requests=[outcome],
    )
    assert record.requests[0].status is None
    with pytest.raises(ValidationError):
        RaceBurstRecord(
            technique="single-packet",  # not a v1 technique (RC-1 seam)
            n=1,
            host="h",
            release_jitter_ms=0,
            completion_order=[0],
            requests=[outcome],
        )


def test_race_request_rejects_wire_unsafe_headers() -> None:
    """Issue 1: CR/LF/NUL and non-token names are argument errors at the model.

    The raw-socket burst path has no h11 to reject them fail-closed, so the
    model boundary makes the smuggling vector unrepresentable — visible in
    the LLM-facing schema errors, before any connection opens.
    """
    from swarmy.tools.http.models import RaceRequest

    with pytest.raises(ValidationError, match="wire-safe"):
        RaceRequest(
            method="GET",
            url="http://app.example.com/",
            headers={"x-probe": "v\r\nX-Smuggled: 1"},
        )
    with pytest.raises(ValidationError, match="wire-safe"):
        RaceRequest(
            method="GET",
            url="http://app.example.com/",
            headers={"bad name:": "v"},  # spaces/colon are not token chars
        )
    with pytest.raises(ValidationError, match="wire-safe"):
        RaceRequest(
            method="GET",
            url="http://app.example.com/",
            headers={"x-nul": "v\x00"},
        )


def test_race_request_rejects_masked_reference_in_url() -> None:
    """Issue 16: the URL channel carries no secret references (fail-fast).

    URL parsing percent-encodes a ``<masked:secret-name>`` reference before
    the substitution seam can see it, so one is rejected at the model
    boundary with a message naming the working channels — a dangling
    reference must never leak to the target as a placeholder.
    """
    from swarmy.tools.http.models import RaceRequest

    with pytest.raises(ValidationError, match="masked:secret-name"):
        RaceRequest(method="GET", url="http://app.example.com/reset?token=<masked:reset_token>")
    # the percent-encoded form (what URL normalization produces) is caught too
    with pytest.raises(ValidationError, match="masked:secret-name"):
        RaceRequest(method="GET", url="http://app.example.com/reset?token=%3cmasked:reset_token%3e")
    # references keep working in the fields the substitution seam resolves
    request = RaceRequest(
        method="GET",
        url="http://app.example.com/reset",
        headers={"authorization": "Bearer <masked:reset_token>"},
        query={"token": "<masked:reset_token>"},
        body="token=<masked:reset_token>",
    )
    assert request.headers["authorization"].endswith("<masked:reset_token>")
