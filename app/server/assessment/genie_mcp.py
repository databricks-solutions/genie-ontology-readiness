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
  only **structure-derived booleans / counts / latency** for each: ``answered`` (a valid
  result came back), a tool-level ``failure`` (the result reported ``isError`` / was
  empty), or ``unavailable`` (a transport/protocol failure — kept separate from a measured
  result). It does NOT derive SQL-generated / clarification (no reliable field in the
  envelope, and scanning answer content would risk data exposure). It NEVER records,
  returns, or logs the answer text, any structured value, or any result-set value
  (CWE-532 / CWE-209) — only the derived diagnostics leave this module.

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

# The Genie managed-MCP server exposes TWO tools per space (observed live against a real
# Genie space): `query_space_<space_id>` (the question tool; `query` arg) and
# `poll_response_<space_id>` (async poll — NOT used for probing). Select the question tool
# by its EXACT name `query_space_<space_id>` (never the poll tool, never merely "the first
# tool", and — unlike a bare `query_space` prefix — never a near-miss like `query_spaces` or
# `query_space_other_operation`), and pass the question as the `query` argument. No exact
# `query_space_<space_id>` tool → unavailable.
_QUERY_TOOL_PREFIX = "query_space_"
_QUERY_ARG = "query"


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
def _jsonrpc_matches(obj, expected_id) -> bool:
    """A parsed object is THE response we're waiting for when it's a JSON-RPC dict that
    either carries the request id we sent, or (when we didn't track one) a top-level
    ``result``/``error`` envelope."""
    if not isinstance(obj, dict):
        return False
    if expected_id is not None:
        return obj.get("id") == expected_id
    return "result" in obj or "error" in obj


def _parse_sse_event(data_lines: list[str], expected_id) -> dict | None:
    """Parse one accumulated SSE event's ``data:`` payload into the matching JSON-RPC
    response, or None if it isn't valid / isn't the one we want."""
    import json

    payload = "\n".join(data_lines).strip()
    if not payload:
        return None
    try:
        obj = json.loads(payload)
    except Exception:
        return None
    return obj if _jsonrpc_matches(obj, expected_id) else None


def _parse_jsonrpc_body(text: str, content_type: str, expected_id=None) -> dict | None:
    """One JSON-RPC response object from a FULLY-BUFFERED managed-MCP reply (plain JSON,
    or an SSE body whose ``data:`` lines carry the JSON). Returns the object matching
    ``expected_id`` (the id we sent), or — when ``expected_id`` is None — the last object
    carrying a ``result``/``error`` envelope. None if nothing matching is present.

    This is the buffered-fallback path; the streaming SSE reader (``_read_sse_response``)
    is preferred for live responses so we finish as soon as the matching id arrives."""
    import json

    text = (text or "").strip()
    if not text:
        return None
    if "text/event-stream" in (content_type or "") or text.startswith("event:") or "\ndata:" in text:
        chosen, data_lines = None, []
        for line in text.splitlines():
            line = line.rstrip("\r")
            if line == "":  # event boundary
                obj = _parse_sse_event(data_lines, expected_id)
                data_lines = []
                if obj is not None:
                    if expected_id is not None:
                        return obj  # the id we wanted — stop early
                    chosen = obj
                continue
            if line.startswith("data:"):
                data_lines.append(line[len("data:"):].lstrip())
        return chosen if chosen is not None else _parse_sse_event(data_lines, expected_id)
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    # A single plain-JSON body is the response; honour an id mismatch only when the body
    # actually carries an id (tolerant of servers that omit it on a single response).
    if expected_id is not None and "id" in obj and obj.get("id") != expected_id:
        return None
    return obj


async def _read_sse_response(resp, expected_id) -> dict | None:
    """Stream an SSE response line-by-line and return the JSON-RPC response as soon as the
    matching ``expected_id`` (or, when None, the first ``result``/``error`` envelope)
    arrives — so we do NOT wait for EOF / a server that holds the stream open. Returns
    None if the matching response never arrives before the stream ends."""
    data_lines: list[str] = []
    async for raw in resp.content:
        line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        line = line.rstrip("\n").rstrip("\r")
        if line == "":  # event boundary — try to parse what we have
            obj = _parse_sse_event(data_lines, expected_id)
            data_lines = []
            if obj is not None:
                return obj
            continue
        if line.startswith(":"):  # SSE comment / heartbeat
            continue
        if line.startswith("data:"):
            data_lines.append(line[len("data:"):].lstrip())
    return _parse_sse_event(data_lines, expected_id)  # trailing event at EOF, if any


async def _rpc(session: aiohttp.ClientSession, url: str, headers: dict, payload: dict,
               *, expect_response: bool = True):
    """POST one JSON-RPC message. Returns ``(status, parsed_or_None, response_headers)``.
    Never raises on an HTTP status; a transport error (connection/timeout) propagates to
    the caller. ``expect_response=False`` is for notifications (no id, no result): the
    body is not awaited/parsed, so a kept-open stream can't hang the notification."""
    expected_id = payload.get("id")
    async with session.post(url, json=payload, headers=headers) as resp:
        resp_headers = resp.headers
        if not expect_response:
            return resp.status, None, resp_headers
        if "text/event-stream" in resp_headers.get("Content-Type", ""):
            parsed = await _read_sse_response(resp, expected_id)
            return resp.status, parsed, resp_headers
        body = await resp.text()
        return resp.status, _parse_jsonrpc_body(body, resp_headers.get("Content-Type", ""), expected_id), resp_headers


def _classify(result: dict) -> dict:
    """Classify ONE genuinely-returned ``tools/call`` result — EXACT to the observed Genie
    managed-MCP envelope — returning ONLY booleans. The result object is discarded by the
    caller immediately after; this function reads solely the STRUCTURE
    (``isError`` + the *presence* of ``content``/``structuredContent``), never any answer
    text or structured value (so no customer data is read, stored, or logged).

    The live envelope exposes no reliable, clearly-named ``generated_sql`` or
    ``needs_clarification`` field, and scanning the answer text to guess them is both
    unreliable and a privacy risk — so those two sub-signals are deliberately NOT derived.
    The two solid outcomes:

    * ``answered`` — ``isError`` not truthy AND some content/structuredContent is present.
    * ``tool_failure`` — a genuinely-returned result that reported ``isError`` truthy, or
      came back empty (no content and no structuredContent). A REAL measured answer
      failure — distinct from a transport/protocol *unavailable* (handled by the caller).
    """
    if not isinstance(result, dict) or result.get("isError"):
        return {"answered": False, "tool_failure": True}
    content = result.get("content")
    structured = result.get("structuredContent")
    has_content = isinstance(content, list) and len(content) > 0
    has_structured = isinstance(structured, dict) and len(structured) > 0
    answered = has_content or has_structured
    return {"answered": answered, "tool_failure": not answered}


def _select_query_tool(tools, space_id: str) -> str | None:
    """The name of the question tool from a ``tools/list`` result: the tool named EXACTLY
    ``query_space_<space_id>`` (case-insensitive). This is the documented real tool name,
    so an exact match selects it precisely while excluding the async
    ``poll_response_<space_id>`` tool, "the first tool", and near-misses a bare
    ``query_space`` prefix would wrongly accept (``query_spaces``,
    ``query_space_other_operation``). Returns None (→ the caller reports the agent
    unavailable) when ``tools`` isn't a list or the exact tool isn't present. The question
    is always passed as the ``query`` argument."""
    if not isinstance(tools, list) or not space_id:
        return None
    want = f"{_QUERY_TOOL_PREFIX}{space_id}".lower()
    for tool in tools:
        if isinstance(tool, dict):
            name = tool.get("name")
            if isinstance(name, str) and name.lower() == want:
                return name
    return None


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

        # 2) notifications/initialized (a notification — no id, no response expected;
        #    expect_response=False so a kept-open stream can't hang the notification).
        try:
            await _rpc(session, url, session_headers,
                       {"jsonrpc": "2.0", "method": "notifications/initialized"},
                       expect_response=False)
        except Exception:
            pass  # best-effort; some servers 202/204 or close early

        # 3) tools/list → select the `query_space_*` question tool (never poll_response).
        status, parsed, _ = await _rpc(session, url, session_headers,
                                       {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        if status in (401, 403):
            raise _McpAuthzError(status)
        if status != 200 or not isinstance(parsed, dict) or parsed.get("error"):
            return _unavailable("error", "The Genie MCP endpoint's tool list couldn't be read.")
        result = parsed.get("result")
        tools = result.get("tools") if isinstance(result, dict) else None
        tool_name = _select_query_tool(tools, space_id)
        if not tool_name:
            return _unavailable("error", "The Genie MCP endpoint exposed no query_space tool to probe.")

        # 4) tools/call per question. Separate a TRANSPORT/PROTOCOL failure (unavailable —
        #    we couldn't probe) from a genuinely-returned tool result (measured). A valid
        #    result is classified (answered, or a tool-level failure); only valid results
        #    count toward answered/tool_failures. No answer content is read/stored/logged.
        measured = answered = tool_failures = transport_unavailable = 0
        latencies: list[int] = []
        for n, question in enumerate(questions[:_MCP_MAX_QUESTIONS_PER_AGENT]):
            started = time.monotonic()
            try:
                status, parsed, _ = await _rpc(session, url, session_headers, {
                    "jsonrpc": "2.0", "id": 100 + n, "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {_QUERY_ARG: question}},
                })
            except _McpAuthzError:
                raise
            except Exception:
                transport_unavailable += 1  # connection error / timeout → unavailable, NOT a 0 answer
                continue
            if status in (401, 403):
                raise _McpAuthzError(status)
            # Validate the HTTP status AND the JSON-RPC/result envelope BEFORE classifying:
            # require EXACTLY 200 (a 202/other 2xx with a body is NOT a completed answer),
            # and reject a top-level JSON-RPC `error`, an unparseable body, or a missing
            # result envelope — each is a transport/protocol failure → unavailable, not measured.
            result = parsed.get("result") if isinstance(parsed, dict) else None
            if status != 200 or not isinstance(parsed, dict) \
                    or parsed.get("error") is not None or not isinstance(result, dict):
                transport_unavailable += 1
                continue
            # A genuinely-returned tool result — this one is MEASURED.
            latencies.append(int((time.monotonic() - started) * 1000))
            measured += 1
            diag = _classify(result)
            answered += 1 if diag["answered"] else 0
            tool_failures += 1 if diag["tool_failure"] else 0

        # Every attempt was a transport/protocol failure → we could not probe this agent.
        # Report unavailable (NOT "0/N answered"), kept separate from a measured bad answer.
        if measured == 0:
            return _unavailable("error",
                                "The agent's MCP probes could not be completed (transport/protocol "
                                "failure — connection, timeout, non-2xx, or an invalid response).")

        return {"available": True, "reason": None,
                "questions_asked": measured, "answered": answered, "tool_failures": tool_failures,
                "unavailable": transport_unavailable,
                "latency_ms_avg": round(sum(latencies) / len(latencies)) if latencies else None,
                "latency_ms_max": max(latencies) if latencies else None}


def _unavailable(reason: str, note: str) -> dict:
    """A per-agent 'not assessed / unavailable' diagnostics record (never scored)."""
    return {"available": False, "reason": reason, "note": note,
            "questions_asked": 0, "answered": 0, "tool_failures": 0, "unavailable": 0,
            "latency_ms_avg": None, "latency_ms_max": None}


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
        "agents_unavailable": len(per_space) - len(probed),
        "questions_asked": sum(d.get("questions_asked", 0) for d in probed),
        "answered": sum(d.get("answered", 0) for d in probed),
        "tool_failures": sum(d.get("tool_failures", 0) for d in probed),
        # transport/protocol failures among probed agents' individual questions
        "questions_unavailable": sum(d.get("unavailable", 0) for d in probed),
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
        # Wait up to the wall-clock budget for all agents.
        done, pending = await asyncio.wait(set(tasks), timeout=GENIE_MCP_BUDGET_SECONDS)
        for task in done:
            try:
                sid, diag = task.result()
                per_space[sid] = diag
            except Exception:
                continue
        # Budget reached: the still-pending agents are "not assessed (budget)".
        for task in pending:
            sid = tasks[task].get("space_id")
            if sid and sid not in per_space:
                per_space[sid] = _unavailable("budget",
                                              "Not assessed — the live MCP probe's time budget was reached.")
    finally:
        # ALWAYS cancel + await every outstanding child task — including on a
        # CancelledError (the deferred-enrichment outer timeout, or a user Stop). Without
        # this, in-flight AND queued agent MCP calls would keep running past the budget;
        # cancelling a queued task (still awaiting the semaphore) means it never starts a
        # new MCP call, and awaiting lets each cancellation settle before we return/propagate.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return {"per_space": per_space, "summary": _summarize(per_space)}
