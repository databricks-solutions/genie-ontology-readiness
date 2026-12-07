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

# The last observed write outcome, so persistence health reflects ACTUAL write success
# — not merely that a connection is available. ``None`` = not yet attempted (treated as
# healthy while enabled), ``True`` = last write succeeded, ``False`` = last write failed
# (e.g. a table-permission error or a dropped connection). Set by ``save_overrides`` and
# reported by ``persistence_ok``, so a failed save degrades the panel on this PUT *and*
# on subsequent GETs until a write succeeds again.
_write_healthy: bool | None = None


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

    True only when Lakebase is enabled/connected AND the last write did not fail.
    A failed INSERT (table-permission error, dropped connection) flips this False so
    the panel shows the degraded state on the failing PUT and on later GETs, rather
    than falsely reporting "saved" from mere connection availability.
    """
    return (await _enabled()) and _write_healthy is not False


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
    global _write_healthy
    if not changes:
        return await _enabled()
    if not await _enabled():
        return False
    try:
        from server.lakebase_client import get_pool, lakebase_connection
        pool = await get_pool()
        if pool is None:
            _write_healthy = False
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
        _write_healthy = True
        return True
    except Exception as e:
        logger.warning(f"save_overrides failed: {e}")
        _write_healthy = False
        return False
