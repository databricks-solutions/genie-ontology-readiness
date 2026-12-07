"""Durable persistence of admin-set runtime overrides in Lakebase (issue #192).

Mirrors the snapshots/plans pattern: one app/workspace-global table, created via
``ensure_table()`` from ``lakebase_client.start_history()``, living in the schema
chosen at startup (``public`` for existing installs, else
``genie_ontology_readiness``). No-ops gracefully when Lakebase is disabled or
unavailable so the app still runs stateless — overrides then live only in memory
for the session (the admin API reports them as non-persistent).

The overrides are keyed by setting key (one effective config per deployment), not
per user, because they change assessment behavior for everyone. Each row records
who last changed it (``updated_by``, a resolved principal) for audit. Values are
stored as JSONB so booleans / numbers / string lists round-trip; the typed
coercion/validation is owned by ``effective_config``.
"""

import json
import logging

from server.config import USE_LAKEBASE

logger = logging.getLogger(__name__)

_TABLE = "ontology_admin_settings"

# Keys whose effective override is NOT durably stored — because a write failed or
# persistence was off when they were set. Tracked PER KEY (not a single global flag)
# so a later successful save of one key can't mask another key that is still
# memory-only: persistence is reported healthy only when EVERY effective override is
# durably stored. A successful save removes its keys from the set; a failed/offline
# save adds them. Reset to empty on process start (anything not durable is lost on a
# restart anyway, and ``reload_from_store`` repopulates memory from durable rows).
_unsaved_keys: set[str] = set()


def _table() -> str:
    """The schema-qualified settings table (the schema is chosen at startup)."""
    from server.lakebase_client import history_table
    return history_table(_TABLE)


async def _enabled() -> bool:
    if not USE_LAKEBASE:
        return False
    try:
        from server.lakebase_client import is_available
        return is_available()
    except Exception:
        return False


async def saves_settings() -> bool:
    """True when admin overrides are persisted (Lakebase is on and connected)."""
    return await _enabled()


async def persistence_ok() -> bool:
    """The single authoritative persistence health signal the API reports.

    True only when Lakebase is enabled/connected AND there are no outstanding
    memory-only overrides — i.e. every effective override is durably stored. A
    failed INSERT (table-permission error, dropped connection) leaves its keys
    unsaved, so the panel keeps showing degraded on the failing PUT and on later
    GETs — even if an unrelated key is saved successfully afterwards — until the
    failed key itself is durably written.
    """
    return (await _enabled()) and not _unsaved_keys


async def ensure_table() -> None:
    if not await _enabled():
        return
    from server.lakebase_client import get_pool, lakebase_connection
    pool = await get_pool()
    if pool is None:
        return
    async with lakebase_connection(pool) as conn:
        await conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {_table()} (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_by TEXT
                )"""
        )


async def load_rows() -> list[dict]:
    """Every stored override as ``{key, value, updated_by, updated_at}``, for the API.

    Returns ``[]`` when persistence is off/unavailable. Rows for keys that are no
    longer runtime-adjustable are dropped so a stale row can never resurrect a
    retired setting.
    """
    if not await _enabled():
        return []
    try:
        from server.effective_config import is_runtime_key
        from server.lakebase_client import get_pool, lakebase_connection
        pool = await get_pool()
        if pool is None:
            return []
        async with lakebase_connection(pool) as conn:
            rows = await conn.fetch(
                f"SELECT key, value, updated_at, updated_by FROM {_table()}"
            )
        out = []
        for r in rows:
            if not is_runtime_key(r["key"]):
                continue
            value = r["value"]
            if isinstance(value, str):
                value = json.loads(value)
            out.append({
                "key": r["key"],
                "value": value,
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                "updated_by": r["updated_by"],
            })
        return out
    except Exception as e:
        logger.warning(f"load_rows failed: {e}")
        return []


async def load_overrides() -> dict:
    """The stored overrides as ``{key: value}`` (value already JSON-decoded)."""
    return {row["key"]: row["value"] for row in await load_rows()}


async def save_overrides(changes: dict, updated_by: str | None) -> bool:
    """Upsert each ``{key: value}`` in ``changes``; returns True when persisted.

    Values must already be the coerced/validated typed values (``effective_config``
    owns validation). Returns False when Lakebase is off/unavailable or a write
    fails — the caller has already applied the change in memory, so the override
    still takes effect for the session; False just means it will not survive a
    restart. Never raises.
    """
    keys = set(changes or {})
    if not changes:
        return await _enabled()
    if not await _enabled():
        _unsaved_keys.update(keys)  # memory-only: not durable
        return False
    try:
        from server.lakebase_client import get_pool, lakebase_connection
        pool = await get_pool()
        if pool is None:
            _unsaved_keys.update(keys)
            return False
        async with lakebase_connection(pool) as conn:
            for key, value in changes.items():
                await conn.execute(
                    f"""INSERT INTO {_table()} (key, value, updated_at, updated_by)
                            VALUES ($1, $2::jsonb, now(), $3)
                        ON CONFLICT (key) DO UPDATE
                            SET value = EXCLUDED.value,
                                updated_at = now(),
                                updated_by = EXCLUDED.updated_by""",
                    key,
                    json.dumps(value),
                    updated_by,
                )
        _unsaved_keys.difference_update(keys)  # these keys are now durable
        return True
    except Exception as e:
        logger.warning(f"save_overrides failed: {e}")
        _unsaved_keys.update(keys)
        return False
