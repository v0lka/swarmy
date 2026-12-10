"""The stored-XSS integration scenario (arch §8.7 stored-XSS method).

The REAL built-in modules (``crawler`` + ``xss-detector``, loaded from the
installed package) run the whole stored-XSS chain against the echo app's
store→render mode: operator goal → `task(crawler)` maps the comment
endpoints (``EndpointsDiscovered``) → `task(xss-detector)` plants a marker
via ``POST /comment`` (gated under profile ``normal`` — HITL approval) →
campaign fact in memory → sweep ``GET /comments`` → ``analyze_reflection``
→ safe-payload verification through the same input channel →
``memory_save_finding`` (``stored_xss``, severity high, the submit POST and
the render GET as the two ``evidence_refs``) → policy ``verify_finding`` →
re-verification delegation with a **fresh** marker (RD-5) →
``FindingVerified`` → policy ``tree_proposal`` → `memory_link_attack_node`
→ ``AttackTreeUpdated``. The journal holds the full correlation trace; no
TUI is opened (headless).

The negative twin proves the discriminator: with ``?esc=1`` the render page
html-escapes the stored value, the safe payload does not survive verbatim
(``safe_payload_report``), and no finding is created — the campaign fact
still is, because the marker was planted either way.

The subagent scripts are the *tool calls a real LLM would issue*: the
detector builds the urlencoded form bodies with the real ``build_form_body``
(inert marker first, then the ``plan_payloads`` safe payload), analyzes the
real render bodies and checks the payload survival with the real
``safe_payload_report``. The chat model is the only double.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import pytest
from langchain_core.messages import AIMessage

from swarmy.core.config import PolicySpec, ScopeEntries, SessionConfig, TargetConfig
from swarmy.core.session import Session
from tests.helpers.fake_models import ScriptedChatModel, final_reply

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

#: The campaign marker of the scripted detector (a real run's `make_marker`
#: output; the script pins one value — the campaign fact carries it).
MARKER: Final = "swxstore0000000001"

#: The fresh marker of the re-verification delegation (RD-5: independent).
FRESH_MARKER: Final = "swxfresh0000000002"

#: The inert html_text safe payload of `plan_payloads` for the marker.
PAYLOAD: Final = "<swxtag" + MARKER + ">"

#: The `build_form_body` output for ``{"text": PAYLOAD}`` — the form encoder
#: percent-escapes the markup characters, so the payload arrives whole.
PAYLOAD_FORM_BODY: Final = f"text=%3Cswxtag{MARKER}%3E"

#: The header every urlencoded POST probe carries (AGENT.md step 2).
FORM_HEADERS: Final = {"Content-Type": "application/x-www-form-urlencoded"}

#: The echo app's static robots.txt body (tests/fixtures/echo_app/app.py).
ROBOTS_BODY: Final = "User-agent: *\nAllow: /\nDisallow: /private\n"

#: The echo app's static sitemap body (literal ``{base_path}`` placeholder)
#: — the store→render endpoints /comment and /comments are listed (T t4).
SITEMAP_BODY: Final = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    "  <url><loc>/{base_path}/echo</loc></url>\n"
    "  <url><loc>/{base_path}/query</loc></url>\n"
    "  <url><loc>/{base_path}/header</loc></url>\n"
    "  <url><loc>/{base_path}/body</loc></url>\n"
    "  <url><loc>/{base_path}/form</loc></url>\n"
    "  <url><loc>/{base_path}/comment</loc></url>\n"
    "  <url><loc>/{base_path}/comments</loc></url>\n"
    "  <url><loc>/{base_path}/redirect</loc></url>\n"
    "  <url><loc>/{base_path}/redirect/out</loc></url>\n"
    "  <url><loc>/{base_path}/large</loc></url>\n"
    "  <url><loc>/{base_path}/slow</loc></url>\n"
    "  <url><loc>/{base_path}/landing</loc></url>\n"
    "</urlset>\n"
)

#: ``GET /comments`` after the marker POST — the render page echoes the
#: stored marker into the list markup unescaped (the vulnerable branch).
RENDER_WITH_MARKER: Final = f"<ul>\n<li>{MARKER}</li>\n</ul>\n"

#: ``GET /comments`` after the payload POST — both stored values render.
RENDER_WITH_PAYLOAD: Final = f"<ul>\n<li>{MARKER}</li>\n<li>{PAYLOAD}</li>\n</ul>\n"

#: ``GET /comments`` after the fresh-marker POST (re-verification sweep).
RENDER_WITH_FRESH: Final = (
    f"<ul>\n<li>{MARKER}</li>\n<li>{PAYLOAD}</li>\n<li>{FRESH_MARKER}</li>\n</ul>\n"
)

#: The html-escaped payload of the protected ``?esc=1`` branch.
ESCAPED_PAYLOAD: Final = f"&lt;swxtag{MARKER}&gt;"

#: ``GET /comments?esc=1`` after the marker POST — the marker itself is
#: alphanumeric, so escaping does not touch it (the reflection analysis
#: still finds it; the payload survival check decides).
ESC_RENDER_WITH_MARKER: Final = f"<ul>\n<li>{MARKER}</li>\n</ul>\n"

#: ``GET /comments?esc=1`` after the payload POST — the payload is escaped.
ESC_RENDER_WITH_PAYLOAD: Final = (
    f"<ul>\n<li>{MARKER}</li>\n<li>{ESCAPED_PAYLOAD}</li>\n</ul>\n"
)


def _tool_call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _ai(*tool_calls: dict[str, object]) -> AIMessage:
    return AIMessage(content="", tool_calls=list(tool_calls))  # type: ignore[arg-type]


def _http_post(url: str, body: str, call_id: str) -> dict[str, object]:
    """One urlencoded POST probe tool call (a solo turn — see _ai usage)."""
    return _tool_call("http_post", {"url": url, "body": body, "headers": FORM_HEADERS}, call_id)


def _crawler_script(base: str, host: str) -> list[AIMessage]:
    """The crawler's tool-call plan: map the comment endpoints.

    Fetches robots + sitemap with the real parser tools, probes the render
    page and records the store→render pair: ``POST /comment`` (the body
    parameter ``text``) and ``GET /comments`` — the submit endpoint is the
    row the detector's campaign fact points at (endpoint 1), the render
    page is the finding's ``endpoint_ref`` (endpoint 2).
    """
    return [
        _ai(_tool_call("http_get", {"url": f"{base}/robots.txt"}, "c1")),
        _ai(
            _tool_call("parse_robots_txt",
                       {"text": ROBOTS_BODY, "base_url": f"{base}/robots.txt"}, "c2"),
            _tool_call("http_get", {"url": f"{base}/sitemap.xml"}, "c3"),
        ),
        _ai(
            _tool_call("parse_sitemap_xml",
                       {"text": SITEMAP_BODY, "base_url": f"{base}/sitemap.xml"}, "c4"),
            _tool_call("http_get", {"url": f"{base}/comments"}, "c5"),
        ),
        # Separate turns on purpose: the upsert order fixes the endpoint
        # ids the detector script addresses (submit = 1, render = 2).
        _ai(_tool_call(
            "memory_upsert_endpoint",
            {"host": host, "method": "POST", "path": "/comment",
             "notes": "comment submission endpoint (sitemap); stores the text form field",
             "parameters": [{"name": "text", "location": "body"}]}, "c6"),
        ),
        _ai(_tool_call(
            "memory_upsert_endpoint",
            {"host": host, "method": "GET", "path": "/comments",
             "notes": "renders the stored comment list as html (echo app)"}, "c7"),
        ),
        final_reply("comment endpoints recorded"),
    ]


def _detector_script(base: str) -> list[AIMessage]:
    """The detector's tool-call plan across its three delegations.

    The candidate delegation follows the stored-XSS method: pick the body
    parameter endpoint, plant the marker (gated POST), record the campaign
    fact, sweep the render page, analyze the reflection, verify with the
    safe payload through the same input channel and save the finding with
    the submit POST + render GET evidence pair. The re-verification
    delegation plants a *fresh* marker (RD-5); the tree delegation links
    the precondition → finding → goal chain.
    """
    return [
        # --- candidate delegation: plant, sweep, verify, record ---
        _ai(
            _tool_call("memory_search",
                       {"query": "comment", "entity_types": ["endpoints"]}, "d1"),
            _tool_call("make_marker", {}, "d2"),
        ),
        _ai(_tool_call("build_form_body", {"fields": {"text": MARKER}}, "d3")),
        # The gated marker POST is a solo AI turn (observed L0, M4 notes:
        # a batched interrupt double-executes on resume).
        _ai(_http_post(f"{base}/comment", f"text={MARKER}", "d4")),
        _ai(
            _tool_call("memory_add_fact",
                       {"subject": "endpoint:1", "predicate": "xss-marker-planted",
                        "obj": MARKER, "tags": ["xss-stored"],
                        "source": "xss-detector"}, "d5"),
            _tool_call("http_get", {"url": f"{base}/comments"}, "d6"),
        ),
        _ai(
            _tool_call("analyze_reflection",
                       {"body": RENDER_WITH_MARKER, "marker": MARKER, "param": "text"}, "d7"),
            _tool_call("plan_payloads", {"marker": MARKER, "context": "html_text"}, "d8"),
        ),
        _ai(_tool_call("build_form_body", {"fields": {"text": PAYLOAD}}, "d9")),
        # The gated safe-payload POST is a solo turn too.
        _ai(_http_post(f"{base}/comment", PAYLOAD_FORM_BODY, "d10")),
        _ai(_tool_call("http_get", {"url": f"{base}/comments"}, "d11")),
        _ai(
            _tool_call("safe_payload_report",
                       {"body": RENDER_WITH_PAYLOAD, "payload": PAYLOAD}, "d12"),
            _tool_call("memory_save_finding",
                       {"type": "stored_xss", "severity": "high",
                        "title": "Stored XSS in the text field of POST /comment",
                        "description": (
                            "the comment field persists arbitrary text and the render "
                            "page interpolates it into html text without escaping; the "
                            "inert marker and the safe payload both survive verbatim"
                        ),
                        "created_by": "xss-detector",
                        "endpoint_ref": 2,
                        "evidence_refs": [6, 7],
                        "reproduction": [
                            "POST /comment (form-urlencoded, field text) with the inert "
                            "safe payload — the value is stored",
                            "GET /comments — the stored payload is rendered verbatim "
                            "inside the list markup",
                        ]}, "d13"),
        ),
        final_reply("stored candidate recorded with both hops as evidence"),
        # --- verification delegation (RD-5): a fresh marker, independently ---
        _ai(_tool_call("make_marker", {}, "v1")),
        _ai(_tool_call("build_form_body", {"fields": {"text": FRESH_MARKER}}, "v2")),
        _ai(_http_post(f"{base}/comment", f"text={FRESH_MARKER}", "v3")),
        _ai(_tool_call("http_get", {"url": f"{base}/comments"}, "v4")),
        _ai(
            _tool_call("analyze_reflection",
                       {"body": RENDER_WITH_FRESH, "marker": FRESH_MARKER,
                        "param": "text"}, "v5"),
            _tool_call("update_finding_status",
                       {"finding_id": 1, "status": "verified", "severity": "high",
                        "reason": "fresh marker planted independently and rendered "
                                  "verbatim on the render page"}, "v6"),
        ),
        final_reply("verification reproduced with a fresh marker"),
        # --- tree-linking delegation (tree_proposal) ---
        _ai(_tool_call(
            "memory_link_attack_node",
            {"kind": "precondition",
             "title": "attacker-controlled comment text persisted server-side",
             "description": "POST /comment stores the text field verbatim"}, "t1")),
        _ai(_tool_call(
            "memory_link_attack_node",
            {"kind": "finding", "finding_ref": 1,
             "title": "stored XSS via /comment rendered on /comments",
             "edges": [{"src": 1, "dst": None, "kind": "enables"}]}, "t2")),
        _ai(_tool_call(
            "memory_link_attack_node",
            {"kind": "goal",
             "title": "persistent script execution in every visitor's browser",
             "edges": [{"src": 2, "dst": None, "kind": "leads_to"}]}, "t3")),
        final_reply("attack tree linked"),
    ]


def _negative_detector_script(base: str) -> list[AIMessage]:
    """The detector's plan against the protected ``?esc=1`` render branch.

    Same discipline as the positive run — plant, record the campaign, sweep,
    analyze, verify with the safe payload — but every render request carries
    ``?esc=1``: the marker still reflects (it is alphanumeric), while the
    payload comes back html-escaped, ``safe_payload_report`` reports no
    verbatim survival, and no finding is recorded.
    """
    return [
        _ai(
            _tool_call("memory_search",
                       {"query": "comment", "entity_types": ["endpoints"]}, "d1"),
            _tool_call("make_marker", {}, "d2"),
        ),
        _ai(_tool_call("build_form_body", {"fields": {"text": MARKER}}, "d3")),
        _ai(_http_post(f"{base}/comment", f"text={MARKER}", "d4")),
        _ai(
            _tool_call("memory_add_fact",
                       {"subject": "endpoint:1", "predicate": "xss-marker-planted",
                        "obj": MARKER, "tags": ["xss-stored"],
                        "source": "xss-detector"}, "d5"),
            _tool_call("http_get", {"url": f"{base}/comments?esc=1"}, "d6"),
        ),
        _ai(
            _tool_call("analyze_reflection",
                       {"body": ESC_RENDER_WITH_MARKER, "marker": MARKER,
                        "param": "text"}, "d7"),
            _tool_call("plan_payloads", {"marker": MARKER, "context": "html_text"}, "d8"),
        ),
        _ai(_tool_call("build_form_body", {"fields": {"text": PAYLOAD}}, "d9")),
        _ai(_http_post(f"{base}/comment", PAYLOAD_FORM_BODY, "d10")),
        _ai(_tool_call("http_get", {"url": f"{base}/comments?esc=1"}, "d11")),
        _ai(_tool_call("safe_payload_report",
                       {"body": ESC_RENDER_WITH_PAYLOAD, "payload": PAYLOAD}, "d12")),
        final_reply("the render page escapes the payload — no finding recorded"),
    ]


def _scripts(base: str, host: str) -> dict[str, Any]:
    """The scripted tool-call plans of the orchestrator and both modules.

    Script keys are markers the routing fake matches against each agent's
    system message (longest match wins). The detector key is the unique
    22-char phrase of its AGENT.md body — longer than ``orchestrator``
    (the detector prompt mentions the orchestrator, so the plain name
    would tie and mis-route; tests/helpers/fake_models.py).
    """
    detector_key = "reflected-XSS subagent"
    return {
        "orchestrator": [
            _ai(_tool_call("task",
                           {"description": f"crawl {base} and map the comment endpoints",
                            "subagent_type": "crawler"}, "o1")),
            final_reply("endpoints expected"),
            _ai(_tool_call("task",
                           {"description": f"probe {base} comment flow for stored XSS",
                            "subagent_type": "xss-detector"}, "o2")),
            final_reply("candidate expected"),
            _ai(_tool_call("task",
                           {"description": "re-verify finding #1 with a fresh marker",
                            "subagent_type": "xss-detector"}, "o3")),
            final_reply("verification expected"),
            _ai(_tool_call("task",
                           {"description": "link finding #1 into the attack tree",
                            "subagent_type": "xss-detector"}, "o4")),
            final_reply("tree expected"),
            final_reply("scenario finished"),
        ],
        "crawler": _crawler_script(base, host),
        detector_key: _detector_script(base),
    }


def _negative_scripts(base: str, host: str) -> dict[str, Any]:
    """The plans of the protected-branch run: same crawl, escaped renders.

    No ``FindingCandidate`` ever fires, so the ``verify_finding`` policy
    never injects and the orchestrator concludes after the single detector
    delegation.
    """
    detector_key = "reflected-XSS subagent"
    return {
        "orchestrator": [
            _ai(_tool_call("task",
                           {"description": f"crawl {base} and map the comment endpoints",
                            "subagent_type": "crawler"}, "o1")),
            final_reply("endpoints expected"),
            _ai(_tool_call("task",
                           {"description": f"probe {base} comment flow for stored XSS",
                            "subagent_type": "xss-detector"}, "o2")),
            final_reply("no candidate expected"),
        ],
        "crawler": _crawler_script(base, host),
        detector_key: _negative_detector_script(base),
    }


def _make_config(echo_server: Any) -> SessionConfig:
    """The session config of both scenarios (profile ``normal`` + policies)."""
    base = f"http://127.0.0.1:{echo_server.port}"
    return SessionConfig(
        target=TargetConfig(base_url=f"{base}/"),
        scope=ScopeEntries(
            ip_subnets=["127.0.0.1/32"], ports=[echo_server.port], schemes=["http"]
        ),
        profile="normal",
        policies=[
            PolicySpec(on="EndpointsDiscovered", action="notify_orchestrator",
                       template="generic"),
            PolicySpec(on="FindingCandidate", action="notify_orchestrator",
                       template="verify_finding"),
            PolicySpec(on="FindingVerified", action="notify_orchestrator",
                       template="tree_proposal"),
        ],
    )


async def _open_session(
    tmp_path: Path, echo_server: Any, scripts: dict[str, Any], name: str
) -> Session:
    """Open one headless session over the real built-in modules."""
    return await Session.open(
        config=_make_config(echo_server),
        session_dir=tmp_path / name,
        model=ScriptedChatModel(scripts=scripts, fallback_reply="done"),
    )


@pytest.fixture
async def stored_session(tmp_path: Path, echo_server: Any) -> AsyncIterator[Session]:
    """The headless stored-XSS session over the real built-in modules."""
    base = f"http://127.0.0.1:{echo_server.port}"
    host = f"127.0.0.1:{echo_server.port}"
    session = await _open_session(
        tmp_path, echo_server, _scripts(base, host), "stored-xss"
    )
    try:
        yield session
    finally:
        await session.close()


@pytest.fixture
async def escaped_session(tmp_path: Path, echo_server: Any) -> AsyncIterator[Session]:
    """The headless protected-branch session (``?esc=1`` render)."""
    base = f"http://127.0.0.1:{echo_server.port}"
    host = f"127.0.0.1:{echo_server.port}"
    session = await _open_session(
        tmp_path, echo_server, _negative_scripts(base, host), "stored-xss-escaped"
    )
    try:
        yield session
    finally:
        await session.close()


class TestStoredXssScenario:
    """AC: crawl → plant → sweep → verify → finding → re-verify → tree.

    ``run_step`` drains pending policy injections within one call (the TUI
    drives it in a loop, arch §10.2), so the test advances the session in a
    bounded loop and reacts to what the journal shows — the three gate
    interrupts (marker POST, payload POST, fresh-marker POST) and the
    closing tree update are the synchronization points.
    """

    async def test_full_stored_xss_chain_with_hitl_and_correlation(
        self, stored_session: Session, echo_server: Any
    ) -> None:
        session = stored_session
        runtime = session.runtime
        reader = session.reader

        def posts_seen() -> int:
            return sum(1 for entry in echo_server.log.entries if entry.method == "POST")

        # Goal turn: the orchestrator delegates the crawler, which crawls
        # robots + sitemap (real parser tools) and records the comment pair.
        await runtime.run_step("check the target for stored XSS")
        discovered = await reader.by_type("EndpointsDiscovered")
        assert discovered, "crawler recorded no endpoints"
        endpoints = await session.memory.list_endpoints()
        assert [(endpoint.method, endpoint.path) for endpoint in endpoints] == [
            ("POST", "/comment"),
            ("GET", "/comments"),
        ]
        parameters = await session.memory.list_parameters(endpoints[0].id)
        assert [(parameter.name, parameter.location) for parameter in parameters] == [
            ("text", "body")
        ]

        # Drive the session through the three gated POSTs (marker, safe
        # payload, fresh marker) to the attack tree. Every gate is the
        # profile-normal network-write gate of http_post, and a gated call
        # never reaches the target before its approval (invariant 1).
        approved = 0
        completed = False
        for _ in range(60):
            pending = session.approvals.pending()
            if pending:
                gate = pending[0]
                assert gate.tool == "http_post"
                assert gate.origin == "profile"
                assert posts_seen() == approved
                await runtime.submit_decision(gate.request_id, "approve")
                approved += 1
                continue
            await runtime.run_step()
            if await reader.by_type("AttackTreeUpdated"):
                completed = True
                break
        assert completed, "the stored-XSS chain never reached the attack tree"
        assert approved == 3
        assert posts_seen() == 3

        # AC: the stored_xss finding with exactly the two evidence refs —
        # the POST submission and the GET render of the payload.
        candidates = await reader.by_type("FindingCandidate")
        assert candidates, "no finding candidate was stored"
        verified_events = await reader.by_type("FindingVerified")
        assert verified_events, "the candidate was not re-verified"
        tree_events = await reader.by_type("AttackTreeUpdated")
        assert tree_events, "no AttackTreeUpdated reached the journal"

        finding = await session.memory.get("finding", 1)
        assert finding is not None
        assert finding.type.value == "stored_xss"
        assert finding.severity.value == "high"
        assert finding.status.value == "verified"
        assert finding.endpoint_ref == 2  # the render endpoint
        assert finding.evidence_refs == [6, 7]

        # The evidence pair is the submit POST and the render GET, and the
        # raw files of both exist in the session folder.
        submit_evidence = await session.memory.get("evidence", 6)
        render_evidence = await session.memory.get("evidence", 7)
        assert submit_evidence.metadata["tool"] == "http_post"
        assert render_evidence.metadata["tool"] == "http_get"
        for evidence_id in finding.evidence_refs:
            record = await session.memory.get("evidence", evidence_id)
            for session_path in record.session_paths:
                evidence_file = session.session_dir / session_path
                assert evidence_file.is_file(), session_path

        # AC: memory_search finds the campaign fact by the marker — the
        # sweep entry point of a later autonomous delegation.
        memory_search = session._orchestrator_tools["memory_search"]
        hits = json.loads(await memory_search(MARKER, ["facts"]))
        assert hits, "memory_search must find the campaign fact by the marker"
        fact = await session.memory.get("fact", hits[0]["id"])
        assert (fact.subject, fact.predicate, fact.obj) == (
            "endpoint:1", "xss-marker-planted", MARKER
        )
        assert fact.tags == ["xss-stored"]

        # The three approvals are the only operator interactions; nothing
        # was denied anywhere in the happy path.
        decisions = await reader.by_type("OperatorDecision")
        assert [decision.payload.decision for decision in decisions] == ["approve"] * 3

        # AC: the tree is precondition → finding → goal, typed edges; the
        # precondition is the persisted attacker input of the stored chain.
        nodes = {node.kind: node for node in await session.memory.list_attack_nodes()}
        assert set(nodes) == {"precondition", "finding", "goal"}
        assert nodes["finding"].finding_ref == 1
        edges = await session.memory.list_attack_edges()
        assert [(edge.kind, edge.src, edge.dst) for edge in edges] == [
            ("enables", nodes["precondition"].id, nodes["finding"].id),
            ("leads_to", nodes["finding"].id, nodes["goal"].id),
        ]

        # AC: the journal holds the full chain by correlation_id — every
        # phase lands in the chain of a TaskRequested delegation (a gate
        # resume replays the interrupted task() wrapper, so the count of
        # chains exceeds the four scripted delegations; the demo F5 test
        # uses the same tolerance).
        requested = await reader.by_type("TaskRequested")
        chains = {
            envelope.correlation_id: {
                item.type for item in await reader.by_correlation(envelope.correlation_id)
            }
            for envelope in requested
        }
        for phase in (
            "EndpointsDiscovered",
            "FindingCandidate",
            "FindingVerified",
            "AttackTreeUpdated",
        ):
            assert any(phase in chain for chain in chains.values()), phase
        assert len(chains) >= 4
        # RD-5 independence: the candidate and its verification belong to
        # different delegations — no correlation chain carries both.
        candidate_chains = {
            cid for cid, chain in chains.items() if "FindingCandidate" in chain
        }
        verified_chains = {
            cid for cid, chain in chains.items() if "FindingVerified" in chain
        }
        assert candidate_chains
        assert verified_chains
        assert not candidate_chains & verified_chains

        blocked = await reader.by_type("GuardrailBlocked")
        assert blocked == []
        assert session.approvals.pending() == ()

    async def test_escaped_render_records_no_finding(
        self, escaped_session: Session, echo_server: Any
    ) -> None:
        """Negative: ``?esc=1`` — payload not verbatim, no finding created."""
        session = escaped_session
        runtime = session.runtime
        reader = session.reader

        def posts_seen() -> int:
            return sum(1 for entry in echo_server.log.entries if entry.method == "POST")

        # Goal turn: the crawler maps the comment endpoints as before.
        await runtime.run_step("check the target for stored XSS")

        # Drive both gated POSTs (marker, payload) to the delegation's end:
        # the second TaskCompleted is the detector's concluding reply.
        approved = 0
        for _ in range(30):
            pending = session.approvals.pending()
            if pending:
                gate = pending[0]
                assert gate.tool == "http_post"
                assert gate.origin == "profile"
                assert posts_seen() == approved
                await runtime.submit_decision(gate.request_id, "approve")
                approved += 1
                continue
            if len(await reader.by_type("TaskCompleted")) >= 2:
                break
            await runtime.run_step()
        assert approved == 2
        assert posts_seen() == 2

        # AC: the escaped render branch records no finding at all — the
        # safe payload did not survive verbatim.
        findings = await session.memory.list_findings()
        assert findings == []
        assert await reader.by_type("FindingCandidate") == []
        assert await reader.by_type("FindingVerified") == []
        assert await reader.by_type("AttackTreeUpdated") == []

        # The campaign fact still exists (the marker was planted): the
        # discriminator is the payload survival, not the campaign record.
        memory_search = session._orchestrator_tools["memory_search"]
        hits = json.loads(await memory_search(MARKER, ["facts"]))
        assert hits, "the campaign fact of the planted marker must exist"

        blocked = await reader.by_type("GuardrailBlocked")
        assert blocked == []
        assert session.approvals.pending() == ()
