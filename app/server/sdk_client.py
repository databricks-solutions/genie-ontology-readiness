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
* otherwise → the shared app **service-principal** client (local CLI profile or
  the Databricks Apps SP).

Why this mirrors the REST path exactly: the single source of truth for "is this
an OBO read or an SP read" is ``config.get_user_token()`` — it returns ``None``
under ``FORCE_SP`` and when no viewer token was forwarded. ``workspace_client``
keys off the same function, so SP-only mode (``FORCE_SP``) and the no-token
unattended/local path resolve to the SP here just as they do for
``get_auth_headers``.

The SDK is synchronous; ``async_call`` bridges one SDK call onto the event
loop's default executor with the current context copied, so the app's async
request path is never blocked.
"""

import asyncio
import contextvars
import logging
from typing import Callable, TypeVar

from databricks.sdk import WorkspaceClient
from databricks.sdk.config import Config

from server.config import _get_workspace_client, get_user_token, get_workspace_host
from server.user_agent import PRODUCT_VERSION, product_name

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Bound a per-request OBO client's work. Constructing a ``Config`` probes the
# host's ``/.well-known/databricks-config`` discovery endpoint (best-effort); the
# SDK's default retry budget (300 s) would otherwise block construction for
# minutes if the host were unreachable. These bounds also cap the actual API
# calls, in line with the tight per-socket budgets the hand-rolled ``aiohttp``
# sessions used for these metadata reads (so failures degrade promptly to the
# caller's fallback rather than hanging a worker).
_OBO_HTTP_TIMEOUT_SECONDS = 30
_OBO_RETRY_TIMEOUT_SECONDS = 30


def workspace_client(force_sp: bool = False) -> WorkspaceClient:
    """A ``WorkspaceClient`` bound to this request's effective identity.

    Mirrors ``config.get_auth_headers(force_sp=...)``: the viewer's forwarded
    token (OBO) when one is present and SP-only mode is not in force, else the
    app service principal. ``get_user_token()`` returns ``None`` under the
    ``FORCE_SP`` deploy knob, so SP-only mode is honored here exactly as it is
    for the REST path.

    The returned client is tagged with the current context's phase-qualified
    product name and the release version, so the SDK stamps the same descriptive
    ``User-Agent`` the hand-rolled sessions did via ``with_ua()``.
    """
    if not force_sp:
        token = get_user_token()
        if token:
            host = get_workspace_host()
            if not host:
                raise RuntimeError("DATABRICKS_HOST not configured for an OBO client")
            cfg = Config(
                host=host,
                token=token,
                auth_type="pat",
                product=product_name(),
                product_version=PRODUCT_VERSION,
                http_timeout_seconds=_OBO_HTTP_TIMEOUT_SECONDS,
                retry_timeout_seconds=_OBO_RETRY_TIMEOUT_SECONDS,
            )
            return WorkspaceClient(config=cfg)
    # SP-only override, no forwarded token, or local dev → the shared, cached
    # service-principal (or CLI-profile) client.
    return _get_workspace_client()


async def async_call(fn: Callable[..., T], *args, **kwargs) -> T:
    """Run one synchronous SDK call on the default executor, off the event loop.

    The current context is copied into the worker thread so contextvars scoped
    to this request (the forwarded user token, the product phase, per-signal
    identity/query capture) stay visible to anything the call touches.

    The callable must **fully materialize** any lazy SDK iterator it returns
    (e.g. ``lambda: list(w.catalogs.list())``) so that iteration — which issues
    the paged HTTP reads — happens in the worker thread, not back on the event
    loop.
    """
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(None, lambda: ctx.run(fn, *args, **kwargs))
