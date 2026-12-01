"""Workspace-agnostic contributor previews via the Databricks Apps GIT-DEPLOY model.

Invoked through scripts/preview.sh.

A preview is a FULL Databricks Apps deploy of ``gor-pr-<slug>`` that points the app at a
Git ref (the PR branch) with source path ``app``, so the **Databricks Apps platform builds
the frontend server-side on deploy** — the same server-side build the standard Git-based
Apps deploy uses (CLAUDE.md: "app/package.json runs the frontend build on deploy"). A
contributor therefore needs **no local Node/npm** and **no local app/frontend/dist**, and a
preview never goes through the local-build bundle/sync path — so previews work in
environments that cannot reach the npm registry locally (the build runs in Databricks cloud).

Properties preserved from the previous bundle-based previews:
  * Per-slug isolated — isolation is the app NAME ``gor-pr-<slug>`` (no shared bundle/
    Terraform state to leak across slugs, so no per-slug state cache to manage).
  * Stateless — only a ``sql-warehouse`` resource is attached; no Lakebase. The app reads
    its committed app.yaml (the ``lakebase-db`` resource is optional, exactly like a
    customer who deploys without history), so history stays off.
  * Workspace-agnostic — uses your CLI auth (``--profile`` / env / default), no workspace
    or profile is built in.

Automatic catalog/system grants are NOT applied for previews; unavailable data degrades
gracefully. An admin can apply the app's /api/setup/grants SQL separately if needed.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Relative path to the app source within the repo — matches databricks.yml's
# source_code_path (./app) and the README's Apps-UI "source code path: app".
APP_SOURCE_PATH = "app"
DEFAULT_GIT_PROVIDER = "gitHub"
# All-users group granted CAN_USE so a preview is shareable org-wide. Overridable via
# SHARE_GROUP (set it empty to skip sharing). "account users" is the account-level group;
# some workspaces use "users" — override if your workspace differs.
DEFAULT_SHARE_GROUP = "account users"
# A newly created app is STOPPED; `apps deploy` is rejected unless the app is RUNNING, so the
# deploy path starts the app and polls compute to ACTIVE first. Both polls are wall-clock bounded
# so a stuck workspace errors clearly instead of hanging. The server-side npm build can be slow,
# hence the generous deploy budget. Overridable via env for constrained workspaces.
COMPUTE_READY_TIMEOUT = int(os.environ.get("PREVIEW_COMPUTE_TIMEOUT", "900"))  # seconds to reach compute ACTIVE
DEPLOY_TIMEOUT = int(os.environ.get("PREVIEW_DEPLOY_TIMEOUT", "1200"))  # seconds for a deployment to finish
POLL_INTERVAL = int(os.environ.get("PREVIEW_POLL_INTERVAL", "10"))  # seconds between readiness polls
# Per-CLI-call cap: a single hung `databricks`/`git` request can otherwise block forever and
# defeat the wall-clock deadlines, so every _run gets a timeout (bounded by the remaining budget
# in poll loops, else this default).
DEFAULT_CALL_TIMEOUT = int(os.environ.get("PREVIEW_CALL_TIMEOUT", "300"))  # seconds per CLI call


def validate_slug(value):
    """Return the canonical slug used for the app name gor-pr-<slug>."""
    slug = value.strip()
    if not slug:
        raise ValueError("preview requires a non-empty PR number or branch slug.")
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", slug):
        raise ValueError("A preview slug must contain only lowercase letters, digits, and hyphens, "
                         "and start/end with a letter or digit.")
    if len(f"gor-pr-{slug}") > 30:
        raise ValueError("A preview slug must be at most 23 characters so the app name is at most 30 characters.")
    return slug


def derive_slug(*, pr=None, slug=None, branch=None):
    """The app-name slug from --pr (preferred), --slug, or a sanitized branch."""
    if pr is not None:
        if not re.fullmatch(r"[0-9]+", pr) or int(pr) < 1:
            raise ValueError("--pr must be a positive PR number.")
        return validate_slug(str(int(pr)))
    if slug is not None:
        return validate_slug(slug)
    if not branch or branch == "HEAD":
        raise ValueError("Cannot derive a slug from detached HEAD; pass --pr or --slug.")
    return validate_slug(re.sub(r"[^a-z0-9-]+", "-", branch.lower()).strip("-"))


def normalize_git_url(url):
    """The https ``.git`` form of a remote URL for the Apps git_repository field.

    Accepts https and scp-like SSH (git@github.com:org/repo.git) and ssh:// forms, so a
    contributor whose ``origin`` is SSH still gets a URL Databricks can clone over https."""
    u = (url or "").strip()
    if not u:
        raise ValueError("Could not determine the Git repository URL; pass --git-url "
                         "(or set an 'origin' remote).")
    scp = re.match(r"^git@([^:]+):(.+)$", u)  # git@github.com:org/repo.git
    if scp:
        u = f"https://{scp.group(1)}/{scp.group(2)}"
    u = re.sub(r"^ssh://git@", "https://", u)
    u = u.rstrip("/")
    if not u.endswith(".git"):
        u += ".git"
    return u


def _run(cmd, env, *, capture=False, check=False, timeout=None):
    """subprocess.run with a bounded timeout so a hung CLI call can never block past the
    wall-clock deadlines. A TimeoutExpired becomes a clear ValueError (which main() turns into a
    nonzero exit). `timeout` defaults to DEFAULT_CALL_TIMEOUT; poll loops pass the remaining budget."""
    try:
        return subprocess.run(cmd, cwd=ROOT, env=env, text=True, capture_output=capture,
                              check=check,
                              timeout=DEFAULT_CALL_TIMEOUT if timeout is None else timeout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"'{' '.join(cmd[:3])} …' did not return within {int(exc.timeout)}s "
                         f"(the CLI call hung); aborting.") from exc


def _origin_url(env):
    r = _run(["git", "remote", "get-url", "origin"], env, capture=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def resolve_ref_and_url(args, env):
    """Return (git_branch, git_url) to deploy. The branch MUST be pushed to the repo.

    Precedence for the branch: --branch; else the head branch of --pr (via `gh pr view`);
    else the current checked-out branch (for --slug or a bare invocation).

    The repo URL is `--git-url` when given, otherwise the `origin` remote — EXCEPT for --pr,
    where (fork-aware) it resolves the PR's head repository too, so a PR opened from a fork
    deploys the fork's branch from the fork's repo rather than the fork's branch name against
    the upstream repo. An explicit --git-url always wins."""
    explicit_url = (args.git_url or "").strip()
    if args.branch and args.branch.strip():
        return args.branch.strip(), normalize_git_url(explicit_url or _origin_url(env))
    if args.pr:
        r = _run(["gh", "pr", "view", str(int(args.pr)), "--json",
                  "headRefName,headRepositoryOwner,headRepository"], env, capture=True)
        if r.returncode != 0 or not r.stdout.strip():
            raise ValueError(f"Could not resolve PR #{args.pr} via `gh pr view` "
                             f"({r.stderr.strip()[:120]}). Install/authenticate `gh`, or pass "
                             "--branch <git-branch> (and --git-url for a fork).")
        try:
            info = json.loads(r.stdout)
            branch = info["headRefName"]
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Unexpected `gh pr view` output for PR #{args.pr}: {exc}. "
                             "Pass --branch <git-branch> explicitly.") from exc
        if explicit_url:
            url = explicit_url
        else:
            owner = (info.get("headRepositoryOwner") or {}).get("login")
            repo = (info.get("headRepository") or {}).get("name")
            # Fork-aware: build the head-repo URL; fall back to origin for the base-repo case.
            url = f"https://github.com/{owner}/{repo}.git" if owner and repo else _origin_url(env)
        return branch, normalize_git_url(url)
    r = _run(["git", "branch", "--show-current"], env, capture=True, check=True)
    branch = r.stdout.strip()
    if not branch:
        raise ValueError("Detached HEAD: pass --branch <git-branch> (or --pr / --slug on a branch).")
    return branch, normalize_git_url(explicit_url or _origin_url(env))


def _share(app_name, env, auth_args):
    """Best-effort: grant the all-users group CAN_USE so the preview is shareable org-wide.

    Uses update-permissions (additive) so it never removes the deployer's own CAN_MANAGE.
    Non-fatal: a workspace that disallows the group just logs a warning."""
    group = env.get("SHARE_GROUP", DEFAULT_SHARE_GROUP).strip()
    if not group:
        return
    acl = {"access_control_list": [{"group_name": group, "permission_level": "CAN_USE"}]}
    r = _run(["databricks", "apps", "update-permissions", app_name, "--json", json.dumps(acl),
              *auth_args], env, capture=True)
    if r.returncode == 0:
        print(f"  shared with '{group}' (CAN_USE)")
    else:
        print(f"  (warning) could not share with '{group}': {r.stderr.strip()[:140]}")


def _get_app(app_name, env, auth_args, *, timeout=None):
    """The app's `apps get` JSON dict, or None if it does not exist / can't be parsed."""
    r = _run(["databricks", "apps", "get", app_name, *auth_args, "--output", "json"],
             env, capture=True, timeout=timeout)
    if r.returncode != 0:
        return None
    try:
        parsed = json.loads(r.stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _warehouse_id(app):
    """The id of the app's attached sql-warehouse resource, or "" if none."""
    for res in (app.get("resources") or []):
        if res.get("name") == "sql-warehouse":
            return ((res.get("sql_warehouse") or {}).get("id") or "")
    return ""


def _compute_state(app):
    """The app's compute lifecycle state (e.g. ACTIVE/STARTING/STOPPED/ERROR), upper-cased."""
    return ((app.get("compute_status") or {}).get("state") or "").upper()


_DEPLOYMENT_LIST_KEYS = ("deployments", "app_deployments")


def _deployment_ids(app_name, env, auth_args, *, timeout=None):
    """A set of existing deployment ids on a SUCCESSFUL, WELL-FORMED `apps list-deployments`
    (possibly the empty set), or None when the snapshot is UNAVAILABLE.

    None must never be conflated with set(): an unavailable snapshot treated as "empty" would
    make a pre-existing stale deployment look new in a (post - pre) diff and re-open the
    stale-tracking fail-open. Validation is strict — ANYTHING not positively a clean list of
    well-formed deployment entries is UNAVAILABLE (None):
      1. command nonzero, timed out, or stdout not parseable JSON -> None;
      2. normalize to the list: a top-level JSON array, or a dict with exactly ONE recognized
         key (deployments / app_deployments) whose value IS a list; anything else -> None;
      3. every entry must be a dict with a non-empty string deployment_id — a single malformed
         entry makes the whole snapshot None (never silently skipped);
      4. only then return the set of ids (legitimately set() for a genuine empty list)."""
    try:
        r = _run(["databricks", "apps", "list-deployments", app_name, *auth_args,
                  "--output", "json"], env, capture=True, timeout=timeout)
    except ValueError:
        return None  # a hung/timed-out list call is UNAVAILABLE, fail closed downstream
    if r.returncode:
        return None
    try:
        data = json.loads(r.stdout)
    except (ValueError, TypeError):
        return None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        keys = [k for k in _DEPLOYMENT_LIST_KEYS if k in data]
        if len(keys) != 1 or not isinstance(data[keys[0]], list):
            return None  # ambiguous/missing key, or value not a list -> unavailable
        items = data[keys[0]]
    else:
        return None  # not a list or dict -> unavailable
    ids = set()
    for entry in items:
        if not isinstance(entry, dict):
            return None
        dep_id = entry.get("deployment_id")
        if not isinstance(dep_id, str) or not dep_id:
            return None  # malformed entry -> whole snapshot unavailable, not partially trusted
        ids.add(dep_id)
    return ids


def _new_deployment_id(app_name, env, auth_args, pre_ids, *, timeout=None):
    """The id of the deployment that appeared AFTER pre_ids was snapshotted — i.e. the one this
    deploy (or the start-time auto-deploy) created. Returns "" (so the caller FAILS CLOSED) when
    difference-based discovery is not trustworthy: the pre-deploy snapshot was UNAVAILABLE
    (pre_ids is None), the current list is UNAVAILABLE, or the new deployment is ambiguous (zero
    or more than one new id). Never diffs against an unreliable snapshot."""
    if pre_ids is None:
        return ""
    now_ids = _deployment_ids(app_name, env, auth_args, timeout=timeout)
    if now_ids is None:
        return ""
    new = now_ids - pre_ids
    return next(iter(new)) if len(new) == 1 else ""


def _deploy_id_from_output(stdout):
    """The deployment_id from `apps deploy --output json` stdout, or "" if not parseable."""
    try:
        return (json.loads(stdout) or {}).get("deployment_id") or ""
    except (ValueError, TypeError):
        return ""


def _deployment_status(app_name, deployment_id, env, auth_args, *, timeout=None):
    """The state of ONE specific deployment via `apps get-deployment`, upper-cased ("" if the
    call fails or is unparseable). Polling a specific id — not whatever active_deployment happens
    to be — means a stale older SUCCEEDED can never be mistaken for the new build finishing."""
    r = _run(["databricks", "apps", "get-deployment", app_name, deployment_id, *auth_args,
              "--output", "json"], env, capture=True, timeout=timeout)
    if r.returncode:
        return ""
    try:
        return ((json.loads(r.stdout) or {}).get("status") or {}).get("state", "").upper()
    except (ValueError, TypeError):
        return ""


def _remaining_or_raise(deadline, message):
    """Seconds left until deadline, recomputed NOW; raise the bounded-timeout error if none left.
    Call immediately before each subprocess call and each sleep so a slow earlier call shrinks
    the budget of the next one and the overall wall-clock deadline is honored exactly."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError(message)
    return remaining


def _benign_start_error(stderr):
    """True when `apps start` failed only because the app is NOT in a startable state (already
    STARTING/UPDATING/RUNNING) — a benign race we recover from by polling, not a real failure.
    A fresh `apps create --no-compute --no-wait` brings compute up in STARTING on its own, so a
    start issued then is rejected ("... as its compute is in STARTING state. App compute needs
    to be STOPPED to start.") and must be tolerated."""
    s = (stderr or "").lower()
    return ("needs to be stopped to start" in s
            or "as its compute is in" in s
            or "already running" in s
            or "already started" in s
            or "already starting" in s)


def _deploy_already_in_progress(stderr):
    """True when `apps deploy` failed only because a deployment is already running. The Apps
    platform auto-triggers an initial git deployment when a git-source app is STARTED, so an
    explicit deploy issued right after start races with it ("Cannot deploy app ... as there is
    an active deployment in progress."). Benign: poll that in-flight deployment to its terminal
    state instead of aborting."""
    return "active deployment in progress" in (stderr or "").lower()


def _ensure_running(app_name, env, auth_args):
    """Start the app if needed, then poll (bounded) until compute is ACTIVE, so the subsequent
    `apps deploy` is accepted (the CLI refuses to deploy a non-RUNNING app).

    State-aware and race-tolerant:
      * ACTIVE   -> done (idempotent: an already-running existing preview is not restarted).
      * STOPPED  -> issue `apps start --no-wait`, then poll.
      * STARTING / any other transitional state -> do NOT start (the CLI rejects starting a
        non-STOPPED app); just poll. A fresh `apps create --no-compute --no-wait` comes up in
        STARTING on its own, so this is the common path.
      * A start that fails only because the app is not in a startable state is benign (keep
        polling); any other start failure, a compute ERROR, or the timeout errors out.

    `--no-wait` stops the CLI from running its own ~20-min blocking waiter, so THIS loop is the
    single authority bounded by COMPUTE_READY_TIMEOUT — a stuck start can't exceed the budget."""
    deadline = time.monotonic() + COMPUTE_READY_TIMEOUT
    expired = (f"{app_name} did not reach compute ACTIVE within {COMPUTE_READY_TIMEOUT}s; "
               f"not deploying. Inspect: databricks apps get {app_name}.")
    started = False
    while True:
        # Recompute the remaining budget immediately before each CLI call and each sleep, so a
        # slow earlier call shrinks the next one and the total stays within COMPUTE_READY_TIMEOUT.
        state = _compute_state(
            _get_app(app_name, env, auth_args, timeout=_remaining_or_raise(deadline, expired)) or {})
        if state == "ACTIVE":
            return
        if state == "ERROR":
            raise ValueError(f"{app_name} compute entered ERROR while starting; not deploying. "
                             f"Inspect: databricks apps get {app_name}.")
        if state == "STOPPED" and not started:
            started = True
            print(f"  starting {app_name} (compute STOPPED -> ACTIVE)")
            r = _run(["databricks", "apps", "start", app_name, "--no-wait", *auth_args],
                     env, capture=True, timeout=_remaining_or_raise(deadline, expired))
            if r.returncode and not _benign_start_error(r.stderr):
                raise ValueError(f"Could not start {app_name}: "
                                 f"{r.stderr.strip() or 'apps start failed'}")
        time.sleep(min(POLL_INTERVAL, _remaining_or_raise(deadline, expired)))


def _wait_for_deployment(app_name, deployment_id, env, auth_args):
    """Poll the SPECIFIC deployment we submitted/are tracking (by id) to a terminal state.

    The deploy ran with --no-wait, so this bounded loop (DEPLOY_TIMEOUT) is the sole authority
    that waits for the server-side build of deployment_id: only THAT deployment reaching
    SUCCEEDED counts (a stale older SUCCEEDED has a different id and is ignored); FAILED/CANCELLED
    raises; a build that never finishes raises on the wall-clock timeout instead of hanging."""
    deadline = time.monotonic() + DEPLOY_TIMEOUT
    expired = (f"{app_name} deployment {deployment_id} did not finish within {DEPLOY_TIMEOUT}s. "
               f"Inspect: databricks apps get-deployment {app_name} {deployment_id}.")
    while True:
        # Recompute the remaining budget immediately before each CLI call and each sleep, so the
        # total build wait stays within DEPLOY_TIMEOUT inclusive of every poll and sleep.
        state = _deployment_status(app_name, deployment_id, env, auth_args,
                                   timeout=_remaining_or_raise(deadline, expired))
        if state == "SUCCEEDED":
            return
        if state in ("FAILED", "CANCELLED", "CANCELED"):
            raise ValueError(f"{app_name} deployment {deployment_id} finished in state {state}; the "
                             f"server-side build did not succeed, so the preview was not updated. "
                             f"Inspect: databricks apps get-deployment {app_name} {deployment_id}.")
        time.sleep(min(POLL_INTERVAL, _remaining_or_raise(deadline, expired)))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="scripts/preview.sh",
        description="Deploy or destroy a stateless gor-pr-<slug> Databricks App in your chosen "
                    "workspace, built server-side from a Git ref (no local Node/npm).",
        epilog="Auth: --profile, DATABRICKS_PROFILE, or normal CLI defaults (including "
               "DATABRICKS_HOST + token). Deploy requires WAREHOUSE_ID in that workspace and a "
               "Git branch pushed to the repo; the Databricks Apps platform builds the frontend "
               "server-side on deploy, so NO local Node/npm and NO app/frontend/dist are needed. "
               "Optional env: GIT_CREDENTIAL_ID (a Databricks Git-credential id if the repo needs "
               "auth), SHARE_GROUP (all-users group to grant CAN_USE, default 'account users'; "
               "empty to skip). No automatic catalog/system grants; unavailable data degrades "
               "gracefully. Destroy needs no warehouse and asks for confirmation unless --yes / "
               "--auto-approve is passed (required for unattended teardown). Use the same "
               "workspace, slug and deploying identity for teardown.",
    )
    parser.add_argument("action", choices=("deploy", "destroy"))
    parser.add_argument("--profile", help="Your Databricks CLI profile; otherwise use normal CLI auth resolution")
    parser.add_argument("--pr", help="PR number (takes precedence over --slug; also resolves the Git branch via gh)")
    parser.add_argument("--slug", help="Explicit lowercase/digit/hyphen app-name identifier, starting/ending "
                        "with a letter or digit, at most 23 characters; otherwise sanitize the current branch")
    parser.add_argument("--branch", help="Git branch to deploy (must be pushed to the repo). "
                        "Default: the PR head for --pr, otherwise the current checked-out branch.")
    parser.add_argument("--git-url", help="Git repository URL the app deploys from (default: the 'origin' remote)")
    parser.add_argument("--git-provider", default=DEFAULT_GIT_PROVIDER,
                        help=f"Git provider (default: {DEFAULT_GIT_PROVIDER})")
    parser.add_argument("--yes", "--auto-approve", action="store_true",
                        help="Skip destroy confirmation (required for unattended/agent teardown)")
    args = parser.parse_args(argv)
    if args.yes and args.action != "destroy":
        parser.error("--yes / --auto-approve applies only to destroy.")
    env = os.environ.copy()
    if args.profile is not None:
        if not args.profile.strip():
            parser.error("--profile must not be empty; omit it to use default CLI auth.")
        env["DATABRICKS_PROFILE"] = args.profile
    profile = env.get("DATABRICKS_PROFILE", "")
    auth_args = ["--profile", profile] if profile else []
    try:
        branch_for_slug = None
        if args.pr is None and args.slug is None:
            branch_for_slug = _run(["git", "branch", "--show-current"], env,
                                   capture=True, check=True).stdout.strip()
        slug = derive_slug(pr=args.pr, slug=args.slug, branch=branch_for_slug)
        app_name = f"gor-pr-{slug}"
        warehouse = env.get("WAREHOUSE_ID", "").strip()
        if args.action == "deploy" and not warehouse:
            parser.error("Set WAREHOUSE_ID to a SQL warehouse in the target workspace.")
        auth = _run(["databricks", "current-user", "me", *auth_args, "--output", "json"],
                    env, capture=True)
        if auth.returncode:
            parser.error("Cannot authenticate to the target workspace. Pass --profile <name>, set "
                         "DATABRICKS_PROFILE / DATABRICKS_HOST with credentials, or configure CLI default auth. "
                         + auth.stderr.strip())
        print(f"{args.action.capitalize()} preview {app_name} using {profile or 'CLI default auth'}", flush=True)

        if args.action == "destroy":
            if not args.yes:
                if not sys.stdin.isatty():
                    parser.error("Refusing to delete without confirmation in a non-interactive shell; "
                                 "pass --yes / --auto-approve for unattended teardown.")
                reply = input(f"Delete preview app {app_name} in {profile or 'the target workspace'}? [y/N] ")
                if reply.strip().lower() not in ("y", "yes"):
                    print("Aborted; nothing was deleted.")
                    return
            _run(["databricks", "apps", "delete", app_name, *auth_args], env, check=True)
            print(f"Deleted {app_name}")
            return

        # Deploy: configure the app to build server-side from the Git ref, then deploy from Git.
        git_branch, git_url = resolve_ref_and_url(args, env)
        body = {
            "name": app_name,
            "description": f"Genie Ontology Readiness — contributor preview ({slug})",
            "git_repository": {"url": git_url, "provider": args.git_provider, "auto_deploy": False},
            "git_source": {"branch": git_branch, "source_code_path": APP_SOURCE_PATH},
            # Stateless: only the SQL warehouse (no lakebase-db). user_api_scopes enables OBO.
            "resources": [{"name": "sql-warehouse",
                           "sql_warehouse": {"id": warehouse, "permission": "CAN_USE"}}],
            "user_api_scopes": ["sql"],
        }
        cred = env.get("GIT_CREDENTIAL_ID", "").strip()
        if cred:
            if not re.fullmatch(r"[0-9]+", cred):
                raise ValueError("GIT_CREDENTIAL_ID must be a numeric Databricks Git-credential id.")
            body["git_repository"]["caller_credential_id"] = int(cred)

        existing = _get_app(app_name, env, auth_args)
        if existing is not None:
            # Validate the live config before redeploying, so we never (a) run a Git deploy against
            # an app that has no Git source (e.g. a legacy bundle-created preview) and fail opaquely,
            # or (b) silently keep stale repo/warehouse config. A changed BRANCH is fine — the deploy
            # below checks out the requested ref — so only repo/provider/warehouse mismatches stop.
            repo_url = (existing.get("git_repository") or {}).get("url", "").strip()
            if not repo_url:
                raise ValueError(
                    f"{app_name} already exists but has NO Git source (e.g. a legacy bundle-created "
                    f"preview, or a workspace-source app). Delete it and redeploy: "
                    f"`scripts/preview.sh destroy --slug {slug} --yes`.")
            if normalize_git_url(repo_url) != git_url:
                raise ValueError(
                    f"{app_name} already deploys from a different Git repo ({repo_url}), not {git_url}. "
                    f"Destroy it and redeploy (`scripts/preview.sh destroy --slug {slug} --yes`), or "
                    f"pass --git-url to match the existing repo.")
            prov = (existing.get("git_repository") or {}).get("provider", "").lower()
            if prov and prov != args.git_provider.lower():
                raise ValueError(
                    f"{app_name} already uses Git provider '{existing['git_repository']['provider']}', "
                    f"not '{args.git_provider}'. Destroy it and redeploy, or pass --git-provider to match.")
            # Require an EXACT sql-warehouse match: a missing resource (have_wh == "") would
            # otherwise slip through and deploy with no warehouse ever attached, so stop on both
            # "missing" and "different" (a different BRANCH stays fine — the deploy checks it out).
            have_wh = _warehouse_id(existing)
            if have_wh != warehouse:
                if not have_wh:
                    raise ValueError(
                        f"{app_name} exists but has NO sql-warehouse resource, so the requested "
                        f"warehouse '{warehouse}' would never attach. Destroy it and redeploy: "
                        f"`scripts/preview.sh destroy --slug {slug} --yes`.")
                raise ValueError(
                    f"{app_name} already uses SQL warehouse '{have_wh}', not '{warehouse}'. Destroy it "
                    f"and redeploy, or set WAREHOUSE_ID={have_wh} to reuse the existing warehouse.")
            print(f"{app_name} exists with a matching Git source; redeploying branch {git_branch} "
                  "(server-side build)")
        else:
            # No positional app-name with --json (the CLI rejects it — `name` is in the body).
            # --no-compute creates the app config + service principal WITHOUT starting compute;
            # --no-wait so create does not block waiting for an ACTIVE compute state (the app is
            # deliberately left stopped). The single authoritative Git build+start is the explicit
            # `apps deploy` below (no ambiguity about whether create deploys, no lock contention).
            print(f"Creating {app_name} from {git_url}@{git_branch} (source path '{APP_SOURCE_PATH}'); "
                  "the Databricks Apps platform builds the frontend server-side")
            _run(["databricks", "apps", "create", "--no-compute", "--no-wait", "--json", json.dumps(body),
                  *auth_args], env, check=True)
        # The app must be RUNNING before `apps deploy` (the CLI refuses otherwise, "Cannot deploy
        # app ... as it is not in RUNNING state"): start it and wait for compute ACTIVE. Idempotent
        # for an already-running existing preview (reconcile path).
        # Snapshot existing deployment ids BEFORE anything that can create a new one (the
        # start-time auto-deploy, or our explicit deploy), so the NEW deployment can be
        # identified by difference rather than by trusting active_deployment (which can still be
        # a stale prior SUCCEEDED while the new build is only pending).
        pre_ids = _deployment_ids(app_name, env, auth_args)
        _ensure_running(app_name, env, auth_args)
        # Deploy from the Git ref — Databricks checks out the branch and runs the package.json
        # build server-side. Passing APP_NAME forces an API deploy (no local project build).
        # --no-wait: do not let the CLI run its own ~20-min blocking waiter; _wait_for_deployment
        # below is the single authority bounded by DEPLOY_TIMEOUT.
        print(f"  deploying {app_name} from branch {git_branch} (server-side build)")
        dep = _run(["databricks", "apps", "deploy", app_name, "--git-branch", git_branch,
                    "--git-source-code-path", APP_SOURCE_PATH, "--no-wait", "--output", "json",
                    *auth_args], env, capture=True)
        if dep.returncode:
            # A fresh git-source app auto-deploys on start, so our explicit deploy can race it.
            # Tolerate ONLY "active deployment in progress"; any other error aborts. Track the
            # genuinely new in-flight deployment (not in pre_ids), or fail closed.
            if not _deploy_already_in_progress(dep.stderr):
                raise ValueError(f"Could not deploy {app_name}: "
                                 f"{dep.stderr.strip() or 'apps deploy failed'}")
            print("  a git deployment is already in progress (auto-triggered on start); "
                  "tracking the new in-flight deployment")
            target_id = _new_deployment_id(app_name, env, auth_args, pre_ids)
        else:
            # Prefer the id the deploy just returned (authoritative); only if absent, identify the
            # new deployment by pre/post difference. NEVER fall back to a pre-existing id.
            target_id = (_deploy_id_from_output(dep.stdout)
                         or _new_deployment_id(app_name, env, auth_args, pre_ids))
        # Fail closed unless we have a trustworthy new id: present, and — when the pre snapshot
        # was VALID (a set, not None/unavailable) — genuinely new (not pre-existing). When the
        # snapshot was unavailable, target_id can ONLY be the authoritative apps-deploy output id
        # (diff discovery returned "" for a None snapshot), so tracking it is safe.
        if not target_id or (pre_ids is not None and target_id in pre_ids):
            raise ValueError(f"Could not determine the NEW deployment id to track for {app_name} "
                             f"(failing closed rather than reporting success for a possibly-stale "
                             f"deployment). Inspect: databricks apps list-deployments {app_name}.")
        # Poll THAT specific new deployment (never a stale active_deployment) to a terminal state:
        # SUCCEEDED proceeds to share + URL; FAILED/CANCELLED fails loudly; a hung build is bounded
        # by DEPLOY_TIMEOUT.
        _wait_for_deployment(app_name, target_id, env, auth_args)

        _share(app_name, env, auth_args)

        app = _run(["databricks", "apps", "get", app_name, *auth_args, "--output", "json"],
                   env, capture=True, check=True)
        url = json.loads(app.stdout).get("url")
        if not url:
            raise ValueError("The Apps API returned no preview URL; inspect the app with databricks apps get.")
        print(url)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
