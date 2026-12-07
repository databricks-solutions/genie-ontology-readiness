"""The effective-config seam (#192): precedence, coercion/validation, and the views.

Precedence is admin override → deployed env default (read live from server.config).
Writes reject unknown and deploy-time keys. Deploy-time view never leaks a secret.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from server import effective_config as ec  # noqa: E402
import server.config as config  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_overrides():
    ec.clear_overrides()
    yield
    ec.clear_overrides()


# --- precedence ---------------------------------------------------------------------

def test_default_is_the_deployed_config_value():
    assert ec.force_sp() == config.FORCE_SP
    assert ec.source("FORCE_SP") == "default"


def test_override_wins_over_the_deployed_default(monkeypatch):
    # Even when the deployed default is flipped, a saved override takes precedence.
    monkeypatch.setattr(config, "FORCE_SP", True)
    assert ec.force_sp() is True            # no override yet → default
    ec.set_overrides({"FORCE_SP": False})
    assert ec.force_sp() is False           # override wins
    assert ec.source("FORCE_SP") == "override"


def test_a_changed_env_default_still_shows_when_no_override(monkeypatch):
    monkeypatch.setattr(config, "PROBE_GENIE_MCP", True)
    assert ec.probe_genie_mcp() is True
    assert ec.source("PROBE_GENIE_MCP") == "default"


def test_catalogs_default_is_copied_not_shared(monkeypatch):
    monkeypatch.setattr(config, "ASSESS_CATALOGS", ["sales"])
    got = ec.assess_catalogs()
    got.append("mutated")
    assert config.ASSESS_CATALOGS == ["sales"]  # the module default is untouched


# --- coercion / validation ----------------------------------------------------------

def test_bool_coercion_accepts_strings_and_bools():
    assert ec.coerce("FORCE_SP", "true") is True
    assert ec.coerce("FORCE_SP", "false") is False
    assert ec.coerce("FORCE_SP", True) is True
    with pytest.raises(ValueError):
        ec.coerce("FORCE_SP", "maybe")


def test_catalog_list_coercion_strips_dedupes_and_validates():
    assert ec.coerce("ASSESS_CATALOGS", "a, b , a") == ["a", "b"]
    assert ec.coerce("ASSESS_CATALOGS", ["x", "y"]) == ["x", "y"]
    with pytest.raises(ValueError):
        ec.coerce("ASSESS_CATALOGS", ["bad name!"])


def test_seconds_must_be_positive_and_finite():
    assert ec.coerce("GOR_MAX_RUN_SECONDS", "3600") == 3600.0
    for bad in ("0", "-5", "nan", "inf", "x"):
        with pytest.raises(ValueError):
            ec.coerce("GOR_MAX_RUN_SECONDS", bad)


def test_genie_space_id_must_be_hex_or_empty():
    assert ec.coerce("GENIE_SPACE_ID", "01abCD9988") == "01abCD9988"
    assert ec.coerce("GENIE_SPACE_ID", "") == ""
    with pytest.raises(ValueError):
        ec.coerce("GENIE_SPACE_ID", "not-hex-zz")


def test_model_and_brand_validation():
    assert ec.coerce("DEFAULT_MODEL", "databricks-claude-sonnet-4-6") == "databricks-claude-sonnet-4-6"
    with pytest.raises(ValueError):
        ec.coerce("DEFAULT_MODEL", "")
    with pytest.raises(ValueError):
        ec.coerce("DEFAULT_MODEL", "has spaces")
    assert ec.coerce("BRAND_NAME", " Acme ") == "Acme"
    with pytest.raises(ValueError):
        ec.coerce("BRAND_NAME", "   ")
    with pytest.raises(ValueError):
        ec.coerce("BRAND_NAME", "two\nlines")


def test_bool_coercion_is_strict_about_numbers():
    assert ec.coerce("FORCE_SP", 1) is True
    assert ec.coerce("FORCE_SP", 0) is False
    for bad in (2, -1, 1.0, 0.5):
        with pytest.raises(ValueError):
            ec.coerce("FORCE_SP", bad)


def test_rejects_credential_shaped_values_in_free_text_and_identifier_fields():
    # Built by concatenation so no contiguous secret literal exists in this source
    # (the repo compliance scan would flag a real-looking token).
    secrets = [
        "dapi" + "a" * 32,
        "ghp_" + "a" * 36,
        "github_pat_" + "a" * 24,
        "AKIA" + "A" * 16,
        "xoxb" + "-" + "1" * 8 + "-" + "a" * 10,
        "AIza" + "a" * 35,
        "Bearer " + "a" * 30,
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    ]
    for key in ("BRAND_NAME", "DEFAULT_MODEL", "GENIE_SPACE_ID"):
        for sec in secrets:
            with pytest.raises(ValueError):
                ec.coerce(key, sec)
    # Catalog list items are rejected too (a token can look like an identifier).
    for sec in secrets:
        with pytest.raises(ValueError):
            ec.coerce("ASSESS_CATALOGS", [sec])


def test_unknown_key_is_rejected():
    with pytest.raises(KeyError):
        ec.coerce("NOT_A_SETTING", 1)
    with pytest.raises(KeyError):
        ec.get("NOT_A_SETTING")


def test_deploy_time_key_is_not_a_runtime_key():
    assert ec.is_runtime_key("FORCE_SP") is True
    assert ec.is_runtime_key("USE_LAKEBASE") is False
    assert ec.is_runtime_key("WAREHOUSE_ID") is False


# --- loading stored overrides -------------------------------------------------------

def test_set_overrides_drops_unknown_and_invalid_rows():
    ec.set_overrides({"NOPE": 1, "FORCE_SP": "true", "GOR_MAX_RUN_SECONDS": "-1"})
    # NOPE (unknown) and the negative seconds (invalid) are dropped; FORCE_SP survives coerced.
    assert ec.current_overrides() == {"FORCE_SP": True}


# --- views ------------------------------------------------------------------------

def test_describe_runtime_lists_every_setting_with_value_source_and_audit():
    ec.set_overrides({"PROBE_GENIE_MCP": True})
    audit = {"PROBE_GENIE_MCP": {"updated_by": "admin@example.com", "updated_at": "2026-01-01T00:00:00+00:00"}}
    rows = {r["key"]: r for r in ec.describe_runtime(audit)}
    assert set(rows) == set(ec.runtime_keys())
    probe = rows["PROBE_GENIE_MCP"]
    assert probe["value"] is True and probe["source"] == "override"
    assert probe["updated_by"] == "admin@example.com"
    # A non-overridden one reports the default and carries no audit.
    assert rows["FORCE_SP"]["source"] == "default"
    assert "updated_by" not in rows["FORCE_SP"]


def test_security_sensitive_flags_are_marked():
    rows = {r["key"]: r for r in ec.describe_runtime()}
    assert rows["FORCE_SP"]["sensitive"] is True
    assert rows["GENIE_ALLOW_SP_FALLBACK"]["sensitive"] is True
    assert rows["BRAND_NAME"]["sensitive"] is False


def test_deploy_time_view_is_present_and_never_leaks_a_token(monkeypatch):
    monkeypatch.setenv("DATABRICKS_TOKEN", "super-secret-token-value")
    rows = {r["key"]: r for r in ec.describe_deploy_time()}
    assert "USE_LAKEBASE" in rows and "WAREHOUSE_ID" in rows and "DATABRICKS_TOKEN" in rows
    # The token is reported by presence only — its value never appears.
    assert rows["DATABRICKS_TOKEN"]["value"] == "set"
    for r in rows.values():
        assert "super-secret-token-value" not in str(r["value"])
        assert r["key"] not in ec.runtime_keys()  # nothing editable leaks in here
