"""Lakebase persistence of admin overrides (#192): table ensure, round-trip, and
graceful degradation. No database — a fake pool stores what the app would write.

Mirrors tests/test_lakebase_history.py's fake-pool pattern.
"""
import asyncio
import datetime
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import pytest  # noqa: E402

from server import admin_settings as asettings  # noqa: E402
from server import effective_config as ec  # noqa: E402
from server import lakebase_client as lc  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_unsaved():
    asettings._unsaved_keys.clear()
    yield
    asettings._unsaved_keys.clear()


class _Conn:
    """Records executed SQL and stores upserted rows so a save/load round-trips."""

    def __init__(self):
        self.executed = []
        self.store = {}  # key -> (value_json, updated_by)

    async def execute(self, sql, *args):
        self.executed.append(sql)
        if sql.lstrip().startswith("INSERT"):
            key, value_json, updated_by = args
            self.store[key] = (value_json, updated_by)

    async def fetch(self, sql, *args):
        self.executed.append(sql)
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        return [
            {"key": k, "value": v[0], "updated_at": when, "updated_by": v[1]}
            for k, v in self.store.items()
        ]


class _ConnCtx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


def _enable(monkeypatch, conn, schema="genie_ontology_readiness"):
    async def _enabled():
        return True
    monkeypatch.setattr(asettings, "_enabled", _enabled)
    monkeypatch.setattr(lc, "_HISTORY_SCHEMA", schema)

    async def get_pool():
        return object()
    monkeypatch.setattr(lc, "get_pool", get_pool)
    monkeypatch.setattr(lc, "lakebase_connection", lambda pool: _ConnCtx(conn))


# --- table ensure -------------------------------------------------------------------

def test_ensure_table_is_schema_qualified(monkeypatch):
    conn = _Conn()
    for schema in ("public", "genie_ontology_readiness"):
        conn.executed.clear()
        _enable(monkeypatch, conn, schema)
        asyncio.run(asettings.ensure_table())
        table = f'"{schema}"."ontology_admin_settings"'
        assert any(f"CREATE TABLE IF NOT EXISTS {table}" in s for s in conn.executed)
        assert not any("CREATE TABLE IF NOT EXISTS ontology_admin_settings" in s for s in conn.executed)


# --- round-trip ---------------------------------------------------------------------

def test_save_then_load_round_trips_typed_values(monkeypatch):
    conn = _Conn()
    _enable(monkeypatch, conn)
    changes = {"FORCE_SP": True, "ASSESS_CATALOGS": ["sales", "marketing"], "GOR_MAX_RUN_SECONDS": 1800.0}
    assert asyncio.run(asettings.save_overrides(changes, updated_by="admin@example.com")) is True
    # Stored as JSON so booleans/lists/numbers survive.
    assert json.loads(conn.store["ASSESS_CATALOGS"][0]) == ["sales", "marketing"]

    rows = asyncio.run(asettings.load_rows())
    by_key = {r["key"]: r for r in rows}
    assert by_key["FORCE_SP"]["value"] is True
    assert by_key["ASSESS_CATALOGS"]["value"] == ["sales", "marketing"]
    assert by_key["GOR_MAX_RUN_SECONDS"]["value"] == 1800.0
    assert by_key["FORCE_SP"]["updated_by"] == "admin@example.com"

    overrides = asyncio.run(asettings.load_overrides())
    assert overrides == {"FORCE_SP": True, "ASSESS_CATALOGS": ["sales", "marketing"],
                         "GOR_MAX_RUN_SECONDS": 1800.0}


def test_upsert_updates_an_existing_key(monkeypatch):
    conn = _Conn()
    _enable(monkeypatch, conn)
    asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "a@example.com"))
    asyncio.run(asettings.save_overrides({"FORCE_SP": False}, "b@example.com"))
    rows = {r["key"]: r for r in asyncio.run(asettings.load_rows())}
    assert rows["FORCE_SP"]["value"] is False
    assert rows["FORCE_SP"]["updated_by"] == "b@example.com"


def test_stale_rows_for_retired_keys_are_dropped_on_load(monkeypatch):
    conn = _Conn()
    _enable(monkeypatch, conn)
    # A row for a key that is no longer runtime-adjustable must not resurrect it.
    conn.store["RETIRED_KEY"] = (json.dumps("x"), "old@example.com")
    conn.store["FORCE_SP"] = (json.dumps(True), "a@example.com")
    rows = {r["key"]: r for r in asyncio.run(asettings.load_rows())}
    assert "RETIRED_KEY" not in rows
    assert rows["FORCE_SP"]["value"] is True


# --- graceful degradation -----------------------------------------------------------

def test_degrades_when_lakebase_off(monkeypatch):
    async def _disabled():
        return False
    monkeypatch.setattr(asettings, "_enabled", _disabled)
    assert asyncio.run(asettings.saves_settings()) is False
    assert asyncio.run(asettings.load_rows()) == []
    assert asyncio.run(asettings.load_overrides()) == {}
    # A write with persistence off reports not-persisted and never raises.
    assert asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "x")) is False


def test_reload_from_store_applies_persisted_overrides(monkeypatch):
    conn = _Conn()
    _enable(monkeypatch, conn)
    ec.clear_overrides()
    try:
        asyncio.run(asettings.save_overrides({"PROBE_GENIE_MCP": True}, "admin@example.com"))
        asyncio.run(ec.reload_from_store())
        assert ec.probe_genie_mcp() is True
        assert ec.source("PROBE_GENIE_MCP") == "override"
    finally:
        ec.clear_overrides()


class _FailConn:
    async def execute(self, sql, *a):
        raise RuntimeError("permission denied for table")

    async def fetch(self, sql, *a):
        return []


def test_persistence_ok_reflects_write_failure_independent_of_connection(monkeypatch):
    # A connected deployment whose write fails (e.g. a table-permission error) must
    # report persistence as NOT ok — connection availability alone is not success.
    asettings._unsaved_keys.clear()
    _enable(monkeypatch, _FailConn())
    assert asyncio.run(asettings.saves_settings()) is True       # connection is "available"
    assert asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "x")) is False
    assert asyncio.run(asettings.persistence_ok()) is False      # but write health is degraded

    # A later successful write of the SAME key clears the degraded state.
    _enable(monkeypatch, _Conn())
    assert asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "x")) is True
    assert asyncio.run(asettings.persistence_ok()) is True
    asettings._unsaved_keys.clear()


def test_a_successful_unrelated_save_does_not_mask_an_earlier_failed_key(monkeypatch):
    # #192 edge case: FORCE_SP write fails (memory-only), then an unrelated BRAND_NAME
    # write succeeds. Persistence must STILL report not-fully-persisted, because
    # FORCE_SP is still only in memory and would vanish on restart.
    asettings._unsaved_keys.clear()
    _enable(monkeypatch, _FailConn())
    assert asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "a")) is False

    _enable(monkeypatch, _Conn())
    assert asyncio.run(asettings.save_overrides({"BRAND_NAME": "Acme"}, "b")) is True
    # The unrelated success must not clear FORCE_SP's outstanding unsaved state.
    assert asettings._unsaved_keys == {"FORCE_SP"}
    assert asyncio.run(asettings.persistence_ok()) is False

    # Saving FORCE_SP itself finally clears the degradation.
    assert asyncio.run(asettings.save_overrides({"FORCE_SP": True}, "a")) is True
    assert asyncio.run(asettings.persistence_ok()) is True
    asettings._unsaved_keys.clear()


def test_reload_from_store_never_raises_on_error(monkeypatch):
    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(asettings, "load_overrides", boom)
    ec.clear_overrides()
    asyncio.run(ec.reload_from_store())  # must not raise
    assert ec.current_overrides() == {}
