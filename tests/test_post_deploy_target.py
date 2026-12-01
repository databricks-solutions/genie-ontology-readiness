"""Unit tests for the per-environment app-name resolution in scripts/post_deploy.py.

These pin the isolation guarantee behind the DABs hardening: a deploy to one
target must resolve ONLY that target's app name, never another environment's
(above all never the bare prod name for a dev/stg deploy), and an explicit
APP_NAME env must never redirect the run. They also pin the exact
`bundle summary` JSON key path resolve_app_name() depends on, so a CLI/shape
drift that would make the "read the name back from the bundle" guarantee inert
fails a test instead of silently always using the fallback.

Contributor previews are NOT a bundle target (scripts/preview.sh deploys a
gor-pr-<slug> app directly from a Git ref), so post_deploy.py has no preview
plumbing to test here — see tests/test_preview.py.
"""
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import post_deploy  # noqa: E402


def _bundle_summary(name):
    return {"resources": {"apps": {"ontology_readiness": {"name": name}}}}


def test_valid_targets_matches_yaml():
    config = yaml.safe_load((Path(__file__).resolve().parent.parent / "databricks.yml").read_text())
    assert set(post_deploy.VALID_TARGETS) == set(config["targets"])
    assert "preview" not in post_deploy.VALID_TARGETS  # previews are not a bundle target


def test_fallback_prod_is_bare(monkeypatch):
    monkeypatch.setattr(post_deploy, "TARGET", "prod")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness"


def test_fallback_dev_stg_are_suffixed(monkeypatch):
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness-dev"
    monkeypatch.setattr(post_deploy, "TARGET", "stg")
    assert post_deploy._fallback_app_name() == "genie-ontology-readiness-stg"


def test_resolve_reads_bundle_summary(monkeypatch):
    """The bundle summary is the source of truth (pins the JSON key path)."""
    monkeypatch.setattr(post_deploy, "TARGET", "stg")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json",
                        lambda *a: _bundle_summary("genie-ontology-readiness-stg"))
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-stg"


def test_resolve_falls_back_to_target_never_prod(monkeypatch):
    """If bundle summary can't be read, a dev deploy must NOT resolve to prod."""
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json", lambda *a: None)
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-dev"


def test_resolve_ignores_explicit_app_name_env(monkeypatch):
    """A stale APP_NAME (e.g. the prod name) must never redirect a dev deploy."""
    monkeypatch.setattr(post_deploy, "TARGET", "dev")
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "")
    monkeypatch.setattr(post_deploy, "cli_json",
                        lambda *a: _bundle_summary("genie-ontology-readiness-dev"))
    monkeypatch.setenv("APP_NAME", "genie-ontology-readiness")  # stale prod name
    assert post_deploy.resolve_app_name() == "genie-ontology-readiness-dev"


@pytest.mark.parametrize("target", ["dev", "stg", "prod"])
def test_summary_threads_only_warehouse(monkeypatch, target):
    monkeypatch.setattr(post_deploy, "TARGET", target)
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "warehouse")
    name = "genie-ontology-readiness" + (f"-{target}" if target != "prod" else "")

    def summary(*args):
        assert args == ("bundle", "summary", "-t", target, "--var", "warehouse_id=warehouse")
        return _bundle_summary(name)

    monkeypatch.setattr(post_deploy, "cli_json", summary)
    assert post_deploy.resolve_app_name() == name


@pytest.mark.parametrize("target", ["dev", "stg", "prod"])
@pytest.mark.parametrize("run_rc", [0, 1])
def test_bundle_publish_threads_warehouse(monkeypatch, target, run_rc):
    """Exercise the real publish path with all external calls stubbed."""
    for key in ("APP_NAME", "WAREHOUSE_ID", "USE_LAKEBASE", "LAKEBASE_INSTANCE",
                "LAKEBASE_DATABASE", "LAKEBASE_SSL_MODE"):
        monkeypatch.setattr(post_deploy, key, getattr(post_deploy, key))
    monkeypatch.setattr(post_deploy, "PROFILE", "test-profile")
    monkeypatch.setattr(post_deploy, "TARGET", target)
    monkeypatch.setattr(post_deploy, "WAREHOUSE_ID", "warehouse")
    name = "genie-ontology-readiness" + (f"-{target}" if target != "prod" else "")
    monkeypatch.setattr(post_deploy, "cli_json", lambda *args: _bundle_summary(name))
    monkeypatch.setattr(post_deploy, "_get_app", lambda name: None)
    values = post_deploy.deploy_settings.resolve(
        {"WAREHOUSE_ID": "warehouse"}, {}, {},
        {"USE_LAKEBASE": "false", "LAKEBASE_SSL_MODE": "verify-full"})
    monkeypatch.setattr(post_deploy, "resolve_settings", lambda live: values)
    monkeypatch.setattr(post_deploy, "render_app_yml", lambda values: None)
    grants = []
    monkeypatch.setattr(post_deploy.subprocess, "run", lambda *args, **kwargs: grants.append(args))
    calls = []

    def cli(*args, **kwargs):
        calls.append(args)
        return run_rc if args[:2] == ("bundle", "run") else 0

    monkeypatch.setattr(post_deploy, "cli", cli)
    post_deploy._main()
    assert len(grants) == 1  # dev/stg/prod always apply the SP read grants

    var_args = ("--var=warehouse_id=warehouse",)
    assert [args for args in calls if args[0] == "bundle"] == [
        ("bundle", "deploy", "-t", target, *var_args),
        ("bundle", "run", "ontology_readiness", "-t", target, *var_args),
    ]


@pytest.mark.parametrize("target", ["dev", "stg", "prod"])
def test_render_keeps_lakebase_valuefrom(monkeypatch, tmp_path, target):
    original = (post_deploy.APP_DIR / "app.yaml").read_text()
    config = tmp_path / "app.yaml"
    config.write_text(original)
    monkeypatch.setattr(post_deploy, "APP_CONFIG", config)
    monkeypatch.setattr(post_deploy, "ORIGINAL_APP_CONFIG", original)
    monkeypatch.setattr(post_deploy, "TARGET", target)
    monkeypatch.setattr(post_deploy, "USE_LAKEBASE", False)
    values = post_deploy.deploy_settings.resolve({}, {}, {}, {})
    post_deploy.render_app_yml(values)
    rendered = yaml.safe_load(config.read_text())
    entries = {entry["name"]: entry for entry in rendered["env"]}
    assert entries["USE_LAKEBASE"]["value"] == "false"
    assert entries["DATABRICKS_WAREHOUSE_ID"]["valueFrom"] == "sql-warehouse"
    assert entries["LAKEBASE_HOST"]["valueFrom"] == "lakebase-db"


@pytest.mark.parametrize("target", ["dev", "stg", "prod"])
def test_cli_cmd_preserves_local_cache(monkeypatch, tmp_path, target):
    monkeypatch.setattr(post_deploy, "TARGET", target)
    monkeypatch.setattr(post_deploy, "APP_DIR", tmp_path / "app")
    cache = tmp_path / ".databricks" / "bundle" / "preview"
    cache.mkdir(parents=True)
    state = cache / "terraform.tfstate"
    state.write_text("local state")
    for action in ("summary", "deploy", "destroy"):
        post_deploy._cli_cmd("bundle", action, "-t", target)
        assert state.read_text() == "local state"
