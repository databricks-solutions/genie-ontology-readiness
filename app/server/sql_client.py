"""SQL Warehouse client using the Databricks SDK Statement Execution API.

Phase 5 of the #60 SDK migration. ``execute_sql`` and its submit/poll/cancel
helpers used to hand-roll ``aiohttp`` against ``/api/2.0/sql/statements``; they now
run through a ``databricks-sdk`` ``WorkspaceClient`` built by ``sdk_client`` (so the
OBO/SP identity, retries, and user-agent are the SDK's), while keeping every bit of
the no-wait submit, 180 s poll, cancel-in-flight and SP-fallback behavior. The
OBO-first/SP-fallback decision itself now lives in the shared
``identity.run_obo_with_sp_fallback`` helper, reused by the Genie reads too.
"""

import asyncio
import contextvars
import logging
from typing import Any, Optional

from databricks.sdk.errors import (
    DeadlineExceeded,
    InternalError,
    TemporarilyUnavailable,
    TooManyRequests,
)
from databricks.sdk.service.sql import (
    Disposition,
    ExecuteStatementRequestOnWaitTimeout,
    Format,
    StatementParameterListItem,
)

from server.behavior_flags import effective, force_sp_override
from server.config import get_user_token, WAREHOUSE_ID, CATALOG, SCHEMA
from server.effective_config import force_sp as _effective_force_sp
from server.identity import run_obo_with_sp_fallback, is_authz_error, _AUTHZ_MARKERS  # noqa: F401
from server.sdk_client import async_call, async_call_protected, workspace_client

logger = logging.getLogger(__name__)

# Backward-compatible alias: the authorization-error predicate used to live here as
# a private helper; it now lives in ``server.identity`` and is re-exported so any
# caller / test referencing ``sql_client._is_authz_error`` keeps working.
_is_authz_error = is_authz_error


# --- Per-signal identity attribution ------------------------------------------
# Records which identity actually served each read, so the assessment output can
# tell the end user whether a signal reflects THEIR grants (OBO) or the app service
# principal's. Scoped to the current task's context: the scorer calls
# start_identity_capture() at the head of each probe task (contextvars are copied
# per task), execute_sql appends the resolved mode, and resolved_identity()
# summarizes it after the probe returns.
_identity_recorder: contextvars.ContextVar = contextvars.ContextVar("identity_recorder", default=None)


def start_identity_capture() -> None:
    """Begin (or reset) identity capture for the current context/task."""
    _identity_recorder.set([])


def record_identity(mode: str) -> None:
    """Record one resolved-identity event ('obo', 'sp_fallback', 'sp_forced_env',
    'sp_forced_call', 'sp_no_token'). No-op when capture isn't active."""
    rec = _identity_recorder.get()
    if rec is not None:
        rec.append(mode)


def record_rest_identity() -> None:
    """Record the identity for a REST read that ALREADY succeeded and bypassed
    execute_sql (so it can't be captured centrally). Mirrors execute_sql's base
    OBO-vs-SP decision in one place, so REST callers don't hand-duplicate the mode
    vocabulary: SP-only mode → the SP, a forwarded viewer token → OBO, otherwise the
    SP. REST reads have no per-call force_sp or fallback, so those modes don't apply.

    SP-only mode is the EFFECTIVE force_sp — the per-request override (behavior_flags,
    #190) layered over the admin-persisted override and the deploy-time FORCE_SP default
    (effective_config, #192) — not the raw module constant. A request may override a
    deployed FORCE_SP=True with force_sp=False, which re-enables OBO for that call
    (get_user_token() reflects the same effective value); attributing such a successful
    OBO read as 'sp_forced_env' would report an identity inconsistent with the credential
    actually used. The env-vs-call label mirrors identity.py: the deployment-global value
    (admin override → env default) drives 'sp_forced_env', a per-request override
    'sp_forced_call'."""
    force_sp_deploy = _effective_force_sp()
    if effective(force_sp_override(), force_sp_deploy):
        record_identity("sp_forced_env" if force_sp_deploy else "sp_forced_call")
    elif get_user_token():
        record_identity("obo")
    else:
        record_identity("sp_no_token")


# --- Per-signal query capture -------------------------------------------------
# Records the exact SQL each probe runs so the assessment can show "the query
# behind this score" (explainability). Scoped per probe task like identity
# capture: the scorer calls start_query_capture() at the head of each probe task,
# execute_sql appends each statement, and captured_queries() returns them.
_query_recorder: contextvars.ContextVar = contextvars.ContextVar("query_recorder", default=None)
# Set for an assessment run: its statements are submitted with no server-side wait, so the
# statement id is known at once and a Stop can cancel the statement (see execute_sql).
_submit_without_wait: contextvars.ContextVar = contextvars.ContextVar("submit_without_wait", default=False)


def submit_without_wait() -> None:
    """Make the statements of this task (and the tasks it starts) submit without waiting."""
    _submit_without_wait.set(True)


def start_query_capture() -> None:
    """Begin (or reset) SQL capture for the current context/task."""
    _query_recorder.set([])


def record_query(sql: str, parameters: Optional[dict[str, Any]] = None) -> None:
    """Record one executed statement. No-op when capture isn't active."""
    rec = _query_recorder.get()
    if rec is not None:
        entry: dict[str, Any] = {"sql": " ".join(sql.split())}
        if parameters:
            entry["parameters"] = {k: str(v) for k, v in parameters.items()}
        rec.append(entry)


def captured_queries() -> list[dict]:
    """The distinct statements recorded since start_query_capture() (may be empty).

    Deduplicated by SQL text + parameters, preserving first-seen order, so the
    "SQL behind this score" disclosure shows each representative query once
    instead of one row per identical repeated statement."""
    rec = _query_recorder.get()
    if not rec:
        return []
    seen: set = set()
    out: list[dict] = []
    for e in rec:
        key = (e.get("sql"), tuple(sorted((e.get("parameters") or {}).items())))
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def resolved_identity() -> Optional[dict]:
    """Summarize the identities recorded since start_identity_capture().

    Returns None when nothing was recorded (e.g. a signal that did no instrumented
    read), else {ran_as, via, label, detail} describing the identity that served it.
    """
    rec = _identity_recorder.get()
    if not rec:
        return None
    modes = set(rec)
    obo = "obo" in modes
    fell_back = "sp_fallback" in modes
    sp_only = bool(modes & {"sp_forced_call", "sp_no_token"})

    if "sp_forced_env" in modes:
        return {"ran_as": "service_principal", "via": "sp_forced_env",
                "label": "App service principal (FORCE_SP)",
                "detail": "This deploy runs in SP-only mode (FORCE_SP); the signal reflects the app "
                          "service principal's grants, not any individual viewer."}
    if obo and (fell_back or sp_only):
        return {"ran_as": "mixed", "via": "sp_fallback",
                "label": "You + app service principal",
                "detail": "Some reads ran on-behalf-of-you and others as the app service principal "
                          "(fallback or an SP-only read), so this signal is a mix of both identities."}
    if fell_back:
        return {"ran_as": "service_principal", "via": "sp_fallback",
                "label": "App service principal (fell back)",
                "detail": "Your account couldn't read this, so it fell back to the app service "
                          "principal — the signal reflects the SP's grants, not yours."}
    if sp_only:
        return {"ran_as": "service_principal", "via": "sp_only",
                "label": "App service principal",
                "detail": "Read as the app service principal, so the signal reflects the SP's grants "
                          "rather than any individual viewer."}
    return {"ran_as": "user", "via": "obo",
            "label": "Your account (on-behalf-of-you)",
            "detail": "Read on-behalf-of-you; this signal reflects your own Unity Catalog grants."}


# How long (wall-clock) to poll a statement that is still running after the initial
# 50 s wait. The old loop counted 120 passes of a 1 s sleep plus a status round-trip
# (~160-180 s in practice); 180 s keeps that, so slow probes such as the Genie audit
# scan on a large account don't start timing out.
DEFAULT_POLL_SECONDS = 180
# The server-side wait on submit, when a caller does not choose one.
DEFAULT_SUBMIT_WAIT_SECONDS = 50


class StatementTimeout(Exception):
    """A statement did not finish within its poll budget (it was cancelled)."""


# Per-socket HTTP timeout for the SQL client: long enough to outlast a server-side
# statement wait (up to DEFAULT_SUBMIT_WAIT_SECONDS=50 s), matching the old aiohttp
# ``sock_read=90`` budget. The tight default (30 s) would cut a waiting submit short.
_SQL_HTTP_TIMEOUT_SECONDS = 90

# Transport-level SDK errors worth retrying on a status read — the typed equivalents
# of the old retryable proxy/gateway statuses {429, 500, 503, 504}. Any other SDK
# error (e.g. an expired token's 401/403 → Unauthenticated/PermissionDenied) fails
# the statement at once. The SDK also retries these internally within its retry
# budget, so by the time one surfaces the loop just treats it as one more transient
# read (bounded by the poll deadline).
_TRANSIENT_SDK_ERRORS = (TooManyRequests, InternalError, TemporarilyUnavailable, DeadlineExceeded)


async def execute_sql(query: str, parameters: Optional[dict[str, Any]] = None, force_sp: bool = False,
                      record: bool = True, poll_seconds: int = DEFAULT_POLL_SECONDS,
                      wait_seconds: Optional[int] = None) -> list[dict]:
    """Execute a SQL query against the Databricks SQL Warehouse.

    Identity model — every signal defaults to on-behalf-of-user (OBO):

    * ``force_sp=True`` is the **override**: run as the app service principal and
      never attempt OBO (for reads the OBO token can't do — e.g. the Genie REST
      API, which the ``sql`` scope doesn't cover, or Lakebase credential minting).
    * Otherwise, when a forwarded end-user token is present, run **as the viewer**
      (OBO). If that read fails (typically because the viewer lacks a grant the
      app SP holds — e.g. system tables), transparently **fall back to the SP**.
    * With no forwarded token (local dev / unattended / scheduled), there is no
      OBO identity, so the read runs as the SP directly.
    * The deploy-time ``FORCE_SP`` knob (config) forces SP-only mode for the whole
      app — OBO is never attempted — regardless of a forwarded token.

    NOTE: the SP fallback trades a little of the "reflects exactly what *you* can
    see" OBO promise for completeness — a viewer may see a signal via the SP that
    they couldn't read themselves. That is the intended behaviour here.
    """
    # Record the statement for the "SQL behind this score" disclosure. Best-effort,
    # scoped to the probe task; a no-op when capture isn't active (e.g. unit tests).
    # record=False lets a chunked scan (e.g. per-catalog batches) opt out and record
    # a single representative query instead of one row per near-identical batch.
    if record:
        record_query(query, parameters)
    if wait_seconds is None:
        if _submit_without_wait.get():
            # An assessment run submits with no wait (its statement id is known, so Stop can
            # cancel it). The server wait it skips is added to the poll budget, so the
            # statement keeps the total time a default submit gives it.
            wait_seconds = 0
            poll_seconds = poll_seconds + DEFAULT_SUBMIT_WAIT_SECONDS
        else:
            wait_seconds = DEFAULT_SUBMIT_WAIT_SECONDS

    # The OBO-first / SP-fallback decision (force_sp override, FORCE_SP knob,
    # no-token → SP, OBO-then-SP-on-authz-error, and the exact identity-label
    # timing) lives in the shared helper, reused by the Genie reads. ``_execute_once``
    # runs the statement once under whichever identity the helper selects.
    async def attempt(force_sp_eff: bool) -> list[dict]:
        return await _execute_once(
            query, parameters, force_sp=force_sp_eff,
            poll_seconds=poll_seconds, wait_seconds=wait_seconds,
        )

    return await run_obo_with_sp_fallback(
        attempt, force_sp=force_sp, authz_error=_is_authz_error, record=record_identity,
    )


async def _execute_once(query: str, parameters: Optional[dict[str, Any]], force_sp: bool,
                        poll_seconds: int = DEFAULT_POLL_SECONDS,
                        wait_seconds: int = DEFAULT_SUBMIT_WAIT_SECONDS) -> list[dict]:
    """Run the query once with a single resolved identity (OBO or SP).

    ``wait_seconds`` is the server-side wait on submit (0-50). 0 returns the
    statement id at once, so the statement can always be cancelled (a task
    cancelled during a 50 s submit wait can't cancel what it can't name).

    The transport is the SDK ``WorkspaceClient.statement_execution`` API, built for
    the resolved identity (OBO viewer or SP) by ``sdk_client.workspace_client``. Each
    synchronous SDK call runs off the event loop under ``_suppress_sdk_body_logging``
    (``async_call_protected``) so result rows never leak to the log (CWE-532), and the
    poll/cancel loop is kept so a run outlives the Apps proxy's stream cut."""
    # Build the client with a per-socket HTTP timeout long enough to outlast a
    # server-side statement wait (so a waiting submit isn't cut short); OBO vs SP is
    # already decided by the caller (the shared fallback helper) via ``force_sp``.
    wc = await workspace_client(force_sp=force_sp, http_timeout_seconds=_SQL_HTTP_TIMEOUT_SECONDS)

    logger.info(f"Executing SQL against warehouse {WAREHOUSE_ID}")

    # The submit runs as its own task, so a Stop that lands while it is in flight can
    # still find the statement it creates (see _cancel_submit_in_flight).
    submit = asyncio.ensure_future(_submit_statement(wc, query, parameters, wait_seconds))
    try:
        result = await asyncio.shield(submit)
    except asyncio.CancelledError:
        if wait_seconds <= 0:
            # A no-wait submit names its statement at once, so a cancel can cancel it.
            await _cancel_submit_in_flight(wc, submit)
        else:
            # A waiting submit only names its statement after its server wait, so there
            # is nothing to cancel in time: stop it and let the cancel through at once.
            submit.cancel()
        raise

    status = result.get("status", {}).get("state", "")
    if status == "FAILED":
        error_msg = result.get("status", {}).get("error", {}).get("message", "Unknown error")
        logger.error(f"SQL query failed: {error_msg}")
        raise Exception(f"SQL query failed: {error_msg}")

    # Handle PENDING/RUNNING -- poll until complete
    if status in ("PENDING", "RUNNING"):
        statement_id = result.get("statement_id")
        result = await _poll_statement(wc, statement_id, poll_seconds)

    return _parse_result(result)


def _param_items(parameters: Optional[dict[str, Any]]) -> Optional[list]:
    """Build the typed ``StatementParameterListItem`` list from a name→value dict,
    inferring INT/DOUBLE/STRING exactly as the old payload did. ``None`` when empty."""
    if not parameters:
        return None
    items = []
    for name, value in parameters.items():
        param_type = "STRING"
        if isinstance(value, int):
            param_type = "INT"
        elif isinstance(value, float):
            param_type = "DOUBLE"
        items.append(StatementParameterListItem(name=name, value=str(value), type=param_type))
    return items


async def _submit_statement(wc, query: str, parameters: Optional[dict[str, Any]],
                            wait_seconds: int) -> dict:
    """Submit one statement via the SDK and return the reply as a dict (``.as_dict()``).

    ``wait_timeout`` is 0 s or 5-50 s (the API rejects 1-4 s); ``CONTINUE`` on
    wait-timeout returns the statement in PENDING/RUNNING (never auto-cancelled) so the
    poll loop takes over. A 0 s submit returns at once, so bound it tightly (30 s); a
    waiting submit is bounded by the client's per-socket HTTP timeout (the server holds
    it up to ``wait_timeout``). Runs off the loop under the CWE-532 body-logging guard,
    since a fast-finishing statement can return inline result rows here."""
    wait_timeout = f"{0 if wait_seconds <= 0 else min(50, max(5, int(wait_seconds)))}s"

    def _call() -> dict:
        return wc.statement_execution.execute_statement(
            statement=query,
            warehouse_id=WAREHOUSE_ID,
            catalog=CATALOG,
            schema=SCHEMA,
            disposition=Disposition.INLINE,
            format=Format.JSON_ARRAY,
            wait_timeout=wait_timeout,
            on_wait_timeout=ExecuteStatementRequestOnWaitTimeout.CONTINUE,
            parameters=_param_items(parameters),
        ).as_dict()

    if wait_seconds <= 0:
        return await asyncio.wait_for(async_call_protected(_call), timeout=30)
    return await async_call_protected(_call)


# How long a Stop waits for a submit still in flight to name its statement. A run's
# submit has no server wait, so the reply normally takes about a second.
SUBMIT_CANCEL_WAIT_SECONDS = 10.0


async def _cancel_submit_in_flight(wc, submit: "asyncio.Future") -> None:
    """A cancel landed while the statement was being submitted, so its id was not known.
    Let the submit finish (bounded), then cancel the statement it made. The caller still
    re-raises the cancel; this never swallows it."""
    try:
        result = await asyncio.wait_for(asyncio.shield(submit), SUBMIT_CANCEL_WAIT_SECONDS)
    except asyncio.TimeoutError:
        submit.cancel()
        logger.info("submit did not reply within %ss of a cancel; giving up on its statement",
                    SUBMIT_CANCEL_WAIT_SECONDS)
        return
    except Exception:
        return  # the submit failed: no statement was made
    statement_id = result.get("statement_id") if isinstance(result, dict) else None
    if statement_id:
        await _cancel_statement(wc, statement_id)


async def _poll_statement(wc, statement_id: str, poll_seconds: int = DEFAULT_POLL_SECONDS) -> dict:
    """Poll for statement completion until a ``poll_seconds`` wall-clock deadline.

    If the statement doesn't finish (deadline passed, or the calling task was
    cancelled: a stalled scan, the run cap, an abandoned run), it is cancelled on
    the warehouse so it doesn't keep running there."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1.0, float(poll_seconds))
    finished = False
    # Start quickly (a statement that is already done is read sooner), then settle at 1 s.
    poll_delay = 0.1

    def _get() -> dict:
        return wc.statement_execution.get_statement(statement_id).as_dict()

    try:
        while True:
            await asyncio.sleep(poll_delay)
            poll_delay = min(poll_delay * 2, 1.0)
            # Bound each status read by the time left, so a query ends near its deadline;
            # there is always one read at or after the deadline, so a statement that just
            # finished isn't lost. A TRANSIENT read failure (slow read, dropped connection,
            # or a retryable gateway status surfaced by the SDK) is retried; any other SDK
            # error (e.g. an expired token's 401/403 → Unauthenticated/PermissionDenied) is
            # raised at once.
            last = loop.time() >= deadline
            remaining = max(2.0, deadline - loop.time())
            try:
                result = await asyncio.wait_for(async_call_protected(_get), timeout=min(30.0, remaining))
            except (asyncio.TimeoutError,) + _TRANSIENT_SDK_ERRORS as e:
                if last:
                    break
                logger.info(f"status read for statement {statement_id} failed ({type(e).__name__}: {e}); retrying")
                continue
            state = result.get("status", {}).get("state", "")
            if state == "SUCCEEDED":
                finished = True
                return result
            elif state == "FAILED":
                finished = True
                error_msg = result.get("status", {}).get("error", {}).get("message", "Unknown")
                raise Exception(f"SQL query failed: {error_msg}")
            elif state in ("CANCELED", "CLOSED"):
                finished = True
                raise Exception(f"SQL query {state.lower()}")
            if last:
                break
        raise StatementTimeout(f"SQL query timed out after {int(poll_seconds)} seconds")
    finally:
        if not finished:
            await _cancel_statement(wc, statement_id)


async def _cancel_statement(wc, statement_id: str) -> None:
    """Best-effort cancel; bounded so a cancelled task isn't held up by it."""
    try:
        await asyncio.wait_for(
            async_call(lambda: wc.statement_execution.cancel_execution(statement_id)), timeout=5)
    except Exception as e:  # incl. asyncio.TimeoutError; a CancelledError propagates (never swallow a run cancel)
        logger.info(f"could not cancel statement {statement_id}: {type(e).__name__}")


def _parse_result(result: dict) -> list[dict]:
    """Parse Statement Execution API response into list of dicts."""
    manifest = result.get("manifest", {})
    columns = manifest.get("schema", {}).get("columns", [])
    col_names = [c["name"] for c in columns]

    data_array = result.get("result", {}).get("data_array", [])

    rows = []
    for row_data in data_array:
        row = {}
        for i, col_name in enumerate(col_names):
            row[col_name] = row_data[i] if i < len(row_data) else None
        rows.append(row)

    return rows
