"""Request-scoped workspace filter for the assessment.

The activity-based signals (Genie Agents, Adoption, Domains top-accessed) read
account-level system tables (``system.access.audit``, ``system.query.history``,
``system.access.table_lineage``) that all carry a ``workspace_id``. On a shared
metastore those reads would otherwise count every workspace in the account. The
UI lets the user pick which workspaces are in scope (searchable include/exclude,
defaulting to the deployed workspace); the assess route records that choice here
and the probes turn it into a parameterized SQL predicate.

Metastore-scoped signals (UC Foundation, Metadata, Relationships, Metrics, and
the Domains tag proxy) read ``information_schema``/tags, which are NOT
workspace-attributable — the filter does not apply to them, and the UI says so.

Scoped to the current task context exactly like the OBO token and progress sink:
the assess handler calls ``set_workspace_filter`` before dispatching probes, and
contextvars are copied into each probe task, so a probe reads the filter without
any change to its call signature.
"""

import contextvars

# Requested filter: include/exclude with ids, mode="all", or None (app workspace).
_workspace_filter: contextvars.ContextVar = contextvars.ContextVar("workspace_filter", default=None)

# Explicit per-request catalog scope for the metadata pillars (from the catalog
# filter). None → derive from workspace bindings / enumerate (see probes).
_catalog_scope: contextvars.ContextVar = contextvars.ContextVar("catalog_scope", default=None)


def set_catalog_scope(catalogs: list | None) -> None:
    """Record the per-request catalog scope (a list of catalog names), or None to
    let the metadata pillars derive scope from workspace bindings / enumeration."""
    if not catalogs:
        _catalog_scope.set(None)
        return
    names = [str(c).strip() for c in catalogs if str(c).strip()]
    _catalog_scope.set(names or None)


def get_catalog_scope() -> list | None:
    """The active per-request catalog scope, or None."""
    return _catalog_scope.get()


# Optional schema allowlist. Only applied when the catalog scope is a single
# catalog (the UI only offers the picker in that case). None → all schemas.
_schema_scope: contextvars.ContextVar = contextvars.ContextVar("schema_scope", default=None)


def set_schema_scope(schemas: list | None) -> None:
    """Record a per-request schema allowlist, or None to assess every schema."""
    if not schemas:
        _schema_scope.set(None)
        return
    names = [str(s).strip() for s in schemas if str(s).strip()]
    _schema_scope.set(names or None)


def get_schema_scope() -> list | None:
    """The active per-request schema allowlist, or None."""
    return _schema_scope.get()


def set_workspace_filter(f: dict | None) -> None:
    """Record the requested filter; only mode='all' explicitly opts out of scoping."""
    _workspace_filter.set(f)


def resolve_workspace_filter(f: dict | None) -> dict | None:
    """Resolve empty input to this app's workspace, independently of SQL identity.

    If runtime workspace discovery is unavailable, an empty include scope fails
    closed in workspace_predicate rather than accidentally scanning the account.
    """
    from server.config import WORKSPACE_ID

    f = f or {}
    if f.get("mode") == "all":
        return None
    ids = [str(x).strip() for x in (f.get("workspace_ids") or []) if str(x).strip()]
    if not ids:
        return {"mode": "include", "workspace_ids": [str(WORKSPACE_ID)] if WORKSPACE_ID else []}
    return {"mode": "exclude" if f.get("mode") == "exclude" else "include", "workspace_ids": ids}


def get_workspace_filter() -> dict | None:
    """The resolved filter, or None for explicit all-workspaces intent."""
    return resolve_workspace_filter(_workspace_filter.get())


def is_multi_workspace() -> bool:
    """True when more than one workspace is explicitly in scope — the signal to
    add a per-workspace dimension to the activity drill-downs. An exclude filter
    (or an explicit all filter) leaves the scope open-ended, which also counts as multi."""
    f = get_workspace_filter()
    if f is None:
        return True  # explicit all → account-wide, so many workspaces
    if f["mode"] == "exclude":
        return True
    return len(f["workspace_ids"]) > 1


def workspace_predicate(column: str = "workspace_id", prefix: str = "wsf") -> tuple[str, dict]:
    """Build a parameterized ``AND ... IN/NOT IN (...)`` fragment for the active
    filter, plus the params dict to merge into the ``execute_sql`` call.

    Returns ("", {}) when no filter is active (all workspaces). The column is cast
    to STRING so a numeric ``workspace_id`` (audit/query.history/table_lineage) and
    the string ids from ``system.access.workspaces_latest`` compare consistently.
    A trailing space keeps it safe to interpolate mid-WHERE.
    """
    f = get_workspace_filter()
    if not f:
        return "", {}
    ids = f["workspace_ids"]
    if not ids:
        return "AND 1 = 0 ", {}
    params = {f"{prefix}_{i}": v for i, v in enumerate(ids)}
    placeholders = ", ".join(f":{k}" for k in params)
    op = "NOT IN" if f["mode"] == "exclude" else "IN"
    return f"AND CAST({column} AS STRING) {op} ({placeholders}) ", params
