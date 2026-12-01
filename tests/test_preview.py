"""Offline tests of contributor preview selection and Git-deploy command orchestration.

A preview is a full Databricks Apps deploy of gor-pr-<slug> from a Git ref, so the Apps
platform builds the frontend server-side — these tests assert the deploy shells out to the
Apps CLI (create/deploy/delete) and NEVER to a local npm build, a bundle, or post_deploy.py.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import preview  # noqa: E402

REPO_GIT_URL = "https://github.com/databricks-solutions/genie-ontology-readiness.git"


@pytest.mark.parametrize("inputs, expected", [
    ({"pr": "00159", "slug": "ignored", "branch": "ignored"}, "159"),
    ({"slug": " feature-pr "}, "feature-pr"),
    ({"slug": "a"}, "a"),
    ({"branch": "Feature/Test_Branch"}, "feature-test-branch"),
    ({"branch": "--Fix///BUG--"}, "fix-bug"),
    ({"slug": "a" * 23}, "a" * 23),
])
def test_derive_slug(inputs, expected):
    assert preview.derive_slug(**inputs) == expected


@pytest.mark.parametrize("inputs", [
    {"pr": "0"}, {"pr": "-1"}, {"pr": "12x"}, {"slug": ""}, {"slug": " \t"},
    {"slug": "-"}, {"slug": "-a"}, {"slug": "a-"}, {"slug": "ABC"}, {"slug": "a_b"}, {"slug": "Feature/X"}, {"slug": "a" * 24},
    {"branch": "HEAD"}, {"branch": ""}, {"branch": "///"}, {"branch": "long/" * 10},
])
def test_invalid_slug(inputs):
    with pytest.raises(ValueError):
        preview.derive_slug(**inputs)


@pytest.mark.parametrize("raw, expected", [
    ("https://github.com/org/repo.git", "https://github.com/org/repo.git"),
    ("https://github.com/org/repo", "https://github.com/org/repo.git"),
    ("git@github.com:org/repo.git", "https://github.com/org/repo.git"),
    ("ssh://git@github.com/org/repo.git", "https://github.com/org/repo.git"),
    ("https://github.com/org/repo/", "https://github.com/org/repo.git"),
])
def test_normalize_git_url(raw, expected):
    assert preview.normalize_git_url(raw) == expected


def test_normalize_git_url_empty_errors():
    with pytest.raises(ValueError):
        preview.normalize_git_url("")


def _mock(monkeypatch, env, *, exists=False, auth_ok=True, isatty=True,
          confirm="y", fail=None, pr_head="pr-head-branch"):
    """Install a fake subprocess.run + stdin and return the recorded (cmd, kwargs) calls."""
    monkeypatch.setattr(preview.os, "environ", dict(env))
    monkeypatch.setattr(preview.sys.stdin, "isatty", lambda: isatty)
    monkeypatch.setattr("builtins.input", lambda *a: confirm)
    calls = []
    created = {"done": False}

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if fail and fail(cmd):
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        rc, out, err = 0, "", ""
        if cmd[:3] == ["git", "branch", "--show-current"]:
            out = "feature/My_PR\n"
        elif cmd[:4] == ["git", "remote", "get-url", "origin"]:
            out = "git@github.com:databricks-solutions/genie-ontology-readiness.git\n"
        elif cmd[:3] == ["gh", "pr", "view"]:
            out = pr_head + "\n"
        elif cmd[:3] == ["databricks", "current-user", "me"]:
            rc, err = (0, "") if auth_ok else (1, "auth unavailable")
        elif cmd[:3] == ["databricks", "apps", "get"]:
            if exists or created["done"]:
                rc, out = 0, json.dumps({"url": "https://preview.example.test"})
            else:
                rc, out = 1, ""  # not created yet -> create path
        elif cmd[:3] == ["databricks", "apps", "create"]:
            created["done"] = True
        cp = subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, cmd, output=out, stderr=err)
        return cp

    monkeypatch.setattr(preview.subprocess, "run", run)
    return calls


def _cmds(calls):
    return [cmd for cmd, _ in calls]


def _json_body(calls):
    """The --json body passed to `apps create`."""
    for cmd, _ in calls:
        if cmd[:3] == ["databricks", "apps", "create"]:
            return json.loads(cmd[cmd.index("--json") + 1])
    raise AssertionError("no apps create call recorded")


def test_deploy_creates_git_app_built_server_side(monkeypatch, capsys):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh-123"}, exists=False)
    preview.main(["deploy", "--pr", "159", "--profile", "contributor"])
    cmds = _cmds(calls)
    # No local build, no bundle, no post_deploy — the platform builds the frontend server-side.
    assert all(c[0] != "npm" for c in cmds)
    assert all("post_deploy.py" not in " ".join(c) for c in cmds)
    assert all(not (c[:2] == ["databricks", "bundle"]) for c in cmds)
    # Orchestration: auth -> existence check -> create -> deploy(from git) -> share -> url.
    assert cmds[0] == ["databricks", "current-user", "me", "--profile", "contributor", "--output", "json"]
    assert ["databricks", "apps", "create", "gor-pr-159", "--no-compute", "--json",
            json.dumps(_json_body(calls)), "--profile", "contributor"] in [list(c) for c in cmds]
    deploy = next(c for c in cmds if c[:3] == ["databricks", "apps", "deploy"])
    assert deploy == ["databricks", "apps", "deploy", "gor-pr-159", "--git-branch", "pr-head-branch",
                      "--git-source-code-path", "app", "--profile", "contributor"]
    assert any(c[:3] == ["databricks", "apps", "update-permissions"] for c in cmds)
    body = _json_body(calls)
    assert body["name"] == "gor-pr-159"
    assert body["git_repository"] == {"url": REPO_GIT_URL, "provider": "gitHub", "auto_deploy": False}
    assert body["git_source"] == {"branch": "pr-head-branch", "source_code_path": "app"}
    assert body["resources"] == [{"name": "sql-warehouse",
                                  "sql_warehouse": {"id": "wh-123", "permission": "CAN_USE"}}]
    assert body["user_api_scopes"] == ["sql"]
    assert "caller_credential_id" not in body["git_repository"]
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_existing_app_redeploys_without_create(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, exists=True)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_branch_override_and_credential(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh", "GIT_CREDENTIAL_ID": "42",
                                "GIT_URL": "ignored"}, exists=False)
    preview.main(["deploy", "--slug", "my-preview", "--branch", "topic/x",
                  "--git-url", "https://github.com/me/fork", "--git-provider", "gitLab"])
    body = _json_body(calls)
    assert body["git_source"]["branch"] == "topic/x"
    assert body["git_repository"]["url"] == "https://github.com/me/fork.git"
    assert body["git_repository"]["provider"] == "gitLab"
    assert body["git_repository"]["caller_credential_id"] == 42
    deploy = next(c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "deploy"])
    assert "topic/x" in deploy


def test_deploy_defaults_branch_to_current_checkout_for_slug(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, exists=False)
    preview.main(["deploy", "--slug", "feat"])
    assert _json_body(calls)["git_source"]["branch"] == "feature/My_PR"


def test_share_group_override_and_skip(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh", "SHARE_GROUP": ""}, exists=True)
    preview.main(["deploy", "--pr", "159"])
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_destroy_deletes_app_with_yes(monkeypatch):
    calls = _mock(monkeypatch, {}, exists=True)
    preview.main(["destroy", "--pr", "159", "--yes", "--profile", "contributor"])
    cmds = _cmds(calls)
    assert cmds[-1] == ["databricks", "apps", "delete", "gor-pr-159", "--profile", "contributor"]
    assert all(c[0] != "npm" and c[:3] != ["databricks", "apps", "create"]
               and c[:3] != ["databricks", "apps", "deploy"] for c in cmds)


def test_destroy_prompts_and_aborts_on_no(monkeypatch):
    calls = _mock(monkeypatch, {}, exists=True, isatty=True, confirm="n")
    preview.main(["destroy", "--pr", "159"])
    assert all(c[:3] != ["databricks", "apps", "delete"] for c in _cmds(calls))


def test_destroy_refuses_without_yes_when_non_interactive(monkeypatch, capsys):
    calls = _mock(monkeypatch, {}, exists=True, isatty=False)
    with pytest.raises(SystemExit) as exc:
        preview.main(["destroy", "--pr", "159"])
    assert exc.value.code != 0
    assert "Refusing to delete without confirmation" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "delete"] for c in _cmds(calls))


@pytest.mark.parametrize("args, env, auth_ok, message", [
    (["deploy", "--pr", "159"], {}, True, "WAREHOUSE_ID"),
    (["destroy", "--pr", "159", "--profile", ""], {}, True, "--profile must not be empty"),
    (["deploy", "--pr", "159"], {"WAREHOUSE_ID": "wh"}, False, "Cannot authenticate"),
])
def test_missing_inputs_stop_before_mutations(monkeypatch, capsys, args, env, auth_ok, message):
    calls = _mock(monkeypatch, env, auth_ok=auth_ok)
    with pytest.raises(SystemExit) as exc:
        preview.main(args)
    assert exc.value.code != 0
    assert message in capsys.readouterr().err
    # Nothing beyond the auth probe may have run (no create/deploy/delete).
    assert all(c[:2] != ["databricks", "apps"] or c[2] == "get" for c in _cmds(calls))


def test_failed_create_does_not_report_success_url(monkeypatch, capsys):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, exists=False,
                  fail=lambda cmd: cmd[:3] == ["databricks", "apps", "create"])
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code == 1
    assert "https://preview.example.test" not in capsys.readouterr().out
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_shell_entry_point_help_from_another_directory(tmp_path):
    result = subprocess.run(["bash", str(preview.ROOT / "scripts" / "preview.sh"), "--help"],
                            cwd=tmp_path, env={**preview.os.environ, "PYTHON": sys.executable},
                            capture_output=True, text=True)
    assert result.returncode == 0
    assert "scripts/preview.sh" in result.stdout
    assert "--profile" in result.stdout and "WAREHOUSE_ID" in result.stdout


def test_shell_entry_point_forwards_unattended_destroy_flag(tmp_path):
    interpreter = tmp_path / "record-args"
    interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    interpreter.chmod(0o755)
    result = subprocess.run(["bash", str(preview.ROOT / "scripts" / "preview.sh"), "destroy", "--pr", "159", "--yes"],
                            cwd=tmp_path, env={**preview.os.environ, "PYTHON": str(interpreter)},
                            capture_output=True, text=True, check=True)
    assert result.stdout.splitlines()[1:] == ["destroy", "--pr", "159", "--yes"]
