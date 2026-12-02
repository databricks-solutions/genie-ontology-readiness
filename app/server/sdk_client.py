"""Databricks SDK client factory — OBO/SP-aware, shared by the backend's
SDK-based transport.

The app's identity model (see ``config.get_auth_headers`` and
``sql_client.execute_sql``) is on-behalf-of-user (OBO) by default with a
service-principal (SP) fallback. This module builds a ``databricks-sdk``
``WorkspaceClient`` bound to the **same identity** that ``get_auth_headers``
would select, so SDK-based call sites inherit the OBO/SP decision unchanged:

* ``force_sp=False`` (default) **and** a forwarded viewer token is present (and
  the ``FORCE_SP`` deploy knob is off — which ``get_user_token()`` already
  reflects) → a per-request client that authenticates with the **viewer's**
  token (OBO).
* otherwise → the app **service principal**, resolved with the *same credential
  precedence* ``get_auth_headers`` uses: injected ``DATABRICKS_TOKEN`` →
  ``w.config.token`` → (only otherwise) the SDK's own ``authenticate()``/OAuth
  via the cached client. Reproducing that precedence matters: the SDK's default
  credential strategy could pick OAuth when a token is also present, which would
  silently change the SP identity relative to the pre-migration ``aiohttp`` path.

Why this mirrors the REST path exactly: the single source of truth for "is this
an OBO read or an SP read" is ``config.get_user_token()`` — it returns ``None``
under ``FORCE_SP`` and when no viewer token was forwarded. ``_build_client``
keys off the same function, so SP-only mode (``FORCE_SP``) and the no-token
unattended/local path resolve to the SP here just as they do for
``get_auth_headers``.

Blocking vs. the event loop: the SDK is synchronous, and constructing a
``Config`` performs **network discovery** (the ``/.well-known/databricks-config``
probe). Both the construction (``workspace_client``) and the subsequent API
calls (``async_call``) are therefore offloaded onto the default executor, and
construction is wrapped in a **hard wall-clock deadline** — the SDK's timeout
settings are per-socket and do not cap retry sleeps or interrupt an in-flight
request, so a slow/unreachable host could otherwise stall the loop or hang a
caller. No synchronous network work ever runs on the event loop.
"""

import asyncio
import contextvars
import logging
import os
import threading
from contextlib import contextmanager
from typing import Callable, TypeVar

from databricks.sdk import WorkspaceClient
from databricks.sdk.config import Config

from server.config import _get_workspace_client, get_user_token, get_workspace_host
from server.user_agent import PRODUCT_VERSION, product_name

logger = logging.getLogger(__name__)

T = TypeVar("T")

# --- CWE-532: keep sensitive SDK response bodies out of the log ---------------
# The Databricks SDK transport logs full HTTP response bodies at DEBUG on the
# ``databricks.sdk`` logger (``databricks/sdk/_base_client.py::_record_request_log``),
# and its redactor (``round_trip_logger.py::_mask``) masks only a fixed set of
# field names — NOT SQL result rows, Genie answer rows, or a credential-response
# ``token``. So any SDK call that returns sensitive data would write it verbatim to
# the app log whenever this logger is at DEBUG (CWE-532). The old raw-aiohttp paths
# never logged the body. The body log is gated solely by ``logger.isEnabledFor(DEBUG)``
# and no Config knob disables it, so sensitive SDK calls run under
# ``_suppress_sdk_body_logging`` (lifted here from ``lakebase_client`` so every new
# SDK call site — SQL rows, Genie results, credentials — shares one guard).
_SDK_LOGGER_NAME = "databricks.sdk"

# Reference-counted suppression state, guarded by a lock because sensitive SDK
# calls CAN overlap (multiple viewers, concurrent probes / credential refreshes)
# and each runs the guard in its own worker thread. The lock serializes the
# enter/exit bookkeeping so the ``databricks.sdk`` level is lifted exactly once
# (on the first active call) and restored exactly once to its ORIGINAL value
# (after the last concurrent call exits) — never lifted mid-overlap, never left
# permanently changed. Without the refcount, one call restoring on exit would
# un-suppress the logger while another is still in flight (leaking its body) and
# could strand the level.
_sdk_log_lock = threading.Lock()
_sdk_log_state = {"count": 0, "saved_level": logging.NOTSET}


@contextmanager
def _suppress_sdk_body_logging():
    """Keep the ``databricks.sdk`` logger above DEBUG while ANY sensitive SDK call
    is active, so the SDK transport cannot DEBUG-log the (unredacted) response body
    — concurrency-safe across overlapping calls.

    Reference-counted under ``_sdk_log_lock``: the first concurrent entrant records
    the current level and (only if DEBUG is effective) raises it to INFO; the last
    to exit restores that saved level. The restore in ``finally`` runs even on
    exception. Higher-severity SDK logging keeps flowing and the logger is never
    muted globally or left modified past the final call. Applied inside the
    worker-thread SDK call (not on the event loop) so that even a call whose
    ``asyncio.wait_for`` times out and orphans its worker thread still suppresses a
    late response-body log."""
    sdk_logger = logging.getLogger(_SDK_LOGGER_NAME)
    with _sdk_log_lock:
        if _sdk_log_state["count"] == 0:
            _sdk_log_state["saved_level"] = sdk_logger.level
            if sdk_logger.getEffectiveLevel() < logging.INFO:
                sdk_logger.setLevel(logging.INFO)
        _sdk_log_state["count"] += 1
    try:
        yield
    finally:
        with _sdk_log_lock:
            _sdk_log_state["count"] -= 1
            if _sdk_log_state["count"] == 0:
                sdk_logger.setLevel(_sdk_log_state["saved_level"])

# Per-socket/retry bounds on a freshly-built client's work (Config discovery AND
# the actual API calls). The SDK's default retry budget (300 s) would otherwise
# let a worker thread sleep through retries for minutes on an unreachable host;
# these also match the tight per-socket budgets the hand-rolled ``aiohttp``
# sessions used for these metadata reads.
_CLIENT_HTTP_TIMEOUT_SECONDS = 30
_CLIENT_RETRY_TIMEOUT_SECONDS = 30

# Hard wall-clock deadline for building a client (construction + Config network
# discovery), enforced on the event-loop side via ``asyncio.wait_for``. Unlike the
# SDK's per-socket timeouts this bounds the *total* time the caller waits, so a
# slow/hanging discovery fails fast instead of sleeping through retries. The
# orphaned worker thread still winds down on its own (bounded by the retry budget
# above); the loop and the caller are freed at the deadline regardless.
CLIENT_BUILD_DEADLINE_SECONDS = 30


# Per-request override of the client HTTP timeout, threaded through the executor
# via the copied context. The SQL execution path needs a client whose per-socket
# HTTP timeout outlasts a server-side statement wait (up to 50 s) — the default
# 30 s would cut a waiting submit short — so it sets this to the old aiohttp
# ``sock_read=90`` budget. A contextvar (not a parameter) so ``_build_client``,
# which runs in a worker thread, picks it up without changing its signature.
_http_timeout_override: contextvars.ContextVar = contextvars.ContextVar(
    "sdk_http_timeout_override", default=None
)


def _effective_http_timeout() -> int:
    return _http_timeout_override.get() or _CLIENT_HTTP_TIMEOUT_SECONDS


def _bounded_config(**kwargs) -> Config:
    """A ``Config`` tagged with the current phase-qualified product + version and
    the bounded timeouts. Keyword args supply host/token/auth_type."""
    return Config(
        product=product_name(),
        product_version=PRODUCT_VERSION,
        http_timeout_seconds=_effective_http_timeout(),
        retry_timeout_seconds=_CLIENT_RETRY_TIMEOUT_SECONDS,
        **kwargs,
    )


def _pat_client(token: str) -> WorkspaceClient:
    """A PAT-authenticated client for ``token`` against the workspace host."""
    host = get_workspace_host()
    if not host:
        raise RuntimeError("DATABRICKS_HOST not configured")
    return WorkspaceClient(config=_bounded_config(host=host, token=token, auth_type="pat"))


def _sp_client() -> WorkspaceClient:
    """The app service-principal client, matching ``get_auth_headers``'s SP
    credential precedence exactly:

    1. an injected ``DATABRICKS_TOKEN`` (local dev / injected), else
    2. the resolved ``w.config.token`` on the cached client, else
    3. the SDK's own ``authenticate()``/OAuth — i.e. the cached client as-is.

    Steps 1-2 force a PAT client so that when OAuth credentials are *also*
    present the token still wins, identical to the pre-migration path (which sent
    the token before ever reaching ``authenticate()``)."""
    env_token = os.environ.get("DATABRICKS_TOKEN")
    if env_token:
        return _pat_client(env_token)
    cached = _get_workspace_client()
    config_token = getattr(cached.config, "token", None)
    if config_token:
        host = get_workspace_host() or cached.config.host
        return WorkspaceClient(config=_bounded_config(host=host, token=config_token, auth_type="pat"))
    # No token anywhere → OAuth/authenticate() via the shared cached client.
    return cached


def _build_client(force_sp: bool = False) -> WorkspaceClient:
    """Resolve the effective identity and construct the client.

    SYNCHRONOUS and performs network discovery (the ``Config`` probe), so it MUST
    run in a worker thread — never call it directly on the event loop. Reads the
    per-request contextvars (forwarded token, product phase); ``async_call``
    copies the context in, so this sees the right request's state and nothing
    leaks across requests or reused worker threads.
    """
    if not force_sp:
        token = get_user_token()
        if token:
            return _pat_client(token)  # OBO — run as the viewer
    return _sp_client()


async def workspace_client(
    force_sp: bool = False, *, http_timeout_seconds: int | None = None
) -> WorkspaceClient:
    """A ``WorkspaceClient`` bound to this request's effective identity, built off
    the event loop under a hard wall-clock deadline.

    Mirrors ``config.get_auth_headers(force_sp=...)`` — see the module docstring.
    Construction (including ``Config`` network discovery) runs in the executor so
    the loop is never blocked, and ``asyncio.wait_for`` caps the total wait so an
    unreachable/slow host fails fast rather than hanging.

    ``http_timeout_seconds`` overrides the per-socket HTTP timeout for the built
    client (PAT identities). The SQL execution path passes a larger value so a
    server-side statement wait isn't cut short by the tight default. The override
    is applied inside the worker-thread build via the copied context, so it is
    scoped to this construction and never leaks to other requests.
    """

    def _build() -> WorkspaceClient:
        token = (
            _http_timeout_override.set(http_timeout_seconds)
            if http_timeout_seconds
            else None
        )
        try:
            return _build_client(force_sp)
        finally:
            if token is not None:
                _http_timeout_override.reset(token)

    try:
        return await asyncio.wait_for(
            async_call(_build),
            timeout=CLIENT_BUILD_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError as e:
        raise RuntimeError(
            f"workspace client construction exceeded {CLIENT_BUILD_DEADLINE_SECONDS}s"
        ) from e


async def workspace_client_for_token(token: str) -> WorkspaceClient:
    """Build a tagged PAT client for an explicit token, regardless of FORCE_SP.

    Discovery runs off the loop; callers can bound construction plus their read.
    """
    return await asyncio.wait_for(
        async_call(_pat_client, token), timeout=CLIENT_BUILD_DEADLINE_SECONDS,
    )


async def async_call(fn: Callable[..., T], *args, **kwargs) -> T:
    """Run one synchronous SDK call on the default executor, off the event loop.

    The current context is copied into the worker thread so contextvars scoped
    to this request (the forwarded user token, the product phase, per-signal
    identity/query capture) stay visible to anything the call touches — and,
    because ``Context.run`` confines those values to this one invocation, a
    reused worker thread never leaks one request's token into another.

    The callable must **fully materialize** any lazy SDK iterator it returns
    (e.g. ``lambda: list(w.catalogs.list())``) so that iteration — which issues
    the paged HTTP reads — happens in the worker thread, not back on the event
    loop.
    """
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(None, lambda: ctx.run(fn, *args, **kwargs))


async def async_call_protected(fn: Callable[..., T], *args, **kwargs) -> T:
    """Like ``async_call``, but runs ``fn`` under ``_suppress_sdk_body_logging`` in
    the worker thread — for SDK calls whose response body is sensitive (SQL result
    rows, Genie answer rows, credentials). Keeps the CWE-532 guard on the same
    thread as the SDK HTTP call, so even a call whose caller-side ``asyncio.wait_for``
    times out and orphans this worker thread still suppresses a late body log.
    """
    def _guarded():
        with _suppress_sdk_body_logging():
            return fn(*args, **kwargs)

    return await async_call(_guarded)
