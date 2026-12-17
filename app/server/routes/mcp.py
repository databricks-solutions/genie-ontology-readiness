"""MCP (Model Context Protocol) JSON-RPC interface over the assessment API (#191).

This is the app **exposing** a minimal MCP server surface — the mirror of the #91
Genie-MCP probe, where the app *consumes* one. It is a thin JSON-RPC 2.0 wrapper
served FROM the existing FastAPI app (mounted at ``/api/mcp``) whose tools call the
#190 in-process assessment handlers in ``routes/assess.py`` directly. There is **no
duplicated scoring logic**, **no HTTP round-trip to self**, and **no new MCP runtime
dependency** — the same JSON-RPC-over-HTTP conventions the Genie-MCP probe already
speaks are reused here (``initialize`` → ``tools/list`` → ``tools/call``).

Identity (critical — no privilege escalation): the JSON-RPC request arrives over the
SAME FastAPI HTTP transport as the REST API, so the Databricks Apps proxy's
``X-Forwarded-Email`` / ``X-Forwarded-Access-Token`` headers are present on it. The
route resolves ownership with the SAME ``current_principal`` dependency the REST
routes use, and forwards the same OBO token into the handlers. So every MCP tool runs
under exactly the app's identity policy (OBO-first, SP fallback; see ``identity.py``)
and NEVER more — it cannot read as a user whose token it does not carry, and it adds
no new secret material or side channel. Per-user reads (status/result/history/
snapshot/compare) are scoped to the resolved principal exactly as the REST routes
scope them, so one caller cannot reach another's runs or history by guessing an id.

Transport: a single JSON-RPC message per POST, answered with ``application/json``
(notifications get HTTP 202 and no body). This is the dependency-light subset of the
MCP spec sufficient for agent tool discovery + invocation; it intentionally does not
implement the streamable-HTTP/SSE session transport.
"""

import json
import logging
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from server.pillars import PILLAR_KEYS
from server.routes import assess
from server.routes._shared import current_principal
from server.security import safe_error

logger = logging.getLogger(__name__)
router = APIRouter()

# MCP protocol version we advertise on ``initialize`` (same line the #91 probe speaks).
MCP_PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "genie-ontology-readiness", "version": "1.0.0"}

# JSON-RPC 2.0 error codes.
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603

_SERVER_INSTRUCTIONS = (
    "Agent-facing interface over the Genie Ontology Readiness assessment. Start a full "
    "7-pillar assessment (optionally blocking until it scores), run a single pillar in "
    "isolation, read a run's status/result, and browse saved assessment history. Scores "
    "are deterministic for a fixed scope + identity. All reads run under the caller's "
    "forwarded identity (OBO-first, service-principal fallback) — never with more access."
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class _RpcError(Exception):
    """A JSON-RPC protocol-level error (bad method / params)."""

    def __init__(self, code: int, message: str, data: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _ToolInputError(Exception):
    """A per-tool input-validation failure. Surfaced as an ``isError`` tool result
    (not a protocol error), so an agent sees the actionable message + valid values."""

    def __init__(self, message: str, data: Optional[dict] = None):
        super().__init__(message)
        self.data = data


# ---------------------------------------------------------------------------
# Reusable JSON-Schema fragments (kept tight + self-describing for discovery)
# ---------------------------------------------------------------------------
_WORKSPACE_FILTER_SCHEMA = {
    "type": "object",
    "description": "Scope the activity-based signals (Genie / Adoption / lineage) to "
                   "specific workspaces. Omit or leave ids empty for the app workspace; "
                   "mode='all' opts in to every workspace. Metastore-scoped pillars ignore it.",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["include", "exclude", "all"],
            "description": "include (default) / exclude the given ids, or all workspaces.",
        },
        "workspace_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Workspace ids the mode applies to.",
        },
    },
    "additionalProperties": False,
}

_SCOPE_PROPERTIES = {
    "workspace_filter": _WORKSPACE_FILTER_SCHEMA,
    "catalogs": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Catalogs the metadata pillars assess. Empty → derived from the "
                       "selected workspaces' bindings, or all visible catalogs.",
    },
    "schemas": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Optional schema allowlist, applied only when `catalogs` resolves "
                       "to a single catalog.",
    },
}

_FLAG_PROPERTIES = {
    "force_sp": {
        "type": "boolean",
        "description": "Force service-principal-only reads for this call (no OBO attempt), "
                       "for a viewer-independent workspace-wide score. Still bounded by the "
                       "SP's own grants — grants no privilege the SP fallback could not reach.",
    },
    "assess_uc_pages": {
        "type": "boolean",
        "description": "Opt in to the best-effort UC Pages signal in the Domains pillar.",
    },
    "probe_genie_mcp": {
        "type": "boolean",
        "description": "Opt in to the diagnostic-only live Genie managed-MCP answer-quality "
                       "probe (never feeds the score).",
    },
}


def _scope_and_flag_properties() -> dict:
    return {**_SCOPE_PROPERTIES, **_FLAG_PROPERTIES}


# ---------------------------------------------------------------------------
# Argument -> AssessRequest (mirrors the REST body exactly; the route model is
# the single source of truth, so validation lives there, not here)
# ---------------------------------------------------------------------------
def _assess_request_from(args: dict) -> assess.AssessRequest:
    """Build the REST ``AssessRequest`` from tool arguments, carrying through only the
    keys the caller supplied so each omitted field keeps its deployed default. Raises
    ``_ToolInputError`` on a malformed scope/flag rather than leaking a 500."""
    body: dict = {}
    for key in ("workspace_filter", "catalogs", "schemas",
                "force_sp", "assess_uc_pages", "probe_genie_mcp"):
        if args.get(key) is not None:
            body[key] = args[key]
    try:
        return assess.AssessRequest(**body)
    except ValidationError as e:
        raise _ToolInputError("Invalid scope or flags for the assessment.",
                              {"detail": e.errors(include_url=False)})


def _require_str(args: dict, name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value:
        raise _ToolInputError(f"'{name}' is required and must be a non-empty string.")
    return value


def _require_int(args: dict, name: str) -> int:
    value = args.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        # Accept an integer-valued string / float too, to be forgiving to agents.
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise _ToolInputError(f"'{name}' is required and must be an integer.")
    return value


def _optional_wait(args: dict, default: float = 0.0) -> float:
    value = args.get("wait", default)
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        raise _ToolInputError("'wait' must be a number of seconds.")


# ---------------------------------------------------------------------------
# Tool handlers — thin wrappers that call the #190 in-process route handlers
# directly, passing the resolved principal + forwarded token. No HTTP to self.
# ---------------------------------------------------------------------------
async def _tool_configure_and_run_assessment(args: dict, principal: str, token: Optional[str]):
    req = _assess_request_from(args)
    return await assess.assess_run_start(req=req, wait=0, principal=principal,
                                         x_forwarded_access_token=token)


async def _tool_run_assessment_and_wait(args: dict, principal: str, token: Optional[str]):
    # Blocking variant: wraps the run endpoint's ?wait= path (bounded by the run cap).
    req = _assess_request_from(args)
    wait = _optional_wait(args, default=240.0)
    return await assess.assess_run_start(req=req, wait=wait, principal=principal,
                                         x_forwarded_access_token=token)


async def _tool_run_pillar(args: dict, principal: str, token: Optional[str]):
    pillar_key = _require_str(args, "pillar_key")
    # Validate against the authoritative PILLAR_KEYS (server.pillars) up front so an
    # agent gets a tight, discoverable rejection; the route re-checks it too.
    if pillar_key not in PILLAR_KEYS:
        raise _ToolInputError(f"Unknown pillar '{pillar_key}'.", {"valid_keys": PILLAR_KEYS})
    req = _assess_request_from(args)
    return await assess.assess_pillar(pillar_key=pillar_key, req=req,
                                      x_forwarded_access_token=token)


async def _tool_get_run_status(args: dict, principal: str, token: Optional[str]):
    run_id = _require_str(args, "run_id")
    return await assess.assess_run_status(run_id=run_id, principal=principal)


async def _tool_get_run_result(args: dict, principal: str, token: Optional[str]):
    run_id = _require_str(args, "run_id")
    wait = _optional_wait(args, default=0.0)
    return await assess.assess_run_result(run_id=run_id, wait=wait, principal=principal)


async def _tool_cancel_run(args: dict, principal: str, token: Optional[str]):
    run_id = _require_str(args, "run_id")
    return await assess.assess_run_cancel(run_id=run_id, principal=principal)


async def _tool_list_snapshots(args: dict, principal: str, token: Optional[str]):
    return await assess.assess_history(principal=principal)


async def _tool_get_snapshot(args: dict, principal: str, token: Optional[str]):
    snapshot_id = _require_int(args, "snapshot_id")
    return await assess.assess_snapshot(snapshot_id=snapshot_id, principal=principal)


async def _tool_compare_snapshots(args: dict, principal: str, token: Optional[str]):
    baseline = _require_int(args, "baseline")
    current = _require_int(args, "current")
    return await assess.assess_compare(baseline=baseline, current=current, principal=principal)


ToolHandler = Callable[[dict, str, Optional[str]], Awaitable[object]]

# Ordered registry: {name: {description, inputSchema, handler}}. Insertion order is the
# tools/list order. Descriptions are self-contained so an agent can discover capability
# with no external docs.
_TOOLS: dict[str, dict] = {
    "configure_and_run_assessment": {
        "description": "Start a full 7-pillar readiness assessment in the background and "
                       "return {run_id}. Non-blocking — poll get_run_status / get_run_result "
                       "(or use run_assessment_and_wait). One run per identity at a time: a "
                       "second start while one is active returns an error with the active run_id.",
        "inputSchema": {
            "type": "object",
            "properties": _scope_and_flag_properties(),
            "additionalProperties": False,
        },
        "handler": _tool_configure_and_run_assessment,
    },
    "run_assessment_and_wait": {
        "description": "Start a full assessment and block up to `wait` seconds (bounded by the "
                       "run cap) for it to finish, returning the scorecard {run_id, overall, "
                       "pillars, top_gaps, scope, scope_hash} inline. If the wait elapses first, "
                       "returns the run status (poll get_run_result after). One-call run+wait.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_scope_and_flag_properties(),
                "wait": {
                    "type": "number",
                    "description": "Seconds to block for completion (default 240; clamped to the "
                                   "server's run cap).",
                },
            },
            "additionalProperties": False,
        },
        "handler": _tool_run_assessment_and_wait,
    },
    "run_pillar": {
        "description": "Run ONE readiness pillar's probe in isolation against a scope and return "
                       "its scorecard entry {key, score, level, available, signals, gaps, metrics, "
                       "identity, source_queries}. The fast path for iterating on a single probe. "
                       "A pillar whose data the caller can't read degrades to available:false "
                       "(never an error). Not renormalized to an overall score.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pillar_key": {
                    "type": "string",
                    "enum": list(PILLAR_KEYS),
                    "description": "Which pillar to run (one of the canonical pillar keys).",
                },
                **_scope_and_flag_properties(),
            },
            "required": ["pillar_key"],
            "additionalProperties": False,
        },
        "handler": _tool_run_pillar,
    },
    "get_run_status": {
        "description": "Machine-readable status for a run: {run_id, state, elapsed_s, error, "
                       "scope, scope_hash} where state is running/finished/cancelled/error. "
                       "Only the caller's own runs are visible (unknown/expired/other → error).",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string", "description": "The run id to inspect."}},
            "required": ["run_id"],
            "additionalProperties": False,
        },
        "handler": _tool_get_run_status,
    },
    "get_run_result": {
        "description": "The final scorecard held on a run: {run_id, overall, pillars, top_gaps, "
                       "scope, scope_hash} (+ snapshot_id/snapshot_saved when history is on). "
                       "Optional `wait` long-polls a still-running assessment. Readable for the "
                       "run's retained lifetime regardless of history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "The run id to read."},
                "wait": {
                    "type": "number",
                    "description": "Seconds to long-poll if the run is still working (default 0).",
                },
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
        "handler": _tool_get_run_result,
    },
    "cancel_run": {
        "description": "Stop one of the caller's runs that is still working. Returns "
                       "{cancelled:true}, or an error when there is nothing to stop.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string", "description": "The run id to stop."}},
            "required": ["run_id"],
            "additionalProperties": False,
        },
        "handler": _tool_cancel_run,
    },
    "list_snapshots": {
        "description": "The caller's saved assessment history as {snapshots:[...]} (requires "
                       "Lakebase history; empty otherwise). Scoped to the caller's identity.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": _tool_list_snapshots,
    },
    "get_snapshot": {
        "description": "Load one of the caller's saved assessments by id (full scorecard). "
                       "Scoped to the caller — a snapshot that isn't theirs returns an error.",
        "inputSchema": {
            "type": "object",
            "properties": {"snapshot_id": {"type": "integer", "description": "The saved snapshot id."}},
            "required": ["snapshot_id"],
            "additionalProperties": False,
        },
        "handler": _tool_get_snapshot,
    },
    "compare_snapshots": {
        "description": "Compare two of the caller's saved assessments → per-pillar + overall "
                       "deltas. `baseline` is the earlier/reference run, `current` the later one, "
                       "so a positive delta reads as a gain. Both must belong to the caller.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "baseline": {"type": "integer", "description": "The baseline (reference) snapshot id."},
                "current": {"type": "integer", "description": "The snapshot id measured against it."},
            },
            "required": ["baseline", "current"],
            "additionalProperties": False,
        },
        "handler": _tool_compare_snapshots,
    },
}


# ---------------------------------------------------------------------------
# JSON-RPC result shaping
# ---------------------------------------------------------------------------
def _unwrap(result: object) -> tuple[object, bool]:
    """Normalize a route handler's return (a plain dict, or a ``JSONResponse`` the route
    uses for its 4xx/202 cases) into ``(payload, is_error)``. A >=400 status marks the
    tool result as an error; 202 (still-running) is NOT an error."""
    if isinstance(result, JSONResponse):
        try:
            payload = json.loads(bytes(result.body))
        except Exception:
            payload = {"error": "The assessment API returned an unreadable response."}
        return payload, result.status_code >= 400
    return result, False


def _tool_result(payload: object, is_error: bool = False) -> dict:
    """An MCP ``tools/call`` result: a JSON text block plus structured content."""
    structured = payload if isinstance(payload, dict) else {"result": payload}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}],
        "structuredContent": structured,
        "isError": is_error,
    }


def _tool_error_result(message: str, data: Optional[dict] = None) -> dict:
    body: dict = {"error": message}
    if data:
        body.update(data)
    return _tool_result(body, is_error=True)


def _rpc_error(msg_id: object, code: int, message: str, data: Optional[dict] = None) -> dict:
    err: dict = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _initialize_result() -> dict:
    return {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": _SERVER_INSTRUCTIONS,
    }


def _tools_list() -> list[dict]:
    return [
        {"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]}
        for name, spec in _TOOLS.items()
    ]


async def _tools_call(params: dict, principal: str, token: Optional[str]) -> dict:
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    tool = _TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        raise _RpcError(_INVALID_PARAMS, f"Unknown tool '{name}'.",
                        {"available_tools": list(_TOOLS)})
    if not isinstance(arguments, dict):
        raise _RpcError(_INVALID_PARAMS, "'arguments' must be an object.")
    try:
        raw = await tool["handler"](arguments, principal, token)
    except _ToolInputError as e:
        return _tool_error_result(str(e), e.data)
    payload, is_error = _unwrap(raw)
    return _tool_result(payload, is_error)


async def _dispatch(method: object, params: dict, principal: str, token: Optional[str]):
    """Return the JSON-RPC ``result`` for a method, or raise ``_RpcError``. Returns
    ``None`` for notification-style methods (the caller omits the response then)."""
    if method == "initialize":
        return _initialize_result()
    if method == "ping":
        return {}
    if isinstance(method, str) and method.startswith("notifications/"):
        return None  # e.g. notifications/initialized — acknowledged, no result
    if method == "tools/list":
        return {"tools": _tools_list()}
    if method == "tools/call":
        return await _tools_call(params, principal, token)
    raise _RpcError(_METHOD_NOT_FOUND, f"Method not found: {method}")


async def _handle_message(message: object, principal: str, token: Optional[str]) -> Optional[dict]:
    """Handle one JSON-RPC message; return the response object, or ``None`` for a
    notification (no ``id``) / notification-method so the transport sends no body."""
    if not isinstance(message, dict):
        return _rpc_error(None, _INVALID_REQUEST, "Invalid Request: expected a JSON-RPC object.")
    if message.get("jsonrpc") != "2.0":
        return _rpc_error(message.get("id"), _INVALID_REQUEST,
                          "Invalid Request: 'jsonrpc' must be '2.0'.")
    is_notification = "id" not in message
    msg_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return None if is_notification else _rpc_error(msg_id, _INVALID_PARAMS,
                                                       "'params' must be an object.")
    try:
        result = await _dispatch(method, params, principal, token)
    except _RpcError as e:
        return None if is_notification else _rpc_error(msg_id, e.code, e.message, e.data)
    except Exception as e:
        reference, safe = safe_error(e, f"mcp method {method}", logger)
        return None if is_notification else _rpc_error(
            msg_id, _INTERNAL_ERROR, safe, {"reference": reference})
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    principal: str = Depends(current_principal),
    x_forwarded_access_token: Optional[str] = Header(default=None),
):
    """MCP JSON-RPC 2.0 endpoint. Accepts a single JSON-RPC request (or batch) and
    answers with ``application/json``; a notification (no ``id``) gets HTTP 202 and no
    body. Identity is resolved exactly as the REST routes resolve it, so every tool
    runs under the caller's own forwarded identity and never with more access."""
    try:
        message = await request.json()
    except Exception:
        return JSONResponse(_rpc_error(None, _PARSE_ERROR, "Parse error: body is not valid JSON."))

    if isinstance(message, list):
        # JSON-RPC batch: answer each, dropping notification responses. An empty batch
        # is itself an invalid request.
        if not message:
            return JSONResponse(_rpc_error(None, _INVALID_REQUEST, "Invalid Request: empty batch."))
        responses = []
        for item in message:
            resp = await _handle_message(item, principal, x_forwarded_access_token)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)

    response = await _handle_message(message, principal, x_forwarded_access_token)
    if response is None:
        return Response(status_code=202)
    return JSONResponse(response)
