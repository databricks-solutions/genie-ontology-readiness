"""Configuration and authentication for Databricks SQL Warehouse, Lakebase, and Genie.

This app reads the *customer's existing* environment to assess Genie Ontology
readiness. It does not seed demo data.

Auth is on-behalf-of-user (OBO) by default:
  - When Databricks Apps **user authorization** is enabled and a user token is
    forwarded (``x-forwarded-access-token``), every signal runs as the
    **logged-in user**, inheriting their Unity Catalog permissions — so the app
    SP need not be granted on every catalog. The per-request token is held in a
    contextvar.
  - If an OBO read fails (e.g. the viewer lacks a grant the SP holds, such as
    system tables), ``execute_sql`` transparently **falls back to the app SP**.
  - ``get_auth_headers(force_sp=True)`` is the SP-only override, for reads the
    OBO token can't perform (Genie REST API — not covered by the ``sql`` scope;
    Lakebase credential minting — the SP owns the Postgres role).
  - With no forwarded token (local dev / unattended / scheduled), reads run as
    the SP directly.
"""

import math
import os
import logging
import contextvars
from databricks.sdk import WorkspaceClient

from server.doc_links import cloud_from_host
from server.runtime_config import resolve_use_lakebase, resolve_workspace_id
from server.user_agent import PRODUCT_NAME, PRODUCT_VERSION

logger = logging.getLogger(__name__)

# Per-request forwarded end-user token (Databricks Apps on-behalf-of-user auth).
# Set by the request handler from the ``x-forwarded-access-token`` header; unset
# (None) for local dev or when user authorization isn't enabled → SP is used.
_user_token: contextvars.ContextVar = contextvars.ContextVar("user_token", default=None)


def set_user_token(token: str | None) -> None:
    """Record the forwarded end-user token for the current request context."""
    _user_token.set(token or None)


def get_user_token() -> str | None:
    """The forwarded end-user token for this request, or None when OBO is not the
    effective identity.

    Under the effective ``force_sp`` — a per-request ``force_sp`` override
    (:mod:`server.behavior_flags`) layered over the admin-persisted override and the
    deploy-time ``FORCE_SP`` default (:mod:`server.effective_config`) — OBO is disabled,
    so we report None even if a token was forwarded. This makes the effective
    ``force_sp`` a single source of truth: every identity decision keyed off this — auth
    headers (SQL *and* REST reads via get_auth_headers), the SP source-resolution cache,
    and the identity-aware user messaging — treats the SP as the identity. The effective
    value composes a per-request override (behavior_flags) over the admin-persisted
    override over the deployed env default, so an admin can switch SP-only mode on or off
    at runtime through this one chokepoint (issue #192).
    """
    from server.behavior_flags import effective, force_sp_override
    from server.effective_config import force_sp as effective_force_sp

    if effective(force_sp_override(), effective_force_sp()):
        return None
    return _user_token.get()

# Detect if running inside Databricks Apps
IS_DATABRICKS_APP = bool(os.environ.get("DATABRICKS_APP_NAME"))

# SQL Warehouse ID (used for all assessment queries)
WAREHOUSE_ID = os.environ.get("DATABRICKS_WAREHOUSE_ID", "")

# Default catalog/schema context for the Statement Execution API. Assessment
# queries are fully qualified (system.information_schema.*), so these are just
# a sane default execution context.
CATALOG = os.environ.get("CATALOG_NAME", "system")
SCHEMA = os.environ.get("SCHEMA_NAME", "information_schema")

# Comma-separated list of catalogs to assess. Empty = assess all catalogs the
# SP can see (excluding system/internal catalogs).
ASSESS_CATALOGS = [
    c.strip() for c in os.environ.get("ASSESS_CATALOGS", "").split(",") if c.strip()
]

# Opt-in: assess UC Knowledge Pages (business-concept definitions) as an extra
# Domains & Stewardship signal (#127). Off by default — when off the app makes NO
# Pages API calls and emits NO Pages signals, so behaviour is unchanged. When on it
# runs best-effort, listing Pages as the app service principal (the forwarded viewer
# token is `sql`-scoped only and can't call the knowledge API). An unfiltered Pages
# list needs account-level MANAGE DISCOVER on the SP — the same grant as Domains. See
# README / CLAUDE.md. An unreadable Pages API never lowers the Domains score.
ASSESS_UC_PAGES = os.environ.get("ASSESS_UC_PAGES", "false").lower() == "true"

# Deploy-time identity override. When true, EVERY read runs as the app service
# principal and OBO is never attempted, even if a viewer token is forwarded.
# Off by default (OBO-first with SP fallback — see sql_client.execute_sql). Set
# via the FORCE_SP env in app.yaml, e.g. to guarantee consistent, workspace-wide
# system-table signals regardless of the viewer's grants.
FORCE_SP = os.environ.get("FORCE_SP", "false").lower() == "true"

# Opt-in: run a best-effort, DIAGNOSTIC-ONLY live Genie-MCP answer-quality probe as
# part of the Genie pillar (#91). Off by default — when off the app makes NO MCP
# calls, emits NO MCP signals, and the Genie pillar behaves exactly as before. When
# on, the probe runs only in the DEFERRED enrichment phase (never on the scored
# critical path): for each standalone agent it asks a few of the agent's own sample /
# benchmark questions against the agent's per-agent managed MCP server
# (POST /api/2.0/mcp/genie/{space_id}), on-behalf-of the viewer with an SP fallback,
# selecting the agent's `query_space_*` tool, and records only solid, structure-derived
# booleans / counts / latency per question (answered, a tool-level failure, or a
# transport/protocol unavailable) — never any answer text, structured value, or row
# values, and it does not guess SQL-generated / clarification. The results are NOT scored: they
# never change genie_usage_score or the pillar score. Requires the `genie` user scope
# on the app (databricks.yml) and, for the question source, CAN_EDIT on the agent; the
# workspace must have the Genie managed-MCP preview enabled. See README / CLAUDE.md.
PROBE_GENIE_MCP = os.environ.get("PROBE_GENIE_MCP", "false").lower() == "true"


def env_seconds(name: str, default: float) -> float:
    """A positive, finite number of seconds from env ``name``, else ``default``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not math.isfinite(value) or value <= 0:
        logger.warning("%s=%r is not a positive, finite number of seconds; using %s", name, raw, default)
        return default
    return value


# Hard cap on one background assessment run (see assessment/runs.py). Scan time
# grows with the number of columns, so a very large metastore can take most of an
# hour. A run whose result cannot be saved (history off) and that nothing reads is
# cancelled after 90 s instead (the no-reader stop).
MAX_RUN_SECONDS = env_seconds("GOR_MAX_RUN_SECONDS", 3 * 60 * 60)

# Lakebase toggle — only used to persist assessment snapshots over time.
# Defaults OFF so the app deploys stateless into any workspace.
# auto (default) = on when a Lakebase host is attached (the lakebase-db resource
# supplies LAKEBASE_HOST); true / false force it. See runtime_config.py.
USE_LAKEBASE = resolve_use_lakebase(os.environ.get("USE_LAKEBASE", "auto"), os.environ.get("LAKEBASE_HOST", ""))

# Workspace id (for building deep links into the customer's workspace UI). Falls back
# to the id the Apps runtime injects.
WORKSPACE_ID, _WORKSPACE_ID_SOURCE = resolve_workspace_id(
    os.environ.get("WORKSPACE_ID", ""), os.environ.get("DATABRICKS_WORKSPACE_ID", ""))

# Optional Genie agent to test answer quality against (pillar 5)
GENIE_SPACE_ID = os.environ.get("GENIE_SPACE_ID", "")

# Brand shown in the app shell (header subtitle, help). A runtime-adjustable
# behavior setting; the deployed default comes from the BRAND_NAME env.
BRAND_NAME = os.environ.get("BRAND_NAME", "Databricks")

# Preferred default Foundation Model API model for the Plan/Chat surfaces. A
# runtime-adjustable behavior setting; the deployed default comes from the
# GOR_DEFAULT_MODEL env (falling back to a current Claude Sonnet endpoint). The
# resolver still verifies the id against the workspace's live serving endpoints,
# so a default that the workspace does not serve degrades to the live list.
DEFAULT_MODEL = os.environ.get("GOR_DEFAULT_MODEL", "databricks-claude-sonnet-4-6")

# Admin allowlist for the in-app Admin panel (issue #192). Comma-separated list of
# principals (the forwarded-identity emails ``resolve_principal`` returns) who may
# EDIT runtime-adjustable settings. Deploy-time-only (set in app.yaml / env); it is
# NOT itself runtime-adjustable, so the panel can never widen who administers it —
# no privilege-escalation path. Empty in a deployed app means nobody can edit (the
# panel is read-only for everyone) until an admin is configured; local development
# (not a Databricks App) is always treated as admin so the panel is usable offline.
ADMIN_PRINCIPALS = frozenset(
    e.strip().lower() for e in os.environ.get("GOR_ADMIN_PRINCIPALS", "").split(",") if e.strip()
)


def is_admin(principal: str | None) -> bool:
    """Whether ``principal`` (a resolved forwarded identity) may edit admin settings.

    Local dev (outside Databricks Apps) is always admin. In a deployed app, only the
    configured ``GOR_ADMIN_PRINCIPALS`` may edit; with none configured the panel is
    read-only for everyone — a safe default that never escalates privilege.
    """
    if not IS_DATABRICKS_APP:
        return True
    if not ADMIN_PRINCIPALS:
        return False
    return (principal or "").strip().lower() in ADMIN_PRINCIPALS

# The Genie Conversation API is not covered by the ``sql`` user_api_scope, so a
# forwarded viewer token cannot call it unless the workspace also grants a Genie
# scope. The app therefore used to run EVERY Genie test as the app service
# principal — which holds SELECT on every assessed catalog. That let any viewer
# ask a question and receive rows from tables they have no grant on: a privilege
# escalation straight into whatever the warehouse holds.
#
# The test now runs on-behalf-of the viewer whenever a viewer token is forwarded,
# so the answer reflects that person's own grants. This knob decides what happens
# when no viewer token exists — which is the normal case unless the workspace has
# enabled user authorization for the app.
#
# Default true preserves the previous behaviour exactly: fall back to the service
# principal and answer the question. Set it to false to make the app decline
# instead, for a deployment where viewers must never see more than their own
# grants allow. Every fallback logs a warning naming the identity that served it.
GENIE_ALLOW_SP_FALLBACK = os.environ.get("GENIE_ALLOW_SP_FALLBACK", "false").lower() == "true"

# Cache workspace client to avoid repeated creation
_workspace_client = None


def _get_workspace_client() -> WorkspaceClient:
    """Get or create a cached WorkspaceClient."""
    global _workspace_client
    if _workspace_client is None:
        if IS_DATABRICKS_APP:
            logger.info("Creating WorkspaceClient for Databricks App environment")
            _workspace_client = WorkspaceClient(product=PRODUCT_NAME, product_version=PRODUCT_VERSION)
        else:
            profile = os.environ.get("DATABRICKS_CLI_PROFILE", "")
            logger.info(f"Creating WorkspaceClient with profile: {profile}")
            _workspace_client = WorkspaceClient(
                profile=profile, product=PRODUCT_NAME, product_version=PRODUCT_VERSION
            )
        logger.info(f"WorkspaceClient host: {_workspace_client.config.host}")
        logger.info(f"WorkspaceClient auth_type: {_workspace_client.config.auth_type}")
    return _workspace_client


def get_workspace_host() -> str:
    """Get workspace host URL with https:// prefix."""
    host = os.environ.get("DATABRICKS_HOST", "")
    if host:
        if not host.startswith("http"):
            host = f"https://{host}"
        return host

    try:
        w = _get_workspace_client()
        host = w.config.host or ""
        if host and not host.startswith("http"):
            host = f"https://{host}"
        return host
    except Exception as e:
        logger.error(f"Could not get workspace host: {e}")
        return ""


_cloud_provider: str | None = None


def get_cloud_provider() -> str:
    """The cloud this workspace runs on (``aws`` | ``azure`` | ``gcp``), for
    routing documentation links to the right cloud's docs.

    ``DATABRICKS_CLOUD`` overrides detection (a safety valve when host parsing
    fails, and how the value is forced in tests); otherwise it is inferred from
    the workspace host. Cached — the cloud is constant for the app's lifetime.
    """
    global _cloud_provider
    if _cloud_provider is None:
        override = os.environ.get("DATABRICKS_CLOUD", "").strip().lower()
        if override in ("aws", "azure", "gcp"):
            _cloud_provider = override
        else:
            _cloud_provider = cloud_from_host(get_workspace_host())
    return _cloud_provider


def reset_cloud_provider_cache() -> None:
    """Clear the cached cloud so the next ``get_cloud_provider()`` re-detects.

    The cloud is constant in a deployed app, so it is resolved once and cached.
    Tests (and any code that sets ``DATABRICKS_CLOUD`` or the host after the first
    call) need a way to force re-detection; without this the first call's value
    sticks for the whole process, making the per-cloud routing helpers untestable.
    """
    global _cloud_provider
    _cloud_provider = None


def get_auth_headers(force_sp: bool = False) -> dict:
    """Get authorization headers -- works locally and in Databricks Apps.

    Returns a dict like {"Authorization": "Bearer <token>"}.

    On-behalf-of-user: unless ``force_sp`` is set (or the ``FORCE_SP`` deploy knob
    is on, which get_user_token() reflects), a forwarded end-user token is used so
    the read runs with the viewer's permissions. ``force_sp=True`` always uses the
    app service principal (the SP-only override — e.g. Genie REST / Lakebase). The
    OBO-first-with-SP-fallback policy for SQL lives in ``sql_client.execute_sql``.
    """
    # On-behalf-of-user (Databricks Apps user authorization). get_user_token()
    # returns None under the FORCE_SP override, so REST reads that call this
    # directly (Genie/domains/serving) also honor SP-only mode — not just execute_sql.
    if not force_sp:
        user_token = get_user_token()
        if user_token:
            return {"Authorization": f"Bearer {user_token}"}

    # Direct token (local dev or injected)
    token = os.environ.get("DATABRICKS_TOKEN")
    if token:
        return {"Authorization": f"Bearer {token}"}

    # OAuth via SDK (Databricks Apps service principal)
    try:
        w = _get_workspace_client()
        if w.config.token:
            return {"Authorization": f"Bearer {w.config.token}"}
        headers = w.config.authenticate()
        if headers:
            return headers
    except Exception as e:
        logger.error(f"Could not get auth headers: {e}")

    return {}
