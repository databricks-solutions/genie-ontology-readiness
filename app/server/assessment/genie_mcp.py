"""Opt-in, DIAGNOSTIC-ONLY live Genie-MCP answer-quality probe (#91).

This is the *live-probing* half of issue #91 (the diagnostic-only serialized-SQL
snippet half shipped in #181). It is gated behind ``config.PROBE_GENIE_MCP`` (default
OFF) and runs ONLY in the deferred Genie-enrichment phase (``enrich_genie_probe``),
never on the scored critical path — the audit-based pillar score is already delivered
before this runs, and nothing here can change it.

What it does, per STANDALONE agent, when the flag is on and the agent exposes sample /
benchmark questions the app can read:

* Opens the agent's **per-agent managed MCP server** —
  ``POST {host}/api/2.0/mcp/genie/{space_id}`` — over the MCP *streamable HTTP*
  transport (JSON-RPC: ``initialize`` → ``notifications/initialized`` → ``tools/list``
  → ``tools/call``), tolerating both ``application/json`` and ``text/event-stream``
  responses and the ``Mcp-Session-Id`` / ``MCP-Protocol-Version`` session headers.
* Asks up to ``_MCP_MAX_QUESTIONS_PER_AGENT`` of the agent's OWN questions and records
  only **booleans / counts / latency** for each: answered, SQL generated, asked a
  clarifying question, errored. It NEVER records, returns, or logs the answer text,
  the generated SQL, or any result-set value (CWE-532 / CWE-209) — only the derived
  diagnostics leave this module.

Identity: each agent's exchange runs through the shared
``identity.run_obo_with_sp_fallback`` helper — the viewer (OBO) token first (the app
now carries the ``genie`` scope), falling back to the app service principal on a
401/403. A per-agent failure (401/403/404/timeout) is isolated to that agent and never
aborts the others or the assessment.

Availability: a workspace without the Genie managed-MCP preview answers 404; a missing
scope / permission answers 401/403; both (and a timeout) are reported as **unavailable**
/ **not assessed** with an actionable note — they never lower a score and never crash.

Transport note (SEAM, mirrors the Domains / UC-Pages probes): this stays on raw
``aiohttp`` rather than the SDK transport because managed MCP needs streamable-HTTP
session handling (``Mcp-Session-Id`` + SSE) that the SDK's typed ``api_client.do`` does
not model, and no ``mcp`` client ships with the pinned ``databricks-sdk``. ``aiohttp``
does not DEBUG-log response bodies the way the SDK transport does, and this module is
careful to log only counts / booleans / status — so the SDK body-logging guard
(``_suppress_sdk_body_logging``) does not apply here; the privacy guarantee is upheld
by never passing answer content to a logger or into the returned diagnostics.
"""

import asyncio
import logging
import re
import time

import aiohttp

from server.config import get_auth_headers, get_workspace_host
from server.identity import run_obo_with_sp_fallback
from server.user_agent import with_ua

logger = logging.getLogger(__name__)

# --- Bounds (all best-effort; the live caller tunes against a real workspace) -------
# Overall wall-clock budget for the ENTIRE MCP phase (all agents). Collected
# incrementally so agents that finish before the deadline keep their results; the rest
# are marked "not assessed (budget)". scoring.py extends the deferred-enrichment
# timeout by this much ONLY when the flag is on, so the fast enrichment is never starved.
GENIE_MCP_BUDGET_SECONDS = 60
# Per managed-MCP tool call (one question). A Genie answer can take 30–120 s; this is a
# deliberate compromise so a slow agent can't pin the budget on one question.
_MCP_CALL_TIMEOUT_SECONDS = 45
# Bound the fan-out so a workspace with many agents can't burst the MCP endpoint.
_MCP_CONCURRENCY = 4
# Questions asked per agent (its own sample + benchmark questions).
_MCP_MAX_QUESTIONS_PER_AGENT = 3
# MCP protocol version we advertise on `initialize` (streamable HTTP).
_MCP_PROTOCOL_VERSION = "2025-06-18"
# Per-HTTP-call network timeout for the JSON-RPC exchange steps (init/list/call).
_MCP_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=_MCP_CALL_TIMEOUT_SECONDS, connect=10,
                                          sock_connect=10, sock_read=_MCP_CALL_TIMEOUT_SECONDS)

# Detect a SQL statement inside a (non-retained) text block — used ONLY to set the
# `sql_generated` boolean; the matched text is never stored or logged.
_SQL_HINT_RE = re.compile(r"```sql|\bSELECT\b.+?\bFROM\b", re.IGNORECASE | re.DOTALL)
# Keys in a tool result's structured content that carry generated SQL.
_SQL_STRUCT_KEYS = ("sql", "query", "statement", "generated_sql")


class _McpAuthzError(Exception):
    """A 401/403 from the MCP endpoint — the one failure the next identity could cover.

    Raised so ``run_obo_with_sp_fallback`` retries the whole exchange as the SP; any
    other transport failure (404, 5xx, timeout) is returned as an unavailable result
    rather than raised, so no pointless SP retry happens."""

    def __init__(self, status: int):
        self.status = status
        super().__init__(f"MCP endpoint returned {status}")


def _mcp_authz_error(exc: BaseException) -> bool:
    return isinstance(exc, _McpAuthzError)


# ---------------------------------------------------------------------------
# Question extraction (curation content, read as the SP via the caller)
# ---------------------------------------------------------------------------
def _as_question_text(entry) -> str | None:
    """A single question string from a sample/benchmark list entry (str or dict)."""
    if isinstance(entry, str):
        text = entry
    elif isinstance(entry, dict):
        text = (entry.get("question") or entry.get("question_text")
                or entry.get("text") or entry.get("content"))
    else:
        return None
    if isinstance(text, str) and text.strip():
        return text.strip()
    return None


def extract_questions(serialized: dict, limit: int = _MCP_MAX_QUESTIONS_PER_AGENT) -> list[str]:
    """Up to ``limit`` of an agent's OWN questions from its serialized space — sample
    questions first, then benchmark questions — de-duplicated, non-empty. Returns ``[]``
    for a missing/malformed payload (the caller then reports 'no accessible questions').

    These are the curator-authored questions, not customer data; they are the probe's
    input. Pure (no I/O) so the degradation is unit-testable."""
    if not isinstance(serialized, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(items) -> None:
        if not isinstance(items, list):
            return
        for entry in items:
            q = _as_question_text(entry)
            if q and q not in seen:
                seen.add(q)
                out.append(q)

    config = serialized.get("config")
    if isinstance(config, dict):
        _add(config.get("sample_questions"))
    benchmarks = serialized.get("benchmarks")
    if isinstance(benchmarks, dict):
        _add(benchmarks.get("questions"))
    return out[:limit]


# ---------------------------------------------------------------------------
# MCP streamable-HTTP JSON-RPC client (minimal, tolerant, body never retained)
# ---------------------------------------------------------------------------
def _parse_jsonrpc_body(text: str, content_type: str) -> dict | None:
    """One JSON-RPC response object from a managed-MCP reply, accepting either a plain
    JSON body or an SSE (``text/event-stream``) body whose ``data:`` lines carry the
    JSON. Returns the last object that has a ``result``/``error`` (the response), or
    None if nothing parseable is present. Tolerant by design — the server may frame the
    reply either way."""
    import json

    text = (text or "").strip()
    if not text:
        return None
    if "text/event-stream" in (content_type or "") or text.startswith("event:") or "\ndata:" in text:
        chosen = None
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if not chunk:
                continue
            try:
                obj = json.loads(chunk)
            except Exception:
                continue
            if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                chosen = obj
        return chosen
    try:
        obj = json.loads(text)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


async def _rpc(session: aiohttp.ClientSession, url: str, headers: dict, payload: dict):
    """POST one JSON-RPC message. Returns ``(status, parsed_or_None, response_headers)``.
    Never raises on an HTTP status; a transport error propagates to the caller."""
    async with session.post(url, json=payload, headers=headers) as resp:
        body = await resp.text()
        parsed = _parse_jsonrpc_body(body, resp.headers.get("Content-Type", ""))
        return resp.status, parsed, resp.headers


def _classify(result: dict) -> dict:
    """Derive the per-question diagnostics from a ``tools/call`` result, returning ONLY
    booleans — the result object (answer text / SQL / rows) is discarded by the caller
    immediately after.

    * ``answered`` — the call returned non-error content with some text.
    * ``sql_generated`` — generated SQL is present (a structured ``sql``/``query`` field,
      or a SQL statement in the text). Boolean only; the SQL itself is never kept.
    * ``clarification`` — no SQL and the reply reads as a clarifying question.
    * ``error`` — the tool reported ``isError`` or returned nothing usable.
    """
    if not isinstance(result, dict):
        return {"answered": False, "sql_generated": False, "clarification": False, "error": True}
    if result.get("isError"):
        return {"answered": False, "sql_generated": False, "clarification": False, "error": True}

    text_parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
    text_blob = "\n".join(text_parts)

    sql_generated = False
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        for key in _SQL_STRUCT_KEYS:
            val = structured.get(key)
            if isinstance(val, str) and val.strip():
                sql_generated = True
                break
    if not sql_generated and text_blob and _SQL_HINT_RE.search(text_blob):
        sql_generated = True

    answered = bool(text_blob.strip()) or sql_generated
    stripped = text_blob.strip()
    clarification = (not sql_generated) and bool(stripped) and stripped.endswith("?")
    return {"answered": answered, "sql_generated": sql_generated,
            "clarification": clarification, "error": not answered}


def _tool_and_arg(tools: list) -> tuple[str | None, str]:
    """Pick the tool to call and the name of its text argument from a ``tools/list``
    result. Genie's managed MCP server exposes one tool per space; take the first and
    read its input schema's first required string property (default ``query``)."""
    if not isinstance(tools, list) or not tools:
        return None, "query"
    tool = tools[0] if isinstance(tools[0], dict) else {}
    name = tool.get("name")
    arg = "query"
    schema = tool.get("inputSchema") or tool.get("input_schema")
    if isinstance(schema, dict):
        props = schema.get("properties")
        required = schema.get("required")
        if isinstance(required, list) and required and isinstance(required[0], str):
            arg = required[0]
        elif isinstance(props, dict) and props:
            arg = next(iter(props))
    return name, arg


async def _exchange(space_id: str, questions: list[str], force_sp: bool, holder: dict) -> dict:
    """Run the full managed-MCP exchange for ONE agent as one identity, returning a
    diagnostics dict (never the answers). Raises ``_McpAuthzError`` on a 401/403 so the
    identity helper retries as the SP; returns an ``available=False`` dict on 404 / a
    non-authz HTTP error so no pointless SP retry happens."""
    holder["ran_as"] = "service_principal" if force_sp else "obo"
    host = get_workspace_host()
    headers = get_auth_headers(force_sp=force_sp)
    if not host or not headers:
        return _unavailable("error", "No workspace host / credentials available for the MCP probe.")

    url = f"{host.rstrip('/')}/api/2.0/mcp/genie/{space_id}"
    base = with_ua({**headers, "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json"})

    async with aiohttp.ClientSession(timeout=_MCP_HTTP_TIMEOUT, headers=with_ua()) as session:
        # 1) initialize
        status, parsed, resp_headers = await _rpc(session, url, base, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": _MCP_PROTOCOL_VERSION, "capabilities": {},
                       "clientInfo": {"name": "genie-ontology-readiness", "version": "mcp-probe"}},
        })
        if status in (401, 403):
            raise _McpAuthzError(status)
        if status == 404:
            return _unavailable("not_found",
                                "The Genie managed-MCP endpoint isn't available for this agent "
                                "(the workspace may not have the Managed MCP preview enabled).")
        if status != 200 or not isinstance(parsed, dict) or parsed.get("error"):
            return _unavailable("error", "The Genie MCP endpoint didn't initialize.")

        proto = _MCP_PROTOCOL_VERSION
        init_result = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        if isinstance(init_result.get("protocolVersion"), str):
            proto = init_result["protocolVersion"]
        session_headers = dict(base)
        session_headers["MCP-Protocol-Version"] = proto
        sid_header = resp_headers.get("Mcp-Session-Id") or resp_headers.get("mcp-session-id")
        if sid_header:
            session_headers["Mcp-Session-Id"] = sid_header

        # 2) notifications/initialized (a notification — no id, no response expected)
        try:
            await _rpc(session, url, session_headers,
                       {"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass  # best-effort; some servers 202/204 or close early

        # 3) tools/list → pick the tool + its text argument
        status, parsed, _ = await _rpc(session, url, session_headers,
                                       {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        if status in (401, 403):
            raise _McpAuthzError(status)
        tools = ((parsed or {}).get("result") or {}).get("tools") if isinstance(parsed, dict) else None
        tool_name, arg_name = _tool_and_arg(tools or [])
        if not tool_name:
            return _unavailable("error", "The Genie MCP endpoint exposed no callable tool.")

        # 4) tools/call per question — booleans only, answers discarded
        counts = {"questions_asked": 0, "answered": 0, "sql_generated": 0,
                  "clarifications": 0, "errors": 0}
        latencies: list[int] = []
        for n, question in enumerate(questions[:_MCP_MAX_QUESTIONS_PER_AGENT]):
            started = time.monotonic()
            try:
                status, parsed, _ = await _rpc(session, url, session_headers, {
                    "jsonrpc": "2.0", "id": 100 + n, "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {arg_name: question}},
                })
            except Exception:
                counts["questions_asked"] += 1
                counts["errors"] += 1
                latencies.append(int((time.monotonic() - started) * 1000))
                continue
            latencies.append(int((time.monotonic() - started) * 1000))
            counts["questions_asked"] += 1
            if status in (401, 403):
                raise _McpAuthzError(status)
            result = (parsed or {}).get("result") if isinstance(parsed, dict) else None
            diag = _classify(result if isinstance(result, dict) else {})
            if diag["answered"]:
                counts["answered"] += 1
            if diag["sql_generated"]:
                counts["sql_generated"] += 1
            if diag["clarification"]:
                counts["clarifications"] += 1
            if diag["error"]:
                counts["errors"] += 1

        return {"available": True, "reason": None,
                "latency_ms_avg": round(sum(latencies) / len(latencies)) if latencies else None,
                "latency_ms_max": max(latencies) if latencies else None,
                **counts}


def _unavailable(reason: str, note: str) -> dict:
    """A per-agent 'not assessed / unavailable' diagnostics record (never scored)."""
    return {"available": False, "reason": reason, "note": note,
            "questions_asked": 0, "answered": 0, "sql_generated": 0,
            "clarifications": 0, "errors": 0, "latency_ms_avg": None, "latency_ms_max": None}


async def _probe_one(space_id: str, questions: list[str]) -> dict:
    """Probe ONE agent under the OBO-first / SP-fallback identity policy. Never raises —
    every failure becomes an unavailable diagnostics record."""
    if not questions:
        rec = _unavailable("no_questions",
                           "No accessible sample/benchmark questions (needs CAN_EDIT on the agent).")
        return rec
    holder: dict = {}
    try:
        rec = await run_obo_with_sp_fallback(
            lambda force_sp: _exchange(space_id, questions, force_sp, holder),
            authz_error=_mcp_authz_error,
            allow_sp_fallback=True,
        )
    except _McpAuthzError:
        rec = _unavailable("forbidden",
                           "The Genie MCP endpoint refused both the viewer and the app service "
                           "principal (needs the `genie` scope and CAN_RUN on the agent).")
    except Exception as exc:
        logger.info("Genie MCP probe failed for one agent: %s", type(exc).__name__)
        rec = _unavailable("error", "The Genie MCP probe couldn't be completed for this agent.")
    rec["ran_as"] = holder.get("ran_as")
    return rec


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _summarize(per_space: dict[str, dict]) -> dict:
    """Roll per-agent diagnostics into a pillar-level summary (counts only, not scored)."""
    probed = [d for d in per_space.values() if d.get("available")]
    summary = {
        "status": "ok" if probed else "unavailable",
        "agents_selected": len(per_space),
        "agents_probed": len(probed),
        "questions_asked": sum(d.get("questions_asked", 0) for d in probed),
        "answered": sum(d.get("answered", 0) for d in probed),
        "sql_generated": sum(d.get("sql_generated", 0) for d in probed),
        "clarifications": sum(d.get("clarifications", 0) for d in probed),
        "errors": sum(d.get("errors", 0) for d in probed),
    }
    if not probed:
        # Surface the most actionable shared reason so the UI shows a real note, not a 0.
        reasons = {d.get("reason") for d in per_space.values()}
        if "forbidden" in reasons:
            summary["note"] = ("Genie MCP probing was unavailable: the endpoint refused the viewer and the "
                               "app service principal. Add the `genie` user scope to the app and grant CAN_RUN.")
        elif "not_found" in reasons:
            summary["note"] = ("The Genie managed-MCP endpoint wasn't available (the workspace may not have the "
                               "Managed MCP preview enabled). Not assessed.")
        elif reasons == {"no_questions"}:
            summary["note"] = ("No agents exposed readable sample/benchmark questions (serialized-space read needs "
                               "CAN_EDIT), so the live MCP probe couldn't run. Not assessed.")
        else:
            summary["note"] = "The live Genie MCP probe couldn't be completed. Not assessed."
    return summary


async def run_mcp_probes(standalone_rows: list[dict], question_source, *,
                         max_agents: int) -> dict:
    """Best-effort live MCP probe across up to ``max_agents`` standalone agents.

    ``standalone_rows`` are the audit drill-down rows (each with ``space_id``/``agent``);
    ``question_source`` is an async ``space_id -> list[str]`` the caller supplies (it
    reads the agent's serialized questions as the SP). Returns
    ``{"per_space": {space_id: diag}, "summary": {...}}`` — pure diagnostics, never a
    score. Bounded by ``_MCP_CONCURRENCY`` and ``GENIE_MCP_BUDGET_SECONDS`` (collected
    incrementally so finished agents survive the deadline). Never raises."""
    candidates = [r for r in standalone_rows if r.get("space_id")][:max_agents]
    if not candidates:
        return {"per_space": {}, "summary": {"status": "unavailable", "agents_selected": 0,
                                             "agents_probed": 0,
                                             "note": "No standalone agents to probe."}}

    semaphore = asyncio.Semaphore(_MCP_CONCURRENCY)
    per_space: dict[str, dict] = {}

    async def _one(row: dict) -> tuple[str, dict]:
        sid = row["space_id"]
        async with semaphore:
            try:
                questions = await question_source(sid)
            except Exception:
                questions = []
            diag = await _probe_one(sid, list(questions or []))
        return sid, diag

    tasks = {asyncio.ensure_future(_one(r)): r for r in candidates}
    try:
        done, pending = await asyncio.wait(tasks.keys(), timeout=GENIE_MCP_BUDGET_SECONDS)
    except Exception:
        done, pending = set(), set(tasks.keys())
    for task in done:
        try:
            sid, diag = task.result()
            per_space[sid] = diag
        except Exception:
            continue
    for task in pending:
        task.cancel()
        row = tasks[task]
        sid = row.get("space_id")
        if sid and sid not in per_space:
            per_space[sid] = _unavailable("budget",
                                          "Not assessed — the live MCP probe's time budget was reached.")
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    return {"per_space": per_space, "summary": _summarize(per_space)}
