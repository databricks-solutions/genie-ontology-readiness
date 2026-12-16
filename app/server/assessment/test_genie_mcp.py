"""Opt-in, diagnostic-only live Genie-MCP answer-quality probe (#91).

Covers: opt-out (flag OFF → no MCP calls / no signals / unchanged output); `query_space_*`
tool selection (never poll_response); the EXACT content-free classifier (answered /
tool-level failure, no SQL/clarification guessing); **transport/protocol failures during
tools/call → UNAVAILABLE, not a measured zero** (BLOCKING 1); per-agent OBO-first →
SP-fallback and per-agent failure isolation; a no-CAN_EDIT agent → not assessed while
others probed; MCP unavailable (404 / 401-403 / timeout) → unavailable note, no crash;
bounded fan-out (agent + question caps, wall-clock budget); **cancellation cancels + awaits
children and starts no new calls** (BLOCKING 2); SCORE INVARIANCE ON-vs-OFF including
unavailable + tool-failure outcomes; SSE early-stop parsing; and no customer-data leak."""
import asyncio
import copy
import json
from unittest.mock import AsyncMock, patch

import pytest

from server.assessment import genie_mcp, probes
from server.signal_spec import genie_usage_score

# Synthetic markers only — stand in for an answer / SQL / row value. None may ever appear
# in the returned diagnostics, metrics, drill-down, or the logs.
ANSWER_MARKER = "synthetic_answer_text_91"
SQL_MARKER = "SELECT synthetic_col FROM synthetic_source_91"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def test_extract_questions_sample_then_benchmark_deduped_and_capped():
    serialized = {
        "config": {"sample_questions": ["Q1", {"question": "Q2"}, "", 5, "Q1"]},
        "benchmarks": {"questions": [{"question_text": "B1"}, {"content": "B2"}, {"text": "B3"}]},
    }
    assert genie_mcp.extract_questions(serialized, limit=3) == ["Q1", "Q2", "B1"]


@pytest.mark.parametrize("bad", [None, 3, "x", {}, {"config": None}, {"benchmarks": {"questions": "no"}}])
def test_extract_questions_malformed_is_empty(bad):
    assert genie_mcp.extract_questions(bad) == []


def test_parse_jsonrpc_plain_sse_and_id_match():
    plain = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    assert genie_mcp._parse_jsonrpc_body(plain, "application/json")["result"] == {"ok": True}
    # id mismatch on a plain body → rejected
    assert genie_mcp._parse_jsonrpc_body(plain, "application/json", expected_id=2) is None
    sse = ('data: {"jsonrpc":"2.0","id":2,"result":{"content":[]}}\n\n'
           'data: {"jsonrpc":"2.0","id":3,"result":{"other":1}}\n\n')
    assert genie_mcp._parse_jsonrpc_body(sse, "text/event-stream", expected_id=2)["result"] == {"content": []}
    assert genie_mcp._parse_jsonrpc_body("", "application/json") is None
    assert genie_mcp._parse_jsonrpc_body("not json", "application/json") is None


class _FakeContent:
    def __init__(self, lines):
        self._lines = lines

    def __aiter__(self):
        async def _gen():
            for line in self._lines:
                yield line
        return _gen()


class _FakeResp:
    def __init__(self, lines):
        self.content = _FakeContent(lines)


def test_read_sse_response_stops_at_matching_id():
    lines = [b"event: message\n", b'data: {"jsonrpc":"2.0","id":2,"result":{"ok":1}}\n', b"\n",
             b'data: {"jsonrpc":"2.0","id":3,"result":{"late":1}}\n', b"\n"]
    obj = asyncio.run(genie_mcp._read_sse_response(_FakeResp(lines), 2))
    assert obj["result"] == {"ok": 1}
    # a matching id that never arrives → None (don't hang on EOF)
    assert asyncio.run(genie_mcp._read_sse_response(_FakeResp(lines), 99)) is None


def test_classify_is_content_free_answered_vs_tool_failure():
    # answered: isError absent + non-empty content. We do NOT read the text value.
    ok = genie_mcp._classify({"content": [{"type": "text", "text": ANSWER_MARKER}],
                              "structuredContent": {"sql": SQL_MARKER}})
    assert ok == {"answered": True, "tool_failure": False}
    assert ANSWER_MARKER not in json.dumps(ok) and SQL_MARKER not in json.dumps(ok)
    # structuredContent-only is still answered
    assert genie_mcp._classify({"structuredContent": {"x": 1}}) == {"answered": True, "tool_failure": False}
    # isError truthy → tool-level failure (a measured bad answer, NOT unavailable)
    assert genie_mcp._classify({"isError": True, "content": [{"type": "text", "text": "x"}]}) == {
        "answered": False, "tool_failure": True}
    # empty but valid result → tool failure
    assert genie_mcp._classify({"content": []}) == {"answered": False, "tool_failure": True}
    # no SQL/clarification keys are ever produced
    assert "sql_generated" not in ok and "clarification" not in ok


def test_select_query_tool_exact_match_only():
    tools = [{"name": "poll_response_abc"}, {"name": "query_space_other_operation"},
             {"name": "query_space_abc", "inputSchema": {"required": ["query"]}}]
    assert genie_mcp._select_query_tool(tools, "abc") == "query_space_abc"
    assert genie_mcp._select_query_tool(tools, "ABC") == "query_space_abc"  # case-insensitive
    # near-misses a bare `query_space` prefix would wrongly accept are NOT selected
    assert genie_mcp._select_query_tool([{"name": "query_spaces"}], "abc") is None
    assert genie_mcp._select_query_tool([{"name": "query_space_other_operation"}], "abc") is None
    assert genie_mcp._select_query_tool([{"name": "poll_response_abc"}], "abc") is None
    assert genie_mcp._select_query_tool([], "abc") is None
    assert genie_mcp._select_query_tool("nope", "abc") is None


# ---------------------------------------------------------------------------
# A scriptable fake MCP transport at the _rpc seam (no network, no aiohttp I/O).
# Models the live envelope: JSON responses; two tools per space (query_space_* +
# poll_response_*); tools/call returns content/isError.
# ---------------------------------------------------------------------------
def _space_id_from_url(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def _fake_rpc(behaviors: dict, calls: list):
    async def _rpc(session, url, headers, payload, *, expect_response=True):
        sid = _space_id_from_url(url)
        method = payload.get("method")
        identity = (headers.get("Authorization") or "").replace("Bearer ", "")
        calls.append((sid, method, identity))
        beh = behaviors.get(sid, {})
        if method == "initialize":
            mode = beh.get("init", "ok")
            if mode == "forbidden_obo" and identity == "obo":
                return 403, None, {}
            if mode == "forbidden_all":
                return 403, None, {}
            if mode == "not_found":
                return 404, None, {}
            if mode == "timeout":
                raise asyncio.TimeoutError()
            return 200, {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}, {}
        if method == "notifications/initialized":
            return 202, None, {}
        if method == "tools/list":
            if beh.get("list") == "badshape":
                return 200, {"result": {"tools": "nope"}}, {}
            return 200, {"result": {"tools": [
                {"name": f"poll_response_{sid}", "inputSchema": {"required": ["conversation_id", "message_id"]}},
                {"name": f"query_space_{sid}", "inputSchema": {
                    "properties": {"conversation_id": {}, "query": {"type": "string"}}, "required": ["query"]}},
            ]}}, {}
        if method == "tools/call":
            mode = beh.get("call")
            if mode == "timeout":
                raise asyncio.TimeoutError()
            if mode == "http404":
                return 404, None, {}
            if mode == "http202":  # a 2xx that ISN'T 200, with a body → not a completed answer
                return 202, {"result": {"content": [{"type": "text", "text": "x"}]}}, {}
            if mode == "malformed":
                return 200, None, {}
            if mode == "rpc_error":
                return 200, {"error": {"code": -32000, "message": "boom"}}, {}
            if mode == "noresult":
                return 200, {"jsonrpc": "2.0", "id": payload["id"]}, {}  # missing result envelope
            if mode == "isError":
                return 200, {"result": {"isError": True, "content": [{"type": "text", "text": "fail"}]}}, {}
            return 200, {"result": {"content": [{"type": "text", "text": ANSWER_MARKER}],
                                    "structuredContent": {"sql": SQL_MARKER}}}, {}
        return 200, {"result": {}}, {}
    return _rpc


def _auth_headers(force_sp=False):
    return {"Authorization": "Bearer sp" if force_sp else "Bearer obo"}


def _run_probes(behaviors, rows, question_map, *, max_agents=30):
    calls = []

    async def qsource(sid):
        return question_map.get(sid, [])

    async def go():
        with patch.object(genie_mcp, "_rpc", _fake_rpc(behaviors, calls)), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value="viewer"):
            return await genie_mcp.run_mcp_probes(rows, qsource, max_agents=max_agents)
    return asyncio.run(go()), calls


# ---------------------------------------------------------------------------
# Orchestration behavior
# ---------------------------------------------------------------------------
def test_normal_probe_records_counts_only_no_leak():
    rows = [{"space_id": "s1", "agent": "Agent 1", "type": "Standalone"}]
    out, calls = _run_probes({}, rows, {"s1": ["q-a", "q-b"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is True and diag["ran_as"] == "obo"
    assert diag["questions_asked"] == 2 and diag["answered"] == 2
    assert diag["tool_failures"] == 0 and diag["unavailable"] == 0
    # The query_space tool was called, never poll_response.
    assert any(m == "tools/call" for _, m, _ in calls)
    summary = out["summary"]
    assert summary["status"] == "ok" and summary["answered"] == 2
    blob = json.dumps(out)
    assert ANSWER_MARKER not in blob and SQL_MARKER not in blob


def test_tool_level_failure_is_measured_not_unavailable():
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    out, _ = _run_probes({"s1": {"call": "isError"}}, rows, {"s1": ["q"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is True  # a genuine answer that FAILED is measured, not unavailable
    assert diag["questions_asked"] == 1 and diag["answered"] == 0 and diag["tool_failures"] == 1
    assert out["summary"]["status"] == "ok"


@pytest.mark.parametrize("mode", ["timeout", "http404", "http202", "malformed", "rpc_error", "noresult"])
def test_transport_failure_during_call_is_unavailable_not_zero(mode):
    # BLOCKING 1: a tools/call that times out / 404s / returns a non-200 2xx / malformed /
    # JSON-RPC error / missing result must NOT show as a measured "0 answered" — UNAVAILABLE.
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    out, _ = _run_probes({"s1": {"call": mode}}, rows, {"s1": ["q"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is False and diag["reason"] == "error"
    assert diag["questions_asked"] == 0 and diag["answered"] == 0
    assert out["summary"]["status"] == "unavailable"


def test_mixed_measured_and_transport_keeps_measured_and_counts_unavailable():
    # Two questions: the fake applies the mode to ALL calls, so emulate "mixed" by a space
    # that answers once then the budget... instead, assert a per-question split via a custom fake.
    calls = []
    state = {"n": 0}

    async def rpc(session, url, headers, payload, *, expect_response=True):
        method = payload.get("method")
        calls.append(method)
        if method == "initialize":
            return 200, {"result": {}}, {}
        if method == "notifications/initialized":
            return 202, None, {}
        if method == "tools/list":
            return 200, {"result": {"tools": [{"name": "query_space_s1", "inputSchema": {"required": ["query"]}}]}}, {}
        if method == "tools/call":
            state["n"] += 1
            if state["n"] == 1:
                return 200, {"result": {"content": [{"type": "text", "text": "x"}]}}, {}
            raise asyncio.TimeoutError()  # second question: transport failure
        return 200, {"result": {}}, {}

    async def qsource(sid):
        return ["q1", "q2"]

    async def go():
        with patch.object(genie_mcp, "_rpc", rpc), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value="viewer"):
            return await genie_mcp.run_mcp_probes(
                [{"space_id": "s1", "agent": "A", "type": "Standalone"}], qsource, max_agents=30)
    out = asyncio.run(go())
    diag = out["per_space"]["s1"]
    assert diag["available"] is True
    assert diag["questions_asked"] == 1 and diag["answered"] == 1 and diag["unavailable"] == 1


def test_obo_first_then_sp_fallback_on_403():
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    out, calls = _run_probes({"s1": {"init": "forbidden_obo"}}, rows, {"s1": ["q"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is True and diag["ran_as"] == "service_principal"
    assert ("s1", "initialize", "obo") in calls and ("s1", "initialize", "sp") in calls


def test_per_agent_failure_isolation_and_unavailable_reasons():
    rows = [
        {"space_id": "ok", "agent": "OK", "type": "Standalone"},
        {"space_id": "nf", "agent": "NF", "type": "Standalone"},
        {"space_id": "forb", "agent": "F", "type": "Standalone"},
        {"space_id": "to", "agent": "T", "type": "Standalone"},
        {"space_id": "noq", "agent": "NQ", "type": "Standalone"},
        {"space_id": "badtool", "agent": "BT", "type": "Standalone"},
    ]
    behaviors = {"nf": {"init": "not_found"}, "forb": {"init": "forbidden_all"},
                 "to": {"init": "timeout"}, "badtool": {"list": "badshape"}}
    qmap = {s: ["q"] for s in ("ok", "nf", "forb", "to", "badtool")}  # noq → no questions
    out, _ = _run_probes(behaviors, rows, qmap)
    ps = out["per_space"]
    assert ps["ok"]["available"] is True
    assert ps["nf"]["available"] is False and ps["nf"]["reason"] == "not_found"
    assert ps["forb"]["available"] is False and ps["forb"]["reason"] == "forbidden"
    assert ps["to"]["available"] is False and ps["to"]["reason"] == "error"
    assert ps["noq"]["available"] is False and ps["noq"]["reason"] == "no_questions"
    assert ps["badtool"]["available"] is False and ps["badtool"]["reason"] == "error"  # no query_space tool
    assert out["summary"]["status"] == "ok"  # the one good agent


def test_no_questions_agent_not_assessed_others_probed():
    rows = [{"space_id": "a", "agent": "A", "type": "Standalone"},
            {"space_id": "b", "agent": "B", "type": "Standalone"}]
    out, _ = _run_probes({}, rows, {"a": ["q"]})
    assert out["per_space"]["a"]["available"] is True
    assert out["per_space"]["b"]["reason"] == "no_questions"


def test_all_unavailable_summary_is_unavailable_with_note():
    rows = [{"space_id": "nf", "agent": "NF", "type": "Standalone"}]
    out, calls = _run_probes({"nf": {"init": "not_found"}}, rows, {"nf": ["q"]})
    assert out["summary"]["status"] == "unavailable"
    assert "Managed MCP preview" in out["summary"]["note"]
    assert not any(m == "tools/call" for _, m, _ in calls)


def test_question_cap_per_agent():
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    out, calls = _run_probes({}, rows, {"s1": [f"q{i}" for i in range(10)]})
    assert out["per_space"]["s1"]["questions_asked"] == genie_mcp._MCP_MAX_QUESTIONS_PER_AGENT
    assert sum(1 for _, m, _ in calls if m == "tools/call") == genie_mcp._MCP_MAX_QUESTIONS_PER_AGENT


def test_agent_cap_bounds_fanout():
    rows = [{"space_id": f"s{i}", "agent": "A", "type": "Standalone"} for i in range(6)]
    out, _ = _run_probes({}, rows, {f"s{i}": ["q"] for i in range(6)}, max_agents=2)
    assert len(out["per_space"]) == 2


def test_wall_clock_budget_marks_pending_not_assessed():
    rows = [{"space_id": "slow", "agent": "A", "type": "Standalone"}]

    async def slow_source(sid):
        await asyncio.sleep(0.3)
        return ["q"]

    async def go():
        with patch.object(genie_mcp, "GENIE_MCP_BUDGET_SECONDS", 0.05), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value="viewer"):
            return await genie_mcp.run_mcp_probes(rows, slow_source, max_agents=30)
    out = asyncio.run(go())
    assert out["per_space"]["slow"]["reason"] == "budget"
    assert out["summary"]["status"] == "unavailable"


def test_cancellation_cancels_and_awaits_children_no_further_calls():
    # BLOCKING 2: cancelling run_mcp_probes must cancel + await all child tasks (active AND
    # queued) so no new MCP call starts after cancellation.
    calls = []
    first = asyncio.Event()

    async def slow_rpc(session, url, headers, payload, *, expect_response=True):
        calls.append(payload.get("method"))
        first.set()
        await asyncio.sleep(10)  # cancellable; held open until cancelled
        return 200, {"result": {}}, {}

    async def qsource(sid):
        return ["q"]

    rows = [{"space_id": f"s{i}", "agent": "A", "type": "Standalone"} for i in range(8)]

    async def go():
        with patch.object(genie_mcp, "_rpc", slow_rpc), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value="viewer"):
            task = asyncio.create_task(genie_mcp.run_mcp_probes(rows, qsource, max_agents=30))
            await first.wait()
            await asyncio.sleep(0.02)  # let the concurrent batch issue their initialize
            count_before = len(calls)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)  # give any (wrongly) surviving task a chance to call
            return count_before, len(calls)
    before, after = asyncio.run(go())
    assert after == before  # NO further MCP calls after cancellation
    assert after <= genie_mcp._MCP_CONCURRENCY  # queued agents never started a call


# ---------------------------------------------------------------------------
# Integration with enrich_genie_probe: opt-out + score invariance (flag on/off)
# ---------------------------------------------------------------------------
_AUDIT = {"total": 2, "active_30d": 1, "distinct_users_30d": 5, "questions_30d": 40, "recency_days": 3}
_ROWS = [{"space_id": "s1", "agent": "Agent 1", "type": "Standalone"},
         {"space_id": "s2", "agent": "Agent 2", "type": "Standalone"}]


class _ApiClient:
    def do(self, method, path, query=None):
        return {"title": "Agent", "serialized_space": json.dumps(
            {"config": {"sample_questions": ["synthetic_question_91?"]},
             "instructions": {"sql_snippets": {}}})}


class _WC:
    api_client = _ApiClient()


def _enrich(flag_on, behaviors=None):
    async def go():
        probes._genie_cache.clear()
        with patch.object(probes, "_probe_genie_mcp", lambda: flag_on), \
             patch.object(probes, "workspace_client", AsyncMock(return_value=_WC())), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes, "_genie_audit_counts", AsyncMock(return_value=dict(_AUDIT))), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=copy.deepcopy(_ROWS))), \
             patch.object(genie_mcp, "_rpc", _fake_rpc(behaviors or {}, [])), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value="viewer"):
            initial = await probes.probe_genie_agents()
            enriched = await probes.enrich_genie_probe(initial)
            return initial, enriched
    return asyncio.run(go())


def test_opt_out_makes_no_mcp_calls_and_unchanged_output():
    with patch.object(genie_mcp, "run_mcp_probes", AsyncMock()) as spy:
        initial, enriched = _enrich(flag_on=False)
    spy.assert_not_called()
    assert "mcp_probe" not in enriched["metrics"]
    labels = [c["label"] for c in (enriched["drill_down"] or {}).get("columns", [])]
    assert not any("MCP" in label for label in labels)


def test_flag_on_adds_diagnostics_but_score_signals_gaps_invariant():
    initial, enriched = _enrich(flag_on=True)
    for key in ("score", "signals", "gaps", "gap_ids"):
        assert enriched[key] == initial[key]
    assert enriched["score"] == genie_usage_score(2, 1, 5, 40, 3)
    assert enriched["metrics"]["mcp_probe"]["status"] == "ok"
    labels = [c["label"] for c in enriched["drill_down"]["columns"]]
    assert "MCP answered" in labels and "MCP tool-fail" in labels
    blob = json.dumps(enriched)
    assert ANSWER_MARKER not in blob and SQL_MARKER not in blob


@pytest.mark.parametrize("behaviors", [
    None,                                                    # all answered
    {"s1": {"init": "not_found"}, "s2": {"init": "not_found"}},   # all unavailable
    {"s1": {"call": "isError"}, "s2": {"call": "isError"}},       # all tool-failures
    {"s1": {"call": "timeout"}, "s2": {"call": "timeout"}},       # all transport-unavailable
])
def test_score_invariant_across_all_mcp_outcomes(behaviors):
    # The pillar score / signals / gaps are the audit pillar's and must be identical ON
    # vs OFF for every MCP outcome — answered, unavailable, AND tool-failure.
    off_initial, off_enriched = _enrich(flag_on=False)
    on_initial, on_enriched = _enrich(flag_on=True, behaviors=behaviors)
    for key in ("score", "signals", "gaps", "gap_ids"):
        assert on_enriched[key] == off_enriched[key] == off_initial[key]
    assert on_enriched["score"] == genie_usage_score(2, 1, 5, 40, 3)
