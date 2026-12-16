"""Workspace-agnostic contributor previews via the Databricks Apps GIT-DEPLOY model.

Invoked through scripts/preview.sh.

A preview is a FULL Databricks Apps deploy of ``gor-pr-<slug>`` that points the app at a
Git ref (the PR branch) with source path ``app``, so the **Databricks Apps platform builds
the frontend server-side on deploy** — the same server-side build the standard Git-based
Apps deploy uses (CLAUDE.md: "app/package.json runs the frontend build on deploy"). A
contributor therefore needs **no local Node/npm** and **no local app/frontend/dist**, and a
preview never goes through the local-build bundle/sync path — so previews work in
environments that cannot reach the npm registry locally (the build runs in Databricks cloud).

Per-PR Lakebase history (ON by default, via branching):
  Each preview gets its OWN isolated assessment/plan history database so the app's per-user
  history feature is exercised. A single DEDICATED, long-lived Lakebase Autoscaling project
  (``--lakebase-project`` / ``PREVIEW_LAKEBASE_PROJECT``, default ``gor-previews``) is
  created once and REUSED (create-or-reuse); each preview then creates a cheap copy-on-write
  BRANCH off it (``gor-pr-<slug>``) with its own database + read-write compute endpoint, and
  the app's ``lakebase-db`` resource is attached in the Autoscaling ``postgres`` shape
  (``{branch, database, permission: CAN_CONNECT_AND_CREATE}``). This script renders NO
  app.yaml: the preview deploys the COMMITTED app.yaml, whose ``USE_LAKEBASE: auto`` +
  ``LAKEBASE_HOST valueFrom: lakebase-db`` turn history on once the resource is attached, and
  the running app resolves the endpoint, the underscore Postgres database name, and the user
  from the attached resource itself (so the ``databricks-postgres`` underscore-name trap is a
  runtime concern, never rendered here). The app's service-principal Postgres role
  (``role_id = gor-<sp>``; ``postgres_role`` = the SP client-id UUID) is created on the
  branch so the SP can log in and CREATE-and-own its history schema on the fresh database.

  ``destroy`` deletes ONLY the per-PR branch + its database (never the shared project, which
  other previews branch off) — idempotent, and guarded so it can only ever delete a
  ``gor-pr-<slug>`` branch.

  Opt out with ``--no-lakebase`` (or ``PREVIEW_LAKEBASE=off``) for a pure-stateless preview
  (only a ``sql-warehouse`` resource; no Lakebase). Lakebase is best-effort: if provisioning
  fails, the deploy continues STATELESS (history off) rather than aborting.

Properties preserved from the previous bundle-based previews:
  * Per-slug isolated — isolation is the app NAME ``gor-pr-<slug>`` (no shared bundle/
    Terraform state to leak across slugs, so no per-slug state cache to manage) and, for
    history, a per-slug copy-on-write Lakebase branch.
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

# --- Per-PR Lakebase history (branching) -------------------------------------------------
# A single dedicated, long-lived Lakebase Autoscaling project is created once and reused;
# each preview branches off it. The default is a generic, workspace-agnostic name (holds no
# workspace value); override with --lakebase-project / PREVIEW_LAKEBASE_PROJECT.
DEFAULT_LAKEBASE_PROJECT = "gor-previews"
# The project's source branch each per-PR branch is a copy-on-write child of (the branch the
# Autoscaling project auto-creates). Overridable via PREVIEW_LAKEBASE_SOURCE_BRANCH.
DEFAULT_LAKEBASE_SOURCE_BRANCH = "production"
# The read-write compute endpoint id ensured on each per-PR branch (mirrors post_deploy.py).
LAKEBASE_ENDPOINT_ID = "primary"
# Lakebase create/get/delete calls are long-running (project create especially); give them a
# bigger budget than the default per-call cap.
LAKEBASE_CALL_TIMEOUT = int(os.environ.get("PREVIEW_LAKEBASE_TIMEOUT", "600"))
# A fresh `apps create --no-wait` response does not reliably carry the service-principal client id
# (it is assigned slightly later; post_deploy.py documents the same caveat), so poll `apps get` for
# it up to this wall-clock budget before giving up and degrading to a stateless preview.
SP_ID_TIMEOUT = int(os.environ.get("PREVIEW_SP_ID_TIMEOUT", "180"))
# Values that opt a preview OUT of Lakebase (PREVIEW_LAKEBASE=…); anything else = on.
_LAKEBASE_OFF_VALUES = {"off", "false", "0", "no", "none", "disable", "disabled"}

# --- Reused-branch ownership reconcile (the "History is off" fix) -------------------------
# A per-PR Lakebase branch is REUSED across previews, so on a redeploy under a NEW app service
# principal the database `gor_pr_<slug>` and its `genie_ontology_readiness` schema can still be
# OWNED BY A PRIOR app SP. The new SP has only CONNECT/CREATE on the database, so its startup
# `CREATE TABLE ... IN genie_ontology_readiness` is denied (Postgres 42501) and the app degrades
# to "History is off". On a reused database preview.py therefore reconciles ownership to the
# CURRENT app SP (OBJECT-SCOPED ALTER SCHEMA/TABLE/SEQUENCE/… + ALTER DATABASE, confined to the
# connected per-PR database — never cluster-wide REASSIGN OWNED) BEFORE the app starts, over a brief
# superuser connection opened AS THE DEPLOYING USER (the previews-project owner / databricks_superuser)
# — the SAME connection mechanism post_deploy.py uses (asyncpg + a token minted on the endpoint via
# `postgres generate-database-credential`). Mirrored natively here rather than imported (post_deploy
# reads globals at import and uses a different subprocess wrapper, which would defeat the mockable
# `_run` seam the preview tests rely on).
#
# The history schema whose ownership is reconciled (mirrors app/server/history_schema.py).
PREVIEW_HISTORY_SCHEMA = "genie_ontology_readiness"
# TLS for the brief superuser connection (mirrors post_deploy.py / lakebase_client.py). `require`
# encrypts but verifies nothing; verify-full builds an SSLContext from a trusted CA bundle.
PREVIEW_LAKEBASE_SSL_MODE = os.environ.get("PREVIEW_LAKEBASE_SSL_MODE", "verify-full")
# An app SP's Postgres role login name is the RAW service-principal client-id UUID (set as
# `postgres_role` in _ensure_sp_postgres_role; also the app's resolve_lakebase_user fallback). This
# matches that UUID shape and is the ONLY owner preview.py will REASSIGN from: any owner that is NOT
# a UUID (a human user email, databricks_superuser, or another built-in) is treated as NOT a prior
# app SP and is left untouched (fail safe) — preview.py never wrests ownership from a human/superuser.
_SP_ROLE_UUID_RE = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                              r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")

# --- Per-PR dedicated SQL warehouse ------------------------------------------------------
# Each preview owns a DEDICATED serverless SQL warehouse named gor-pr-<slug> (the same name as
# the app), created-or-reused on deploy and reaped on destroy — so a preview never borrows (and
# can never be throttled by) another project's warehouse. It is tuned small because a preview is
# low-traffic: serverless PRO, a single small cluster, and a short idle auto-stop. Size and
# auto-stop are overridable (--warehouse-size / PREVIEW_WAREHOUSE_SIZE, --warehouse-auto-stop-mins
# / PREVIEW_WAREHOUSE_AUTO_STOP_MINS). A warehouse is REQUIRED (unlike Lakebase, which degrades to
# stateless, a preview cannot run without one): a managed-create failure with no bring-your-own
# WAREHOUSE_ID FAILS the deploy with an actionable error.
DEFAULT_WAREHOUSE_SIZE = "Small"
DEFAULT_WAREHOUSE_AUTO_STOP_MINS = 10
# warehouses create/get/list/delete are quick (create uses --no-wait); a per-call cap still guards
# a hung CLI call, matching the Lakebase/App call budgets.
WAREHOUSE_CALL_TIMEOUT = int(os.environ.get("PREVIEW_WAREHOUSE_TIMEOUT", "300"))
# The authoritative OWNERSHIP marker set on a tool-created (managed) warehouse: a custom tag whose
# value is the per-PR warehouse name. Ownership-by-tag (not merely by name) is what lets destroy
# prove the warehouse was created by this tool — an exact-name match alone is NOT proof of
# ownership (a bring-your-own or leftover warehouse could carry a colliding gor-pr-<slug> name).
# The tag survives the deploy->destroy process boundary (it lives on the warehouse, read back via
# `warehouses get`), so even a fresh-checkout sweeper teardown can verify it. Set ONLY on the
# managed create path; the BYO path makes no create/update calls, so a BYO warehouse never gets it.
WAREHOUSE_MANAGED_TAG_KEY = "gor_preview_managed"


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


# --- Per-PR Lakebase branching helpers ---------------------------------------------------
# These mirror the proven create-or-reuse / role / underscore-name logic in
# scripts/post_deploy.py, but are implemented natively on preview.py's own ``_run`` seam
# (threading --profile via auth_args) rather than imported: post_deploy.py reads PROFILE/
# TARGET at import time and uses a different subprocess wrapper, so importing it would couple
# the preview flow to that module's globals and defeat the mockable ``_run`` seam the preview
# tests rely on. dev/stg/prod (post_deploy.py) behaviour is therefore unchanged.


def _pg_id(value):
    """A valid Lakebase resource id: 1-63 chars, lowercase letters/digits/hyphens, starting
    with a letter (``gor``-prefixed if needed). Mirrors post_deploy._pg_id."""
    out = re.sub(r"[^a-z0-9-]", "-", (value or "").lower()).strip("-") or "gor"
    if not out[0].isalpha():
        out = "gor-" + out
    return out[:63]


def _pg_role_id(sp_client_id):
    """The app SP's Postgres role_id: ``gor-<sanitized sp>`` (a valid, letter-prefixed resource
    id). The role's ``postgres_role`` stays the RAW SP client-id UUID. Mirrors post_deploy."""
    return _pg_id("gor-" + (sp_client_id or ""))


def _preview_branch_id(slug):
    """The per-PR branch (and database) id derived from the slug: ``gor-pr-<slug>``."""
    return _pg_id(f"gor-pr-{slug}")


def _preview_branch_name(project_id, slug):
    """The per-PR branch resource path ``projects/<project>/branches/gor-pr-<slug>``."""
    return f"projects/{_pg_id(project_id)}/branches/{_preview_branch_id(slug)}"


def _pg_get_json(get_verb, resource_name, env, auth_args):
    """The postgres resource dict for ``get_verb`` (e.g. get-project), or None when the read is
    non-zero / unparseable / not a dict. A None here means "treat as absent" for create-or-reuse;
    a genuine create error is surfaced by the create call itself."""
    r = _run(["databricks", "postgres", get_verb, resource_name, *auth_args, "--output", "json"],
             env, capture=True, timeout=LAKEBASE_CALL_TIMEOUT)
    if r.returncode:
        return None
    try:
        parsed = json.loads(r.stdout)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) and parsed else None


def _pg_ensure(get_verb, resource_name, create_cmd, env, auth_args, label):
    """Create-or-reuse a postgres resource: reuse when the get returns it, else create. An
    "already exists" create error (a race) is treated as reuse. Any other create failure raises
    ValueError, which the deploy flow catches to degrade the preview to stateless."""
    if _pg_get_json(get_verb, resource_name, env, auth_args) is not None:
        print(f"  reuse {label} {resource_name}")
        return
    print(f"  create {label} {resource_name}")
    r = _run(["databricks", "postgres", *create_cmd, *auth_args], env, capture=True,
             timeout=LAKEBASE_CALL_TIMEOUT)
    if r.returncode == 0:
        return
    # get-first is the primary reuse path; this covers the get-absent-then-create race, matching
    # the REAL conflict signals (ALREADY_EXISTS / RESOURCE_CONFLICT), not just a literal string, so
    # a concurrent create falls back to reuse instead of wrongly degrading the preview to stateless.
    if any(s in (r.stdout + r.stderr).lower() for s in _PG_ALREADY_EXISTS):
        print(f"  reuse {label} {resource_name} (already exists)")
        return
    raise ValueError(f"could not create {label} {resource_name}: "
                     f"{(r.stderr or r.stdout).strip()[:200] or 'postgres create failed'}")


def _postgres_database_name(database_resource, env, auth_args):
    """The resolved underscore Postgres name of an Autoscaling database resource (from
    ``get-database … .status.postgres_database``), or "". Used ONLY as a diagnostic log here —
    the hyphenated resource id is never rendered as the Postgres name (the databricks-postgres
    trap); the running app resolves the real name from the attached resource."""
    db = _pg_get_json("get-database", database_resource, env, auth_args)
    if db:
        return (db.get("status") or {}).get("postgres_database") or ""
    return ""


# The real CLI/API conflict signals for an already-existing resource (create-or-reuse tolerates
# them as "reuse"); get-first is the primary reuse path, this is the race/already-present fallback.
_PG_ALREADY_EXISTS = ("already exists", "already_exists", "alreadyexists", "resource_already_exists",
                      "resource_conflict", "resourceconflict", " conflict")


def _pg_db_name(slug):
    """The Postgres database NAME (not the resource id) for a per-PR database: an underscore
    identifier ``gor_pr_<slug>`` (Postgres names use underscores, not hyphens). Set explicitly at
    create time as spec.postgres_database; the resource id keeps hyphens (``gor-pr-<slug>``)."""
    name = re.sub(r"[^a-z0-9_]", "_", f"gor_pr_{slug}".lower()).strip("_") or "gor_pr"
    if not name[0].isalpha():
        name = "gor_" + name
    return name[:63]


def _provision_preview_lakebase(project_id, slug, sp_client_id, env, auth_args, *,
                                source_branch_id, ttl, user_email=""):
    """Create-or-reuse the dedicated project, the per-PR branch (copy-on-write off the source
    branch), its read-write endpoint, the app SP's OWNING Postgres role, and the database. Returns
    the attach destination ``{"branch", "database", "endpoint"}``; raises ValueError on a hard
    provisioning failure (the caller isolates that into a stateless deploy).

    The dedicated project is SHARED and long-lived (reused across previews); only the branch +
    role + database are per-PR. The database is created OWNED BY the SP's role, so the SP creates
    and owns its history schema on it (no cross-user grant needed).

    Ordering is load-bearing: project -> branch -> endpoint -> SP ROLE -> database. create-database
    REQUIRES spec.role to name an EXISTING role in the SAME branch (the owner), so the role must be
    created first."""
    pid = _pg_id(project_id)
    project = f"projects/{pid}"
    branch_id = _preview_branch_id(slug)
    branch = f"{project}/branches/{branch_id}"
    database = f"{branch}/databases/{branch_id}"
    endpoint = f"{branch}/endpoints/{LAKEBASE_ENDPOINT_ID}"
    print(f"[Lakebase] dedicated project '{pid}', per-PR branch '{branch_id}'")
    # 1. Dedicated, long-lived project (create-or-reuse). Auto-provisions its source branch.
    _pg_ensure("get-project", project, ["create-project", pid], env, auth_args, "Lakebase project")
    # 2. Per-PR branch: a cheap copy-on-write child of the project's source branch.
    spec = {"source_branch": f"{project}/branches/{source_branch_id}"}
    spec.update({"ttl": ttl} if ttl else {"no_expiry": True})
    _pg_ensure("get-branch", branch,
               ["create-branch", project, branch_id, "--json", json.dumps({"spec": spec})],
               env, auth_args, "Lakebase branch")
    # 3. Read-write compute endpoint on the branch (history writes need one).
    _pg_ensure("get-endpoint", endpoint, ["create-endpoint", branch, LAKEBASE_ENDPOINT_ID],
               env, auth_args, "Lakebase endpoint")
    # 4. The app SP's Postgres role — created BEFORE the database because the database's owner
    #    (spec.role) must reference an existing role in the same branch.
    role_name = _ensure_sp_postgres_role(branch, sp_client_id, env, auth_args)
    # 5. Fresh per-PR database. create-database REQUIRES the `database` body to carry spec.role (the
    #    OWNING role's RESOURCE NAME: projects/<p>/branches/<b>/roles/gor-<sp>) AND
    #    spec.postgres_database (the underscore Postgres NAME). The hyphenated --database-id alone
    #    leaves the body empty ("Field 'database' is required ...") and omitting role is rejected
    #    ("Field 'database.spec.role' is required ..."). The resource id stays hyphenated
    #    (gor-pr-<slug>); the Postgres name is gor_pr_<slug>; the app resolves the underscore name
    #    from the attached resource at runtime (databricks-postgres trap handled there).
    # Whether the per-PR database already exists BEFORE this ensure: a reused branch's database is
    # the case that needs an ownership reconcile (it may still be owned by a PRIOR app SP).
    db_existed = _pg_get_json("get-database", database, env, auth_args) is not None
    db_body = json.dumps({"spec": {"postgres_database": _pg_db_name(slug), "role": role_name}})
    _pg_ensure("get-database", database,
               ["create-database", branch, "--database-id", branch_id, "--json", db_body],
               env, auth_args, "Lakebase database")
    # REUSED database: its `genie_ontology_readiness` schema (and the database itself) may be OWNED
    # BY A PRIOR app SP, so THIS (new) SP would be denied CREATE TABLE and the preview would show
    # "History is off". Reconcile ownership to the current SP BEFORE compute starts. On a FRESH
    # create (just made OWNED BY this SP via spec.role) there is nothing to reconcile, so this is
    # skipped. Scoped strictly to this gor_pr_<slug> database, fail-safe, and failure-isolated.
    if db_existed:
        _reconcile_preview_db_ownership(endpoint, database, slug, sp_client_id, user_email,
                                        env, auth_args)
    # Diagnostic ONLY (never rendered): surface the resolved underscore Postgres name so the
    # live operator can see the databricks-postgres trap is handled by runtime resolution.
    pg_name = _postgres_database_name(database, env, auth_args)
    if pg_name:
        print(f"  Lakebase database resource '{branch_id}' -> Postgres name '{pg_name}'")
    return {"branch": branch, "database": database, "endpoint": endpoint}


def _lakebase_postgres_resource(prov):
    """The ``lakebase-db`` app resource in the Autoscaling ``postgres`` shape. ``database`` is the
    database RESOURCE PATH (the running app resolves its underscore Postgres name itself)."""
    return {"name": "lakebase-db",
            "postgres": {"branch": prov["branch"], "database": prov["database"],
                         "permission": "CAN_CONNECT_AND_CREATE"}}


def _sp_client_id(app):
    """The app's service-principal client id, or "" (in the ``apps create`` response / ``apps get``)."""
    return (app or {}).get("service_principal_client_id", "") or ""


def _resolve_sp_client_id(app_name, env, auth_args, initial=""):
    """Resolve the app's SP client id ROBUSTLY. A fresh ``apps create --no-compute --no-wait``
    response often omits ``service_principal_client_id`` — the SP is assigned slightly later and is
    only reliably readable via ``apps get`` (post_deploy.py documents the same "known only after the
    app is created" caveat). So if ``initial`` (from the create response / live app) is empty, POLL
    ``apps get`` up to SP_ID_TIMEOUT, tolerating transient read errors / hung calls. Returns "" if
    it never resolves in the bound — the caller then degrades to stateless (never aborts)."""
    if initial:
        return initial
    deadline = time.monotonic() + SP_ID_TIMEOUT
    while True:
        try:
            sp = _sp_client_id(_get_app(app_name, env, auth_args,
                                        timeout=min(DEFAULT_CALL_TIMEOUT,
                                                    max(1.0, deadline - time.monotonic()))))
        except (ValueError, OSError):
            sp = ""  # a hung/timed-out read is transient here — keep polling within the budget
        if sp:
            return sp
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("  (warning) the app's service-principal id did not resolve within "
                  f"{SP_ID_TIMEOUT}s")
            return ""
        print("  waiting for the app's service-principal id to be assigned...")
        time.sleep(min(POLL_INTERVAL, remaining))


def _ensure_sp_postgres_role(branch, sp_client_id, env, auth_args):
    """Create-or-reuse the app SP's Postgres role on the branch (``role_id = gor-<sp>``,
    ``postgres_role`` = the SP client-id UUID) and return its RESOURCE NAME
    (``projects/<p>/branches/<b>/roles/gor-<sp>``), which create-database uses as the owner
    (spec.role). Raises ValueError on a hard failure (missing SP id, or a non-conflict create
    error) so the caller can isolate it and fall back to a truly stateless app; an already-existing
    role is reuse, not failure."""
    if not sp_client_id:
        raise ValueError("the app's service-principal id is not known, so the Postgres role "
                         "cannot be created")
    role_id = _pg_role_id(sp_client_id)
    name = f"{branch}/roles/{role_id}"
    if _pg_get_json("get-role", name, env, auth_args) is not None:
        print(f"  reuse SP Postgres role {name}")
        return name
    body = json.dumps({"spec": {"identity_type": "SERVICE_PRINCIPAL",
                                "postgres_role": sp_client_id, "auth_method": "LAKEBASE_OAUTH_V1"}})
    print(f"  create SP Postgres role {name}")
    r = _run(["databricks", "postgres", "create-role", branch, "--role-id", role_id, "--json", body,
              *auth_args], env, capture=True, timeout=LAKEBASE_CALL_TIMEOUT)
    if r.returncode and not any(s in (r.stdout + r.stderr).lower() for s in _PG_ALREADY_EXISTS):
        raise ValueError(f"could not create the SP Postgres role: "
                         f"{(r.stderr or r.stdout).strip()[:160] or 'create-role failed'}")
    return name


def _endpoint_host(endpoint, env, auth_args):
    """The host of an Autoscaling compute endpoint (``get-endpoint … .status.hosts.host``), or ""
    if it cannot be read. Mirrors post_deploy._endpoint_host."""
    ep = _pg_get_json("get-endpoint", endpoint, env, auth_args)
    if ep:
        return (((ep.get("status") or {}).get("hosts") or {}).get("host")) or ""
    return ""


def _pg_generate_credential(endpoint, env, auth_args):
    """A short-lived OAuth token for the Autoscaling endpoint, minted via
    ``postgres generate-database-credential`` (mirrors post_deploy._credential_autoscaling). "" on
    any failure — the caller then skips the ownership reconcile (fail safe)."""
    r = _run(["databricks", "postgres", "generate-database-credential", endpoint, *auth_args,
              "--output", "json"], env, capture=True, timeout=LAKEBASE_CALL_TIMEOUT)
    if r.returncode:
        return ""
    try:
        parsed = json.loads(r.stdout) if r.stdout.strip() else {}
    except (ValueError, TypeError):
        return ""
    return (parsed.get("token") or "") if isinstance(parsed, dict) else ""


def _lakebase_ssl():
    """The asyncpg ``ssl`` arg for PREVIEW_LAKEBASE_SSL_MODE (mirrors post_deploy._lakebase_ssl):
    verify-ca / verify-full build an SSLContext from a trusted CA bundle (the Lakebase endpoint is
    publicly signed); any other mode passes through as the plain string."""
    import ssl
    mode = (PREVIEW_LAKEBASE_SSL_MODE or "").lower()
    if mode not in ("verify-ca", "verify-full"):
        return PREVIEW_LAKEBASE_SSL_MODE
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    if mode == "verify-ca":
        ctx.check_hostname = False
    return ctx


def _looks_like_app_sp_role(role):
    """True only when ``role`` is a service-principal client-id UUID — the ONLY owner preview.py
    will REASSIGN from. Fail-safe: a human user email, databricks_superuser, or any non-UUID role
    is NOT recognized as a prior app SP and is never reassigned."""
    return bool(role and _SP_ROLE_UUID_RE.match(role.strip()))


def _redact_role(role):
    """A redaction-safe rendering of a Postgres role for logs: an SP UUID shows only its prefix;
    any other role (e.g. a human email) is fully masked, so the log never leaks a principal."""
    role = (role or "").strip()
    if not role:
        return "<none>"
    if _SP_ROLE_UUID_RE.match(role):
        return role[:8] + "…"
    return "<redacted-non-sp-role>"


def _q(ident):
    """A safely double-quoted Postgres identifier (embedded quotes doubled). The owner role is also
    quoted this way; role/object names come from pg_catalog, but quoting keeps the DDL robust."""
    return '"' + str(ident).replace('"', '""') + '"'


def _is_safe_preview_endpoint(endpoint, slug):
    """True ONLY for this slug's per-PR compute endpoint
    ``projects/<project>/branches/gor-pr-<slug>/endpoints/<id>`` — the branch-level guard that keeps
    the reconcile from ever operating against the ``production`` source branch, the shared project,
    or any other branch. Mirrors _is_safe_preview_branch, extended to the endpoint path."""
    m = re.fullmatch(r"projects/[a-z0-9-]+/branches/(gor-pr-[a-z0-9-]+)/endpoints/[a-z0-9-]+",
                     (endpoint or "").strip())
    return bool(m and m.group(1) == _preview_branch_id(slug))


# pg_class.relkind -> the ALTER verb for an ownership change. Only these object kinds are reconciled
# (the history schema holds tables + their sequences; views/matviews are covered defensively).
_RELKIND_ALTER = {"r": "TABLE", "p": "TABLE", "S": "SEQUENCE", "v": "VIEW", "m": "MATERIALIZED VIEW"}


def _owner_reconcile_statements(pg_db_name, slug, db_owner, schema_owner, schema_objects,
                                current_role):
    """PURE planner: OBJECT-SCOPED ownership-transfer SQL that reconciles the per-PR database's
    ``genie_ontology_readiness`` schema (and the objects IN it, and optionally the database) to
    ``current_role``, plus a list of human-readable skip reasons.

    Deliberately NOT ``REASSIGN OWNED BY`` — that reassigns EVERY object the old role owns across the
    whole cluster (other databases, tablespaces), which a per-DB connection cannot contain. Instead
    this emits ``ALTER SCHEMA`` / ``ALTER TABLE|SEQUENCE|VIEW|MATERIALIZED VIEW`` / ``ALTER DATABASE``
    confined to the connected per-PR database only.

    Safety enforced HERE so the I/O path cannot run a stray statement:
      * PREFIX GUARD — no statements unless ``pg_db_name`` is EXACTLY this slug's ``gor_pr_<slug>``.
      * FAIL-SAFE on unknown owners — only transfers FROM an owner that is a prior app SP (a UUID); a
        human / superuser / unknown owner is recorded as a skip and left untouched.
      * IDEMPOTENT — objects/schema/database already owned by ``current_role`` yield no statement.

    ``schema_objects`` is a list of ``(relkind, name, owner[, table_owned_seq])`` rows read from
    pg_catalog SCOPED to the connected database's ``genie_ontology_readiness`` schema, ordered so
    tables/views precede any remaining standalone sequences. ``table_owned_seq`` (4th element, for a
    sequence) marks a SERIAL/BIGSERIAL/IDENTITY sequence that a table in this schema owns — those are
    SKIPPED: changing a table's owner automatically transfers its dependent sequences, and a
    standalone ``ALTER SEQUENCE ... OWNER`` on a table-linked sequence is REJECTED by Postgres.
    Returns ``(statements, skips)``."""
    skips = []
    expected = _pg_db_name(slug)
    if pg_db_name != expected:
        return [], [f"resolved database '{pg_db_name}' is not this preview's '{expected}' — "
                    "refusing to touch ownership (prefix guard)"]
    if not current_role:
        return [], ["the current app SP Postgres role is unknown — skipping ownership reconcile"]
    statements = []
    cur_q = _q(current_role)
    schema_q = _q(PREVIEW_HISTORY_SCHEMA)

    def _transfer(owner, label, emit):
        """Append ``emit`` when ``owner`` is a prior app SP that is not already the current role;
        skip (log) a non-SP owner; no-op when already current."""
        owner = (owner or "").strip()
        if not owner or owner == current_role:
            return
        if not _looks_like_app_sp_role(owner):
            skips.append(f"{label} is owned by {_redact_role(owner)}, which is NOT a prior app "
                         "service principal — leaving ownership unchanged (fail safe)")
            return
        statements.append(emit)

    # 1. the schema object itself.
    _transfer(schema_owner, f"schema {PREVIEW_HISTORY_SCHEMA}",
              f'ALTER SCHEMA {schema_q} OWNER TO {cur_q}')
    # 2. every table/view/matview IN that schema (object-scoped; never cluster-wide). A
    #    table-owned (SERIAL/BIGSERIAL/IDENTITY) sequence is SKIPPED — it follows its table's owner
    #    automatically, and altering it standalone is rejected by Postgres.
    for obj in (schema_objects or []):
        relkind, name, owner = obj[0], obj[1], obj[2]
        table_owned_seq = obj[3] if len(obj) > 3 else False
        verb = _RELKIND_ALTER.get(relkind)
        if not verb:
            continue
        if relkind == "S" and table_owned_seq:
            continue  # dependent sequence — transferred with its owning table
        _transfer(owner, f"{PREVIEW_HISTORY_SCHEMA}.{name}",
                  f'ALTER {verb} {schema_q}.{_q(name)} OWNER TO {cur_q}')
    # 3. the single validated per-PR database (optional, authoritative owner change).
    _transfer(db_owner, "database", f'ALTER DATABASE {_q(pg_db_name)} OWNER TO {cur_q}')
    return statements, skips


def _apply_owner_reconcile_sql(host, pg_db_name, user, token, slug, current_role):
    """Open the brief superuser connection (asyncpg, as the deploying user) to ``pg_db_name``,
    detect the owners of the database, the ``genie_ontology_readiness`` schema, and every object IN
    that schema, then run the object-scoped reconcile plan INSIDE A SINGLE TRANSACTION so a mid-way
    failure rolls back (never a half-applied ownership state). Separated from the orchestrator so
    tests can stub the DB round-trip; raises on a connection/SQL failure (the orchestrator isolates
    it)."""
    import asyncio

    async def _go():
        import asyncpg
        conn = await asyncpg.connect(host=host, port=5432, database=pg_db_name, user=user,
                                     password=token, ssl=_lakebase_ssl(),
                                     timeout=LAKEBASE_CALL_TIMEOUT)
        try:
            db_owner = await conn.fetchval(
                "SELECT pg_catalog.pg_get_userbyid(datdba) FROM pg_catalog.pg_database "
                "WHERE datname = current_database()")
            schema_owner = await conn.fetchval(
                "SELECT pg_catalog.pg_get_userbyid(nspowner) FROM pg_catalog.pg_namespace "
                "WHERE nspname = $1", PREVIEW_HISTORY_SCHEMA)
            # Objects are read SCOPED to this schema in the CONNECTED database (pg_class is per-DB),
            # so nothing outside the per-PR database is ever enumerated or altered. `table_owned`
            # flags a sequence that a table column owns (SERIAL/BIGSERIAL via pg_depend deptype 'a',
            # or IDENTITY via 'i') — such a sequence is transferred WITH its table and must not be
            # altered standalone. ORDER BY puts tables/views before any remaining standalone
            # sequence, then by name, for deterministic, dependency-safe output.
            rows = await conn.fetch(
                "SELECT c.relkind AS relkind, c.relname AS name, "
                "       pg_catalog.pg_get_userbyid(c.relowner) AS owner, "
                "       EXISTS (SELECT 1 FROM pg_catalog.pg_depend d "
                "               WHERE d.classid = 'pg_catalog.pg_class'::regclass "
                "                 AND d.objid = c.oid "
                "                 AND d.refclassid = 'pg_catalog.pg_class'::regclass "
                "                 AND d.refobjsubid > 0 AND d.deptype IN ('a', 'i')) AS table_owned "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = $1 AND c.relkind IN ('r', 'p', 'S', 'v', 'm') "
                "ORDER BY (c.relkind = 'S'), c.relname",
                PREVIEW_HISTORY_SCHEMA)

            def _kind(v):
                return (v if isinstance(v, str)
                        else v.decode() if isinstance(v, (bytes, bytearray)) else str(v))
            objects = [(_kind(r["relkind"]), r["name"], r["owner"], bool(r["table_owned"]))
                       for r in rows]
            statements, skips = _owner_reconcile_statements(pg_db_name, slug, db_owner, schema_owner,
                                                            objects, current_role)
            for reason in skips:
                print(f"  (owner reconcile) {reason}")
            if not statements:
                print(f"  Lakebase ownership on {pg_db_name} already current "
                      f"(db owner {_redact_role(db_owner)}, schema owner {_redact_role(schema_owner)})"
                      "; nothing to reconcile")
                return
            print(f"  reconciling Lakebase ownership on {pg_db_name}: db owner "
                  f"{_redact_role(db_owner)} / schema owner {_redact_role(schema_owner)} -> "
                  f"{_redact_role(current_role)} ({len(statements)} object-scoped statement(s))")
            # ONE transaction: all-or-nothing, so a failure mid-way leaves nothing committed.
            async with conn.transaction():
                for stmt in statements:
                    await conn.execute(stmt)
            print(f"  reconciled Lakebase ownership on {pg_db_name} "
                  f"({len(statements)} statement(s))")
        finally:
            await conn.close()

    asyncio.run(_go())


def _reconcile_preview_db_ownership(endpoint, database_resource, slug, sp_client_id, user_email,
                                    env, auth_args):
    """On a REUSED per-PR database, reconcile ownership of the ``genie_ontology_readiness`` schema
    and its objects (and the database) to the CURRENT app SP, so the SP can create/own its history
    tables and the preview is NOT stuck on "History is off".

    Runs object-scoped ownership DDL over a brief superuser connection opened AS THE DEPLOYING USER.
    SAFETY, in layers:
      * BRANCH/ENDPOINT GUARD — the endpoint must be exactly this slug's per-PR branch
        (``.../branches/gor-pr-<slug>/endpoints/...``); the ``production`` branch, the shared
        project, or any other branch is refused. The database name must be exactly ``gor_pr_<slug>``.
      * REFUSE UNRESOLVED — if the live database name cannot be resolved, do NOT guess/assume a name;
        skip. (The endpoint is validated as-is, never fabricated.)
      * OBJECT-SCOPED — only ALTERs objects IN the connected per-PR database; never REASSIGN OWNED,
        so nothing cluster-wide (other databases, tablespaces) is ever touched.
      * FAIL-SAFE — transfers only FROM a role recognized as a prior app SP (a UUID); a human /
        superuser / unknown owner is logged and skipped.
      * ATOMIC — all statements run in one transaction (rollback on partial failure).
      * FAILURE-ISOLATED — never raises; a failure leaves the reconcile undone and the deploy
        proceeds (the app itself is unaffected).

    FOLLOW-UP (out of scope here): scripts/post_deploy.py (real dev/stg/prod deploys) carries the
    same latent "owner assumed fresh" assumption, but is not currently biting (stable prod SP). If a
    prod SP ever rotates, give post_deploy.py an equivalent reconcile."""
    try:
        if not sp_client_id:
            print("  (owner reconcile) the app SP id is unknown — skipping")
            return
        if not user_email:
            print("  (owner reconcile) no deploying-user identity to connect as — skipping")
            return
        # BRANCH/ENDPOINT GUARD: refuse anything that is not THIS slug's per-PR compute endpoint
        # (so a production/shared endpoint can never be operated on, even if the DB name looks right).
        if not _is_safe_preview_endpoint(endpoint, slug):
            print(f"  (owner reconcile) endpoint '{endpoint}' is not this preview's "
                  f"gor-pr-{slug} branch endpoint — skipping (branch guard)")
            return
        # REFUSE UNRESOLVED: resolve the live underscore database name; NEVER fall back to a guess.
        pg_db_name = _postgres_database_name(database_resource, env, auth_args)
        if not pg_db_name:
            print("  (owner reconcile) could not resolve the live database name — skipping "
                  "(refusing to operate on an assumed target)")
            return
        if pg_db_name != _pg_db_name(slug):
            print(f"  (owner reconcile) resolved database '{pg_db_name}' is not "
                  f"'{_pg_db_name(slug)}' — skipping (prefix guard)")
            return
        host = _endpoint_host(endpoint, env, auth_args)
        if not host:
            print("  (owner reconcile) could not resolve the endpoint host — skipping")
            return
        token = _pg_generate_credential(endpoint, env, auth_args)
        if not token:
            print("  (owner reconcile) could not mint a database credential — skipping")
            return
        _apply_owner_reconcile_sql(host, pg_db_name, user_email, token, slug, sp_client_id)
    except Exception as exc:  # noqa: BLE001 — a reconcile failure must never abort the deploy
        print(f"  (warning) Lakebase ownership reconcile failed ({type(exc).__name__}: "
              f"{str(exc)[:120]}); continuing — history may remain off until ownership is fixed")


def _attached_lakebase_branch(app):
    """The branch path of the app's attached ``lakebase-db`` (Autoscaling) resource, or ""."""
    for res in ((app or {}).get("resources") or []):
        if res.get("name") == "lakebase-db":
            return (res.get("postgres") or {}).get("branch", "") or ""
    return ""


def _resources_without_lakebase(app):
    """The app's resources with any ``lakebase-db`` removed, shaped for an ``apps update`` body
    (so every OTHER resource — notably sql-warehouse — is preserved on attach/detach)."""
    out = []
    for res in ((app or {}).get("resources") or []):
        if res.get("name") == "lakebase-db":
            continue
        item = {"name": res["name"]}
        for key in ("sql_warehouse", "database", "postgres", "secret", "serving_endpoint", "job"):
            if res.get(key) is not None:
                item[key] = res[key]
        out.append(item)
    return out


def _preserve_git_repository(app):
    """The ``git_repository`` (url + provider, plus auto_deploy / caller_credential_id when set) to
    carry through an ``apps update``, or None when the app has no git source. ``apps update`` is a
    FULL REPLACE — omitting this clears the app's git config and breaks ``apps deploy --git-branch``
    ("Git repository must be configured ..."), which is exactly the live attach bug this guards."""
    gr = (app or {}).get("git_repository") or {}
    if not gr.get("url"):
        return None
    out = {"url": gr["url"], "provider": gr.get("provider", "") or DEFAULT_GIT_PROVIDER}
    for key in ("auto_deploy", "caller_credential_id"):
        if gr.get(key) is not None:
            out[key] = gr[key]
    return out


def _git_source_app(*candidates):
    """The first candidate app dict (in preference order) that carries a usable ``git_repository``
    (url), else None. Used to build a full-replace apps-update body from a source that actually HAS
    the git config — preferring the complete in-memory snapshot over a possibly-incomplete refresh —
    so the update can never clear git_repository."""
    for candidate in candidates:
        if _preserve_git_repository(candidate):
            return candidate
    return None


def _apps_update_resources(app_name, app, resources, env, auth_args):
    """Set the app's resources via ``apps update`` — a documented FULL REPLACE, so send the COMPLETE
    desired app spec: name, the preserved git_repository, user_api_scopes, and the full resources
    list. Two Apps-API constraints, both live-caught, shape this body:

      (a) git_repository MUST be included, or the app stops being a git app and the subsequent
          ``apps deploy --git-branch`` is rejected ("Git repository must be configured ...").
      (b) git_source MUST NOT be included: the preview app is created with auto_deploy DISABLED
          (#170 deploys via an explicit ``apps deploy``), and the API rejects git_source on an
          UpdateApp unless auto_deploy is enabled ("git_source can only be set ... when auto_deploy
          is enabled"). It is unnecessary anyway — the explicit ``apps deploy --git-branch <b>
          --git-source-code-path app`` right after re-supplies the branch + source path at deploy
          time.

    REFUSE-RULE: if git_repository cannot be determined from ``app``, REFUSE the update (warn,
    return False) rather than send a body that omits it — because the update is full-replace, an
    omitted git_repository would CLEAR it (the "Git repository must be configured" failure). The
    caller then degrades (stateless / "history state UNCERTAIN"), never a git-clearing PUT.

    Returns True on success, False on any failure (refusal, non-zero rc, OR a hung/timed-out call).
    NEVER raises, so both attach and detach stay fully failure-isolated."""
    git_repository = _preserve_git_repository(app)
    if not git_repository:
        print("  (warning) cannot resolve the app's git_repository to preserve on a full-replace "
              "apps update (sending the update would CLEAR it); refusing the resource update.")
        return False
    body = {"name": app_name, "resources": resources, "user_api_scopes": ["sql", "genie"],
            "git_repository": git_repository}
    try:
        r = _run(["databricks", "apps", "update", app_name, "--json", json.dumps(body), *auth_args],
                 env, capture=True)
    except (ValueError, OSError) as exc:  # _run turns a hung/timed-out call into ValueError
        print(f"  (warning) apps update (resources) failed: {exc}")
        return False
    if r.returncode:
        print(f"  (warning) apps update (resources) failed: {(r.stderr or r.stdout).strip()[:160]}")
        return False
    return True


def _attach_lakebase(app_name, app, resource, env, auth_args):
    """Merge the ``lakebase-db`` resource into the app's resources (keeping the rest AND the app's
    git config). Raises ValueError on failure so the caller isolates it and detaches to a stateless
    app."""
    if not _apps_update_resources(app_name, app, _resources_without_lakebase(app) + [resource],
                                  env, auth_args):
        raise ValueError("could not attach the lakebase-db resource")
    print("  attached the lakebase-db resource (Autoscaling postgres shape)")


def _ensure_lakebase_detached(app_name, resource_app, git_app, env, auth_args):
    """Make the app genuinely stateless: if a ``lakebase-db`` resource is attached, remove it (so
    opt-out and failed-provisioning redeploys never leave history silently ON), preserving the git
    config and every other resource. NEVER raises.

    Two decoupled inputs:
      * ``resource_app`` — the CURRENT resource state (whether lakebase-db is attached, and the
        resource list to rebuild the detach body from). On the recovery path this is the REFRESHED
        ``apps get`` (server truth), so a server-side attach the in-memory snapshot missed (e.g. a
        client-timed-out ``apps update`` the server actually applied) is still detected + detached.
      * ``git_app`` — the source of git_repository to preserve (prefer the complete in-memory
        snapshot). Usually the same object as ``resource_app``.

    Returns True when the app ends up with no lakebase-db (already none, or detached now), and
    False when a detach was needed but FAILED or was REFUSED (git_repository unresolvable) — the
    caller must then warn loudly (history state uncertain) rather than claim stateless."""
    if not _attached_lakebase_branch(resource_app):
        return True
    if _apps_update_resources(app_name, git_app, _resources_without_lakebase(resource_app),
                              env, auth_args):
        print("  detached the lakebase-db resource (stateless)")
        return True
    return False


def _reconcile_preview_lakebase(app_name, app, project_id, slug, lakebase_on, env, auth_args, *,
                                user_email=""):
    """Bring the app to the intended history state, FAILURE-ISOLATED (never raises) so the git
    deploy always runs and the app always reaches RUNNING.

    Returns True when the lakebase-db resource is attached (history on), False when the app is left
    stateless. Runs BEFORE compute starts, so the SP's Postgres role and the attached resource are
    both in place before the start-time git auto-deploy.

    - Opt-out (lakebase_on False): ensure NO lakebase-db remains (detach if present) -> stateless.
    - On: provision project/branch/endpoint/SP-role/database (that order), attach the resource. ANY
      error -> warn, detach any lakebase-db (so a failed provision never leaves history silently
      on), and return False (stateless). The deploy continues regardless."""
    if not lakebase_on:
        print("[Lakebase] disabled for this preview (--no-lakebase / PREVIEW_LAKEBASE=off); "
              "ensuring the app is stateless")
        # Detach INSIDE the isolation: _ensure_lakebase_detached never raises, so even an
        # apps-update timeout here cannot abort the deploy; a failed detach warns loudly. No
        # provisioning ran, so the in-memory snapshot IS the current server state (both inputs).
        if not _ensure_lakebase_detached(app_name, app, app, env, auth_args):
            print("  (warning) could NOT detach the existing lakebase-db resource; the preview may "
                  "STILL HAVE HISTORY ON (Lakebase state uncertain). Continuing with the deploy.")
        return False
    source_branch = (env.get("PREVIEW_LAKEBASE_SOURCE_BRANCH") or DEFAULT_LAKEBASE_SOURCE_BRANCH).strip()
    ttl = (env.get("PREVIEW_LAKEBASE_BRANCH_TTL") or "").strip()
    try:
        # SP id first — it owns the Postgres role, which the database references as its owner. A
        # fresh create response may omit it, so resolve it robustly (poll `apps get`, bounded).
        # Provisioning (incl. the SP role) runs BEFORE compute starts, so the start-time git
        # auto-deploy container already has both its role and the attached resource.
        sp = _resolve_sp_client_id(app_name, env, auth_args, initial=_sp_client_id(app))
        prov = _provision_preview_lakebase(project_id, slug, sp, env, auth_args,
                                           source_branch_id=source_branch, ttl=ttl,
                                           user_email=user_email)
        _attach_lakebase(app_name, app, _lakebase_postgres_resource(prov), env, auth_args)
        return True
    except (ValueError, OSError) as exc:
        print(f"  (warning) Lakebase setup failed ({exc}).")
        # Recovery must NEVER escape/abort AND must never over-claim stateless. Decouple the two
        # uses of the snapshot:
        #   * resource state (is lakebase-db attached? which resources?) = the REFRESHED `apps get`
        #     (SERVER TRUTH) — so a client-timed-out attach the server actually APPLIED is still
        #     detected and detached, instead of trusting the stale warehouse-only in-memory snapshot.
        #   * git_repository (for the full-replace preservation body) = a snapshot that HAS it,
        #     preferring the complete in-memory one.
        # If the server state can't be read, do NOT claim stateless — warn UNCERTAIN.
        try:
            refreshed = _get_app(app_name, env, auth_args)
        except (ValueError, OSError):
            refreshed = None
        if refreshed is None:
            print("  (warning) could not re-read the app to confirm its Lakebase state after the "
                  "failure; history state is UNCERTAIN (a server-side attachment may remain). "
                  "Continuing with the deploy.")
            return False
        git_app = _git_source_app(app, refreshed) or refreshed  # prefer in-memory git; refuse-rule covers no-git
        if _ensure_lakebase_detached(app_name, refreshed, git_app, env, auth_args):
            print("  the preview will run STATELESS (history off). The app itself is unaffected.")
        else:
            print("  (warning) could NOT detach a server-side lakebase-db resource after the "
                  "failure; the app MAY RETAIN a Lakebase attachment (history state UNCERTAIN). "
                  "Continuing with the deploy.")
        return False


def _is_safe_preview_branch(branch, slug):
    """True only for ``projects/<project>/branches/gor-pr-<slug>`` matching THIS slug — the guard
    that keeps teardown from ever deleting a shared/source branch or the project."""
    m = re.fullmatch(r"projects/[a-z0-9-]+/branches/(gor-pr-[a-z0-9-]+)", (branch or "").strip())
    return bool(m and m.group(1) == _preview_branch_id(slug))


def _delete_preview_branch(branch, slug, env, auth_args):
    """Delete the per-PR branch (which removes its database, endpoint and role). Idempotent
    (tolerates already-gone) and guarded to a gor-pr-<slug> branch. NEVER deletes the project."""
    if not _is_safe_preview_branch(branch, slug):
        print(f"  (skipping Lakebase branch deletion: '{branch}' is not a gor-pr-{slug} branch)")
        return
    print(f"  deleting Lakebase branch {branch} (and its database)")
    r = _run(["databricks", "postgres", "delete-branch", branch, "--purge", *auth_args],
             env, capture=True, timeout=LAKEBASE_CALL_TIMEOUT)
    if r.returncode == 0:
        print(f"  deleted Lakebase branch {branch}")
        return
    text = (r.stdout + r.stderr).lower()
    if any(s in text for s in ("does not exist", "not found", "resource_does_not_exist", "no such")):
        print(f"  Lakebase branch {branch} already gone")
        return
    print(f"  (warning) could not delete Lakebase branch {branch}: "
          f"{(r.stderr or r.stdout).strip()[:160]}")


def _lakebase_requested(args, env):
    """Whether this preview uses Lakebase history. ON by default; OFF only with --no-lakebase or
    PREVIEW_LAKEBASE set to an opt-out value."""
    if getattr(args, "no_lakebase", False):
        return False
    return (env.get("PREVIEW_LAKEBASE", "") or "").strip().lower() not in _LAKEBASE_OFF_VALUES


def _resolve_lakebase_project(args, env):
    """The dedicated Lakebase project id: --lakebase-project, else PREVIEW_LAKEBASE_PROJECT, else
    the default. Sanitized to a valid resource id."""
    chosen = (getattr(args, "lakebase_project", None) or env.get("PREVIEW_LAKEBASE_PROJECT")
              or DEFAULT_LAKEBASE_PROJECT)
    return _pg_id(chosen.strip() or DEFAULT_LAKEBASE_PROJECT)


# --- Per-PR dedicated SQL warehouse (create-on-deploy / delete-on-destroy) ---------------
# These mirror the Lakebase create-or-reuse / guarded teardown pattern: a dedicated warehouse named
# gor-pr-<slug> is created-or-reused on deploy and reaped on destroy. OWNERSHIP is proven by a
# custom TAG (WAREHOUSE_MANAGED_TAG_KEY) set only on the managed create path — NOT by the name
# alone, because an exact-name match is not proof the tool created it (a bring-your-own or leftover
# warehouse could carry a colliding gor-pr-<slug> name). Destroy deletes ONLY when BOTH the name
# matches AND the managed tag is present; the name is the secondary guard, the tag is authoritative.
# The BYO path issues no create/update calls, so a BYO warehouse never carries the tag and is never
# deleted — even if its name collides.


def _warehouse_name(slug):
    """The dedicated per-PR SQL warehouse name — deliberately the SAME as the app name,
    gor-pr-<slug> — so teardown can discover and NAME-guard it unambiguously."""
    return f"gor-pr-{slug}"


def _resolve_warehouse_size(args, env):
    """The warehouse cluster size: --warehouse-size, else PREVIEW_WAREHOUSE_SIZE, else the small
    default. (Databricks validates the actual size string at create time.)"""
    chosen = (getattr(args, "warehouse_size", None) or env.get("PREVIEW_WAREHOUSE_SIZE")
              or DEFAULT_WAREHOUSE_SIZE)
    return chosen.strip() or DEFAULT_WAREHOUSE_SIZE


def _resolve_warehouse_auto_stop(args, env):
    """The warehouse idle auto-stop in minutes: --warehouse-auto-stop-mins, else
    PREVIEW_WAREHOUSE_AUTO_STOP_MINS, else the short default. Must be a non-negative whole number
    (0 disables auto-stop); a non-integer raises ValueError (main() turns it into a clean exit)."""
    raw = (getattr(args, "warehouse_auto_stop_mins", None)
           or env.get("PREVIEW_WAREHOUSE_AUTO_STOP_MINS") or str(DEFAULT_WAREHOUSE_AUTO_STOP_MINS))
    try:
        mins = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"warehouse auto-stop must be a whole number of minutes, got {raw!r}.") from exc
    if mins < 0:
        raise ValueError("warehouse auto-stop minutes must be >= 0 (0 disables auto-stop).")
    return mins


def _get_warehouse(warehouse_id, env, auth_args):
    """The `warehouses get <id>` JSON dict, or None (empty id / nonzero / unparseable / not a
    dict). Used to read a warehouse's NAME for the teardown guard and reuse checks."""
    if not warehouse_id:
        return None
    r = _run(["databricks", "warehouses", "get", warehouse_id, *auth_args, "--output", "json"],
             env, capture=True, timeout=WAREHOUSE_CALL_TIMEOUT)
    if r.returncode:
        return None
    try:
        parsed = json.loads(r.stdout)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _list_warehouses(env, auth_args):
    """The list of SQL warehouse dicts, or RAISE ValueError when the inventory is UNREADABLE
    (nonzero / unparseable / unexpected shape). Callers that decide whether to CREATE must fail
    closed on an unreadable inventory: treating a transient list error as "no warehouses exist"
    would create a DUPLICATE. `warehouses list --output json` returns either a bare JSON array or a
    ``{"warehouses": [...]}`` object across CLI versions; empty stdout means an empty inventory."""
    r = _run(["databricks", "warehouses", "list", *auth_args, "--output", "json"],
             env, capture=True, timeout=WAREHOUSE_CALL_TIMEOUT)
    if r.returncode:
        raise ValueError(f"could not list SQL warehouses: "
                         f"{(r.stderr or r.stdout).strip()[:200] or 'warehouses list failed'}")
    if not r.stdout.strip():
        return []  # a genuinely empty inventory
    try:
        data = json.loads(r.stdout)
    except (ValueError, TypeError) as exc:
        raise ValueError("could not parse the SQL warehouses list (unreadable inventory).") from exc
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("warehouses"), list):
        return data["warehouses"]
    raise ValueError("unexpected SQL warehouses list response (unreadable inventory).")


def _find_warehouse_by_name(name, env, auth_args):
    """The id of the FIRST SQL warehouse named EXACTLY ``name``, or "" when the inventory was read
    successfully and none matched. RAISES ValueError (via _list_warehouses) when the inventory is
    UNREADABLE — so a caller deciding whether to create fails closed instead of duplicating.
    Underpins create-or-reuse (exact-name reuse, so a redeploy never duplicates) and teardown
    discovery."""
    for wh in _list_warehouses(env, auth_args):
        if isinstance(wh, dict) and wh.get("name") == name:
            wid = wh.get("id") or ""
            if wid:
                return wid
    return ""


def _warehouse_custom_tags(wh):
    """The list of ``{key, value}`` custom-tag dicts on a warehouse-get response, or []. The SQL
    Warehouses API nests them under ``tags.custom_tags`` (EndpointTags)."""
    tags = ((wh or {}).get("tags") or {}).get("custom_tags")
    return tags if isinstance(tags, list) else []


def _has_managed_tag(wh, name):
    """True when the warehouse carries the managed OWNERSHIP tag for ``name`` — i.e. a custom tag
    ``{"key": WAREHOUSE_MANAGED_TAG_KEY, "value": name}``. This is the authoritative proof the tool
    created it (a BYO/foreign warehouse with a colliding name lacks the tag)."""
    return any(isinstance(t, dict) and t.get("key") == WAREHOUSE_MANAGED_TAG_KEY
               and t.get("value") == name
               for t in _warehouse_custom_tags(wh))


def _create_preview_warehouse(name, size, auto_stop_mins, env, auth_args):
    """Create the dedicated serverless (PRO) SQL warehouse for this preview and return its id.

    Small, single-cluster, short idle auto-stop — a preview is low-traffic. The whole request goes
    through ``--json`` so it can carry the managed OWNERSHIP tag (``tags.custom_tags`` →
    {WAREHOUSE_MANAGED_TAG_KEY: <name>}); ``--no-wait`` so the create does not block up to ~20 min
    on a RUNNING state (the warehouse auto-starts on the first query, and attaching a STOPPED/
    STARTING warehouse to the app resource is fine). A warehouse is REQUIRED, so any create failure
    RAISES ValueError (the deploy fails with an actionable error, pointing at the create-warehouse
    permission or the WAREHOUSE_ID bring-your-own override) rather than degrading. Because create
    runs BEFORE ``apps create``, a failure leaves no half-built app; and a managed warehouse
    orphaned by a LATER failure is harmless — the next deploy reuses it by name and destroy reaps it
    (name + managed tag)."""
    print(f"  create dedicated SQL warehouse {name} "
          f"(serverless PRO, size {size}, auto-stop {auto_stop_mins}m, 1 cluster)")
    create_body = {
        "name": name,
        "cluster_size": size,
        "enable_serverless_compute": True,
        "warehouse_type": "PRO",
        "auto_stop_mins": auto_stop_mins,
        "min_num_clusters": 1,
        "max_num_clusters": 1,
        # The authoritative ownership marker read back on destroy (EndpointTags shape).
        "tags": {"custom_tags": [{"key": WAREHOUSE_MANAGED_TAG_KEY, "value": name}]},
    }
    r = _run(["databricks", "warehouses", "create", "--json", json.dumps(create_body),
              "--no-wait", "--output", "json", *auth_args],
             env, capture=True, timeout=WAREHOUSE_CALL_TIMEOUT)
    if r.returncode:
        raise ValueError(
            f"could not create the dedicated SQL warehouse '{name}': "
            f"{(r.stderr or r.stdout).strip()[:200] or 'warehouses create failed'}. The deploying "
            f"identity needs permission to create SQL warehouses — or pass WAREHOUSE_ID=<an "
            f"existing warehouse id> to bring your own (then never created or deleted by this tool).")
    try:
        created = json.loads(r.stdout) if r.stdout.strip() else {}
    except (ValueError, TypeError):
        created = {}
    wid = (created.get("id") if isinstance(created, dict) else "") or ""
    if not wid:
        # The create response did not carry an id; resolve it by the (just-created) exact name.
        # _find_warehouse_by_name raises on an unreadable inventory, which correctly fails the
        # deploy closed rather than attaching an unknown warehouse.
        wid = _find_warehouse_by_name(name, env, auth_args)
    if not wid:
        raise ValueError(f"created the SQL warehouse '{name}' but could not resolve its id; aborting "
                         "the deploy rather than attaching an unknown warehouse.")
    print(f"  created SQL warehouse {name} ({wid})")
    return wid


def _resolve_deploy_warehouse(slug, existing, size, auto_stop_mins, env, auth_args):
    """Resolve the SQL warehouse id to attach for a deploy; returns the id or RAISES ValueError
    (stopping the deploy) on an unsafe/ambiguous state or a managed-create failure.

    BYO (WAREHOUSE_ID set): use that warehouse as-is — NEVER created, NEVER deleted (its name is
    not gor-pr-<slug>, which the destroy guard relies on). For an existing app, keep the historical
    mismatch stops (a missing, or a different, sql-warehouse resource).

    Managed (no WAREHOUSE_ID): a dedicated serverless warehouse named gor-pr-<slug>.
      * NEW app      -> reuse an existing gor-pr-<slug> warehouse by exact name, else create one.
      * EXISTING app -> the app must already reference its gor-pr-<slug> warehouse (reuse that id);
        any OTHER attachment stops WITHOUT creating an orphan (destroy + redeploy, or set
        WAREHOUSE_ID to the existing id to bring it as your own)."""
    byo = env.get("WAREHOUSE_ID", "").strip()
    have_wh = _warehouse_id(existing) if existing else ""
    if byo:
        if existing is not None and have_wh != byo:
            if not have_wh:
                raise ValueError(
                    f"gor-pr-{slug} exists but has NO sql-warehouse resource, so the requested "
                    f"warehouse '{byo}' would never attach. Destroy it and redeploy: "
                    f"`scripts/preview.sh destroy --slug {slug} --yes`.")
            raise ValueError(
                f"gor-pr-{slug} already uses SQL warehouse '{have_wh}', not '{byo}'. Destroy it "
                f"and redeploy, or set WAREHOUSE_ID={have_wh} to reuse the existing warehouse.")
        return byo
    name = _warehouse_name(slug)
    if existing is not None:
        if not have_wh:
            raise ValueError(
                f"gor-pr-{slug} exists but has NO sql-warehouse resource. Destroy it and redeploy: "
                f"`scripts/preview.sh destroy --slug {slug} --yes`.")
        found = _find_warehouse_by_name(name, env, auth_args)
        if found and found == have_wh:
            print(f"  reuse dedicated SQL warehouse {name} ({have_wh})")
            return have_wh
        # The app references a warehouse that is NOT the current managed gor-pr-<slug> warehouse (a
        # manually-changed resource, a stale id after the warehouse was deleted, or a former BYO
        # deploy). Do NOT create an orphan; stop with guidance.
        raise ValueError(
            f"gor-pr-{slug} references SQL warehouse '{have_wh}', which is not its dedicated '{name}' "
            f"warehouse. Destroy it and redeploy (`scripts/preview.sh destroy --slug {slug} --yes`) "
            f"to provision a fresh dedicated warehouse, or set WAREHOUSE_ID={have_wh} to keep using it.")
    # New app: reuse an existing dedicated warehouse by exact name, else create a fresh one.
    found = _find_warehouse_by_name(name, env, auth_args)
    if found:
        print(f"  reuse dedicated SQL warehouse {name} ({found})")
        return found
    return _create_preview_warehouse(name, size, auto_stop_mins, env, auth_args)


def _find_preview_warehouse(app, slug, env, auth_args):
    """The id of a CANDIDATE gor-pr-<slug> warehouse to reap on destroy, or "". Prefers the app's
    ATTACHED sql-warehouse id (when that warehouse is NAMED gor-pr-<slug>); otherwise searches by
    exact name for an orphan left by a degraded deploy or an already-deleted app. This only
    NARROWS by name — the authoritative OWNERSHIP check (name AND managed tag) is applied in
    _delete_preview_warehouse, so a BYO/foreign warehouse with a colliding name discovered here is
    still never deleted. NEVER raises: an unreadable inventory degrades to "" (warn) so teardown of
    the app + Lakebase branch always completes; a later destroy re-run reaps the warehouse."""
    name = _warehouse_name(slug)
    attached = _warehouse_id(app) if app else ""
    if attached:
        wh = _get_warehouse(attached, env, auth_args)
        if wh and wh.get("name") == name:
            return attached
    # The attachment is not a gor-pr-<slug> warehouse (BYO, or unreadable) -> search for an orphan
    # by exact name. Fail-safe for teardown: an unreadable inventory is NOT fatal here.
    try:
        return _find_warehouse_by_name(name, env, auth_args)
    except (ValueError, OSError) as exc:
        print(f"  (warning) could not search for the dedicated SQL warehouse to reap ({exc}); "
              "leaving it for a later destroy re-run.")
        return ""


def _delete_preview_warehouse(warehouse_id, slug, env, auth_args):
    """Delete the per-PR dedicated SQL warehouse, GUARDED by OWNERSHIP (re-verified here via
    `warehouses get`): it deletes ONLY when BOTH (a) the warehouse name is EXACTLY gor-pr-<slug>
    AND (b) it carries the managed ownership tag (WAREHOUSE_MANAGED_TAG_KEY == gor-pr-<slug>). A
    name match WITHOUT the tag is a bring-your-own/foreign warehouse with a colliding name and is
    LEFT INTACT. The tag is authoritative; the name is a secondary guard. Idempotent: an
    already-gone warehouse is tolerated. NEVER raises, so teardown always completes."""
    if not warehouse_id:
        return
    name = _warehouse_name(slug)
    wh = _get_warehouse(warehouse_id, env, auth_args)
    if wh is None:
        print(f"  (skipping SQL warehouse deletion: could not read warehouse {warehouse_id} to "
              f"confirm it is the tool-created '{name}')")
        return
    if wh.get("name") != name:
        print(f"  (skipping SQL warehouse deletion: warehouse {warehouse_id} is named "
              f"'{wh.get('name')}', not '{name}')")
        return
    if not _has_managed_tag(wh, name):
        # Name collides but the warehouse was NOT created by this tool (no managed tag) — it is a
        # bring-your-own/foreign warehouse. NEVER delete it.
        print(f"  (skipping SQL warehouse deletion: '{name}' ({warehouse_id}) is not tool-created — "
              f"it lacks the '{WAREHOUSE_MANAGED_TAG_KEY}' ownership tag — so it is left intact)")
        return
    print(f"  deleting dedicated SQL warehouse {name} ({warehouse_id})")
    r = _run(["databricks", "warehouses", "delete", warehouse_id, *auth_args], env, capture=True,
             timeout=WAREHOUSE_CALL_TIMEOUT)
    if r.returncode == 0:
        print(f"  deleted SQL warehouse {name}")
        return
    text = (r.stdout + r.stderr).lower()
    if any(s in text for s in ("does not exist", "not found", "resource_does_not_exist", "no such")):
        print(f"  SQL warehouse {name} already gone")
        return
    print(f"  (warning) could not delete SQL warehouse {name} ({warehouse_id}): "
          f"{(r.stderr or r.stdout).strip()[:160]}")


# --- Admin-principals injection (whoever deploys a preview is its admin) ------------------
# The app gates its admin panel on the GOR_ADMIN_PRINCIPALS env (os.environ in app/server/config.py).
# A preview is a GIT deploy, and the Apps App API has NO env field — the only per-deploy lever is the
# AppDeployment `env_vars` list, which OVERRIDES the committed app.yaml env. To avoid betting on
# whether that override merges per-key or replaces the whole env, preview.py sends the COMPLETE
# committed env set (every entry re-emitted verbatim, each `valueFrom` resource reference passed
# through UNCHANGED as the API's value_from — never resolved to a literal) plus GOR_ADMIN_PRINCIPALS
# merged with the deploying principal. Crucially the env is read from the GIT REF ACTUALLY BEING
# DEPLOYED (not the orchestrator's local checkout), so a --pr/--branch/fork deploy re-emits exactly
# the env that will run. The committed code carries only the mechanism (resolve-at-deploy + inject);
# the principal is resolved at deploy via `current-user me`.


def _deployed_app_yaml_text(git_branch, git_url, env):
    """The committed ``app/app.yaml`` text from the EXACT GIT REF BEING DEPLOYED — the same remote
    (``git_url``) and branch (``git_branch``) the subsequent ``apps deploy`` checks out server-side.

    AUTHORITATIVE, never local: it ALWAYS fetches ``git_url`` at ``git_branch`` and reads
    ``FETCH_HEAD`` — it deliberately does NOT consult the local working copy, a local same-named
    branch, or an ``origin/<branch>`` tracking ref, any of which can be stale or (for a fork) a
    same-named but different branch, and would supply the WRONG env under env_vars override semantics.

    FAIL SAFE: raises ValueError when the ref cannot be fetched/read, so a preview is never deployed
    with a divergent or guessed env (never silently falls back to the local app/app.yaml)."""
    rel = f"{APP_SOURCE_PATH}/app.yaml"
    f = _run(["git", "fetch", "--depth=1", git_url, git_branch], env, capture=True,
             timeout=DEFAULT_CALL_TIMEOUT)
    if f.returncode == 0:
        r = _run(["git", "show", f"FETCH_HEAD:{rel}"], env, capture=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout
    raise ValueError(f"could not fetch/read {rel} from the deployed ref '{git_branch}' of {git_url}; "
                     "refusing to deploy with a possibly-divergent or guessed env (the deployment "
                     "env_vars override replaces app.yaml, so the full committed env MUST come from "
                     "the exact remote ref that will run — never a local/tracking copy).")


def _parse_app_yaml_env(text, source="the deployed app.yaml"):
    """The env entries from committed app.yaml ``text``, each shaped as a deployment EnvVar dict that
    preserves the entry: ``{"name", "value"}`` or ``{"name", "value_from"}`` (app.yaml's camelCase
    ``valueFrom`` reference is passed through UNCHANGED as the API's ``value_from``).

    FAIL SAFE: raises ValueError when the YAML is unparseable or has no non-empty ``env:`` section
    (or an entry is missing a name), so a preview is NEVER deployed with a partial/empty deployment
    env that would drop its warehouse/Lakebase wiring."""
    try:
        import yaml
        data = yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 — any parse failure is a hard, fail-safe abort
        raise ValueError(f"could not parse {source} ({type(exc).__name__}); refusing to deploy a "
                         "preview with a partial/empty env.") from exc
    env = (data or {}).get("env") if isinstance(data, dict) else None
    if not isinstance(env, list) or not env:
        raise ValueError(f"{source} has no non-empty `env:` section; refusing to deploy a preview "
                         "with a partial/empty env (a deployment env_vars override would drop the "
                         "app's warehouse/Lakebase variables).")
    entries = []
    for item in env:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise ValueError(f"{source} has an env entry without a name; refusing to deploy with a "
                             "malformed env.")
        out = {"name": str(item["name"])}
        if item.get("valueFrom") is not None:
            out["value_from"] = str(item["valueFrom"])
        else:
            out["value"] = "" if item.get("value") is None else str(item["value"])
        entries.append(out)
    return entries


def _merge_admin_principals(entries, deploy_user):
    """Return ``(entries_with_admin, admins)``: append (or merge-by-key) GOR_ADMIN_PRINCIPALS so
    ``deploy_user`` is an admin of this preview, APPENDING to any already-configured LITERAL admin
    list rather than clobbering it. De-duplicated case-insensitively, order preserved. No principal
    is hardcoded — ``deploy_user`` is resolved at deploy time.

    RESOURCE-BACKED admins: if the committed GOR_ADMIN_PRINCIPALS is ``value_from`` (a resource
    reference) rather than a literal, a literal deployer principal cannot be safely merged into it —
    so ABORT (ValueError) rather than SILENTLY replace the resource reference with a literal. When
    there is no deployer to add, the resource-backed entry is preserved verbatim (``admins`` None)."""
    deploy_user = (deploy_user or "").strip()
    kept, existing_raw, existing_resource = [], "", None
    for e in entries:
        if e.get("name") == "GOR_ADMIN_PRINCIPALS":
            if "value_from" in e:
                existing_resource = e  # resource-backed (e.g. a secret/resource) — see below
            else:
                existing_raw = e.get("value", "") or ""  # merge any already-configured literal list
            continue
        kept.append(e)
    if existing_resource is not None:
        if deploy_user:
            raise ValueError(
                "the deployed app.yaml sets GOR_ADMIN_PRINCIPALS from a resource (value_from); "
                "refusing to silently replace that resource-backed admin list with a literal. "
                "Make GOR_ADMIN_PRINCIPALS a literal `value` in app.yaml, or configure the admin "
                "allowlist in that resource.")
        kept.append(existing_resource)  # nothing to add — preserve the reference verbatim
        return kept, None
    admins, seen = [], set()
    for principal in existing_raw.split(",") + ([deploy_user] if deploy_user else []):
        principal = principal.strip()
        if principal and principal.lower() not in seen:
            admins.append(principal)
            seen.add(principal.lower())
    kept.append({"name": "GOR_ADMIN_PRINCIPALS", "value": ",".join(admins)})
    return kept, admins


def _deploy_user_name(auth_stdout):
    """The deploying principal (``current-user me`` .userName), or "". Used both as the owner-
    reconcile superuser identity and as the admin principal injected into the preview."""
    try:
        me = json.loads(auth_stdout) if (auth_stdout or "").strip() else {}
    except (ValueError, TypeError):
        return ""
    return (me.get("userName") or "").strip() if isinstance(me, dict) else ""


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="scripts/preview.sh",
        description="Deploy or destroy a gor-pr-<slug> Databricks App in your chosen workspace, "
                    "built server-side from a Git ref (no local Node/npm), with per-PR Lakebase "
                    "history on by default (branched off a shared dedicated project).",
        epilog="Auth: --profile, DATABRICKS_PROFILE, or normal CLI defaults (including "
               "DATABRICKS_HOST + token). Deploy needs a Git branch pushed to the repo; the "
               "Databricks Apps platform builds the frontend server-side on deploy, so NO local "
               "Node/npm and NO app/frontend/dist are needed. Each preview provisions its OWN "
               "dedicated serverless SQL warehouse named gor-pr-<slug> (created-or-reused, size "
               "--warehouse-size / PREVIEW_WAREHOUSE_SIZE default 'Small', idle auto-stop "
               "--warehouse-auto-stop-mins / PREVIEW_WAREHOUSE_AUTO_STOP_MINS default 10) and "
               "reaps it on destroy — the deploying identity needs permission to create SQL "
               "warehouses. Set WAREHOUSE_ID=<existing warehouse id> to bring your own instead "
               "(then never created or deleted by this tool). Optional env: GIT_CREDENTIAL_ID (a "
               "Databricks Git-credential id if the repo needs auth), SHARE_GROUP (all-users group "
               "to grant CAN_USE, default 'account users'; empty to skip). Per-PR Lakebase history "
               "is ON by default: a shared dedicated Lakebase project (--lakebase-project / "
               "PREVIEW_LAKEBASE_PROJECT, default 'gor-previews') is created-or-reused and each "
               "preview branches off it; use --no-lakebase (or PREVIEW_LAKEBASE=off) for a "
               "stateless preview. Lakebase provisioning is best-effort — a failure degrades to "
               "stateless, not an abort — but a warehouse is REQUIRED (a managed-create failure "
               "with no WAREHOUSE_ID fails the deploy). No automatic catalog/system grants; "
               "unavailable data degrades gracefully. Destroy deletes the app, the per-PR Lakebase "
               "branch+database, AND the per-PR gor-pr-<slug> warehouse (each guarded to the "
               "per-PR name; never the shared project or a bring-your-own warehouse), and asks for "
               "confirmation unless --yes / --auto-approve is passed (required for unattended "
               "teardown). Use the same workspace, slug and deploying identity for teardown.",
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
    parser.add_argument("--lakebase-project", dest="lakebase_project",
                        help="Dedicated Lakebase Autoscaling project to branch per-PR history off "
                        f"(created-or-reused; default: PREVIEW_LAKEBASE_PROJECT or '{DEFAULT_LAKEBASE_PROJECT}')")
    parser.add_argument("--no-lakebase", dest="no_lakebase", action="store_true",
                        help="Deploy a stateless preview (no Lakebase history); same as PREVIEW_LAKEBASE=off")
    parser.add_argument("--warehouse-size", dest="warehouse_size",
                        help="Size of the dedicated per-PR SQL warehouse (default: PREVIEW_WAREHOUSE_SIZE "
                        f"or '{DEFAULT_WAREHOUSE_SIZE}'). Ignored when WAREHOUSE_ID brings your own warehouse.")
    parser.add_argument("--warehouse-auto-stop-mins", dest="warehouse_auto_stop_mins",
                        help="Idle minutes before the dedicated per-PR SQL warehouse auto-stops "
                        f"(default: PREVIEW_WAREHOUSE_AUTO_STOP_MINS or {DEFAULT_WAREHOUSE_AUTO_STOP_MINS}; "
                        "0 disables). Ignored when WAREHOUSE_ID brings your own warehouse.")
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
        # WAREHOUSE_ID is now OPTIONAL (bring-your-own); a managed per-PR warehouse is created-or-
        # reused during deploy when it is unset. The warehouse-size / auto-stop are validated here
        # so a bad value stops BEFORE any workspace mutation (ignored on the BYO + destroy paths).
        if args.action == "deploy" and not env.get("WAREHOUSE_ID", "").strip():
            warehouse_size = _resolve_warehouse_size(args, env)
            warehouse_auto_stop = _resolve_warehouse_auto_stop(args, env)
        else:
            warehouse_size, warehouse_auto_stop = DEFAULT_WAREHOUSE_SIZE, DEFAULT_WAREHOUSE_AUTO_STOP_MINS
        auth = _run(["databricks", "current-user", "me", *auth_args, "--output", "json"],
                    env, capture=True)
        if auth.returncode:
            parser.error("Cannot authenticate to the target workspace. Pass --profile <name>, set "
                         "DATABRICKS_PROFILE / DATABRICKS_HOST with credentials, or configure CLI default auth. "
                         + auth.stderr.strip())
        print(f"{args.action.capitalize()} preview {app_name} using {profile or 'CLI default auth'}", flush=True)
        # The deploying principal: the superuser identity for the owner reconcile (FIX 1) AND the
        # admin principal injected into the preview (FIX 2). Resolved here, never hardcoded.
        deploy_user = _deploy_user_name(auth.stdout)

        lakebase_on = _lakebase_requested(args, env)
        project_id = _resolve_lakebase_project(args, env)

        if args.action == "destroy":
            # Teardown ALWAYS reaps the per-PR branch, so branches never leak (the sweeper and
            # manual teardown both depend on this) — --no-lakebase is a DEPLOY-only concept.
            # Discover the branch from the app's lakebase-db resource (authoritative) BEFORE
            # deleting the app; fall back to the derived name when the app is gone / stateless /
            # left a branch from a degraded deploy. The guard below ensures only a gor-pr-<slug>
            # branch is ever deleted, never the shared project.
            existing = _get_app(app_name, env, auth_args)
            branch_to_delete = (_attached_lakebase_branch(existing) if existing else "") \
                or _preview_branch_name(project_id, slug)
            # Discover the per-PR dedicated SQL warehouse to reap BEFORE deleting the app (its
            # attached sql-warehouse resource is the authoritative source), falling back to the
            # gor-pr-<slug> name for an orphan left by a degraded deploy / already-gone app. Only a
            # warehouse NAMED gor-pr-<slug> is ever returned, so a bring-your-own warehouse (named
            # otherwise) is never discovered — and the delete below re-verifies the name guard.
            warehouse_to_delete = _find_preview_warehouse(existing, slug, env, auth_args)
            if not args.yes:
                if not sys.stdin.isatty():
                    parser.error("Refusing to delete without confirmation in a non-interactive shell; "
                                 "pass --yes / --auto-approve for unattended teardown.")
                extras = []
                if branch_to_delete:
                    extras.append(f"Lakebase branch {branch_to_delete}")
                if warehouse_to_delete:
                    extras.append(f"SQL warehouse {_warehouse_name(slug)} ({warehouse_to_delete})")
                extra = (" and " + " and ".join(extras)) if extras else ""
                reply = input(f"Delete preview app {app_name}{extra} in "
                              f"{profile or 'the target workspace'}? [y/N] ")
                if reply.strip().lower() not in ("y", "yes"):
                    print("Aborted; nothing was deleted.")
                    return
            # Delete the app. Tolerate an already-gone app so teardown is idempotent (an external
            # sweeper may call destroy more than once for the same closed PR).
            d = _run(["databricks", "apps", "delete", app_name, *auth_args], env, capture=True)
            if d.returncode == 0:
                print(f"Deleted {app_name}")
            elif any(s in (d.stdout + d.stderr).lower()
                     for s in ("does not exist", "not found", "resource_does_not_exist")):
                print(f"{app_name} already gone")
            else:
                raise ValueError(f"Could not delete {app_name}: "
                                 f"{d.stderr.strip() or 'apps delete failed'}")
            # Delete ONLY the per-PR branch + its database — NEVER the shared project.
            if branch_to_delete:
                _delete_preview_branch(branch_to_delete, slug, env, auth_args)
            # Delete ONLY the per-PR gor-pr-<slug> warehouse the tool created — NEVER a shared or
            # bring-your-own warehouse (the name guard in _delete_preview_warehouse enforces this).
            _delete_preview_warehouse(warehouse_to_delete, slug, env, auth_args)
            return

        # Deploy: configure the app to build server-side from the Git ref, then deploy from Git.
        git_branch, git_url = resolve_ref_and_url(args, env)

        # `app_for_reconcile` is the app object the Lakebase reconcile reads (its SP id + current
        # resources): the live app for a redeploy, or the `apps create` response for a new app.
        app_for_reconcile = None
        existing = _get_app(app_name, env, auth_args)
        if existing is not None:
            # Validate the live Git config before redeploying, so we never (a) run a Git deploy
            # against an app that has no Git source (e.g. a legacy bundle-created preview) and fail
            # opaquely, or (b) silently keep a stale repo. A changed BRANCH is fine — the deploy
            # below checks out the requested ref — so only repo/provider mismatches stop here. (The
            # sql-warehouse match is validated inside _resolve_deploy_warehouse.)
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

        # Resolve the SQL warehouse to attach: bring-your-own (WAREHOUSE_ID) as-is, else a dedicated
        # serverless gor-pr-<slug> warehouse created-or-reused for this preview. A managed-create
        # failure (no BYO id) raises here — BEFORE `apps create` — so the deploy fails cleanly with
        # no half-built app and a warehouse is always attached when the app is created.
        warehouse = _resolve_deploy_warehouse(slug, existing, warehouse_size, warehouse_auto_stop,
                                              env, auth_args)
        body = {
            "name": app_name,
            "description": f"Genie Ontology Readiness — contributor preview ({slug})",
            "git_repository": {"url": git_url, "provider": args.git_provider, "auto_deploy": False},
            "git_source": {"branch": git_branch, "source_code_path": APP_SOURCE_PATH},
            # Always the SQL warehouse; the lakebase-db resource is appended below when Lakebase
            # history is provisioned. user_api_scopes enables OBO: `sql` for warehouse/UC reads,
            # `genie` for the opt-in live Genie-MCP probe (#91, off unless PROBE_GENIE_MCP is set
            # on the branch). bundle deploy applies user_api_scopes on app CREATE only — mirrors
            # the CLAUDE.md apps-update note.
            "resources": [{"name": "sql-warehouse",
                           "sql_warehouse": {"id": warehouse, "permission": "CAN_USE"}}],
            "user_api_scopes": ["sql", "genie"],
        }
        cred = env.get("GIT_CREDENTIAL_ID", "").strip()
        if cred:
            if not re.fullmatch(r"[0-9]+", cred):
                raise ValueError("GIT_CREDENTIAL_ID must be a numeric Databricks Git-credential id.")
            body["git_repository"]["caller_credential_id"] = int(cred)

        if existing is not None:
            print(f"{app_name} exists with a matching Git source; redeploying branch {git_branch} "
                  "(server-side build)")
            app_for_reconcile = existing  # has the SP id + current resources already
        else:
            # The create body carries only the SQL warehouse; the lakebase-db resource is attached
            # (or any stale one detached) by the reconcile below, uniformly for new and existing
            # apps. No positional app-name with --json (the CLI rejects it — `name` is in the body).
            # --no-compute creates the app config + service principal WITHOUT starting compute;
            # --no-wait so create does not block waiting for an ACTIVE compute state. --output json
            # so the create RESPONSE gives the SP client id for the role step (no extra apps get).
            print(f"Creating {app_name} from {git_url}@{git_branch} (source path '{APP_SOURCE_PATH}'); "
                  "the Databricks Apps platform builds the frontend server-side")
            cr = _run(["databricks", "apps", "create", "--no-compute", "--no-wait", "--json",
                       json.dumps(body), "--output", "json", *auth_args], env, capture=True, check=True)
            try:
                created = json.loads(cr.stdout) if cr.stdout.strip() else {}
            except (ValueError, TypeError):
                created = {}
            # The new app currently has exactly the resources + git config we just sent; carry the
            # git_repository so the lakebase-db attach (a full-replace apps update) preserves it.
            app_for_reconcile = {"service_principal_client_id": _sp_client_id(created),
                                 "git_repository": body.get("git_repository"),
                                 "resources": body["resources"]}

        # Reconcile per-PR Lakebase BEFORE compute starts, so the SP's Postgres role and the
        # attached (or detached) resource are both in place before the start-time git auto-deploy.
        # Fully failure-isolated: ANY error (provision/attach/role) degrades to a stateless app and
        # the deploy still runs; opt-out or a failed provision leaves NO lakebase-db attached.
        history_attached = _reconcile_preview_lakebase(app_name, app_for_reconcile, project_id, slug,
                                                       lakebase_on, env, auth_args,
                                                       user_email=deploy_user)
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
        # FIX 2: make the DEPLOYING user an admin of this preview's admin panel. Deployment env_vars
        # OVERRIDE the committed app.yaml env, so send the COMPLETE committed env set (valueFrom
        # references unchanged) with GOR_ADMIN_PRINCIPALS merged with the deployer — never a partial
        # env (that would drop warehouse/Lakebase wiring). The env is read from the GIT REF ACTUALLY
        # BEING DEPLOYED (git_branch@git_url), not the local checkout, so a --pr/--branch/fork deploy
        # re-emits exactly the env that will run. FAIL SAFE: this aborts the deploy if that env is
        # missing/unparseable, or if GOR_ADMIN_PRINCIPALS is resource-backed and cannot be merged.
        # Git ref stays on the flags; env_vars rides the --json body (disjoint fields, merged by CLI).
        deployed_env = _parse_app_yaml_env(_deployed_app_yaml_text(git_branch, git_url, env))
        env_entries, admins = _merge_admin_principals(deployed_env, deploy_user)
        if deploy_user and admins is not None:
            print(f"  injecting GOR_ADMIN_PRINCIPALS ({len(admins)} admin(s)) so the deploying "
                  "principal can edit this preview's admin panel")
        dep = _run(["databricks", "apps", "deploy", app_name, "--git-branch", git_branch,
                    "--git-source-code-path", APP_SOURCE_PATH, "--no-wait", "--output", "json",
                    "--json", json.dumps({"env_vars": env_entries}),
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
        # Confirm the lakebase-db resource survived the deploy (git `apps deploy` should not strip
        # resources set at create/update). A mismatch does NOT abort — the preview still runs,
        # just stateless — but it surfaces the condition loudly for the operator to investigate.
        if history_attached:
            try:
                attached = _attached_lakebase_branch(json.loads(app.stdout))
            except (ValueError, TypeError):
                attached = ""
            if attached:
                print(f"  Lakebase history enabled (branch {attached})")
            else:
                print("  (warning) the lakebase-db resource is not attached after deploy; the "
                      "preview is running STATELESS (history off). Inspect the app's resources.")
        url = json.loads(app.stdout).get("url")
        if not url:
            raise ValueError("The Apps API returned no preview URL; inspect the app with databricks apps get.")
        print(url)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
