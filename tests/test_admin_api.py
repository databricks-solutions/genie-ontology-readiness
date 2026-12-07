"""The admin settings API (#192): GET shape, PUT happy-path + validation + the
admin guard, and graceful degradation when Lakebase is off.

The route handlers are called directly with a resolved principal (the FastAPI
dependency is just ``resolve_principal``), as tests/test_config_health.py does for
the config route.
"""
import asyncio
import sys
from pathlib import Path

from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from server import effective_config as ec  # noqa: E402
from server import admin_settings as asettings  # noqa: E402
from server import lakebase_client as lc  # noqa: E402
import server.config as config  # noqa: E402
from server.routes import admin as admin_route  # noqa: E402


def _setup(monkeypatch, *, is_app=False, admins=frozenset(), persisted=False, stored_rows=None):
    ec.clear_overrides()
    # Models list is an SDK call — stub it.
    async def _models():
        return [{"id": "databricks-claude-sonnet-4-6"}, {"id": "databricks-meta-llama"}]
    monkeypatch.setattr(admin_route, "list_available_models", _models)

    # Persistence layer — stubbed so no database is needed. ``persistence_ok`` is the
    # authoritative health signal the GET payload reports (write health, not mere
    # connection availability); ``saves_settings`` is kept for callers that use it.
    async def _saves():
        return persisted
    monkeypatch.setattr(asettings, "saves_settings", _saves)
    monkeypatch.setattr(asettings, "persistence_ok", _saves)

    async def _rows():
        return list(stored_rows or [])
    monkeypatch.setattr(asettings, "load_rows", _rows)

    saved = {}

    async def _save(changes, updated_by):
        saved["changes"] = changes
        saved["updated_by"] = updated_by
        return persisted
    monkeypatch.setattr(asettings, "save_overrides", _save)

    # Admin gate inputs.
    monkeypatch.setattr(config, "IS_DATABRICKS_APP", is_app)
    monkeypatch.setattr(config, "ADMIN_PRINCIPALS", frozenset(admins))
    return saved


def _get(principal):
    return asyncio.run(admin_route.get_admin_settings(principal=principal))


def _put(principal, body):
    return asyncio.run(admin_route.put_admin_settings(principal=principal, body=body))


# --- GET ---------------------------------------------------------------------------

def test_get_returns_runtime_and_deploy_time_sections(monkeypatch):
    _setup(monkeypatch)
    try:
        out = _get("local-dev")
        assert {s["key"] for s in out["runtime_settings"]} == set(ec.runtime_keys())
        assert any(s["key"] == "USE_LAKEBASE" for s in out["deploy_time_settings"])
        assert out["can_edit"] is True  # local dev
        assert out["persistence"]["persisted"] is False
        assert "databricks-claude-sonnet-4-6" in out["model_options"]
    finally:
        ec.clear_overrides()


def test_get_marks_can_edit_false_for_non_admin_in_deployed_app(monkeypatch):
    _setup(monkeypatch, is_app=True, admins={"admin@example.com"})
    out_admin = _get("admin@example.com")
    out_viewer = _get("viewer@example.com")
    assert out_admin["can_edit"] is True
    assert out_viewer["can_edit"] is False


# --- PUT happy path ----------------------------------------------------------------

def test_put_applies_and_persists_an_override(monkeypatch):
    saved = _setup(monkeypatch, persisted=True)
    try:
        out = _put("local-dev", {"settings": {"PROBE_GENIE_MCP": True}})
        assert out["applied"] == ["PROBE_GENIE_MCP"]
        assert out["persistence"]["persisted"] is True
        assert saved["changes"] == {"PROBE_GENIE_MCP": True}
        # It takes effect immediately through the seam.
        assert ec.probe_genie_mcp() is True
    finally:
        ec.clear_overrides()


def test_put_coerces_string_values(monkeypatch):
    _setup(monkeypatch, persisted=True)
    try:
        out = _put("local-dev", {"settings": {"FORCE_SP": "true", "ASSESS_CATALOGS": "a, b"}})
        assert set(out["applied"]) == {"FORCE_SP", "ASSESS_CATALOGS"}
        assert ec.force_sp() is True
        assert ec.assess_catalogs() == ["a", "b"]
    finally:
        ec.clear_overrides()


# --- PUT validation ----------------------------------------------------------------

def _status(resp):
    return resp.status_code if isinstance(resp, JSONResponse) else 200


def test_put_rejects_unknown_key(monkeypatch):
    _setup(monkeypatch)
    resp = _put("local-dev", {"settings": {"NOPE": 1}})
    assert _status(resp) == 400
    assert b"Unknown setting" in resp.body


def test_put_rejects_deploy_time_key(monkeypatch):
    _setup(monkeypatch)
    resp = _put("local-dev", {"settings": {"USE_LAKEBASE": True}})
    assert _status(resp) == 400
    assert b"deploy-time-only" in resp.body
    assert ec.current_overrides() == {}  # nothing applied


def test_put_rejects_invalid_value_and_applies_nothing(monkeypatch):
    _setup(monkeypatch)
    resp = _put("local-dev", {"settings": {"PROBE_GENIE_MCP": True, "GOR_MAX_RUN_SECONDS": -1}})
    assert _status(resp) == 400
    assert b"Invalid value for GOR_MAX_RUN_SECONDS" in resp.body
    # All-or-nothing: the valid key in the same request was NOT applied.
    assert ec.current_overrides() == {}


def test_put_rejects_empty_body(monkeypatch):
    _setup(monkeypatch)
    assert _status(_put("local-dev", {"settings": {}})) == 400
    assert _status(_put("local-dev", None)) == 400


# --- admin guard -------------------------------------------------------------------

def test_put_forbidden_for_non_admin(monkeypatch):
    _setup(monkeypatch, is_app=True, admins={"admin@example.com"})
    resp = _put("viewer@example.com", {"settings": {"PROBE_GENIE_MCP": True}})
    assert _status(resp) == 403
    assert ec.current_overrides() == {}  # no change leaked through


def test_put_allowed_for_configured_admin(monkeypatch):
    _setup(monkeypatch, is_app=True, admins={"admin@example.com"}, persisted=True)
    try:
        out = _put("admin@example.com", {"settings": {"PROBE_GENIE_MCP": True}})
        assert out["applied"] == ["PROBE_GENIE_MCP"]
    finally:
        ec.clear_overrides()


# --- graceful degradation ----------------------------------------------------------

def test_put_with_persistence_off_applies_in_memory_and_reports_not_persisted(monkeypatch):
    _setup(monkeypatch, persisted=False)
    try:
        out = _put("local-dev", {"settings": {"BRAND_NAME": "Acme"}})
        assert out["persistence"]["persisted"] is False  # clearly non-persistent
        assert out["applied"] == ["BRAND_NAME"]
        assert ec.brand_name() == "Acme"       # still takes effect this session
    finally:
        ec.clear_overrides()


def test_put_reports_not_persisted_when_the_write_fails_despite_a_connection(monkeypatch):
    # The authoritative persisted flag reflects ACTUAL write success, not connection
    # availability: a connected deployment whose INSERT fails must not read as "saved".
    _setup(monkeypatch, persisted=True)  # persistence_ok stub = connected/healthy

    async def _save_fail(changes, updated_by):
        return False
    monkeypatch.setattr(asettings, "save_overrides", _save_fail)
    try:
        out = _put("local-dev", {"settings": {"PROBE_GENIE_MCP": True}})
        assert out["persistence"]["persisted"] is False  # write result wins over connection
        assert ec.probe_genie_mcp() is True              # still applied in memory
    finally:
        ec.clear_overrides()


class _CtxConn:
    """A fake Lakebase connection whose INSERT fails only for FORCE_SP."""

    async def execute(self, sql, *a):
        if a and a[0] == "FORCE_SP":
            raise RuntimeError("permission denied for table")

    async def fetch(self, sql, *a):
        return []


class _Ctx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


def test_put_response_reflects_aggregate_persistence_not_just_this_write(monkeypatch):
    # #192 PUT-bypass regression (exercised through the route with the REAL
    # persistence layer + a fake pool): FORCE_SP fails to save (memory-only), then an
    # unrelated BRAND_NAME saves fine. The SECOND PUT's response must STILL report
    # persistence.persisted=False, because FORCE_SP is still only in memory — so the
    # PUT response and a later GET agree and the panel keeps the degraded banner.
    ec.clear_overrides()
    asettings._unsaved_keys.clear()

    async def _models():
        return []
    monkeypatch.setattr(admin_route, "list_available_models", _models)
    monkeypatch.setattr(config, "IS_DATABRICKS_APP", False)  # admin in local dev

    async def _enabled():
        return True
    monkeypatch.setattr(asettings, "_enabled", _enabled)
    monkeypatch.setattr(lc, "_HISTORY_SCHEMA", "genie_ontology_readiness")

    async def _get_pool():
        return object()
    monkeypatch.setattr(lc, "get_pool", _get_pool)
    monkeypatch.setattr(lc, "lakebase_connection", lambda pool: _Ctx(_CtxConn()))

    try:
        out1 = _put("admin", {"settings": {"FORCE_SP": True}})
        assert out1["persistence"]["persisted"] is False      # the failed write
        out2 = _put("admin", {"settings": {"BRAND_NAME": "Acme"}})
        assert out2["persistence"]["persisted"] is False      # FORCE_SP still unsaved
        assert asettings._unsaved_keys == {"FORCE_SP"}
    finally:
        ec.clear_overrides()
        asettings._unsaved_keys.clear()


def test_concurrent_writes_keep_memory_and_store_consistent(monkeypatch):
    # The memory+store update is serialized, so interleaved PUTs of the SAME key can't
    # leave the effective value and the persisted value disagreeing (last writer wins
    # for both). Asymmetric sleeps would reorder completion without the lock.
    ec.clear_overrides()

    async def _models():
        return []
    monkeypatch.setattr(admin_route, "list_available_models", _models)
    monkeypatch.setattr(config, "IS_DATABRICKS_APP", False)  # admin in local dev

    store: dict = {}

    async def _rows():
        return [{"key": k, "value": v, "updated_by": "x", "updated_at": None} for k, v in store.items()]
    monkeypatch.setattr(asettings, "load_rows", _rows)

    async def _pok():
        return True
    monkeypatch.setattr(asettings, "persistence_ok", _pok)

    async def _save(changes, updated_by):
        # The first writer (FORCE_SP=True) persists LAST; without the lock this would
        # make the store's last value True while memory's last value is False.
        await asyncio.sleep(0.02 if changes.get("FORCE_SP") else 0.0)
        store.update(changes)
        return True
    monkeypatch.setattr(asettings, "save_overrides", _save)

    async def run():
        await asyncio.gather(
            admin_route.put_admin_settings(principal="a", body={"settings": {"FORCE_SP": True}}),
            admin_route.put_admin_settings(principal="b", body={"settings": {"FORCE_SP": False}}),
        )
    try:
        asyncio.run(run())
        # Effective (memory) value and the persisted value agree.
        assert ec.current_overrides()["FORCE_SP"] == store["FORCE_SP"]
    finally:
        ec.clear_overrides()
