"""Unity Catalog workspace-catalog binding resolution.

Determines which catalogs are accessible from a given set of workspaces, so the
catalog-metadata pillars can scope to the catalogs actually tied to the workspaces
the user selected (instead of one pinned catalog or every account catalog).

A catalog is accessible from a workspace when it is either:
  * OPEN (``isolation_mode = OPEN``) — reachable from every workspace, or
  * ISOLATED and explicitly bound to that workspace (READ_ONLY or READ_WRITE).

Uses the Unity Catalog SDK (no system table exposes bindings):
  WorkspaceClient.catalogs.list()                          → name + isolation_mode
  WorkspaceClient.workspace_bindings.get_bindings("catalog", n) → [{binding_type, workspace_id}]

These run through ``server.sdk_client.workspace_client()`` — i.e. on-behalf-of
the forwarded viewer when a viewer token is present, otherwise as the app SP,
with **no** ``force_sp`` override and **no** SP retry — so resolution uses
whatever identity the app already has, exactly as the previous REST path did.

Reading bindings can require elevated privilege; callers treat a ``None`` result
as "couldn't resolve" and fall back to enumerating SP-visible catalogs.
"""

import asyncio
import logging
from typing import Optional

from server.sdk_client import async_call, workspace_client
from server.sql_client import record_rest_identity, execute_sql

logger = logging.getLogger(__name__)

# Never part of a customer's own data estate — excluded from binding resolution.
_INTERNAL = {"system", "__databricks_internal", "samples", "hive_metastore"}
_BINDINGS_CONCURRENCY = 8


def _access_from_binding_type(bt: str) -> str:
    return "READ_WRITE" if str(bt).upper().endswith("READ_WRITE") else "READ"


def _isolation_str(mode) -> str:
    """Normalize the SDK ``IsolationMode`` enum (or ``None``) to the short string
    the REST API returned and the pure decision logic / UI badge expect:
    ``'OPEN'`` | ``'ISOLATED'``. The SDK enum's value is the long form
    (``ISOLATION_MODE_ISOLATED``); strip the prefix so callers compare against
    ``'ISOLATED'`` exactly as before. Defaults to ``'OPEN'`` (the REST default)."""
    if mode is None:
        return "OPEN"
    value = getattr(mode, "value", mode)
    return str(value).upper().replace("ISOLATION_MODE_", "") or "OPEN"


def _binding_type_str(bt) -> str:
    """The SDK ``WorkspaceBindingBindingType`` enum's string value (or ``bt`` as a
    string). ``_access_from_binding_type`` matches the ``...READ_WRITE`` suffix, so
    both the long (``BINDING_TYPE_READ_WRITE``) and bare (``READ_WRITE``) forms work."""
    return str(getattr(bt, "value", bt) or "")


def _select_accessible(
    catalogs_meta: list[dict],
    bindings_by_catalog: dict[str, list[dict]],
    workspace_ids: set[str],
) -> list[dict]:
    """Pure decision: which catalogs are accessible from ``workspace_ids``.

    OPEN catalogs are always accessible; ISOLATED catalogs only when bound to one
    of the workspaces. Returns [{name, access, isolation}] where access is
    'OPEN' | 'READ' | 'READ_WRITE' (the strongest matching binding wins).
    """
    out = []
    for c in catalogs_meta:
        name = c.get("name")
        if not name or name in _INTERNAL:
            continue
        isolation = (c.get("isolation_mode") or "OPEN").upper()
        if isolation != "ISOLATED":
            out.append({"name": name, "access": "OPEN", "isolation": isolation})
            continue
        access = None
        for b in bindings_by_catalog.get(name, []):
            if str(b.get("workspace_id")) in workspace_ids:
                a = _access_from_binding_type(b.get("binding_type", ""))
                if a == "READ_WRITE" or access is None:
                    access = a
        if access:
            out.append({"name": name, "access": access, "isolation": isolation})
    return out


async def _list_catalogs_meta(wc) -> Optional[list[dict]]:
    """``[{name, isolation_mode}]`` for non-internal catalogs read with client
    ``wc``, or ``None`` if the catalogs API can't be read with that identity.

    Returns ``None`` (not ``[]``) on any failure — the SDK call raising (e.g. a
    403 for a viewer/SP without metastore read) — so callers fall back to SQL
    enumeration exactly as before."""
    try:
        catalogs = await async_call(lambda: list(wc.catalogs.list()))
    except Exception as e:
        logger.info("catalogs list unavailable (%s); caller falls back", type(e).__name__)
        return None
    return [
        {"name": c.name, "isolation_mode": _isolation_str(c.isolation_mode)}
        for c in catalogs
        if c.name and c.name not in _INTERNAL
    ]


async def _client_or_none():
    """Build the request's effective-identity client, or ``None`` when one can't
    be made (no workspace host, or construction/discovery exceeds the hard
    deadline) — caller then falls back to enumeration. Construction is offloaded
    off the event loop inside ``workspace_client``."""
    try:
        return await workspace_client()
    except Exception as e:
        logger.info("no workspace client for binding resolution (%s); caller falls back", type(e).__name__)
        return None


async def accessible_catalogs(workspace_ids: set[str]) -> Optional[list[dict]]:
    """Catalogs accessible from ``workspace_ids`` per UC bindings, or None if the
    catalog/binding APIs can't be read (caller falls back to enumeration)."""
    wc = await _client_or_none()
    if wc is None:
        return None
    catalogs_meta = await _list_catalogs_meta(wc)
    if catalogs_meta is None:
        return None
    if not catalogs_meta:
        return []

    # Only ISOLATED catalogs need a bindings lookup (OPEN is reachable from all).
    isolated = [c["name"] for c in catalogs_meta if c["isolation_mode"] == "ISOLATED"]
    sem = asyncio.Semaphore(_BINDINGS_CONCURRENCY)

    async def _bindings(name: str) -> tuple[str, list[dict]]:
        async with sem:
            # A failed per-catalog bindings read is swallowed to an empty list (the
            # affected isolated catalog is then silently omitted from the scoped
            # list) — the documented, pre-existing degradation for this path.
            try:
                rows = await async_call(
                    lambda: list(wc.workspace_bindings.get_bindings("catalog", name))
                )
            except Exception:
                return name, []
            return name, [
                {"binding_type": _binding_type_str(b.binding_type), "workspace_id": b.workspace_id}
                for b in rows
            ]

    results = await asyncio.gather(*(_bindings(n) for n in isolated)) if isolated else []
    bindings_by_catalog = dict(results)

    record_rest_identity()
    return _select_accessible(catalogs_meta, bindings_by_catalog, {str(w) for w in workspace_ids})


async def all_catalogs() -> Optional[list[dict]]:
    """All non-internal catalogs on the metastore (name + isolation), access 'ALL'.
    Used when the workspace filter isn't a specific include selection. None on failure."""
    wc = await _client_or_none()
    if wc is None:
        return None
    catalogs_meta = await _list_catalogs_meta(wc)
    if catalogs_meta is None:
        return None
    record_rest_identity()
    return [
        {"name": c["name"], "access": "ALL", "isolation": c["isolation_mode"]}
        for c in catalogs_meta
    ]


async def sql_enumerate_catalogs() -> list[dict]:
    """SQL fallback catalog list when the UC REST APIs can't be read (the common
    case for an app service principal without metastore-admin). Returns
    [{name, access:'ALL', isolation:'UNKNOWN'}] — no binding info, but enough to
    populate a manual catalog filter. Excludes internal/`__`-prefixed catalogs."""
    rows = []
    try:
        rows = await execute_sql("SELECT catalog_name AS c FROM system.information_schema.catalogs")
    except Exception:
        try:
            rows = await execute_sql("SHOW CATALOGS")
        except Exception:
            return []
    names = [(r.get("c") if isinstance(r, dict) and "c" in r else list(r.values())[0]) for r in rows]
    return [
        {"name": n, "access": "ALL", "isolation": "UNKNOWN"}
        for n in names
        if n and n not in _INTERNAL and not str(n).startswith("__")
    ]
