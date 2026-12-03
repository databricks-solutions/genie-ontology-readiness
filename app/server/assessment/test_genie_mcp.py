"""Opt-in, diagnostic-only live Genie-MCP answer-quality probe (#91).

Covers: opt-out (flag OFF → no MCP calls / no signals / unchanged output); per-agent
OBO-first → SP-fallback and per-agent failure isolation; a no-CAN_EDIT agent (no
questions) reported 'not assessed' while others are still probed; MCP unavailable
(404 / 401-403 / timeout) → unavailable note, no crash; bounded fan-out (agent + question
caps, wall-clock budget); SCORE INVARIANCE to every MCP diagnostic; and no customer-data
leak (only booleans/counts/latency ever leave the probe)."""
import asyncio
import copy
import json
from unittest.mock import AsyncMock, patch

import pytest

from server.assessment import genie_mcp, probes
from server.signal_spec import genie_usage_score

# Synthetic markers only — stand in for an answer / SQL / row value. None of these may
# ever appear in the returned diagnostics, metrics, drill-down, or the logs.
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
    qs = genie_mcp.extract_questions(serialized, limit=3)
    assert qs == ["Q1", "Q2", "B1"]  # sample first, deduped, non-empty, capped at 3


@pytest.mark.parametrize("bad", [None, 3, "x", {}, {"config": None}, {"benchmarks": {"questions": "no"}}])
def test_extract_questions_malformed_is_empty(bad):
    assert genie_mcp.extract_questions(bad) == []


def test_parse_jsonrpc_plain_and_sse():
    plain = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    assert genie_mcp._parse_jsonrpc_body(plain, "application/json")["result"] == {"ok": True}
    sse = ("event: message\n"
           'data: {"jsonrpc":"2.0","id":2,"result":{"content":[]}}\n\n')
    assert genie_mcp._parse_jsonrpc_body(sse, "text/event-stream")["result"] == {"content": []}
    assert genie_mcp._parse_jsonrpc_body("", "application/json") is None
    assert genie_mcp._parse_jsonrpc_body("not json", "application/json") is None


def test_classify_returns_only_booleans_never_payload():
    result = {"content": [{"type": "text", "text": ANSWER_MARKER}],
              "structuredContent": {"sql": SQL_MARKER}}
    diag = genie_mcp._classify(result)
    assert diag == {"answered": True, "sql_generated": True, "clarification": False, "error": False}
    blob = json.dumps(diag)
    assert ANSWER_MARKER not in blob and SQL_MARKER not in blob
    # clarification: a question-shaped text with no SQL
    assert genie_mcp._classify({"content": [{"type": "text", "text": "Which region?"}]})[
        "clarification"] is True
    # isError → error, nothing answered
    assert genie_mcp._classify({"isError": True, "content": [{"type": "text", "text": ANSWER_MARKER}]}) == {
        "answered": False, "sql_generated": False, "clarification": False, "error": True}


def test_tool_and_arg_reads_schema():
    tools = [{"name": "query_space", "inputSchema": {"properties": {"q": {}}, "required": ["q"]}}]
    assert genie_mcp._tool_and_arg(tools) == ("query_space", "q")
    assert genie_mcp._tool_and_arg([]) == (None, "query")


# ---------------------------------------------------------------------------
# A scriptable fake MCP transport at the _rpc seam (no network, no aiohttp I/O).
# ---------------------------------------------------------------------------
def _space_id_from_url(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def _fake_rpc(behaviors: dict, calls: list):
    """Return a fake ``_rpc`` whose behavior is keyed by space id. Each behavior is a
    dict with optional ``init`` override; default behavior answers normally with SQL.
    ``calls`` records (space_id, method, identity) for assertions."""
    async def _rpc(session, url, headers, payload):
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
            return 200, {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}, \
                {"Mcp-Session-Id": f"sess-{sid}"}
        if method == "notifications/initialized":
            return 202, None, {}
        if method == "tools/list":
            return 200, {"result": {"tools": [{"name": "query", "inputSchema": {
                "properties": {"query": {}}, "required": ["query"]}}]}}, {}
        if method == "tools/call":
            if beh.get("call") == "clarify":
                return 200, {"result": {"content": [{"type": "text", "text": "Which year?"}]}}, {}
            return 200, {"result": {"content": [{"type": "text", "text": ANSWER_MARKER}],
                                    "structuredContent": {"sql": SQL_MARKER}}}, {}
        return 200, {"result": {}}, {}
    return _rpc


def _auth_headers(force_sp=False):
    return {"Authorization": "Bearer sp" if force_sp else "Bearer obo"}


def _run_probes(behaviors, rows, question_map, *, max_agents=30, viewer=True):
    calls = []
    async def qsource(sid):
        return question_map.get(sid, [])
    async def go():
        with patch.object(genie_mcp, "_rpc", _fake_rpc(behaviors, calls)), \
             patch.object(genie_mcp, "get_auth_headers", _auth_headers), \
             patch.object(genie_mcp, "get_workspace_host", return_value="https://example.com"), \
             patch("server.identity.get_user_token", return_value=("viewer" if viewer else None)):
            return await genie_mcp.run_mcp_probes(rows, qsource, max_agents=max_agents)
    return asyncio.run(go()), calls


# ---------------------------------------------------------------------------
# Orchestration behavior
# ---------------------------------------------------------------------------
def test_normal_probe_records_counts_only_no_leak():
    rows = [{"space_id": "s1", "agent": "Agent 1", "type": "Standalone"}]
    out, calls = _run_probes({}, rows, {"s1": ["q-a", "q-b"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is True
    assert diag["questions_asked"] == 2 and diag["answered"] == 2 and diag["sql_generated"] == 2
    assert diag["ran_as"] == "obo"
    summary = out["summary"]
    assert summary["status"] == "ok" and summary["answered"] == 2
    # Privacy: no answer text / SQL anywhere in the returned structure.
    blob = json.dumps(out)
    assert ANSWER_MARKER not in blob and SQL_MARKER not in blob


def test_obo_first_then_sp_fallback_on_403():
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    out, calls = _run_probes({"s1": {"init": "forbidden_obo"}}, rows, {"s1": ["q"]})
    diag = out["per_space"]["s1"]
    assert diag["available"] is True and diag["ran_as"] == "service_principal"
    # The OBO init was tried first (obo), then the whole exchange retried as sp.
    assert ("s1", "initialize", "obo") in calls
    assert ("s1", "initialize", "sp") in calls


def test_per_agent_failure_isolation_and_unavailable_reasons():
    rows = [
        {"space_id": "ok", "agent": "OK", "type": "Standalone"},
        {"space_id": "nf", "agent": "NF", "type": "Standalone"},
        {"space_id": "forb", "agent": "F", "type": "Standalone"},
        {"space_id": "to", "agent": "T", "type": "Standalone"},
        {"space_id": "noq", "agent": "NQ", "type": "Standalone"},
    ]
    behaviors = {"nf": {"init": "not_found"}, "forb": {"init": "forbidden_all"},
                 "to": {"init": "timeout"}}
    qmap = {"ok": ["q"], "nf": ["q"], "forb": ["q"], "to": ["q"]}  # noq → no questions
    out, _ = _run_probes(behaviors, rows, qmap)
    ps = out["per_space"]
    assert ps["ok"]["available"] is True                    # others still probed
    assert ps["nf"] == {**ps["nf"], "available": False, "reason": "not_found"}
    assert ps["forb"]["available"] is False and ps["forb"]["reason"] == "forbidden"
    assert ps["to"]["available"] is False and ps["to"]["reason"] == "error"
    assert ps["noq"]["available"] is False and ps["noq"]["reason"] == "no_questions"
    # one good probe → summary ok, and every unavailable agent carries a note.
    assert out["summary"]["status"] == "ok"


def test_no_questions_agent_not_assessed_others_probed():
    rows = [{"space_id": "a", "agent": "A", "type": "Standalone"},
            {"space_id": "b", "agent": "B", "type": "Standalone"}]
    out, _ = _run_probes({}, rows, {"a": ["q"]})  # b has no accessible questions
    assert out["per_space"]["a"]["available"] is True
    assert out["per_space"]["b"]["reason"] == "no_questions"


def test_all_unavailable_summary_is_unavailable_with_note():
    rows = [{"space_id": "nf", "agent": "NF", "type": "Standalone"}]
    out, calls = _run_probes({"nf": {"init": "not_found"}}, rows, {"nf": ["q"]})
    assert out["summary"]["status"] == "unavailable"
    assert "Managed MCP preview" in out["summary"]["note"]
    assert not any(m == "tools/call" for _, m, _ in calls)  # no question asked on 404


def test_question_cap_per_agent():
    rows = [{"space_id": "s1", "agent": "A", "type": "Standalone"}]
    many = [f"q{i}" for i in range(10)]
    out, calls = _run_probes({}, rows, {"s1": many})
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


# ---------------------------------------------------------------------------
# Integration with enrich_genie_probe: opt-out + score invariance (flag on/off)
# ---------------------------------------------------------------------------
_AUDIT = {"total": 2, "active_30d": 1, "distinct_users_30d": 5, "questions_30d": 40, "recency_days": 3}
_ROWS = [{"space_id": "s1", "agent": "Agent 1", "type": "Standalone"},
         {"space_id": "s2", "agent": "Agent 2", "type": "Standalone"}]


class _ApiClient:
    def do(self, method, path, query=None):
        # Serialized read for curation (#181) and for MCP question extraction.
        return {"title": "Agent", "serialized_space": json.dumps(
            {"config": {"sample_questions": [ANSWER_MARKER + "?"]},
             "instructions": {"sql_snippets": {}}})}


class _WC:
    api_client = _ApiClient()


def _enrich(flag_on):
    async def go():
        probes._genie_cache.clear()
        with patch.object(probes, "PROBE_GENIE_MCP", flag_on), \
             patch.object(probes, "workspace_client", AsyncMock(return_value=_WC())), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes, "_genie_audit_counts", AsyncMock(return_value=dict(_AUDIT))), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=copy.deepcopy(_ROWS))), \
             patch.object(genie_mcp, "_rpc", _fake_rpc({}, [])), \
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
    # No MCP columns on the drill-down.
    labels = [c["label"] for c in (enriched["drill_down"] or {}).get("columns", [])]
    assert not any("MCP" in label for label in labels)


def test_flag_on_adds_diagnostics_but_score_signals_gaps_invariant():
    initial, enriched = _enrich(flag_on=True)
    # Score / signals / gaps are the audit pillar's and must be byte-identical.
    for key in ("score", "signals", "gaps", "gap_ids"):
        assert enriched[key] == initial[key]
    assert enriched["score"] == genie_usage_score(2, 1, 5, 40, 3)
    # Diagnostics are present and additive.
    assert enriched["metrics"]["mcp_probe"]["status"] == "ok"
    labels = [c["label"] for c in enriched["drill_down"]["columns"]]
    assert "MCP answered" in labels
    # Privacy end-to-end: the synthetic answer/SQL markers never surface.
    blob = json.dumps(enriched)
    assert ANSWER_MARKER not in blob and SQL_MARKER not in blob
