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


def _stub_list_deployments(monkeypatch, *, returncode=0, stdout="", timeout=False):
    """Stub subprocess.run for a direct _deployment_ids call: one list-deployments result."""
    def run(cmd, **kwargs):
        if timeout:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")
    monkeypatch.setattr(preview.subprocess, "run", run)


@pytest.mark.parametrize("stdout, returncode, timeout, expected", [
    # Well-formed -> a set of ids (possibly empty).
    ('[{"deployment_id": "a"}, {"deployment_id": "b"}]', 0, False, {"a", "b"}),
    ('[]', 0, False, set()),                                   # genuine empty list -> set()
    ('{"deployments": [{"deployment_id": "a"}]}', 0, False, {"a"}),
    ('{"app_deployments": []}', 0, False, set()),
    # Unavailable -> None (never set()).
    ("", 1, False, None),                                      # command nonzero
    (None, 0, True, None),                                     # hung / timed out
    ("this is not json", 0, False, None),                      # unparseable JSON
    ('{"unexpected": true}', 0, False, None),                  # unrecognized shape
    ('{"deployments": {}}', 0, False, None),                   # recognized key, value is a dict
    ('{"deployments": "x"}', 0, False, None),                  # recognized key, value is a string
    ('{"deployments": [], "app_deployments": []}', 0, False, None),  # ambiguous: two keys
    ('[{}]', 0, False, None),                                  # list entry with no id
    ('[{"deployment_id": ""}]', 0, False, None),               # empty id
    ('[{"deployment_id": 123}]', 0, False, None),              # non-string id
    ('["x"]', 0, False, None),                                 # non-dict entry
    ('"x"', 0, False, None),                                   # top-level not a list/dict
])
def test_deployment_ids_strict_shape(monkeypatch, stdout, returncode, timeout, expected):
    _stub_list_deployments(monkeypatch, returncode=returncode, stdout=stdout or "",
                           timeout=timeout)
    assert preview._deployment_ids("gor-pr-1", {}, []) == expected


def _compat_app(env):
    """A live apps-get JSON whose Git source + warehouse MATCH what a default --pr deploy
    requests, so reconciliation proceeds to redeploy."""
    return {"url": "https://preview.example.test",
            "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
            "resources": [{"name": "sql-warehouse",
                           "sql_warehouse": {"id": env.get("WAREHOUSE_ID", ""), "permission": "CAN_USE"}}]}


def _mock(monkeypatch, env, *, existing=None, auth_ok=True, isatty=True, confirm="y",
          fail=None, pr_head="pr-head-branch", pr_owner="databricks-solutions",
          pr_repo="genie-ontology-readiness", already_active=None, compute_states=None,
          start_rc=0, start_stderr="", deploy_rc=0, deploy_stderr="", new_deploy_id="dep-new",
          active_deploy_id=None, active_deploy_state="SUCCEEDED", deployment_states=None,
          pre_deploy_ids=(), deploy_emits_id=True, reveal_new=True, snapshot_bad=None,
          hang=None):
    """Install a fake subprocess.run + stdin and return the recorded (cmd, kwargs) calls.

    existing: None -> the app does not exist (create path); True -> a default compatible
    app (see _compat_app); a dict -> that exact `apps get` JSON.

    Compute model: each app-returning `apps get` reports the next state from compute_states
    (last repeats), so a test can drive STARTING->ACTIVE, STOPPED->ACTIVE, or a stuck state for
    the bounded timeout poll. Default: "ACTIVE" if already active (existing is True), else
    "STOPPED" until `apps start` then "ACTIVE".

    Deployment model: `apps deploy` returns deploy_rc/deploy_stderr; on success its stdout JSON
    carries deployment_id = new_deploy_id. `apps get` reports active_deployment with
    deployment_id = active_deploy_id (defaults to new_deploy_id) and status.state =
    active_deploy_state. `apps get-deployment <app> <id>` reports the next state from
    deployment_states (default ["SUCCEEDED"], last repeats) — this models the SPECIFIC tracked
    deployment, independent of the (possibly stale) active_deployment.

    Deployment-id discovery: `apps list-deployments` returns pre_deploy_ids on the FIRST call
    (the pre-deploy snapshot) and, on every later call, pre_deploy_ids + new_deploy_id when
    reveal_new (modelling the new deployment appearing after the snapshot). snapshot_bad makes
    that FIRST (snapshot) call unreliable: "rc" (nonzero), "timeout" (hung), "malformed"
    (unparseable), "shape" (unrecognized JSON), "coll_dict" ({"deployments": {}} — value not a
    list), or "coll_entry" ([{}] — entry without an id) — later calls behave normally. `apps
    deploy` stdout carries
    deployment_id = new_deploy_id only when deploy_emits_id. `apps start` returns
    start_rc/start_stderr. hang(cmd) -> raise TimeoutExpired to simulate a hung CLI call."""
    monkeypatch.setattr(preview.os, "environ", dict(env))
    monkeypatch.setattr(preview.sys.stdin, "isatty", lambda: isatty)
    monkeypatch.setattr("builtins.input", lambda *a: confirm)
    monkeypatch.setattr(preview.time, "sleep", lambda *_a: None)
    live = _compat_app(env) if existing is True else existing
    if already_active is None:
        already_active = existing is True
    seq = list(compute_states) if compute_states is not None else None
    seqd = list(deployment_states) if deployment_states is not None else ["SUCCEEDED"]
    active_id = new_deploy_id if active_deploy_id is None else active_deploy_id
    calls = []
    created = {"done": False}
    started = {"done": False}
    snapshotted = {"done": False}

    def next_compute():
        if seq is None:
            if already_active:
                return "ACTIVE"
            return "ACTIVE" if started["done"] else "STOPPED"
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def next_deploy():
        return seqd.pop(0) if len(seqd) > 1 else seqd[0]

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if hang and hang(cmd):
            raise subprocess.TimeoutExpired(cmd, 1)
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
            out = json.dumps({"headRefName": pr_head,
                              "headRepositoryOwner": {"login": pr_owner},
                              "headRepository": {"name": pr_repo}})
        elif cmd[:3] == ["databricks", "current-user", "me"]:
            rc, err = (0, "") if auth_ok else (1, "auth unavailable")
        elif cmd[:3] == ["databricks", "apps", "get"]:
            if live is not None:
                base = dict(live)
            elif created["done"]:
                base = {"url": "https://preview.example.test"}
            else:
                base = None  # not created yet -> create path (404)
            if base is None:
                rc, out = 1, ""
            else:
                base["compute_status"] = {"state": next_compute()}
                base["active_deployment"] = {"deployment_id": active_id,
                                             "status": {"state": active_deploy_state}}
                rc, out = 0, json.dumps(base)
        elif cmd[:3] == ["databricks", "apps", "list-deployments"]:
            first = not snapshotted["done"]  # the first call is the pre-deploy snapshot
            snapshotted["done"] = True
            if first and snapshot_bad == "timeout":
                raise subprocess.TimeoutExpired(cmd, 1)  # hung snapshot -> unavailable
            if first and snapshot_bad == "rc":
                rc, out = 1, ""            # command failed -> unavailable snapshot
            elif first and snapshot_bad == "malformed":
                out = "this is not json"   # unparseable -> unavailable
            elif first and snapshot_bad == "shape":
                out = json.dumps({"unexpected": True})  # unrecognized shape -> unavailable
            elif first and snapshot_bad == "coll_dict":
                out = json.dumps({"deployments": {}})   # recognized key, value not a list
            elif first and snapshot_bad == "coll_entry":
                out = json.dumps([{}])                   # a list, but an entry with no id
            else:
                ids = list(pre_deploy_ids)
                if not first and reveal_new:
                    ids = ids + [new_deploy_id]  # the new deployment appears AFTER the snapshot
                out = json.dumps([{"deployment_id": i} for i in ids])
        elif cmd[:3] == ["databricks", "apps", "get-deployment"]:
            rc, out = 0, json.dumps({"deployment_id": cmd[4], "status": {"state": next_deploy()}})
        elif cmd[:3] == ["databricks", "apps", "deploy"]:
            rc, err = deploy_rc, deploy_stderr
            if rc == 0:
                body = {"status": {"state": "IN_PROGRESS"}}
                if deploy_emits_id:
                    body["deployment_id"] = new_deploy_id
                out = json.dumps(body)
        elif cmd[:3] == ["databricks", "apps", "create"]:
            created["done"] = True
        elif cmd[:3] == ["databricks", "apps", "start"]:
            started["done"] = True
            rc, err = start_rc, start_stderr
        cp = subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, cmd, output=out, stderr=err)
        return cp

    monkeypatch.setattr(preview.subprocess, "run", run)
    return calls


def _cmds(calls):
    return [cmd for cmd, _ in calls]


def _fake_clock(monkeypatch, step=5.0):
    """Replace preview.time.monotonic with a counter that advances `step` seconds per call, so a
    bounded poll loop reaches its wall-clock deadline deterministically after a few iterations
    (the real polling path is exercised; time.sleep is already a no-op under _mock)."""
    t = {"now": 0.0}

    def mono():
        t["now"] += step
        return t["now"]

    monkeypatch.setattr(preview.time, "monotonic", mono)


def _json_body(calls):
    """The --json body passed to `apps create`."""
    for cmd, _ in calls:
        if cmd[:3] == ["databricks", "apps", "create"]:
            return json.loads(cmd[cmd.index("--json") + 1])
    raise AssertionError("no apps create call recorded")


def test_deploy_creates_git_app_built_server_side(monkeypatch, capsys):
    # A fresh `apps create --no-compute --no-wait` brings compute up in STARTING on its own.
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh-123"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159", "--profile", "contributor"])
    cmds = _cmds(calls)
    # No local build, no bundle, no post_deploy — the platform builds the frontend server-side.
    assert all(c[0] != "npm" for c in cmds)
    assert all("post_deploy.py" not in " ".join(c) for c in cmds)
    assert all(not (c[:2] == ["databricks", "bundle"]) for c in cmds)
    # Orchestration: auth -> existence check -> create -> deploy(from git) -> share -> url.
    assert cmds[0] == ["databricks", "current-user", "me", "--profile", "contributor", "--output", "json"]
    # BLOCKING 1: no positional app name with --json (name is in the body). BLOCKING 2: --no-wait.
    assert ["databricks", "apps", "create", "--no-compute", "--no-wait", "--json",
            json.dumps(_json_body(calls)), "--profile", "contributor"] in [list(c) for c in cmds]
    assert all("gor-pr-159" not in c for c in cmds if c[:3] == ["databricks", "apps", "create"])
    deploy = next(c for c in cmds if c[:3] == ["databricks", "apps", "deploy"])
    # --no-wait: the CLI must not run its own blocking waiter; our bounded poll is the authority.
    assert deploy == ["databricks", "apps", "deploy", "gor-pr-159", "--git-branch", "pr-head-branch",
                      "--git-source-code-path", "app", "--no-wait", "--output", "json",
                      "--profile", "contributor"]
    # A fresh create is already STARTING, so the app is NOT started again; the deploy path just
    # polls compute to ACTIVE (a readiness `apps get`) before the deploy.
    assert all(c[:3] != ["databricks", "apps", "start"] for c in cmds)
    i_create = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "create"])
    i_deploy = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "deploy"])
    assert i_create < i_deploy
    assert any(c[:3] == ["databricks", "apps", "get"] for c in cmds[i_create + 1:i_deploy])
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
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_existing_without_git_source_stops(monkeypatch, capsys):
    """A legacy bundle-created preview has no git_repository — stop, don't git-deploy opaquely."""
    legacy = {"url": "https://preview.example.test",
              "resources": [{"name": "sql-warehouse", "sql_warehouse": {"id": "wh"}}]}
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=legacy)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "NO Git source" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "deploy"] and c[:3] != ["databricks", "apps", "create"]
               for c in _cmds(calls))


def test_deploy_existing_with_different_repo_stops(monkeypatch, capsys):
    other = {"url": "https://preview.example.test",
             "git_repository": {"url": "https://github.com/someone/other.git", "provider": "gitHub"},
             "resources": [{"name": "sql-warehouse", "sql_warehouse": {"id": "wh"}}]}
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=other)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "different Git repo" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_existing_with_different_warehouse_stops(monkeypatch, capsys):
    other = {"url": "https://preview.example.test",
             "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
             "resources": [{"name": "sql-warehouse", "sql_warehouse": {"id": "other-wh"}}]}
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=other)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "already uses SQL warehouse" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_existing_without_sql_warehouse_stops(monkeypatch, capsys):
    """An existing app with no sql-warehouse resource (resources: []) must be REJECTED, not
    deployed warehouse-less. have_wh == "" previously slipped through the `have_wh and ...` guard."""
    nowh = {"url": "https://preview.example.test",
            "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
            "resources": []}
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=nowh)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "NO sql-warehouse resource" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_polls_deployment_and_fails_on_failed_build(monkeypatch, capsys):
    """The tracked deployment reaching FAILED exits nonzero and never shares or prints a URL."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  deployment_states=["FAILED"])
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    err = capsys.readouterr()
    assert "FAILED" in err.err
    assert "https://preview.example.test" not in err.out
    # The deploy was attempted, but no share and no success URL for a broken build.
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_deploy_readiness_timeout_raises_before_deploy(monkeypatch, capsys):
    """Compute stuck in STARTING is bounded by COMPUTE_READY_TIMEOUT: the readiness poll raises a
    clear error after the wall-clock budget and never calls apps deploy. Exercises the real poll
    loop (several apps get) via a fake clock, not an instant-return mock."""
    monkeypatch.setattr(preview, "COMPUTE_READY_TIMEOUT", 5)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING"])
    _fake_clock(monkeypatch, step=1.0)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "did not reach compute ACTIVE" in capsys.readouterr().err
    # STARTING is not a startable state -> start is NOT issued; and we must not deploy.
    assert all(c[:3] != ["databricks", "apps", "start"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))
    # Proof the poll actually looped (bounded by the budget) rather than returning instantly.
    assert sum(1 for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get"]) >= 2


def test_deploy_stopped_app_is_started_with_no_wait(monkeypatch):
    """A STOPPED app is started with `apps start --no-wait`, then polled to ACTIVE before deploy."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STOPPED", "ACTIVE"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    start = next(c for c in cmds if c[:3] == ["databricks", "apps", "start"])
    assert "--no-wait" in start  # our bounded poll is the authority, not the CLI waiter
    i_start = cmds.index(start)
    i_deploy = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "deploy"])
    assert i_start < i_deploy


def test_deploy_tolerates_wrong_state_start_error(monkeypatch, capsys):
    """A STOPPED->ACTIVE race where `apps start` is rejected ("needs to be STOPPED to start") is
    benign: the flow keeps polling to ACTIVE and deploys instead of aborting."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STOPPED", "ACTIVE"], start_rc=1,
                  start_stderr=("Cannot start app gor-pr-159 as its compute is in STARTING state. "
                                "App compute needs to be STOPPED to start."))
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert any(c[:3] == ["databricks", "apps", "start"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_genuine_start_failure_aborts(monkeypatch, capsys):
    """A non-wrong-state start failure (e.g. permission denied) is NOT swallowed; it aborts."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STOPPED", "ACTIVE"], start_rc=1,
                  start_stderr="PERMISSION_DENIED: user cannot start this app")
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "Could not start" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_times_out_waiting_for_deployment(monkeypatch, capsys):
    """A build that never reaches a terminal state is bounded by DEPLOY_TIMEOUT (not the CLI
    waiter): after the wall-clock budget the deployment poll raises a clear error, with no URL."""
    monkeypatch.setattr(preview, "DEPLOY_TIMEOUT", 5)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["ACTIVE"], deployment_states=["IN_PROGRESS"])
    _fake_clock(monkeypatch, step=1.0)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    err = capsys.readouterr()
    assert "did not finish within" in err.err
    assert "https://preview.example.test" not in err.out
    deploy = next(c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "deploy"])
    assert "--no-wait" in deploy
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))
    # Proof it polled the specific deployment (get-deployment) repeatedly within the budget.
    assert sum(1 for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get-deployment"]) >= 2


def test_deploy_tolerates_active_deployment_in_progress(monkeypatch, capsys):
    """Fresh create+start auto-triggers a git deployment, so our explicit `apps deploy` races it
    and errors "active deployment in progress". Benign: identify the NEW in-flight deployment by
    pre/post snapshot diff (a stale dep-old is present and must be ignored), track it to
    SUCCEEDED, then share + print the URL (exit 0)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], deploy_rc=1,
                  deploy_stderr=("Cannot deploy app gor-pr-159 as there is an active deployment "
                                 "in progress."),
                  new_deploy_id="dep-new", pre_deploy_ids=["dep-old"],
                  deployment_states=["IN_PROGRESS", "SUCCEEDED"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)
    gd = [c for c in cmds if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)  # the genuinely new id, never stale dep-old
    assert any(c[:3] == ["databricks", "apps", "update-permissions"] for c in cmds)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_in_progress_without_distinguishable_new_fails_closed(monkeypatch, capsys):
    """Benign in-progress BUT the new in-flight deployment cannot be distinguished from the stale
    prior one (reveal_new=False) -> FAIL CLOSED: no get-deployment of a stale id, no share/URL."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], deploy_rc=1,
                  deploy_stderr="Cannot deploy app gor-pr-159 as there is an active deployment in progress.",
                  pre_deploy_ids=["dep-old"], reveal_new=False)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "failing closed" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "get-deployment"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_deploy_other_deploy_error_aborts(monkeypatch, capsys):
    """A non-'in progress' deploy error is NOT masked: abort nonzero with no share/URL."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  deploy_rc=1, deploy_stderr="INVALID_PARAMETER: bad --git-branch")
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "Could not deploy" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "get-deployment"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_deploy_tracks_new_deployment_not_stale_active(monkeypatch, capsys):
    """Redeploy of a running app: the PREVIOUS deployment still reads SUCCEEDED (active_deployment
    = dep-old) while the NEW one we submitted (dep-new) is pending then FAILS. The script must
    track dep-new and exit nonzero — never report the stale dep-old SUCCEEDED."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  new_deploy_id="dep-new", active_deploy_id="dep-old",
                  active_deploy_state="SUCCEEDED", deployment_states=["IN_PROGRESS", "FAILED"])
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    err = capsys.readouterr()
    assert "dep-new" in err.err and "FAILED" in err.err
    assert "https://preview.example.test" not in err.out
    gd = [c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)  # polled the submitted id, not the stale active
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


@pytest.mark.parametrize("snapshot_bad",
                         ["rc", "timeout", "malformed", "shape", "coll_dict", "coll_entry"])
def test_deploy_unreliable_presnapshot_fails_closed_not_stale(monkeypatch, capsys, snapshot_bad):
    """If the pre-deploy snapshot is UNAVAILABLE (command failed / malformed / unknown shape) it
    must NOT be treated as empty: difference-based discovery is disabled, so a stale dep-old that
    is the only listed deployment afterward is NOT mistaken for new. With no authoritative
    apps-deploy output id (benign in-progress path), the script FAILS CLOSED — no get-deployment
    of the stale id, no share/URL."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], deploy_rc=1,
                  deploy_stderr="Cannot deploy app gor-pr-159 as there is an active deployment in progress.",
                  pre_deploy_ids=["dep-old"], reveal_new=False, snapshot_bad=snapshot_bad)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "failing closed" in capsys.readouterr().err
    gd = [c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert all(c[4] != "dep-old" for c in gd)  # never tracked the stale id
    assert not gd                               # in fact tracked nothing — failed closed
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_deploy_unreliable_presnapshot_still_tracks_authoritative_output_id(monkeypatch, capsys):
    """An unavailable pre-snapshot is fine IF `apps deploy` returns an authoritative deployment_id
    (success path): that id is tracked (it did not come from an unreliable diff)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True, deploy_emits_id=True,
                  new_deploy_id="dep-new", pre_deploy_ids=["dep-old"], snapshot_bad="rc",
                  deployment_states=["IN_PROGRESS", "SUCCEEDED"])
    preview.main(["deploy", "--pr", "159"])
    gd = [c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_valid_empty_presnapshot_still_diffs(monkeypatch, capsys):
    """A VALID empty snapshot (list succeeded, zero deployments) must still support diff-based
    discovery: no output id, empty pre, a genuinely new deployment appears -> tracked to
    SUCCEEDED and URL printed."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True, deploy_emits_id=False,
                  new_deploy_id="dep-new", pre_deploy_ids=(), reveal_new=True,
                  deployment_states=["IN_PROGRESS", "SUCCEEDED"])
    preview.main(["deploy", "--pr", "159"])
    gd = [c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_success_without_output_id_tracks_new_not_stale(monkeypatch, capsys):
    """Success path where `apps deploy` emits NO deployment_id and a stale OLD SUCCEEDED (dep-old)
    is present. The script must NOT report success off the stale id: it identifies the NEW id by
    pre/post snapshot diff and polls THAT."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True, deploy_emits_id=False,
                  new_deploy_id="dep-new", pre_deploy_ids=["dep-old"],
                  active_deploy_id="dep-old", active_deploy_state="SUCCEEDED",
                  deployment_states=["IN_PROGRESS", "SUCCEEDED"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    gd = [c for c in cmds if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)        # tracked the new id
    assert all(c[4] != "dep-old" for c in gd)               # never the stale SUCCEEDED id
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_success_without_output_id_and_no_new_fails_closed(monkeypatch, capsys):
    """Success path, no output deployment_id, and the new deployment is indistinguishable from a
    stale one (reveal_new=False) -> FAIL CLOSED rather than reporting success off a stale id."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True, deploy_emits_id=False,
                  new_deploy_id="dep-new", pre_deploy_ids=["dep-old"], reveal_new=False,
                  active_deploy_id="dep-old", active_deploy_state="SUCCEEDED")
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "failing closed" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "get-deployment"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_ensure_running_recomputes_budget_per_call(monkeypatch):
    """BLOCKING 2 (compute loop): the budget is recomputed before EACH call, so `apps start`
    gets a SMALLER timeout than the `apps get` that preceded it (a slow get shrinks the start
    budget), and the overall wait stays bounded by COMPUTE_READY_TIMEOUT."""
    monkeypatch.setattr(preview, "COMPUTE_READY_TIMEOUT", 100)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STOPPED", "ACTIVE"])
    _fake_clock(monkeypatch, step=5.0)
    preview.main(["deploy", "--pr", "159"])
    cmds = [cmd for cmd, _ in calls]
    i_start = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "start"])
    i_get = max(i for i, c in enumerate(cmds[:i_start]) if c[:3] == ["databricks", "apps", "get"])
    start_to = calls[i_start][1]["timeout"]
    get_to = calls[i_get][1]["timeout"]
    assert 0 < start_to < get_to <= 100  # recomputed, strictly smaller, within the budget


def test_wait_for_deployment_recomputes_budget_per_call(monkeypatch):
    """BLOCKING 2 (deploy loop): successive get-deployment polls get strictly DECREASING timeouts
    (remaining budget), and the wait stays bounded by DEPLOY_TIMEOUT."""
    monkeypatch.setattr(preview, "DEPLOY_TIMEOUT", 100)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  deployment_states=["IN_PROGRESS", "IN_PROGRESS", "SUCCEEDED"])
    _fake_clock(monkeypatch, step=5.0)
    preview.main(["deploy", "--pr", "159"])
    timeouts = [kw["timeout"] for cmd, kw in calls
                if cmd[:3] == ["databricks", "apps", "get-deployment"]]
    assert len(timeouts) >= 2
    assert all(a > b for a, b in zip(timeouts, timeouts[1:]))  # strictly decreasing
    assert all(0 < t <= 100 for t in timeouts)                 # within the budget


def test_deploy_new_deployment_succeeds_prints_url(monkeypatch, capsys):
    """Redeploy of a running app: the NEW deployment (dep-new) goes pending -> SUCCEEDED; the
    stale active (dep-old) is ignored; share + URL happen, exit 0."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  new_deploy_id="dep-new", active_deploy_id="dep-old",
                  active_deploy_state="SUCCEEDED", deployment_states=["IN_PROGRESS", "SUCCEEDED"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "start"] for c in cmds)  # already RUNNING
    gd = [c for c in cmds if c[:3] == ["databricks", "apps", "get-deployment"]]
    assert gd and all(c[4] == "dep-new" for c in gd)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_hung_cli_call_is_bounded(monkeypatch, capsys):
    """A CLI call that hangs (TimeoutExpired) becomes a clear bounded error, not an infinite
    block — so the wall-clock deadlines hold even if an individual call never returns."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  hang=lambda c: c[:3] == ["databricks", "apps", "get-deployment"])
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert "hung" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_deploy_existing_running_app_is_not_restarted(monkeypatch):
    """Reconcile path: an already-ACTIVE existing preview deploys without a redundant start."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "start"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_fork_pr_uses_fork_repo(monkeypatch):
    """A PR opened from a fork deploys the fork's branch from the fork's repo URL."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  pr_owner="forkuser", pr_repo="genie-ontology-readiness", pr_head="feat/x")
    preview.main(["deploy", "--pr", "7"])
    body = _json_body(calls)
    assert body["git_repository"]["url"] == "https://github.com/forkuser/genie-ontology-readiness.git"
    assert body["git_source"]["branch"] == "feat/x"


def test_deploy_branch_override_and_credential(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh", "GIT_CREDENTIAL_ID": "42",
                                "GIT_URL": "ignored"}, existing=None)
    preview.main(["deploy", "--slug", "my-preview", "--branch", "topic/x",
                  "--git-url", "https://github.com/me/fork", "--git-provider", "gitLab"])
    body = _json_body(calls)
    assert body["git_source"]["branch"] == "topic/x"
    assert body["git_repository"]["url"] == "https://github.com/me/fork.git"
    assert body["git_repository"]["provider"] == "gitLab"
    assert body["git_repository"]["caller_credential_id"] == 42
    deploy = next(c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "deploy"])
    assert "topic/x" in deploy
    # --branch skips gh entirely.
    assert all(c[:3] != ["gh", "pr", "view"] for c in _cmds(calls))


def test_deploy_defaults_branch_to_current_checkout_for_slug(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None)
    preview.main(["deploy", "--slug", "feat"])
    assert _json_body(calls)["git_source"]["branch"] == "feature/My_PR"


def test_share_group_override_and_skip(monkeypatch):
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh", "SHARE_GROUP": ""}, existing=True)
    preview.main(["deploy", "--pr", "159"])
    assert all(c[:3] != ["databricks", "apps", "update-permissions"] for c in _cmds(calls))


def test_destroy_deletes_app_with_yes(monkeypatch):
    calls = _mock(monkeypatch, {}, existing=True)
    preview.main(["destroy", "--pr", "159", "--yes", "--profile", "contributor"])
    cmds = _cmds(calls)
    assert cmds[-1] == ["databricks", "apps", "delete", "gor-pr-159", "--profile", "contributor"]
    assert all(c[0] != "npm" and c[:3] != ["databricks", "apps", "create"]
               and c[:3] != ["databricks", "apps", "deploy"] for c in cmds)


def test_destroy_prompts_and_aborts_on_no(monkeypatch):
    calls = _mock(monkeypatch, {}, existing=True, isatty=True, confirm="n")
    preview.main(["destroy", "--pr", "159"])
    assert all(c[:3] != ["databricks", "apps", "delete"] for c in _cmds(calls))


def test_destroy_refuses_without_yes_when_non_interactive(monkeypatch, capsys):
    calls = _mock(monkeypatch, {}, existing=True, isatty=False)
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
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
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
