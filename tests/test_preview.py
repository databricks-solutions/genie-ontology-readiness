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
            "service_principal_client_id": "sp-abc-123",
            "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
            "git_source": {"branch": "pr-head-branch", "source_code_path": "app"},
            "resources": [{"name": "sql-warehouse",
                           "sql_warehouse": {"id": env.get("WAREHOUSE_ID", ""), "permission": "CAN_USE"}}]}


def _mock(monkeypatch, env, *, existing=None, auth_ok=True, isatty=True, confirm="y",
          deploy_user="deployer@example.com",
          fail=None, pr_head="pr-head-branch", pr_owner="databricks-solutions",
          pr_repo="genie-ontology-readiness", already_active=None, compute_states=None,
          start_rc=0, start_stderr="", deploy_rc=0, deploy_stderr="", new_deploy_id="dep-new",
          active_deploy_id=None, active_deploy_state="SUCCEEDED", deployment_states=None,
          pre_deploy_ids=(), deploy_emits_id=True, reveal_new=True, snapshot_bad=None,
          hang=None, sp_client_id="sp-abc-123", lb_existing=(), pg_db_name=None,
          attached_branch=None, pg_fail=None, branch_missing=False, pg_conflict=None,
          create_sp_empty=False, wh_list=(), wh_get=None, created_wh_id="wh-created",
          wh_create_fail=False, wh_create_no_id=False, wh_delete_missing=False,
          wh_list_fail=False, deployed_app_yaml=None, app_yaml_unavailable=False):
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
    created = {"done": False, "resources": []}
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
        elif cmd[:2] == ["git", "show"] or cmd[:2] == ["git", "fetch"]:
            # FIX 2 reads the committed app.yaml env from the GIT REF being deployed. Model that
            # read: `git show <ref>:app/app.yaml` (and the fork-fetch fallback) returns the deployed
            # app.yaml text. app_yaml_unavailable makes every such read fail (ref not resolvable);
            # deployed_app_yaml overrides the content so a test can diverge it from the local file.
            if cmd[:2] == ["git", "fetch"]:
                rc = 1 if app_yaml_unavailable else 0
            elif app_yaml_unavailable:
                rc = 1
            elif deployed_app_yaml is not None:
                out = deployed_app_yaml
            else:
                out = (preview.ROOT / "app" / "app.yaml").read_text()
        elif cmd[:3] == ["gh", "pr", "view"]:
            out = json.dumps({"headRefName": pr_head,
                              "headRepositoryOwner": {"login": pr_owner},
                              "headRepository": {"name": pr_repo}})
        elif cmd[:3] == ["databricks", "current-user", "me"]:
            if auth_ok:
                rc, out = 0, json.dumps({"userName": deploy_user} if deploy_user else {})
            else:
                rc, err = 1, "auth unavailable"
        elif cmd[:3] == ["databricks", "apps", "get"]:
            if live is not None:
                base = dict(live)
            elif created["done"]:
                base = {"url": "https://preview.example.test",
                        "service_principal_client_id": sp_client_id,
                        "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
                        "resources": [dict(r) for r in created["resources"]]}
            else:
                base = None  # not created yet -> create path (404)
            if base is None:
                rc, out = 1, ""
            else:
                base["compute_status"] = {"state": next_compute()}
                base["active_deployment"] = {"deployment_id": active_id,
                                             "status": {"state": active_deploy_state}}
                if attached_branch is not None:
                    res = [r for r in (base.get("resources") or []) if r.get("name") != "lakebase-db"]
                    res.append({"name": "lakebase-db", "postgres": {
                        "branch": attached_branch,
                        "database": f"{attached_branch}/databases/x",
                        "permission": "CAN_CONNECT_AND_CREATE"}})
                    base["resources"] = res
                rc, out = 0, json.dumps(base)
        elif cmd[:2] == ["databricks", "postgres"]:
            verb = cmd[2]
            name = cmd[3] if len(cmd) > 3 else ""
            if pg_fail and pg_fail(cmd):
                rc, err = 1, "postgres command failed"
            elif pg_conflict and pg_conflict(cmd):
                rc, err = 1, "RESOURCE_ALREADY_EXISTS: resource already exists"
            elif verb == "delete-branch" and branch_missing:
                rc, err = 1, "RESOURCE_DOES_NOT_EXIST: branch does not exist"
            elif verb == "get-database" and pg_db_name:
                rc, out = 0, json.dumps({"name": name, "status": {"postgres_database": pg_db_name}})
            elif verb.startswith("get-"):
                if verb in lb_existing:
                    rc, out = 0, json.dumps({"name": name})
                else:
                    rc = 1  # absent -> create-or-reuse will create it
            # create-*/delete-branch: fall through to success (rc=0, out="")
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
            try:
                created_body = json.loads(cmd[cmd.index("--json") + 1])
            except (ValueError, IndexError):
                created_body = {}
            created["resources"] = created_body.get("resources", [])
            # The create RESPONSE carries the resources just sent. A fresh `--no-wait` create
            # often omits the SP client id (assigned slightly later); create_sp_empty models that,
            # so the deploy must poll `apps get` (which DOES return it) to resolve it.
            out = json.dumps({"name": created_body.get("name", ""),
                              "service_principal_client_id": "" if create_sp_empty else sp_client_id,
                              "resources": created_body.get("resources", [])})
        elif cmd[:3] == ["databricks", "apps", "start"]:
            started["done"] = True
            rc, err = start_rc, start_stderr
        elif cmd[:2] == ["databricks", "warehouses"]:
            # Dedicated per-PR warehouse model:
            #   list   -> wh_list (iterable of {"id","name",...}) as a JSON array; wh_list_fail
            #             makes the inventory UNREADABLE (rc=1) so callers fail closed.
            #   get ID -> wh_get[ID] ({"id","name","tags"...}) if present, else a 404 (rc=1).
            #   create -> {"id": created_wh_id, "name": <body.name>} (or no id when wh_create_no_id,
            #             or rc=1 when wh_create_fail). The whole request is in the --json body.
            #   delete -> rc=0 (or a RESOURCE_DOES_NOT_EXIST 404 when wh_delete_missing).
            verb = cmd[2]
            if verb == "list":
                if wh_list_fail:
                    rc, err = 1, "INTERNAL_ERROR: could not list warehouses"
                else:
                    out = json.dumps([dict(w) for w in wh_list])
            elif verb == "get":
                wid = cmd[3] if len(cmd) > 3 else ""
                found_wh = (wh_get or {}).get(wid)
                if found_wh is not None:
                    rc, out = 0, json.dumps(found_wh)
                else:
                    rc = 1
            elif verb == "create":
                if wh_create_fail:
                    rc, err = 1, "PERMISSION_DENIED: cannot create warehouse"
                else:
                    try:
                        cbody = json.loads(cmd[cmd.index("--json") + 1])
                    except (ValueError, IndexError):
                        cbody = {}
                    created_wh = {"name": cbody.get("name", "")}
                    if not wh_create_no_id:
                        created_wh["id"] = created_wh_id
                    out = json.dumps(created_wh)
            elif verb == "delete":
                if wh_delete_missing:
                    rc, err = 1, "RESOURCE_DOES_NOT_EXIST: warehouse does not exist"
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


def _deploy_env_vars(calls):
    """The deployment `env_vars` list passed to `apps deploy --json` (FIX 2)."""
    for cmd, _ in calls:
        if cmd[:3] == ["databricks", "apps", "deploy"] and "--json" in cmd:
            return json.loads(cmd[cmd.index("--json") + 1]).get("env_vars", [])
    raise AssertionError("no apps deploy --json env_vars recorded")


def test_deploy_creates_git_app_built_server_side(monkeypatch, capsys):
    # A fresh `apps create --no-compute --no-wait` brings compute up in STARTING on its own.
    # Lakebase is ON by default; the branch is attached via `apps update` before compute start.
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
    # --output json so the create response carries the SP client id for the role step.
    assert ["databricks", "apps", "create", "--no-compute", "--no-wait", "--json",
            json.dumps(_json_body(calls)), "--output", "json", "--profile", "contributor"] in [list(c) for c in cmds]
    assert all("gor-pr-159" not in c for c in cmds if c[:3] == ["databricks", "apps", "create"])
    deploy = next(c for c in cmds if c[:3] == ["databricks", "apps", "deploy"])
    # --no-wait: the CLI must not run its own blocking waiter; our bounded poll is the authority.
    # The deployment carries --json {"env_vars": …} (FIX 2) so the deploying principal is an admin;
    # the git ref stays on the flags (disjoint fields merged by the CLI). The env_vars body is built
    # INDEPENDENTLY here (parse the committed app.yaml + merge the deployer) so the assertion is NOT
    # self-referential — it checks the command against the expected constructed env.
    expected_env, _ = preview._merge_admin_principals(
        preview._parse_app_yaml_env((preview.ROOT / "app" / "app.yaml").read_text()),
        "deployer@example.com")
    assert deploy == ["databricks", "apps", "deploy", "gor-pr-159", "--git-branch", "pr-head-branch",
                      "--git-source-code-path", "app", "--no-wait", "--output", "json",
                      "--json", json.dumps({"env_vars": expected_env}),
                      "--profile", "contributor"]
    # A fresh create is already STARTING, so the app is NOT started again.
    assert all(c[:3] != ["databricks", "apps", "start"] for c in cmds)
    i_create = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "create"])
    i_deploy = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "deploy"])
    assert i_create < i_deploy
    assert any(c[:3] == ["databricks", "apps", "update-permissions"] for c in cmds)
    body = _json_body(calls)
    assert body["name"] == "gor-pr-159"
    assert body["git_repository"] == {"url": REPO_GIT_URL, "provider": "gitHub", "auto_deploy": False}
    assert body["git_source"] == {"branch": "pr-head-branch", "source_code_path": "app"}
    # The create body is warehouse-only; the lakebase-db resource is attached afterwards via
    # `apps update` (uniform for new + existing apps), BEFORE compute starts.
    assert body["resources"] == [{"name": "sql-warehouse",
                                  "sql_warehouse": {"id": "wh-123", "permission": "CAN_USE"}}]
    assert body["user_api_scopes"] == ["sql", "genie"]
    assert "caller_credential_id" not in body["git_repository"]
    update = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    lb = next(r for r in payload["resources"] if r["name"] == "lakebase-db")
    # `database` is the database RESOURCE PATH (never a Postgres name) — the running app resolves
    # the underscore name itself, so the databricks-postgres trap is never hit by a rendered value.
    assert lb["postgres"] == {"branch": "projects/gor-previews/branches/gor-pr-159",
                              "database": "projects/gor-previews/branches/gor-pr-159/databases/gor-pr-159",
                              "permission": "CAN_CONNECT_AND_CREATE"}
    assert any(r["name"] == "sql-warehouse" for r in payload["resources"])  # warehouse preserved
    # `apps update` is a FULL REPLACE. Two live-caught constraints: (a) git_repository MUST be
    # present or `apps deploy --git-branch` is rejected ("Git repository must be configured ...");
    # (b) git_source MUST be OMITTED (auto_deploy is disabled; the API rejects git_source on
    # UpdateApp then — the explicit `apps deploy --git-branch` re-supplies branch + source path).
    assert payload["name"] == "gor-pr-159"
    assert payload["git_repository"]["url"] == REPO_GIT_URL
    assert payload["git_repository"]["provider"] == "gitHub"
    assert "git_source" not in payload
    assert payload["user_api_scopes"] == ["sql", "genie"]
    i_update = cmds.index(update)
    assert i_update < i_deploy  # attach precedes the git deploy, which then still runs
    # Dedicated project created-or-reused; per-PR branch/endpoint/database created off it.
    assert ["databricks", "postgres", "create-project", "gor-previews"] in [c[:4] for c in cmds]
    assert any(c[:3] == ["databricks", "postgres", "create-branch"]
               and c[3] == "projects/gor-previews" and c[4] == "gor-pr-159" for c in cmds)
    # create-database carries the required `database` body: BOTH spec.postgres_database (the
    # UNDERSCORE Postgres name) AND spec.role (the OWNING role's RESOURCE NAME). The hyphenated
    # --database-id alone is rejected ("Field 'database' is required ..."), and omitting role is
    # rejected ("Field 'database.spec.role' is required ..."). Resource id stays hyphenated.
    cdb = next(c for c in cmds if c[:3] == ["databricks", "postgres", "create-database"])
    assert cdb[3] == "projects/gor-previews/branches/gor-pr-159"
    assert "--database-id" in cdb and cdb[cdb.index("--database-id") + 1] == "gor-pr-159"
    assert json.loads(cdb[cdb.index("--json") + 1]) == {"spec": {
        "postgres_database": "gor_pr_159",
        "role": "projects/gor-previews/branches/gor-pr-159/roles/gor-sp-abc-123"}}
    # SP role (gor-<sp>, postgres_role = the SP UUID) on the branch, created BEFORE the database
    # (its owner) and BEFORE compute start (F).
    role = next(c for c in cmds if c[:3] == ["databricks", "postgres", "create-role"])
    assert role[3] == "projects/gor-previews/branches/gor-pr-159"
    assert "gor-sp-abc-123" in role and json.dumps(
        {"spec": {"identity_type": "SERVICE_PRINCIPAL", "postgres_role": "sp-abc-123",
                  "auth_method": "LAKEBASE_OAUTH_V1"}}) in role
    i_role = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-role"])
    i_cdb = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-database"])
    assert i_role < i_cdb  # role before the database (G: database spec.role references it)
    assert i_role < i_deploy  # role before the tracked git deploy
    # No RESOLVED Postgres database NAME rendered into env (the databricks-postgres trap): the
    # deploy env_vars re-emit app.yaml's LAKEBASE_DATABASE with its committed EMPTY value, never the
    # resolved gor_pr_<slug> name. The underscore name appears ONLY in the create-database
    # spec.postgres_database body, never as an env value.
    env_vars = _deploy_env_vars(calls)
    lb_db = next((e for e in env_vars if e["name"] == "LAKEBASE_DATABASE"), None)
    assert lb_db is not None and lb_db.get("value", "") == ""
    assert all(e.get("value", "") != "gor_pr_159" for e in env_vars)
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


def test_destroy_deletes_app_and_derived_branch_with_yes(monkeypatch):
    # The live app has no lakebase-db resource, so destroy falls back to the DERIVED per-PR branch
    # (covers an orphan branch left by a degraded deploy). App deleted first, then the branch.
    calls = _mock(monkeypatch, {}, existing=True)
    preview.main(["destroy", "--pr", "159", "--yes", "--profile", "contributor"])
    cmds = _cmds(calls)
    assert ["databricks", "apps", "delete", "gor-pr-159", "--profile", "contributor"] in cmds
    assert cmds[-1] == ["databricks", "postgres", "delete-branch",
                        "projects/gor-previews/branches/gor-pr-159", "--purge",
                        "--profile", "contributor"]
    i_app = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "delete"])
    i_branch = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "delete-branch"])
    assert i_app < i_branch  # discover branch -> delete app -> delete branch
    # NEVER delete the shared project.
    assert all(c[:3] != ["databricks", "postgres", "delete-project"] for c in cmds)
    assert all(c[0] != "npm" and c[:3] != ["databricks", "apps", "create"]
               and c[:3] != ["databricks", "apps", "deploy"] for c in cmds)


def test_destroy_uses_attached_branch_over_derived(monkeypatch):
    """When the live app HAS a lakebase-db resource, destroy deletes THAT branch (authoritative),
    not the derived name — important when the project was overridden at deploy time."""
    calls = _mock(monkeypatch, {}, existing=True, attached_branch="projects/custom-proj/branches/gor-pr-159")
    preview.main(["destroy", "--pr", "159", "--yes"])
    delb = next(c for c in _cmds(calls) if c[:3] == ["databricks", "postgres", "delete-branch"])
    assert delb[3] == "projects/custom-proj/branches/gor-pr-159"


def test_destroy_always_deletes_branch_even_with_no_lakebase(monkeypatch):
    """BLOCKING D: --no-lakebase is DEPLOY-only. Destroy ALWAYS reaps the per-PR branch so branches
    never leak (the sweeper and manual teardown depend on this), even when --no-lakebase is passed
    and even when the app is already gone (derived branch)."""
    calls = _mock(monkeypatch, {}, existing=None)  # app already gone
    preview.main(["destroy", "--pr", "159", "--yes", "--no-lakebase"])
    delb = next(c for c in _cmds(calls) if c[:3] == ["databricks", "postgres", "delete-branch"])
    assert delb[3] == "projects/gor-previews/branches/gor-pr-159"
    assert all(c[:3] != ["databricks", "postgres", "delete-project"] for c in _cmds(calls))


def test_destroy_tolerates_already_gone_branch(monkeypatch, capsys):
    """Idempotent teardown (an external sweeper may call destroy twice for the same closed PR): a
    delete-branch that reports the branch is already gone exits 0 without raising."""
    calls = _mock(monkeypatch, {}, existing=True, branch_missing=True)
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert any(c[:3] == ["databricks", "postgres", "delete-branch"] for c in _cmds(calls))
    assert "already gone" in capsys.readouterr().out


def test_destroy_branch_guard_refuses_non_preview_branch(monkeypatch):
    """The teardown guard never deletes a branch that is not gor-pr-<slug> (e.g. a misconfigured
    resource pointing at 'production') — protects the shared project's source branch."""
    calls = _mock(monkeypatch, {}, existing=True,
                  attached_branch="projects/gor-previews/branches/production")
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert all(c[:3] != ["databricks", "postgres", "delete-branch"] for c in _cmds(calls))


def test_deploy_reuses_existing_project_and_branch(monkeypatch, capsys):
    """When the dedicated project and per-PR branch already exist, they are REUSED (no create),
    but a fresh create-or-reuse still runs for each — idempotent re-deploy of the same slug."""
    existing_lb = ("get-project", "get-branch", "get-endpoint", "get-database", "get-role")
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], lb_existing=existing_lb)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    # Every resource was READ (get-*) and NONE created, because all already existed.
    assert ["databricks", "postgres", "get-project", "projects/gor-previews"] in [c[:4] for c in cmds]
    assert all(c[:3] != ["databricks", "postgres", "create-project"] for c in cmds)
    assert all(c[:3] != ["databricks", "postgres", "create-branch"] for c in cmds)
    assert all(c[:3] != ["databricks", "postgres", "create-role"] for c in cmds)
    out = capsys.readouterr().out
    assert "reuse Lakebase project" in out and "reuse Lakebase branch" in out


def test_deploy_custom_project_name(monkeypatch):
    """--lakebase-project overrides the dedicated project the per-PR branch is created off."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159", "--lakebase-project", "my-gor-previews"])
    update = next(c for c in _cmds(calls) if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    lb = next(r for r in payload["resources"] if r["name"] == "lakebase-db")
    assert lb["postgres"]["branch"] == "projects/my-gor-previews/branches/gor-pr-159"


def test_deploy_role_created_before_compute_start(monkeypatch):
    """F: the SP Postgres role is created BEFORE the app's compute is started (so the start-time
    git auto-deploy's container already has a role to log in with)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STOPPED", "ACTIVE"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    i_role = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-role"])
    i_start = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "start"])
    assert i_role < i_start


def test_deploy_opt_out_is_stateless(monkeypatch):
    """--no-lakebase yields a pure-stateless preview: warehouse-only create body and NO Lakebase
    provisioning calls (nothing is attached on a fresh app, so no detach is needed either)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    body = _json_body(calls)
    assert body["resources"] == [{"name": "sql-warehouse",
                                  "sql_warehouse": {"id": "wh", "permission": "CAN_USE"}}]
    assert all(c[:2] != ["databricks", "postgres"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "update"] for c in _cmds(calls))  # nothing to detach


def test_deploy_opt_out_via_env_is_stateless(monkeypatch):
    """PREVIEW_LAKEBASE=off is equivalent to --no-lakebase."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh", "PREVIEW_LAKEBASE": "off"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159"])
    body = _json_body(calls)
    assert len(body["resources"]) == 1
    assert all(c[:2] != ["databricks", "postgres"] for c in _cmds(calls))


def test_deploy_opt_out_detaches_existing_lakebase(monkeypatch, capsys):
    """BLOCKING C: --no-lakebase on an app that ALREADY has a lakebase-db resource DETACHES it, so
    the redeployed app is genuinely stateless (history does not silently stay on)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  attached_branch="projects/gor-previews/branches/gor-pr-159")
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    cmds = _cmds(calls)
    update = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    assert all(r["name"] != "lakebase-db" for r in payload["resources"])  # detached
    assert any(r["name"] == "sql-warehouse" for r in payload["resources"])  # warehouse kept
    # The detach is ALSO a full-replace update: keep git_repository, omit git_source.
    assert payload["git_repository"]["url"] == REPO_GIT_URL
    assert "git_source" not in payload
    assert payload["user_api_scopes"] == ["sql", "genie"]
    assert all(c[:2] != ["databricks", "postgres"] for c in cmds)  # no provisioning when off
    assert "detached" in capsys.readouterr().out


def test_deploy_lakebase_provisioning_failure_degrades_to_stateless(monkeypatch, capsys):
    """BLOCKING B/C: a Lakebase provisioning error (create-branch fails) degrades to a STATELESS
    preview — the app is still created (warehouse only) and the git deploy still runs, exit 0, and
    NO lakebase-db resource is left attached."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"],
                  pg_fail=lambda c: c[:3] == ["databricks", "postgres", "create-branch"])
    preview.main(["deploy", "--pr", "159"])
    body = _json_body(calls)
    assert body["resources"] == [{"name": "sql-warehouse",
                                  "sql_warehouse": {"id": "wh", "permission": "CAN_USE"}}]
    out = capsys.readouterr().out
    assert "Lakebase setup failed" in out
    assert out.rstrip().endswith("https://preview.example.test")  # deploy still succeeded
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_attach_timeout_degrades_to_stateless(monkeypatch, capsys):
    """BLOCKING B: a timeout (TimeoutExpired -> ValueError in _run) during the lakebase-db ATTACH
    (apps update) is isolated — it does NOT abort; the git deploy still runs and the app reaches
    RUNNING (exit 0, URL printed)."""
    def hang(cmd):
        return cmd[:3] == ["databricks", "apps", "update"]
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], hang=hang)
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "Lakebase setup failed" in out
    assert out.rstrip().endswith("https://preview.example.test")
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_role_timeout_degrades_to_stateless(monkeypatch, capsys):
    """BLOCKING B: a timeout during SP-role creation is isolated the same way — stateless, exit 0,
    git deploy still runs."""
    def hang(cmd):
        return cmd[:3] == ["databricks", "postgres", "create-role"]
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], hang=hang)
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "Lakebase setup failed" in out
    assert out.rstrip().endswith("https://preview.example.test")
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_create_database_body_has_nonempty_role_created_first(monkeypatch):
    """G: create-database carries a NON-EMPTY spec.role (the owning role resource name) AND the SP
    role is created BEFORE create-database (the database spec references it as owner)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "7"])
    cmds = _cmds(calls)
    cdb = next(c for c in cmds if c[:3] == ["databricks", "postgres", "create-database"])
    spec = json.loads(cdb[cdb.index("--json") + 1])["spec"]
    assert spec["role"] == "projects/gor-previews/branches/gor-pr-7/roles/gor-sp-abc-123"
    assert spec["role"]  # non-empty (the live "Field 'database.spec.role' is required" fix)
    assert spec["postgres_database"] == "gor_pr_7"
    i_role = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-role"])
    i_cdb = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-database"])
    assert i_role < i_cdb


def test_opt_out_detach_timeout_still_deploys(monkeypatch, capsys):
    """codex #2: --no-lakebase with an EXISTING attachment where the detach `apps update` TIMES OUT
    must NOT abort — the failure is isolated, a loud warning is printed, and the git deploy runs
    (exit 0, URL printed)."""
    _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
          attached_branch="projects/gor-previews/branches/gor-pr-159",
          hang=lambda c: c[:3] == ["databricks", "apps", "update"])
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    out = capsys.readouterr().out
    assert "STILL HAVE HISTORY ON" in out  # loud uncertain-state warning, not an abort
    assert out.rstrip().endswith("https://preview.example.test")


def test_provisioning_failure_with_existing_attachment_attempts_detach(monkeypatch):
    """codex #3: an EXISTING lakebase-db + a provisioning failure must ATTEMPT to detach the stale
    resource (so history can't silently stay on), and still deploy."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  attached_branch="projects/gor-previews/branches/gor-pr-159",
                  pg_fail=lambda c: c[:3] == ["databricks", "postgres", "create-branch"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    # A detach `apps update` was issued dropping the lakebase-db (warehouse kept).
    detach = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(detach[detach.index("--json") + 1])
    assert all(r["name"] != "lakebase-db" for r in payload["resources"])
    assert any(r["name"] == "sql-warehouse" for r in payload["resources"])
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)  # deploy still ran


def test_provisioning_failure_detach_failure_warns_uncertain_not_stateless(monkeypatch, capsys):
    """codex #3: when BOTH provisioning AND the follow-up detach fail, do NOT claim stateless —
    warn loudly that history state is UNCERTAIN, and still deploy (exit 0)."""
    def boom(cmd):
        return (cmd[:3] == ["databricks", "postgres", "create-branch"]
                or cmd[:3] == ["databricks", "apps", "update"])
    _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
          attached_branch="projects/gor-previews/branches/gor-pr-159", hang=boom)
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "history state UNCERTAIN" in out
    assert out.rstrip().endswith("https://preview.example.test")


def test_create_or_reuse_tolerates_conflict_race(monkeypatch, capsys):
    """codex #5: a get-absent-then-create race where create raises RESOURCE_ALREADY_EXISTS is
    treated as REUSE (not a hard error that would wrongly degrade to stateless). History stays on."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING", "ACTIVE"],
                  attached_branch="projects/gor-previews/branches/gor-pr-159",
                  pg_conflict=lambda c: c[:3] == ["databricks", "postgres", "create-branch"])
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "already exists" in out  # fell back to reuse
    assert "Lakebase setup failed" not in out  # NOT treated as a failure
    # Provisioning continued past the branch to the database + attach.
    assert any(c[:3] == ["databricks", "postgres", "create-database"] for c in _cmds(calls))
    assert out.rstrip().endswith("https://preview.example.test")


def test_deploy_resolves_sp_id_by_polling_when_create_omits_it(monkeypatch):
    """BLOCKING H: a fresh `apps create --no-wait` response omits the SP client id (assigned
    slightly later). The deploy POLLS `apps get` until it is populated, THEN creates the role +
    database (spec.role) and attaches — so the running app boots with history ON."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], create_sp_empty=True)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    i_create = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "create"])
    i_role = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "create-role"])
    # The SP id came from an `apps get` issued AFTER create (the poll), before the role step.
    assert any(c[:3] == ["databricks", "apps", "get"] for c in cmds[i_create + 1:i_role])
    role = next(c for c in cmds if c[:3] == ["databricks", "postgres", "create-role"])
    assert "gor-sp-abc-123" in role  # resolved id used for the role
    cdb = next(c for c in cmds if c[:3] == ["databricks", "postgres", "create-database"])
    assert json.loads(cdb[cdb.index("--json") + 1])["spec"]["role"].endswith("/roles/gor-sp-abc-123")
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_sp_id_never_resolves_degrades_to_stateless(monkeypatch, capsys):
    """H (boundary): if the SP id never resolves within the bound, degrade to stateless — warn and
    continue the deploy (exit 0), never abort."""
    monkeypatch.setattr(preview, "SP_ID_TIMEOUT", 0)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"], sp_client_id="")  # apps get also empty
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "service-principal id did not resolve" in out
    assert out.rstrip().endswith("https://preview.example.test")
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_provisioning_failure_recovery_refresh_unreadable_warns_uncertain(monkeypatch, capsys):
    """codex: if the recovery refresh (`apps get`) can't be read after a provisioning failure, the
    handler must NOT escape/abort AND must NOT over-claim stateless — it can't confirm the server's
    resource state, so it warns UNCERTAIN (no detach, no false stateless), and the deploy still
    completes (exit 0)."""
    state = {"branch_seen": False, "hung": False}

    def hang(cmd):
        if cmd[:3] == ["databricks", "postgres", "create-branch"]:
            state["branch_seen"] = True
            return False  # let create-branch FAIL via pg_fail, not hang
        if state["branch_seen"] and not state["hung"] and cmd[:3] == ["databricks", "apps", "get"]:
            state["hung"] = True
            return True   # hang ONLY the recovery refresh (first apps get after the failure)
        return False

    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True,
                  attached_branch="projects/gor-previews/branches/gor-pr-159",
                  pg_fail=lambda c: c[:3] == ["databricks", "postgres", "create-branch"], hang=hang)
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "Lakebase setup failed" in out
    assert "UNCERTAIN" in out                         # could not confirm server state
    assert "STATELESS (history off)" not in out       # NEVER a false stateless claim
    assert out.rstrip().endswith("https://preview.example.test")  # did NOT abort
    # Could not read server truth -> did NOT send a (possibly wrong) detach.
    assert all(c[:3] != ["databricks", "apps", "update"] for c in _cmds(calls))


def test_recovery_detaches_server_applied_attach_despite_client_timeout(monkeypatch, capsys):
    """codex (the FALSE-stateless edge): the attach `apps update` TIMES OUT client-side but the
    SERVER actually APPLIED it. Recovery reads the REFRESHED app (shows lakebase-db attached) and
    MUST detach it — using the refreshed resource state (server truth), not the stale warehouse-only
    in-memory snapshot — then (and only then) claim stateless. git preserved, git_source omitted,
    resources = refreshed MINUS lakebase-db."""
    state = {"hung": False}

    def hang(cmd):
        if cmd[:3] == ["databricks", "apps", "update"] and not state["hung"]:
            state["hung"] = True
            return True   # hang ONLY the first apps update (the attach); the detach then succeeds
        return False

    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING", "ACTIVE"],
                  attached_branch="projects/gor-previews/branches/gor-pr-159", hang=hang)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    updates = [c for c in cmds if c[:3] == ["databricks", "apps", "update"]]
    assert len(updates) >= 2  # the hung attach, then the recovery detach
    detach = updates[-1]
    payload = json.loads(detach[detach.index("--json") + 1])
    assert all(r["name"] != "lakebase-db" for r in payload["resources"])  # detached (server truth)
    assert any(r["name"] == "sql-warehouse" for r in payload["resources"])  # refreshed resources kept
    assert payload["git_repository"]["url"]           # git preserved
    assert "git_source" not in payload                # git_source omitted
    out = capsys.readouterr().out
    assert "detached" in out
    assert out.rstrip().endswith("https://preview.example.test")


def test_git_source_app_precedence():
    """Precedence helper: pick a source that HAS git_repository, preferring the (complete) in-memory
    snapshot over a possibly-incomplete refreshed one; None when neither carries git."""
    complete = {"git_repository": {"url": "x.git", "provider": "gitHub"}, "resources": []}
    no_git = {"resources": [{"name": "sql-warehouse", "sql_warehouse": {"id": "wh"}}]}
    assert preview._git_source_app(complete, no_git) is complete   # in-memory has git -> preferred
    assert preview._git_source_app(no_git, complete) is complete   # fall back to the one WITH git
    assert preview._git_source_app(no_git, no_git) is None         # none -> caller refuses


def test_apps_update_refuses_to_clear_git_repository(monkeypatch):
    """REFUSE-RULE: when git_repository cannot be determined, _apps_update_resources returns False
    and sends NO apps update (a full-replace body without git_repository would CLEAR it)."""
    ran = {"n": 0}

    def run(cmd, **kwargs):
        ran["n"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(preview.subprocess, "run", run)
    app_without_git = {"resources": [{"name": "sql-warehouse", "sql_warehouse": {"id": "wh"}}]}
    ok = preview._apps_update_resources(
        "gor-pr-1", app_without_git,
        [{"name": "sql-warehouse", "sql_warehouse": {"id": "wh"}},
         {"name": "lakebase-db", "postgres": {"branch": "b", "database": "d",
                                              "permission": "CAN_CONNECT_AND_CREATE"}}],
        {}, [])
    assert ok is False
    assert ran["n"] == 0  # refused BEFORE any apps update -> no git-clearing PUT


def test_attach_refuses_and_degrades_when_git_unresolvable(monkeypatch, capsys):
    """REFUSE-RULE end to end: if git_repository is unresolvable, the attach refuses (no
    git-clearing apps update is sent), the deploy DEGRADES to stateless, and still exits 0."""
    monkeypatch.setattr(preview, "_preserve_git_repository", lambda app: None)
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "update"] for c in cmds)  # no git-clearing PUT
    out = capsys.readouterr().out
    assert "refusing the resource update" in out
    assert out.rstrip().endswith("https://preview.example.test")  # deploy still proceeded (degrade)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_existing_app_attaches_lakebase_resource(monkeypatch):
    """Redeploy of an existing preview attaches the lakebase-db resource via `apps update` (merge),
    ensures the SP Postgres role, and still redeploys from Git without a create."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=True)
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)
    update = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    names = [r["name"] for r in payload["resources"]]
    assert "sql-warehouse" in names and "lakebase-db" in names  # merged, warehouse kept
    lb = next(r for r in payload["resources"] if r["name"] == "lakebase-db")
    assert lb["postgres"]["branch"] == "projects/gor-previews/branches/gor-pr-159"
    # Full-replace update preserves git_repository (keeps it a git app) but omits git_source.
    assert payload["git_repository"]["url"] == REPO_GIT_URL
    assert "git_source" not in payload
    assert any(c[:3] == ["databricks", "postgres", "create-role"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_attach_update_body_keeps_git_repository_omits_git_source(monkeypatch, capsys):
    """LIVE-CAUGHT (two constraints): the lakebase-db attach is a full-replace `apps update`, so it
    MUST include git_repository (or `apps deploy --git-branch` is rejected: "Git repository must be
    configured ..."), and it MUST NOT include git_source (auto_deploy is disabled; the API rejects
    git_source on UpdateApp then). The explicit `apps deploy --git-branch` re-supplies the ref, so
    the git deploy still runs after the attach."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159"])
    cmds = _cmds(calls)
    update = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    assert payload["git_repository"]["url"] and payload["git_repository"]["provider"]  # (a) kept
    assert "git_source" not in payload                                                 # (b) omitted
    assert payload["user_api_scopes"] == ["sql", "genie"]
    assert {"sql-warehouse", "lakebase-db"} <= {r["name"] for r in payload["resources"]}
    i_update = cmds.index(update)
    i_deploy = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "deploy"])
    assert i_update < i_deploy  # git deploy runs AFTER the attach (and is not blocked)
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_reports_history_enabled_when_resource_survives(monkeypatch, capsys):
    """When the final apps-get shows the lakebase-db resource attached, the deploy reports history
    enabled (the committed app.yaml's USE_LAKEBASE=auto + valueFrom turn it on at runtime)."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"],
                  attached_branch="projects/gor-previews/branches/gor-pr-159")
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "Lakebase history enabled (branch projects/gor-previews/branches/gor-pr-159)" in out
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in _cmds(calls))


def test_deploy_warns_when_resource_stripped_after_deploy(monkeypatch, capsys):
    """If the lakebase-db resource is NOT present after deploy (hypothetically stripped), the
    deploy does not abort — it warns and still prints the URL (preview runs stateless)."""
    _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
          compute_states=["STARTING", "ACTIVE"], attached_branch=None)
    preview.main(["deploy", "--pr", "159"])
    out = capsys.readouterr().out
    assert "not attached after deploy" in out
    assert out.rstrip().endswith("https://preview.example.test")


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
    # WAREHOUSE_ID is no longer required (a dedicated warehouse is created-or-reused when it is
    # unset); the remaining pre-mutation stops are an empty --profile and an auth failure.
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


# --- Dedicated per-PR SQL warehouse (create-on-deploy / delete-on-destroy) ---------------
# Each preview owns an isolated serverless warehouse named gor-pr-<slug> instead of borrowing a
# shared one via WAREHOUSE_ID. WAREHOUSE_ID stays as an OPTIONAL bring-your-own override; a BYO
# warehouse is never created and never deleted (the destroy guard is NAME-based: only a warehouse
# named gor-pr-<slug> is ever reaped).


def _app_with_warehouse(wh_id):
    """A live apps-get JSON (git source matching a default --pr deploy) whose sql-warehouse
    resource points at `wh_id` — for managed-redeploy and destroy teardown tests."""
    return {"url": "https://preview.example.test",
            "service_principal_client_id": "sp-abc-123",
            "git_repository": {"url": REPO_GIT_URL, "provider": "gitHub"},
            "resources": [{"name": "sql-warehouse",
                           "sql_warehouse": {"id": wh_id, "permission": "CAN_USE"}}]}


def _wh_create_cmd(calls):
    return next((c for c, _ in calls if c[:3] == ["databricks", "warehouses", "create"]), None)


def _wh_create_body(calls):
    """The --json request body passed to `warehouses create` (the whole request goes via --json so
    it can carry the managed ownership tag)."""
    create = _wh_create_cmd(calls)
    assert create is not None, "no warehouses create call recorded"
    return json.loads(create[create.index("--json") + 1])


def _managed_wh(wh_id, slug="159"):
    """A `warehouses get` response for a TOOL-CREATED warehouse: name gor-pr-<slug> AND the managed
    ownership tag — so destroy's name+tag guard allows deletion."""
    name = f"gor-pr-{slug}"
    return {"id": wh_id, "name": name,
            "tags": {"custom_tags": [{"key": "gor_preview_managed", "value": name}]}}


def test_deploy_managed_creates_dedicated_warehouse(monkeypatch, capsys):
    """No WAREHOUSE_ID + a NEW app + no existing gor-pr-<slug> warehouse -> create a DEDICATED
    serverless PRO warehouse named gor-pr-<slug> (small, single cluster, short auto-stop) and
    attach ITS id as the sql-warehouse resource."""
    calls = _mock(monkeypatch, {}, existing=None, compute_states=["STARTING", "ACTIVE"],
                  wh_list=(), created_wh_id="wh-created")
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    create = _wh_create_cmd(calls)
    assert create is not None
    assert "--no-wait" in create
    body = _wh_create_body(calls)
    assert body["name"] == "gor-pr-159"
    assert body["cluster_size"] == "Small"
    assert body["enable_serverless_compute"] is True
    assert body["warehouse_type"] == "PRO"
    assert body["auto_stop_mins"] == 10
    assert body["min_num_clusters"] == 1
    assert body["max_num_clusters"] == 1
    # The authoritative OWNERSHIP tag: value == the per-PR warehouse name.
    assert body["tags"]["custom_tags"] == [{"key": "gor_preview_managed", "value": "gor-pr-159"}]
    # The created warehouse id is attached in the create body (replacing the use-WAREHOUSE_ID path).
    assert _json_body(calls)["resources"] == [
        {"name": "sql-warehouse", "sql_warehouse": {"id": "wh-created", "permission": "CAN_USE"}}]
    assert capsys.readouterr().out.rstrip().endswith("https://preview.example.test")


def test_deploy_managed_reuses_existing_warehouse_no_duplicate(monkeypatch):
    """A re-deploy/re-run reuses the gor-pr-<slug> warehouse by EXACT name — never duplicates:
    when one already exists, no `warehouses create` is issued and its id is attached both in the
    create body AND carried through into the lakebase-attach UpdateApp resources body."""
    calls = _mock(monkeypatch, {}, existing=None, compute_states=["STARTING", "ACTIVE"],
                  wh_list=[{"id": "wh-existing", "name": "gor-pr-159"}])
    preview.main(["deploy", "--pr", "159"])  # Lakebase ON so an UpdateApp (attach) is issued
    cmds = _cmds(calls)
    assert any(c[:3] == ["databricks", "warehouses", "list"] for c in cmds)
    assert all(c[:3] != ["databricks", "warehouses", "create"] for c in cmds)  # reused, not duplicated
    assert _json_body(calls)["resources"][0]["sql_warehouse"]["id"] == "wh-existing"
    # The reused warehouse id survives into the full-replace UpdateApp resources body.
    update = next(c for c in cmds if c[:3] == ["databricks", "apps", "update"])
    payload = json.loads(update[update.index("--json") + 1])
    wh = next(r for r in payload["resources"] if r["name"] == "sql-warehouse")
    assert wh["sql_warehouse"]["id"] == "wh-existing"


def test_deploy_managed_redeploy_reuses_attached_warehouse(monkeypatch):
    """Redeploying an EXISTING app that already references its gor-pr-<slug> warehouse reuses that
    id (no create), and still redeploys from Git without recreating the app."""
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("wh-managed"), already_active=True,
                  wh_list=[{"id": "wh-managed", "name": "gor-pr-159"}])
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "warehouses", "create"] for c in cmds)
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)
    assert any(c[:3] == ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_managed_existing_app_wrong_warehouse_stops(monkeypatch, capsys):
    """An existing app that references a warehouse which is NOT its dedicated gor-pr-<slug>
    warehouse stops WITHOUT creating an orphan (destroy + redeploy, or bring it as WAREHOUSE_ID)."""
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("other-wh"), already_active=True,
                  wh_list=())
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    assert exc.value.code != 0
    assert "not its dedicated" in capsys.readouterr().err
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "warehouses", "create"] for c in cmds)  # no orphan created
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_byo_warehouse_never_creates_or_lists(monkeypatch):
    """WAREHOUSE_ID brings your own warehouse: it is attached as-is, and the tool neither creates
    nor lists warehouses — so it can never be the owner that deletes it."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "byo-wh"}, existing=None,
                  compute_states=["STARTING", "ACTIVE"])
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    cmds = _cmds(calls)
    assert all(c[:2] != ["databricks", "warehouses"] for c in cmds)  # no create/list/get/delete
    assert _json_body(calls)["resources"][0]["sql_warehouse"]["id"] == "byo-wh"


def test_deploy_managed_warehouse_size_and_autostop_via_flags(monkeypatch):
    """--warehouse-size / --warehouse-auto-stop-mins override the dedicated warehouse config."""
    calls = _mock(monkeypatch, {}, existing=None, compute_states=["STARTING", "ACTIVE"], wh_list=())
    preview.main(["deploy", "--pr", "159", "--no-lakebase",
                  "--warehouse-size", "Large", "--warehouse-auto-stop-mins", "25"])
    body = _wh_create_body(calls)
    assert body["cluster_size"] == "Large"
    assert body["auto_stop_mins"] == 25


def test_deploy_managed_warehouse_size_and_autostop_via_env(monkeypatch):
    """PREVIEW_WAREHOUSE_SIZE / PREVIEW_WAREHOUSE_AUTO_STOP_MINS override the defaults too."""
    calls = _mock(monkeypatch, {"PREVIEW_WAREHOUSE_SIZE": "Medium",
                                "PREVIEW_WAREHOUSE_AUTO_STOP_MINS": "5"},
                  existing=None, compute_states=["STARTING", "ACTIVE"], wh_list=())
    preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    body = _wh_create_body(calls)
    assert body["cluster_size"] == "Medium"
    assert body["auto_stop_mins"] == 5


def test_deploy_rejects_bad_warehouse_auto_stop(monkeypatch, capsys):
    """A non-integer auto-stop is rejected BEFORE any workspace mutation."""
    calls = _mock(monkeypatch, {}, existing=None, wh_list=())
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159", "--no-lakebase", "--warehouse-auto-stop-mins", "soon"])
    assert exc.value.code != 0
    assert "auto-stop must be a whole number" in capsys.readouterr().err
    assert all(c[:2] != ["databricks", "warehouses"] for c in _cmds(calls))
    assert all(c[:3] != ["databricks", "apps", "create"] for c in _cmds(calls))


def test_deploy_managed_create_failure_fails_deploy_no_app(monkeypatch, capsys):
    """A warehouse is REQUIRED: a managed-create failure with no WAREHOUSE_ID FAILS the deploy with
    an actionable error, BEFORE the app is created (no half-built app, no apps deploy)."""
    calls = _mock(monkeypatch, {}, existing=None, wh_list=(), wh_create_fail=True)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    assert exc.value.code != 0
    err = capsys.readouterr().err
    assert "could not create the dedicated SQL warehouse" in err
    assert "WAREHOUSE_ID" in err  # points at the bring-your-own override
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)  # app never created
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in cmds)


def test_deploy_managed_create_without_id_fails_closed(monkeypatch, capsys):
    """If create returns no id AND the warehouse can't be resolved by name afterward, the deploy
    FAILS rather than attaching an unknown/empty warehouse."""
    calls = _mock(monkeypatch, {}, existing=None, wh_list=(), wh_create_no_id=True)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    assert exc.value.code != 0
    assert "could not resolve its id" in capsys.readouterr().err
    assert all(c[:3] != ["databricks", "apps", "create"] for c in _cmds(calls))


def test_destroy_deletes_dedicated_warehouse(monkeypatch):
    """Destroy reaps the per-PR gor-pr-<slug> warehouse discovered from the app's attached resource
    (verified by name AND the managed ownership tag), after deleting the app + Lakebase branch. The
    teardown order is app -> Lakebase branch -> warehouse."""
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("wh-managed"),
                  wh_get={"wh-managed": _managed_wh("wh-managed")})
    preview.main(["destroy", "--pr", "159", "--yes"])
    cmds = _cmds(calls)
    delete = next(c for c in cmds if c[:3] == ["databricks", "warehouses", "delete"])
    assert delete == ["databricks", "warehouses", "delete", "wh-managed"]
    # Ordering: app -> Lakebase branch -> warehouse.
    i_app = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "apps", "delete"])
    i_branch = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "postgres", "delete-branch"])
    i_wh = next(i for i, c in enumerate(cmds) if c[:3] == ["databricks", "warehouses", "delete"])
    assert i_app < i_branch < i_wh
    assert all(c[:3] != ["databricks", "warehouses", "create"] for c in cmds)


def test_destroy_warehouse_guard_refuses_non_preview_name(monkeypatch):
    """The teardown NAME guard never deletes a warehouse that is not named gor-pr-<slug> — so a
    shared/other warehouse attached to the app (e.g. a misconfigured resource) is left intact."""
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("shared-wh"),
                  wh_get={"shared-wh": {"id": "shared-wh", "name": "team-shared-warehouse"}},
                  wh_list=())
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert all(c[:3] != ["databricks", "warehouses", "delete"] for c in _cmds(calls))


def test_destroy_byo_warehouse_is_not_deleted(monkeypatch):
    """A bring-your-own warehouse (named something other than gor-pr-<slug>) is NEVER deleted on
    destroy: discovery finds no managed warehouse and nothing is deleted."""
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("byo-wh"),
                  wh_get={"byo-wh": {"id": "byo-wh", "name": "my-personal-warehouse"}}, wh_list=())
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert all(c[:3] != ["databricks", "warehouses", "delete"] for c in _cmds(calls))


def test_destroy_same_name_byo_without_tag_is_not_deleted(monkeypatch, capsys):
    """REGRESSION (the blocking bug): a BYO/foreign warehouse whose name COLLIDES with gor-pr-<slug>
    but which the tool did NOT create (no managed ownership tag) must NEVER be deleted — the tag,
    not the name, is the authoritative ownership proof."""
    collide = {"id": "byo-collide", "name": "gor-pr-159",
               "tags": {"custom_tags": [{"key": "team", "value": "analytics"}]}}  # NO managed tag
    calls = _mock(monkeypatch, {}, existing=_app_with_warehouse("byo-collide"),
                  wh_get={"byo-collide": collide})
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert all(c[:3] != ["databricks", "warehouses", "delete"] for c in _cmds(calls))
    assert "lacks the 'gor_preview_managed' ownership tag" in capsys.readouterr().out


def test_delete_preview_warehouse_guard_requires_name_and_tag(monkeypatch):
    """The deletion helper's OWN guard (independent of discovery): it deletes ONLY when the re-read
    warehouse has BOTH the exact name AND the managed tag. A name match without the tag, a tag
    without the name, or an unreadable get -> NO delete issued."""
    def _calls_for(get_response):
        recorded = []

        def run(cmd, **kwargs):
            recorded.append(cmd)
            if cmd[:3] == ["databricks", "warehouses", "get"]:
                if get_response is None:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(get_response), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        monkeypatch.setattr(preview.subprocess, "run", run)
        preview._delete_preview_warehouse("wh-x", "159", {}, [])
        return recorded

    tag = [{"key": "gor_preview_managed", "value": "gor-pr-159"}]
    # (a) name + tag -> DELETE.
    deleted = _calls_for({"id": "wh-x", "name": "gor-pr-159", "tags": {"custom_tags": tag}})
    assert ["databricks", "warehouses", "delete", "wh-x"] in deleted
    # (b) name matches but NO managed tag -> NO delete (BYO/foreign colliding name).
    assert all(c[:3] != ["databricks", "warehouses", "delete"]
               for c in _calls_for({"id": "wh-x", "name": "gor-pr-159", "tags": {"custom_tags": []}}))
    # (c) managed tag present but name does NOT match -> NO delete (name is the secondary guard).
    assert all(c[:3] != ["databricks", "warehouses", "delete"]
               for c in _calls_for({"id": "wh-x", "name": "other", "tags": {"custom_tags": tag}}))
    # (d) unreadable get -> NO delete.
    assert all(c[:3] != ["databricks", "warehouses", "delete"] for c in _calls_for(None))


def test_deploy_fails_closed_on_unreadable_warehouse_inventory(monkeypatch, capsys):
    """NON-BLOCKING A: a transient `warehouses list` failure must NOT be read as 'no warehouse
    exists' (which would CREATE a duplicate). The deploy fails closed with a clear error and never
    creates a warehouse or the app."""
    calls = _mock(monkeypatch, {}, existing=None, wh_list_fail=True)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159", "--no-lakebase"])
    assert exc.value.code != 0
    assert "could not list SQL warehouses" in capsys.readouterr().err
    cmds = _cmds(calls)
    assert all(c[:3] != ["databricks", "warehouses", "create"] for c in cmds)  # no duplicate created
    assert all(c[:3] != ["databricks", "apps", "create"] for c in cmds)


def test_destroy_tolerates_unreadable_inventory_when_app_gone(monkeypatch, capsys):
    """Teardown robustness: an unreadable inventory during warehouse discovery (app already gone)
    does NOT abort destroy — it warns and leaves the warehouse for a later re-run; the app + branch
    teardown still complete."""
    calls = _mock(monkeypatch, {}, existing=None, wh_list_fail=True)
    preview.main(["destroy", "--pr", "159", "--yes"])
    out = capsys.readouterr().out
    assert "could not search for the dedicated SQL warehouse" in out
    assert all(c[:3] != ["databricks", "warehouses", "delete"] for c in _cmds(calls))
    assert any(c[:3] == ["databricks", "postgres", "delete-branch"] for c in _cmds(calls))


def test_destroy_tolerates_already_gone_warehouse(monkeypatch, capsys):
    """Idempotent teardown: a delete that reports the warehouse already gone exits 0 without
    raising."""
    _mock(monkeypatch, {}, existing=_app_with_warehouse("wh-managed"),
          wh_get={"wh-managed": _managed_wh("wh-managed")}, wh_delete_missing=True)
    preview.main(["destroy", "--pr", "159", "--yes"])
    assert "SQL warehouse gor-pr-159 already gone" in capsys.readouterr().out


def test_destroy_finds_orphan_warehouse_by_name_when_app_gone(monkeypatch):
    """When the app is already gone, destroy still reaps a gor-pr-<slug> warehouse discovered by
    exact name (an orphan left by a degraded deploy) — provided it carries the managed tag."""
    calls = _mock(monkeypatch, {}, existing=None,
                  wh_list=[{"id": "wh-orphan", "name": "gor-pr-159"}],
                  wh_get={"wh-orphan": _managed_wh("wh-orphan")})
    preview.main(["destroy", "--pr", "159", "--yes"])
    delete = next(c for c in _cmds(calls) if c[:3] == ["databricks", "warehouses", "delete"])
    assert delete == ["databricks", "warehouses", "delete", "wh-orphan"]


# ============================================================================================
# FIX 1 — reused-branch stale-owner RECREATE (the "History is off" fix)
# ============================================================================================
#
# In-Postgres ownership reassignment is unexecutable under the real Lakebase privilege model, so a
# STALE-owned per-PR database is RECREATED via the control plane. EVERY destructive parameter is
# derived from ONE canonical validated database resource, with all components cross-checked.

_PROJ = "gor-previews"
_CUR_SP = "11111111-1111-1111-1111-111111111111"
_OLD_SP = "22222222-2222-2222-2222-222222222222"
_BR_159 = "projects/gor-previews/branches/gor-pr-159"
_EP_159 = _BR_159 + "/endpoints/primary"
_DB_159 = _BR_159 + "/databases/gor-pr-159"
_ROLE_CUR = _BR_159 + "/roles/gor-" + _CUR_SP
_ROLE_OLD = _BR_159 + "/roles/gor-" + _OLD_SP
# Production / cross-project paths that MUST be refused before any delete.
_EP_PROD = "projects/gor-previews/branches/production/endpoints/primary"
_DB_PROD = "projects/gor-previews/branches/production/databases/gor-pr-159"
_DB_OTHER_PROJ = "projects/other-project/branches/gor-pr-159/databases/gor-pr-159"
_EP_OTHER_PROJ = "projects/other-project/branches/gor-pr-159/endpoints/primary"


def _cp(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)


# ---- single canonical target (the cross-component binding) --------------------------------

def test_canonical_target_derives_everything_from_the_database_resource():
    """All destructive params are DERIVED from the one validated database resource — never taken
    from separate inputs."""
    target, reason = preview._canonical_recreate_target(
        "159", _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR)
    assert reason is None
    assert target == {"project": "gor-previews", "branch": _BR_159, "database": _DB_159,
                      "database_id": "gor-pr-159", "pg_name": "gor_pr_159"}


@pytest.mark.parametrize("kwargs, needle", [
    # endpoint in project A (gor-previews) but database in project B -> project guard
    (dict(endpoint=_EP_159, database_resource=_DB_OTHER_PROJ), "project"),
    # database in gor-previews but endpoint in another project -> cross-component
    (dict(endpoint=_EP_OTHER_PROJ, database_resource=_DB_159), "cross-component"),
    # production branch in the database resource -> resource guard (never a production delete)
    (dict(endpoint=_EP_159, database_resource=_DB_PROD), "resource guard"),
    # production endpoint with a valid gor-pr-159 database -> cross-component (branch mismatch)
    (dict(endpoint=_EP_PROD, database_resource=_DB_159), "cross-component"),
])
def test_canonical_target_rejects_cross_component_inconsistency(kwargs, needle):
    target, reason = preview._canonical_recreate_target(
        "159", _PROJ, kwargs["endpoint"], kwargs["database_resource"], "gor_pr_159", _ROLE_CUR)
    assert target is None and needle in reason


def test_canonical_target_rejects_name_and_role_mismatch():
    # resolved Postgres name not gor_pr_159 -> name guard
    t, r = preview._canonical_recreate_target("159", _PROJ, _EP_159, _DB_159, "databricks_postgres", _ROLE_CUR)
    assert t is None and "name guard" in r
    # current-SP role on a different branch -> cross-component
    bad_role = "projects/gor-previews/branches/production/roles/gor-" + _CUR_SP
    t, r = preview._canonical_recreate_target("159", _PROJ, _EP_159, _DB_159, "gor_pr_159", bad_role)
    assert t is None and "cross-component" in r


# ---- pure decider -------------------------------------------------------------------------

def test_recreate_decision_recreate_on_stale_prior_sp():
    action, reason, target = preview._stale_owner_recreate_decision(
        "159", _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_OLD, _ROLE_CUR)
    assert action == "recreate" and "prior app SP" in reason
    assert target["branch"] == _BR_159 and target["database"] == _DB_159


def test_recreate_decision_noop_when_current_owns():
    action, _reason, target = preview._stale_owner_recreate_decision(
        "159", _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR, _ROLE_CUR)
    assert action == "noop" and target is None


def test_recreate_decision_fail_safe_on_non_sp_owner():
    for tail in ("ralph.laite@example.com", "databricks_superuser"):
        owner = _BR_159 + "/roles/" + tail
        action, reason, target = preview._stale_owner_recreate_decision(
            "159", _PROJ, _EP_159, _DB_159, "gor_pr_159", owner, _ROLE_CUR)
        assert action == "skip" and "fail safe" in reason and target is None
        assert "ralph.laite@example.com" not in reason


def test_recreate_decision_rejects_production_endpoint():
    action, reason, target = preview._stale_owner_recreate_decision(
        "159", _PROJ, _EP_PROD, _DB_159, "gor_pr_159", _ROLE_OLD, _ROLE_CUR)
    assert action == "skip" and "cross-component" in reason and target is None


def test_recreate_decision_refuses_unresolved_db_name():
    action, reason, _t = preview._stale_owner_recreate_decision(
        "159", _PROJ, _EP_159, _DB_159, "", _ROLE_OLD, _ROLE_CUR)
    assert action == "skip" and "name guard" in reason


def test_recreate_decision_refuses_unresolved_owner():
    action, reason, _t = preview._stale_owner_recreate_decision(
        "159", _PROJ, _EP_159, _DB_159, "gor_pr_159", "", _ROLE_CUR)
    assert action == "skip" and "owning role" in reason


# ---- control-plane owner read + recreate --------------------------------------------------

def test_db_owner_role_reads_status_then_spec(monkeypatch):
    def run(cmd, **kw):
        if cmd[:3] == ["databricks", "postgres", "get-database"]:
            return _cp(cmd, 0, json.dumps({"spec": {"role": _ROLE_OLD}}))  # no status.role present
        return _cp(cmd, 1, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    assert preview._db_owner_role(_DB_159, {}, []) == _ROLE_OLD


def _owner_run(role, *, delete_rc=0, create_rc=0, create_err="", create_raise=None,
               db_resource=_DB_159, pg_name="gor_pr_159"):
    """Fake subprocess.run: get-database(db_resource) -> pg_name owned by `role`; delete/create per
    args (create_raise simulates a timeout/exception). Records all calls."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["databricks", "postgres", "get-database"]:
            return _cp(cmd, 0, json.dumps({"status": {"postgres_database": pg_name, "role": role}}))
        if cmd[:3] == ["databricks", "postgres", "delete-database"]:
            return _cp(cmd, delete_rc, "", "" if delete_rc == 0 else "delete failed")
        if cmd[:3] == ["databricks", "postgres", "create-database"]:
            if create_raise is not None:
                raise create_raise
            return _cp(cmd, create_rc, "", create_err)
        return _cp(cmd, 0, "")
    return run, calls


def _reconcile(**over):
    """Call the orchestrator with the canonical gor-pr-159 args, overridable per-test."""
    args = dict(database_resource=_DB_159, slug="159", project_id=_PROJ, role_name=_ROLE_CUR,
                sp_client_id="sp-abc-123", endpoint=_EP_159, env={}, auth_args=[])
    args.update(over)
    preview._reconcile_preview_db_ownership(
        args["database_resource"], args["slug"], args["project_id"], args["role_name"],
        args["sp_client_id"], args["endpoint"], args["env"], args["auth_args"])


def test_reconcile_recreates_stale_db_via_control_plane(monkeypatch):
    """A stale prior-SP-owned DB is recreated via the exact control-plane delete+create — delete the
    gor-pr-159 database, then create with PARENT + --database-id + name all DERIVED from that same
    resource and owned by the CURRENT SP role. NEVER a SQL DROP/ALTER."""
    run, calls = _owner_run(_ROLE_OLD)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()
    delete = next(c for c in calls if c[:3] == ["databricks", "postgres", "delete-database"])
    assert delete == ["databricks", "postgres", "delete-database", _DB_159]
    create = next(c for c in calls if c[:3] == ["databricks", "postgres", "create-database"])
    assert create[3] == _BR_159                                   # PARENT derived from the resource
    assert create[create.index("--database-id") + 1] == "gor-pr-159"
    assert json.loads(create[create.index("--json") + 1]) == {
        "spec": {"postgres_database": "gor_pr_159", "role": _ROLE_CUR}}
    i_del = next(i for i, c in enumerate(calls) if c[:3] == ["databricks", "postgres", "delete-database"])
    i_cre = next(i for i, c in enumerate(calls) if c[:3] == ["databricks", "postgres", "create-database"])
    assert i_del < i_cre
    joined = " ".join(" ".join(c) for c in calls).upper()
    assert "DROP" not in joined and "ALTER" not in joined
    assert "REASSIGN" not in joined and "OWNER TO" not in joined


def test_reconcile_noop_when_current_sp_already_owns(monkeypatch):
    run, calls = _owner_run(_ROLE_CUR)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)


def test_reconcile_fail_safe_skips_delete_on_non_sp_owner(monkeypatch, capsys):
    run, calls = _owner_run(_BR_159 + "/roles/databricks_superuser")
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert "fail safe" in capsys.readouterr().out


def test_reconcile_aborts_cross_project_endpoint_vs_database(monkeypatch, capsys):
    """codex attack (i): a valid endpoint in gor-previews + a same-slug database in ANOTHER project
    must ABORT before any delete (project guard)."""
    run, calls = _owner_run(_ROLE_OLD, db_resource=_DB_OTHER_PROJ)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(database_resource=_DB_OTHER_PROJ)   # endpoint stays _EP_159 in gor-previews
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)
    assert "project" in capsys.readouterr().out


def test_reconcile_aborts_production_branch_database(monkeypatch, capsys):
    """codex attack (ii): a production-branch database (or any non-gor-pr-<slug>) is refused — no
    delete, no create — and create can only ever be DERIVED onto the gor-pr-<slug> branch."""
    run, calls = _owner_run(_ROLE_OLD, db_resource=_DB_PROD)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(database_resource=_DB_PROD)
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)
    assert "resource guard" in capsys.readouterr().out


def test_reconcile_rejects_production_endpoint_no_delete(monkeypatch, capsys):
    run, calls = _owner_run(_ROLE_OLD)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(endpoint=_EP_PROD)
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert "cross-component" in capsys.readouterr().out


def test_reconcile_refuses_unresolved_db_name_no_delete(monkeypatch, capsys):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["databricks", "postgres", "get-database"]:
            return _cp(cmd, 1, "")   # name + owner unresolved
        return _cp(cmd, 0, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert "name guard" in capsys.readouterr().out


def test_recreate_helper_itself_refuses_inconsistent_target(monkeypatch):
    """The recreate helper re-derives + re-validates independently: called directly with a
    production-branch database it raises and does NOT delete (does not trust the caller)."""
    calls = []
    monkeypatch.setattr(preview.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or _cp(cmd, 0, ""))
    with pytest.raises(ValueError, match="refusing to recreate"):
        preview._recreate_preview_database("159", _PROJ, _EP_159, _DB_PROD, "gor_pr_159", _ROLE_CUR, {}, [])
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)


def test_reconcile_delete_succeeds_create_fails_returncode_critical(monkeypatch, capsys):
    run, _calls = _owner_run(_ROLE_OLD, create_rc=1, create_err="quota exceeded")
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()   # must NOT raise
    out = capsys.readouterr().out
    assert "CRITICAL" in out and "WITHOUT its database" in out


def test_reconcile_delete_succeeds_create_raises_exception_critical(monkeypatch, capsys):
    """FIX B: a create that RAISES (not just nonzero) after a successful delete is still CRITICAL."""
    run, _calls = _owner_run(_ROLE_OLD, create_raise=OSError("exec failed"))
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()   # must NOT raise
    out = capsys.readouterr().out
    assert "CRITICAL" in out and "WITHOUT its database" in out


def test_reconcile_delete_succeeds_create_times_out_critical(monkeypatch, capsys):
    """FIX B: a create that TIMES OUT after a successful delete is still CRITICAL (not a generic
    warning)."""
    run, _calls = _owner_run(_ROLE_OLD,
                             create_raise=subprocess.TimeoutExpired(["create"], 1))
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile()   # must NOT raise
    out = capsys.readouterr().out
    assert "CRITICAL" in out and ("uncertain completion" in out or "WITHOUT its database" in out)


def test_reconcile_delete_tolerates_already_gone_then_creates(monkeypatch):
    def run(cmd, **kw):
        if cmd[:3] == ["databricks", "postgres", "get-database"]:
            return _cp(cmd, 0, json.dumps({"status": {"postgres_database": "gor_pr_159", "role": _ROLE_OLD}}))
        if cmd[:3] == ["databricks", "postgres", "delete-database"]:
            return _cp(cmd, 1, "", "RESOURCE_DOES_NOT_EXIST: database does not exist")
        return _cp(cmd, 0, "")
    calls = []

    def rec(cmd, **kw):
        calls.append(cmd)
        return run(cmd, **kw)
    monkeypatch.setattr(preview.subprocess, "run", rec)
    _reconcile()
    assert any(c[:3] == ["databricks", "postgres", "create-database"] for c in calls)


def test_reconcile_not_triggered_on_fresh_database(monkeypatch):
    recorded = []
    monkeypatch.setattr(preview, "_reconcile_preview_db_ownership",
                        lambda *a, **k: recorded.append(a))
    _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None)
    preview.main(["deploy", "--pr", "159"])
    assert recorded == []


def test_reconcile_triggered_on_reused_database(monkeypatch):
    """A REUSED per-PR database invokes the orchestrator with (database_resource, slug, project_id,
    role_name, sp_client_id, endpoint) — the database resource + project are the source of truth."""
    recorded = []
    monkeypatch.setattr(preview, "_reconcile_preview_db_ownership",
                        lambda *a, **k: recorded.append(a))
    _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None,
          lb_existing=("get-project", "get-branch", "get-endpoint", "get-role", "get-database"))
    preview.main(["deploy", "--pr", "159"])
    assert len(recorded) == 1
    database_resource, slug, project_id, role_name, sp_client_id, endpoint = recorded[0][:6]
    assert database_resource == _DB_159
    assert slug == "159"
    assert project_id == _PROJ
    assert role_name == "projects/gor-previews/branches/gor-pr-159/roles/gor-sp-abc-123"
    assert sp_client_id == "sp-abc-123"
    assert endpoint == _EP_159


# ---- raw project/slug validated BEFORE normalization (never guess a destructive identity) -

@pytest.mark.parametrize("bad_project", [None, "", "   "])
def test_canonical_target_rejects_unresolved_project(bad_project):
    """A missing/empty project is refused BEFORE _pg_id would normalize it to 'gor' — no target."""
    target, reason = preview._canonical_recreate_target(
        "159", bad_project, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR)
    assert target is None and "project" in reason


@pytest.mark.parametrize("bad_slug", [None, "", "   ", "Bad_Slug", "gor pr"])
def test_canonical_target_rejects_unresolved_or_malformed_slug(bad_slug):
    """A missing/empty/malformed slug is refused BEFORE _preview_branch_id/_pg_db_name would turn it
    into gor-pr-none / gor_pr_none — no target."""
    target, reason = preview._canonical_recreate_target(
        bad_slug, _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR)
    assert target is None and "slug" in reason


def test_canonical_target_rejects_overlong_slug():
    """An overlong slug (beyond the CLI's 23-char limit, enforced via the shared validate_slug) is
    refused in the binder — so a truncated gor-pr-<slug> / gor_pr_<slug> target cannot form."""
    target, reason = preview._canonical_recreate_target(
        "a" * 57, _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR)
    assert target is None and "slug" in reason


def test_overlong_slug_collision_pair_both_refused_zero_destructive(monkeypatch):
    """The exact collision pair: two DISTINCT overlong slugs that previously TRUNCATED (at 63 chars)
    to the SAME destructive target. The test builds EVERY component (database resource, endpoint,
    roles, Postgres name) from that shared TRUNCATED target, so the resource-mismatch guard would
    NOT catch these — ONLY slug length-validation does. Both slugs must be refused in the decider AND
    the helper with zero delete/create, so this test fails if length-validation is ever removed."""
    slug_x, slug_y = "a" * 56 + "x", "a" * 56 + "y"
    tb = "gor-pr-" + "a" * 56                      # the shared truncated branch id both normalize to
    assert preview._preview_branch_id(slug_x) == tb == preview._preview_branch_id(slug_y)
    base = "projects/gor-previews/branches/" + tb
    db_trunc = base + "/databases/" + tb
    ep_trunc = base + "/endpoints/primary"
    role_cur = base + "/roles/gor-" + _CUR_SP
    role_old = base + "/roles/gor-" + _OLD_SP
    pg_trunc = preview._pg_db_name(slug_x)         # the shared truncated Postgres name
    assert pg_trunc == preview._pg_db_name(slug_y)
    for slug in (slug_x, slug_y):
        # Every component is consistent with the truncated target, so the resource guard passes; only
        # the length check can reject -> decider returns no target, helper refuses with no calls.
        action, _reason, target = preview._stale_owner_recreate_decision(
            slug, _PROJ, ep_trunc, db_trunc, pg_trunc, role_old, role_cur)
        assert action == "skip" and target is None
        calls = []
        monkeypatch.setattr(preview.subprocess, "run",
                            lambda cmd, **kw: calls.append(cmd) or _cp(cmd, 0, ""))
        with pytest.raises(ValueError, match="refusing to recreate"):
            preview._recreate_preview_database(
                slug, _PROJ, ep_trunc, db_trunc, pg_trunc, role_cur, {}, [])
        assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
        assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)


def test_recreate_helper_refuses_unresolved_project_zero_destructive_calls(monkeypatch):
    """`_recreate_preview_database` independently revalidates: project_id=None -> raises, NO
    delete-database and NO create-database call."""
    calls = []
    monkeypatch.setattr(preview.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _cp(cmd, 0, ""))
    with pytest.raises(ValueError, match="refusing to recreate"):
        preview._recreate_preview_database("159", None, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR, {}, [])
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)


def test_recreate_helper_refuses_unresolved_slug_zero_destructive_calls(monkeypatch):
    """slug=None -> raises, NO delete-database and NO create-database call (no gor-pr-none target)."""
    calls = []
    monkeypatch.setattr(preview.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _cp(cmd, 0, ""))
    with pytest.raises(ValueError, match="refusing to recreate"):
        preview._recreate_preview_database(None, _PROJ, _EP_159, _DB_159, "gor_pr_159", _ROLE_CUR, {}, [])
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)


def test_reconcile_refuses_unresolved_project_no_delete(monkeypatch, capsys):
    """Orchestrator with an unresolved project -> skip, no destructive calls (join the fail-safe)."""
    run, calls = _owner_run(_ROLE_OLD)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(project_id=None)
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)
    assert "project" in capsys.readouterr().out


def test_reconcile_refuses_unresolved_slug_no_delete(monkeypatch, capsys):
    run, calls = _owner_run(_ROLE_OLD)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(slug="")
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)
    assert "slug" in capsys.readouterr().out


def test_reconcile_rejects_wrong_database_id(monkeypatch, capsys):
    """A database resource whose --database-id != gor-pr-<slug> (branch ok) -> ABORT, no delete."""
    wrong_id = _BR_159 + "/databases/gor-pr-158"
    run, calls = _owner_run(_ROLE_OLD, db_resource=wrong_id)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(database_resource=wrong_id)
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert "resource guard" in capsys.readouterr().out


def test_reconcile_rejects_other_preview_target(monkeypatch, capsys):
    """An 'other-preview' database (gor-pr-158, a DIFFERENT slug than the deploy's 159) -> ABORT, no
    delete — delete/create must target EXACTLY this deploy's own slug."""
    other = "projects/gor-previews/branches/gor-pr-158/databases/gor-pr-158"
    run, calls = _owner_run(_ROLE_OLD, db_resource=other)
    monkeypatch.setattr(preview.subprocess, "run", run)
    _reconcile(database_resource=other)   # deploy slug stays 159
    assert all(c[:3] != ["databricks", "postgres", "delete-database"] for c in calls)
    assert all(c[:3] != ["databricks", "postgres", "create-database"] for c in calls)
    assert "resource guard" in capsys.readouterr().out


# ============================================================================================
# FIX 2 — make the deploying user an admin of the preview's admin panel
# ============================================================================================

def test_parse_app_yaml_env_reemits_committed_env_preserving_valuefrom():
    """The committed app.yaml env is re-emitted verbatim as deployment EnvVars — crucially the
    valueFrom resource references (DATABRICKS_WAREHOUSE_ID / LAKEBASE_HOST) are passed through as
    `value_from`, NOT resolved to literals."""
    text = (preview.ROOT / "app" / "app.yaml").read_text()
    entries = preview._parse_app_yaml_env(text)
    assert {"name": "DATABRICKS_WAREHOUSE_ID", "value_from": "sql-warehouse"} in entries
    assert {"name": "LAKEBASE_HOST", "value_from": "lakebase-db"} in entries
    assert {"name": "USE_LAKEBASE", "value": "auto"} in entries
    # no committed entry carries BOTH a value and a value_from
    assert all(("value" in e) ^ ("value_from" in e) for e in entries)


def test_parse_app_yaml_env_fail_safe_on_no_env_section():
    with pytest.raises(ValueError, match="no non-empty"):
        preview._parse_app_yaml_env("command:\n  - python\n  - app.py\n")


def test_parse_app_yaml_env_fail_safe_on_unparseable():
    with pytest.raises(ValueError, match="no non-empty|could not parse"):
        preview._parse_app_yaml_env("::: not valid yaml :::\n\t- broken")


def test_deployed_app_yaml_text_fetches_the_selected_remote_ref_first(monkeypatch):
    """The env text comes AUTHORITATIVELY from the fetched remote ref (`git fetch <url> <branch>`
    then `git show FETCH_HEAD:app/app.yaml`) — the fetch of the SELECTED remote happens first."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["git", "fetch"]:
            return _cp(cmd, 0, "")
        if cmd[:2] == ["git", "show"] and cmd[2] == "FETCH_HEAD:app/app.yaml":
            return _cp(cmd, 0, "env:\n  - name: FROM_DEPLOYED_REF\n    value: yes\n")
        return _cp(cmd, 1, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    text = preview._deployed_app_yaml_text("feature/x", "https://github.com/org/repo.git", {})
    assert "FROM_DEPLOYED_REF" in text
    fetch = next(c for c in calls if c[:2] == ["git", "fetch"])
    assert fetch[-2:] == ["https://github.com/org/repo.git", "feature/x"]  # the SELECTED remote+ref
    # the FETCH_HEAD read happens only AFTER the fetch (authoritative, not a local ref)
    assert [c[:2] for c in calls].index(["git", "fetch"]) < \
           next(i for i, c in enumerate(calls) if c[:2] == ["git", "show"])


def test_deployed_app_yaml_text_ignores_local_same_named_fork_branch(monkeypatch):
    """A fork branch that SHARES A NAME with a LOCAL branch: the fetched FORK ref must win — a local
    `git show <branch>:...` is NEVER consulted."""
    def run(cmd, **kw):
        if cmd[:2] == ["git", "fetch"]:
            return _cp(cmd, 0, "")
        if cmd[:2] == ["git", "show"] and cmd[2] == "FETCH_HEAD:app/app.yaml":
            return _cp(cmd, 0, "env:\n  - name: FORK_WINS\n    value: yes\n")
        if cmd[:2] == ["git", "show"]:
            # a LOCAL same-named branch exists with DIFFERENT content — must be ignored
            return _cp(cmd, 0, "env:\n  - name: LOCAL_STALE\n    value: no\n")
        return _cp(cmd, 1, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    text = preview._deployed_app_yaml_text("topic", "https://github.com/fork/repo.git", {})
    assert "FORK_WINS" in text and "LOCAL_STALE" not in text


def test_deployed_app_yaml_text_ignores_stale_local_and_origin_refs(monkeypatch):
    """With stale local AND origin/<branch> tracking refs present, the FRESHLY-FETCHED ref wins."""
    def run(cmd, **kw):
        if cmd[:2] == ["git", "fetch"]:
            return _cp(cmd, 0, "")
        if cmd[:2] == ["git", "show"] and cmd[2] == "FETCH_HEAD:app/app.yaml":
            return _cp(cmd, 0, "env:\n  - name: FRESH\n    value: yes\n")
        if cmd[:2] == ["git", "show"]:  # local `main`/`origin/main` tracking refs, stale
            return _cp(cmd, 0, "env:\n  - name: STALE\n    value: no\n")
        return _cp(cmd, 1, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    text = preview._deployed_app_yaml_text("main", "https://github.com/org/repo.git", {})
    assert "FRESH" in text and "STALE" not in text


def test_deployed_app_yaml_text_fail_safe_when_fetch_fails(monkeypatch):
    """If the authoritative remote ref cannot be fetched, ABORT (fail-safe) — NEVER fall back to a
    local/tracking copy (even if a local `git show` would succeed)."""
    def run(cmd, **kw):
        if cmd[:2] == ["git", "fetch"]:
            return _cp(cmd, 1, "fatal: couldn't fetch")
        if cmd[:2] == ["git", "show"]:
            return _cp(cmd, 0, "env:\n  - name: LOCAL\n    value: no\n")  # present but must be ignored
        return _cp(cmd, 1, "")
    monkeypatch.setattr(preview.subprocess, "run", run)
    with pytest.raises(ValueError, match="deployed ref"):
        preview._deployed_app_yaml_text("feature/x", "https://github.com/org/repo.git", {})


def test_merge_admin_principals_appends_deployer_when_none_configured():
    out, admins = preview._merge_admin_principals(
        [{"name": "USE_LAKEBASE", "value": "auto"}], "deployer@example.com")
    assert {"name": "USE_LAKEBASE", "value": "auto"} in out       # other entries preserved
    assert {"name": "GOR_ADMIN_PRINCIPALS", "value": "deployer@example.com"} in out
    assert admins == ["deployer@example.com"]


def test_merge_admin_principals_appends_not_clobbers_existing_list():
    out, admins = preview._merge_admin_principals(
        [{"name": "GOR_ADMIN_PRINCIPALS", "value": "boss@example.com, boss@example.com "}],
        "deployer@example.com")
    adm = [e for e in out if e["name"] == "GOR_ADMIN_PRINCIPALS"]
    assert len(adm) == 1  # exactly one entry, not a duplicate
    assert adm[0]["value"] == "boss@example.com,deployer@example.com"  # existing kept, deployer appended
    assert admins == ["boss@example.com", "deployer@example.com"]


def test_merge_admin_principals_dedups_deployer_case_insensitively():
    out, admins = preview._merge_admin_principals(
        [{"name": "GOR_ADMIN_PRINCIPALS", "value": "Deployer@Example.com"}], "deployer@example.com")
    assert admins == ["Deployer@Example.com"]  # dedup, original casing preserved, no clobber


def test_merge_admin_principals_aborts_on_resource_backed_with_deployer():
    """A resource-backed (value_from) GOR_ADMIN_PRINCIPALS cannot be merged with a literal deployer
    principal — ABORT rather than silently replace the reference with a literal."""
    with pytest.raises(ValueError, match="resource"):
        preview._merge_admin_principals(
            [{"name": "GOR_ADMIN_PRINCIPALS", "value_from": "admin-secret"}], "deployer@example.com")


def test_merge_admin_principals_preserves_resource_backed_when_no_deployer():
    """With nothing to add (no deployer), a resource-backed admin entry is preserved verbatim."""
    out, admins = preview._merge_admin_principals(
        [{"name": "GOR_ADMIN_PRINCIPALS", "value_from": "admin-secret"}], "")
    assert {"name": "GOR_ADMIN_PRINCIPALS", "value_from": "admin-secret"} in out
    assert admins is None


def test_deploy_injects_full_env_plus_deployer_admin(monkeypatch):
    """End-to-end: the git deploy sends the COMPLETE committed env (valueFrom preserved) PLUS
    GOR_ADMIN_PRINCIPALS resolved to the deploying principal."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, deploy_user="alice@example.com")
    preview.main(["deploy", "--pr", "159"])
    env_vars = _deploy_env_vars(calls)
    # full committed env re-emitted, including the valueFrom resource references
    assert {"name": "DATABRICKS_WAREHOUSE_ID", "value_from": "sql-warehouse"} in env_vars
    assert {"name": "LAKEBASE_HOST", "value_from": "lakebase-db"} in env_vars
    # the deploying principal is injected as an admin (resolved at deploy, never hardcoded)
    adm = next(e for e in env_vars if e["name"] == "GOR_ADMIN_PRINCIPALS")
    assert adm["value"] == "alice@example.com"


def test_deploy_uses_deployed_ref_env_not_local(monkeypatch):
    """The deployment env_vars come from the DEPLOYED ref's app.yaml, even when it diverges from the
    orchestrator's local app/app.yaml (e.g. a --pr/fork deploy that added a new env var)."""
    divergent = ("env:\n"
                 "  - name: DATABRICKS_WAREHOUSE_ID\n    valueFrom: sql-warehouse\n"
                 "  - name: ONLY_ON_DEPLOYED_BRANCH\n    value: \"42\"\n")
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, deploy_user="alice@example.com",
                  deployed_app_yaml=divergent)
    preview.main(["deploy", "--pr", "159"])
    env_vars = _deploy_env_vars(calls)
    assert {"name": "ONLY_ON_DEPLOYED_BRANCH", "value": "42"} in env_vars  # from the deployed ref
    assert {"name": "DATABRICKS_WAREHOUSE_ID", "value_from": "sql-warehouse"} in env_vars
    adm = next(e for e in env_vars if e["name"] == "GOR_ADMIN_PRINCIPALS")
    assert adm["value"] == "alice@example.com"


def test_deploy_aborts_when_app_yaml_env_unavailable(monkeypatch, capsys):
    """FAIL SAFE: if the committed app.yaml env cannot be read from the deployed ref, the deploy
    ABORTS rather than deploying with a partial env (which, since env_vars overrides app.yaml, would
    drop the warehouse/Lakebase wiring). The git deploy must never run."""
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, app_yaml_unavailable=True)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))  # never deployed
    assert "deployed ref" in capsys.readouterr().err


def test_deploy_aborts_when_admin_principals_resource_backed(monkeypatch, capsys):
    """FAIL SAFE: if the deployed app.yaml sets GOR_ADMIN_PRINCIPALS from a resource (value_from),
    refuse to silently replace it with a literal — abort rather than downgrade."""
    resource_backed = ("env:\n"
                       "  - name: DATABRICKS_WAREHOUSE_ID\n    valueFrom: sql-warehouse\n"
                       "  - name: GOR_ADMIN_PRINCIPALS\n    valueFrom: admin-secret\n")
    calls = _mock(monkeypatch, {"WAREHOUSE_ID": "wh"}, existing=None, deploy_user="alice@example.com",
                  deployed_app_yaml=resource_backed)
    with pytest.raises(SystemExit) as exc:
        preview.main(["deploy", "--pr", "159"])
    assert exc.value.code != 0
    assert all(c[:3] != ["databricks", "apps", "deploy"] for c in _cmds(calls))
    assert "resource" in capsys.readouterr().err
