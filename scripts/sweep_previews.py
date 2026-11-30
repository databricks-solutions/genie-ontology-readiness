#!/usr/bin/env python3
"""Backstop reaper for stale ephemeral `gor-pr-<slug>` preview apps.

Per-PR previews are created by scripts/preview.py (the `preview` bundle target)
and are meant to be torn down when their PR is merged or closed. This script is
the committed *backstop*: it enumerates the live `gor-pr-` preview apps (and any
entries our pipeline recorded in .polly/registry.json) and reaps only those whose
PR is no longer open, so a crashed or forgotten teardown never leaves orphans.

Safety is the point of this tool, so every destructive path is narrowly gated:

* It only ever acts on apps whose name starts with ``gor-pr-`` and is NOT one of
  the fixed dev/stg/prod target names — the long-lived environments can never be
  swept even if one somehow shared the prefix.
* A candidate is reaped ONLY if its PR state (via `gh`) is MERGED or CLOSED. An
  OPEN PR, or a PR whose state can't be determined, is left untouched.
* The default mode is DRY-RUN: it prints exactly what it would delete and why and
  changes nothing. Deletion requires an explicit ``--apply``.
* A worktree or local branch is removed ONLY when it is recorded for that slug in
  .polly/registry.json — never a path/branch the registry doesn't claim as ours.

Optional TTL / cost-guard: ``--max-age-days N`` makes a preview ALSO reapable when
its app is older than N days even if its PR is still OPEN, so long-lived previews
can't quietly accrue cost. The app's age comes from the Databricks app's
create/update time, falling back to the registry entry's ``created_at``; when age
can't be determined the preview is never TTL-reaped (recorded as a skip). TTL reaps
are labelled ``ttl`` in the output, distinct from ``pr-merged`` / ``pr-closed``, and
a dry-run lists exactly which open-PR previews would be TTL-reaped and their ages so
an operator can warn owners first. Every safety rule above still applies to TTL reaps.

App teardown reuses scripts/preview.sh so the reaper and the normal teardown path
share one implementation (isolated per-slug bundle state, confirmation handling).

Usage:
    scripts/sweep_previews.py                       # dry-run, all previews
    scripts/sweep_previews.py --apply               # actually reap stale previews
    scripts/sweep_previews.py --pr 159 --apply      # scope to one PR
    scripts/sweep_previews.py --max-age-days 7      # dry-run: also flag previews >7 days old
    scripts/sweep_previews.py --max-age-days 7 --apply   # reap merged/closed OR >7-day-old previews
    scripts/sweep_previews.py --slug feature --profile my-profile
"""

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preview  # noqa: E402  reuse slug validation + the shared gor-pr- prefix rules

ROOT = Path(__file__).resolve().parent.parent
PREVIEW_SH = ROOT / "scripts" / "preview.sh"

# The one prefix every ephemeral preview app shares (see databricks.yml preview target).
PREFIX = "gor-pr-"

# The fixed, long-lived apps pinned per target in databricks.yml. These are NEVER
# ephemeral previews and must never be reaped. None of them start with PREFIX, but
# we still deny them explicitly so a future rename can never make one sweepable.
FIXED_APP_NAMES = frozenset({
    "genie-ontology-readiness",       # prod
    "genie-ontology-readiness-dev",   # dev
    "genie-ontology-readiness-stg",   # stg
    "gor-no-target-selected",         # the deliberate non-environment base placeholder
})

# PR states that make a preview reapable. OPEN (and any unknown/unqueryable state)
# is deliberately excluded.
REAPABLE_PR_STATES = frozenset({"MERGED", "CLOSED"})


@dataclass
class Candidate:
    """One preview app we are considering reaping."""

    slug: str
    # Canonical teardown target: ALWAYS f"gor-pr-{slug}". This is exactly the app
    # scripts/preview.sh will destroy, so it is the name the denylist is checked on.
    app_name: str
    app_live: bool = False          # seen in the live `databricks apps list`
    pr: Optional[str] = None        # authoritative PR number for THIS slug
    worktree: Optional[str] = None  # registry-recorded worktree path (ours to remove)
    branch: Optional[str] = None    # registry-recorded local branch (ours to delete)
    in_registry: bool = False
    reg_key: object = field(default=None, repr=False)
    # When set, the candidate is unsafe to act on (PR conflict, malformed registry
    # PR, or a registry app_name inconsistent with the slug); it is always skipped.
    disqualified: Optional[str] = None
    # Raw registry `created_at` timestamp, used as the TTL age fallback when the
    # live Databricks app create/update time is unavailable.
    registry_created_at: Optional[str] = None


# --------------------------------------------------------------------------- #
# .polly/registry.json handling (tolerant: absent, empty, list, or keyed dict)
# --------------------------------------------------------------------------- #
def _valid_pr(value):
    """Return the canonical string form of a positive-integer PR number, else None.

    Malformed registry PR values (non-numeric, zero, negative, floats like "1.0")
    are rejected so they can never authorize a teardown.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return str(number) if number > 0 else None


def _entry_slug(entry):
    if not isinstance(entry, dict):
        return None
    if entry.get("slug"):
        return str(entry["slug"])
    name = entry.get("app_name") or entry.get("app") or entry.get("name")
    if isinstance(name, str) and name.startswith(PREFIX):
        return name[len(PREFIX):]
    pr = _valid_pr(entry.get("pr") if entry.get("pr") is not None else entry.get("pr_number"))
    return pr


def _slug_from_key(key):
    if not isinstance(key, str):
        return None
    return key[len(PREFIX):] if key.startswith(PREFIX) else key


def _entry_declared_app_name(entry):
    """The app name a registry entry explicitly claims (for cross-checking), or None."""
    name = entry.get("app_name") or entry.get("app") or entry.get("name")
    return name if isinstance(name, str) and name else None


def _entry_raw_pr(entry):
    return entry.get("pr") if entry.get("pr") is not None else entry.get("pr_number")


class Registry:
    """A tolerant view over .polly/registry.json.

    Accepts a top-level list of entries, a dict keyed by slug (values are entries),
    or a single entry dict. An absent, empty, or unreadable file degrades to "no
    entries" so the sweeper still works from the live apps list alone.
    """

    def __init__(self, path, raw, present):
        self.path = path
        self.raw = raw
        self.present = present

    @classmethod
    def load(cls, root):
        path = Path(root) / ".polly" / "registry.json"
        if not path.exists():
            return cls(path, None, False)
        try:
            raw = json.loads(path.read_text())
        except (ValueError, OSError):
            # A corrupt/unreadable registry is treated as absent: we never guess at
            # worktrees/branches, and we won't rewrite a file we couldn't parse.
            return cls(path, None, False)
        return cls(path, raw, True)

    def entries(self):
        """Yield (key, entry_dict) pairs regardless of the on-disk shape."""
        raw = self.raw
        if not raw:
            return []
        if isinstance(raw, list):
            return [(i, e) for i, e in enumerate(raw) if isinstance(e, dict)]
        if isinstance(raw, dict):
            if all(isinstance(v, dict) for v in raw.values()):
                return list(raw.items())
            if any(k in raw for k in ("slug", "app_name", "app", "name", "pr")):
                return [(None, raw)]
        return []

    def remove_slugs(self, slugs):
        """Drop every entry whose slug is in `slugs`, preserving the container shape."""
        if not self.present or self.raw is None or not slugs:
            return False
        changed = False
        if isinstance(self.raw, list):
            kept = []
            for e in self.raw:
                if isinstance(e, dict) and _entry_slug(e) in slugs:
                    changed = True
                    continue
                kept.append(e)
            self.raw = kept
        elif isinstance(self.raw, dict):
            if self.raw and all(isinstance(v, dict) for v in self.raw.values()):
                for key in list(self.raw):
                    entry_slug = _slug_from_key(key) or _entry_slug(self.raw[key])
                    if entry_slug in slugs:
                        del self.raw[key]
                        changed = True
            elif _entry_slug(self.raw) in slugs:
                self.raw = {}
                changed = True
        return changed

    def save(self):
        self.path.write_text(json.dumps(self.raw, indent=2) + "\n")


# --------------------------------------------------------------------------- #
# External command seams (mocked in tests)
# --------------------------------------------------------------------------- #
def _run(cmd, cwd=ROOT):
    """Run a command, turning a missing/non-executable binary into a failed result.

    An OSError (e.g. the `gh`/`databricks` CLI is not installed) is reported as a
    non-zero CompletedProcess rather than raised, so one unusable tool can't abort
    the whole sweep — the caller records it as a per-item failure instead.
    """
    try:
        return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)
    except OSError as exc:
        message = f"{cmd[0]}: {exc}"
        return subprocess.CompletedProcess(cmd, 127, stdout="", stderr=message)


def _profile_args(profile):
    return ["--profile", profile] if profile else []


def list_preview_apps(profile=None):
    """Return the names of live apps whose name starts with the gor-pr- prefix."""
    res = _run(["databricks", "apps", "list", "--output", "json", *_profile_args(profile)])
    if res.returncode != 0:
        raise RuntimeError(f"`databricks apps list` failed: {res.stderr.strip() or res.stdout.strip()}")
    data = json.loads(res.stdout or "[]")
    apps = data.get("apps", []) if isinstance(data, dict) else data
    names = [a.get("name") for a in apps if isinstance(a, dict) and a.get("name")]
    return [n for n in names if n.startswith(PREFIX)]


def app_create_times(profile=None):
    """Best-effort map of gor-pr- app name -> creation datetime (for the TTL guard).

    Reads the Databricks app create/update time from `databricks apps list`. Any
    failure (CLI error, bad JSON, missing/unparseable timestamp) simply omits that
    app, so the TTL path degrades to "age indeterminate" (never a spurious reap)
    rather than aborting.
    """
    res = _run(["databricks", "apps", "list", "--output", "json", *_profile_args(profile)])
    if res.returncode != 0:
        return {}
    try:
        data = json.loads(res.stdout or "[]")
    except ValueError:
        return {}
    apps = data.get("apps", []) if isinstance(data, dict) else data
    times = {}
    for app in apps if isinstance(apps, list) else []:
        if not isinstance(app, dict):
            continue
        name = app.get("name")
        if not isinstance(name, str) or not name.startswith(PREFIX):
            continue
        created = _parse_timestamp(app.get("create_time") or app.get("created_at")
                                   or app.get("update_time"))
        if created is not None:
            times[name] = created
    return times


def get_pr_state(pr, cwd=ROOT):
    """Return the uppercased GitHub PR state (MERGED/CLOSED/OPEN) or None if unknown."""
    res = _run(["gh", "pr", "view", str(pr), "--json", "state", "--jq", ".state"], cwd=cwd)
    if res.returncode != 0:
        return None
    state = res.stdout.strip().upper()
    return state or None


def destroy_preview(slug, profile=None, cwd=ROOT):
    """Tear down one preview via scripts/preview.sh. Returns (ok, CompletedProcess)."""
    scope = ["--pr", slug] if slug.isdigit() else ["--slug", slug]
    cmd = [str(PREVIEW_SH), "destroy", *scope, "--yes", *_profile_args(profile)]
    res = _run(cmd, cwd=cwd)
    return res.returncode == 0, res


def remove_worktree(path, cwd=ROOT):
    res = _run(["git", "worktree", "remove", str(path)], cwd=cwd)
    return res.returncode == 0, res


def delete_branch(branch, cwd=ROOT):
    res = _run(["git", "branch", "-D", str(branch)], cwd=cwd)
    return res.returncode == 0, res


# --------------------------------------------------------------------------- #
# Pure planning helpers
# --------------------------------------------------------------------------- #
def is_sweepable_name(name):
    """A name is sweepable only if it is a gor-pr- preview and not a fixed app."""
    return isinstance(name, str) and name.startswith(PREFIX) and name not in FIXED_APP_NAMES


# Trim over-long fractional seconds (Databricks timestamps can carry nanoseconds)
# down to the 6 digits datetime.fromisoformat accepts.
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


def _parse_timestamp(value):
    """Parse an RFC3339/ISO-8601 timestamp into a tz-aware UTC datetime, else None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _FRACTION_RE.sub(r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def resolve_age_days(candidate, app_times, now):
    """Age of the preview in days, or None when it can't be determined.

    Prefers the live Databricks app create/update time; falls back to the registry
    entry's created_at. An unknown age must never authorize a TTL reap.
    """
    created = app_times.get(candidate.app_name)
    if created is None:
        created = _parse_timestamp(candidate.registry_created_at)
    if created is None:
        return None
    return (now - created).total_seconds() / 86400.0


def build_candidates(app_names, registry, scope_slug=None):
    """Merge live preview apps with registry entries into one candidate per slug."""
    candidates = {}
    for name in app_names:
        if not name.startswith(PREFIX):
            continue
        slug = name[len(PREFIX):]
        candidates[slug] = Candidate(
            slug=slug,
            app_name=name,
            app_live=True,
            pr=slug if slug.isdigit() else None,
        )
    for key, entry in registry.entries():
        # For a keyed-dict registry the key is the canonical slug; a list entry has
        # an int index key (ignored) and carries its slug in the entry itself.
        slug = _slug_from_key(key) or _entry_slug(entry)
        if not slug:
            continue
        # The app name is ALWAYS derived from the slug — never taken from the
        # registry — so the denylist check inspects the exact teardown target.
        canonical = f"{PREFIX}{slug}"
        cand = candidates.get(slug)
        if cand is None:
            cand = Candidate(slug=slug, app_name=canonical, app_live=False)
            candidates[slug] = cand
        cand.in_registry = True
        cand.reg_key = key

        # Cross-check any registry-declared app name against the canonical target:
        # an inconsistency means the registry is pointing teardown at a different
        # app than the denylist would vet, so refuse the candidate entirely.
        declared = _entry_declared_app_name(entry)
        if declared and declared != canonical:
            cand.disqualified = (f"registry app_name {declared!r} is inconsistent with slug "
                                 f"{slug!r} (teardown target is {canonical!r})")

        # Resolve the authoritative PR for THIS slug. A numeric slug is its own PR;
        # a registry PR is accepted only when it agrees. A disagreement is a hard
        # conflict (never trust the registry over the slug); a malformed registry PR
        # is ignored when a numeric slug can stand in, else it disqualifies.
        slug_pr = slug if slug.isdigit() else None
        raw_pr = _entry_raw_pr(entry)
        reg_pr = _valid_pr(raw_pr)
        if slug_pr:
            if reg_pr and reg_pr != slug_pr:
                cand.disqualified = cand.disqualified or (
                    f"registry PR #{reg_pr} conflicts with numeric slug {slug} (authoritative PR #{slug_pr})")
            cand.pr = slug_pr
        elif reg_pr:
            cand.pr = reg_pr
        elif raw_pr is not None:
            cand.disqualified = cand.disqualified or (
                f"registry PR value {raw_pr!r} is not a positive integer")
            cand.pr = None
        else:
            cand.pr = None

        cand.worktree = entry.get("worktree") or entry.get("worktree_path")
        cand.branch = entry.get("branch")
        cand.registry_created_at = entry.get("created_at") or entry.get("created")
    result = list(candidates.values())
    if scope_slug is not None:
        result = [c for c in result if c.slug == scope_slug]
    return result


def decide(candidate, pr_state, max_age_days=None, age_days=None):
    """Return (action, reason) where action is 'reap', 'skip', or 'fail'.

    Reasons are labelled so TTL reaps are distinguishable from PR-state reaps:
    ``pr-merged`` / ``pr-closed`` for the normal rule, ``ttl ...`` for an over-age
    open-PR preview reaped by the --max-age-days cost guard.
    """
    if candidate.disqualified:
        return "skip", candidate.disqualified
    if not is_sweepable_name(candidate.app_name):
        return "skip", "protected / non-ephemeral app name (never a gor-pr- preview to reap)"
    if candidate.pr is None:
        return "skip", "no PR number resolvable from slug or registry"
    if pr_state is None:
        return "fail", "could not determine PR state (gh query failed)"
    if pr_state in REAPABLE_PR_STATES:
        return "reap", f"pr-{pr_state.lower()}"
    # The PR is not merged/closed (OPEN, or an unexpected state). Absent a TTL it
    # is always kept; with a TTL it is reaped only when provably over-age.
    if max_age_days is None:
        if pr_state == "OPEN":
            return "skip", "PR still OPEN"
        return "skip", f"unexpected PR state {pr_state!r}"
    if age_days is None:
        return "skip", f"PR {pr_state}; app age indeterminate — no TTL reap"
    if age_days > max_age_days:
        return "reap", f"ttl age {age_days:.1f}d > {max_age_days:g}d (PR {pr_state})"
    return "skip", f"PR {pr_state}; age {age_days:.1f}d <= {max_age_days:g}d (under TTL)"


def plan_actions(candidate):
    """Human-readable list of the concrete deletions reaping this candidate implies."""
    actions = [("destroy app", candidate.app_name)]
    if candidate.in_registry and candidate.worktree:
        actions.append(("remove worktree", candidate.worktree))
    if candidate.in_registry and candidate.branch:
        actions.append(("delete branch", candidate.branch))
    return actions


# --------------------------------------------------------------------------- #
# Reaping
# --------------------------------------------------------------------------- #
def reap(candidate, profile, cwd=ROOT):
    """Perform the deletions for a reapable candidate. Returns (ok, list_of_errors)."""
    errors = []
    # Last-chance guard: re-derive the exact teardown target from the slug and
    # re-validate it (prefix + denylist) immediately before any destruction, so a
    # fixed app name can never be torn down even if upstream logic regressed.
    target = f"{PREFIX}{candidate.slug}"
    if not is_sweepable_name(target):
        return False, [f"refusing to destroy non-sweepable app name {target!r}"]
    ok, res = destroy_preview(candidate.slug, profile, cwd=cwd)
    if not ok:
        errors.append(f"bundle destroy failed: {res.stderr.strip() or res.stdout.strip()}")
        return False, errors  # leave worktree/branch/registry intact so a rerun retries
    if candidate.in_registry and candidate.worktree:
        wok, wres = remove_worktree(candidate.worktree, cwd=cwd)
        if not wok:
            errors.append(f"worktree remove failed: {wres.stderr.strip() or wres.stdout.strip()}")
            return False, errors
    if candidate.in_registry and candidate.branch:
        bok, bres = delete_branch(candidate.branch, cwd=cwd)
        if not bok:
            errors.append(f"branch delete failed: {bres.stderr.strip() or bres.stdout.strip()}")
            return False, errors
    return True, errors


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _resolve_scope_slug(parser, args):
    if args.pr is None and args.slug is None:
        return None
    try:
        return preview.derive_slug(pr=args.pr, slug=args.slug)
    except ValueError as exc:
        parser.error(str(exc))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="scripts/sweep_previews.py",
        description="Backstop reaper for stale gor-pr-<slug> preview apps (PR merged or closed).",
        epilog="DRY-RUN by default: prints what it would delete and changes nothing. Pass --apply "
               "to delete. Only ever touches apps named gor-pr-* whose PR is MERGED/CLOSED (or, with "
               "--max-age-days, is older than N days even if its PR is OPEN); the fixed dev/stg/prod "
               "apps are never swept. A worktree/branch is removed only when recorded for that slug in "
               ".polly/registry.json. App teardown reuses scripts/preview.sh.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="Actually delete reapable previews (default is a no-op dry run).")
    parser.add_argument("--max-age-days", type=float, default=None, metavar="N",
                        help="Cost guard: also reap a preview whose app is older than N days, even if "
                             "its PR is still OPEN. Off by default. Indeterminate age is never reaped.")
    parser.add_argument("--profile", help="Databricks CLI profile; passed through to preview.sh and apps list.")
    parser.add_argument("--pr", help="Scope to a single PR number.")
    parser.add_argument("--slug", help="Scope to a single preview slug.")
    args = parser.parse_args(argv)
    if args.pr is not None and args.slug is not None:
        parser.error("Pass at most one of --pr / --slug.")
    if args.profile is not None and not args.profile.strip():
        parser.error("--profile must not be empty; omit it to use default CLI auth.")
    if args.max_age_days is not None and args.max_age_days <= 0:
        parser.error("--max-age-days must be a positive number of days.")

    scope_slug = _resolve_scope_slug(parser, args)
    registry = Registry.load(ROOT)

    # TTL cost-guard inputs (only consulted when --max-age-days is set): a best-effort
    # map of live app -> creation time, and a single `now` so every age is measured
    # against the same instant.
    app_times = app_create_times(args.profile) if args.max_age_days is not None else {}
    now = datetime.now(timezone.utc)

    reaped, skipped, failed = [], [], []
    reaped_slugs = set()

    # A failed live enumeration must NOT abort the run: we still reap any
    # registry-tracked previews that don't depend on the live list, record the
    # enumeration failure, and always print the summary below. Suppressing the
    # summary here would make a broken CLI look like "nothing to reap".
    enumeration_ok = True
    try:
        app_names = list_preview_apps(args.profile)
    except (RuntimeError, ValueError, OSError) as exc:
        enumeration_ok = False
        app_names = []
        failed.append((None, f"live enumeration failed: {exc}"))
        print(f"  FAIL   live app enumeration — {exc}", flush=True)

    candidates = build_candidates(app_names, registry, scope_slug=scope_slug)
    mode = "APPLY" if args.apply else "DRY-RUN"
    enum_note = "" if enumeration_ok else " — LIVE ENUMERATION INCOMPLETE, registry-only"
    print(f"sweep_previews [{mode}] — {len(candidates)} candidate preview(s) "
          f"({len(app_names)} live gor-pr- app(s){enum_note})", flush=True)
    for cand in sorted(candidates, key=lambda c: c.slug):
        # Each candidate is isolated: any unexpected error is recorded as a failure
        # and the loop moves on, so one bad candidate never aborts the sweep or
        # suppresses the final summary.
        try:
            # Only query GitHub for a candidate that is otherwise safe to act on.
            if not cand.disqualified and is_sweepable_name(cand.app_name) and cand.pr is not None:
                state = get_pr_state(cand.pr)
            else:
                state = None
            age_days = resolve_age_days(cand, app_times, now) if args.max_age_days is not None else None
            action, reason = decide(cand, state, max_age_days=args.max_age_days, age_days=age_days)
            if action == "skip":
                skipped.append((cand, reason))
                print(f"  SKIP   {cand.app_name} — {reason}", flush=True)
                continue
            if action == "fail":
                failed.append((cand, reason))
                print(f"  FAIL   {cand.app_name} — {reason}", flush=True)
                continue
            plan = plan_actions(cand)
            detail = "; ".join(f"{what}: {target}" for what, target in plan)
            if not args.apply:
                print(f"  WOULD REAP {cand.app_name} ({reason}) — {detail}", flush=True)
                reaped.append((cand, reason))
                continue
            print(f"  REAP   {cand.app_name} ({reason}) — {detail}", flush=True)
            ok, errors = reap(cand, args.profile)
            if ok:
                reaped.append((cand, reason))
                if cand.in_registry:
                    reaped_slugs.add(cand.slug)
            else:
                failed.append((cand, "; ".join(errors)))
                for err in errors:
                    print(f"         ! {err}", flush=True)
        except Exception as exc:  # noqa: BLE001 — isolate failures so the sweep continues
            failed.append((cand, f"unexpected error: {exc}"))
            print(f"  FAIL   {cand.app_name} — unexpected error: {exc}", flush=True)

    if args.apply and reaped_slugs:
        try:
            if registry.remove_slugs(reaped_slugs):
                registry.save()
                print(f"  registry: dropped {len(reaped_slugs)} entr(y/ies)", flush=True)
        except OSError as exc:
            failed.append((None, f"registry save failed: {exc}"))
            print(f"  FAIL   registry save — {exc}", flush=True)

    verb = "reaped" if args.apply else "would reap"
    ttl_reaps = sum(1 for _, reason in reaped if reason.startswith("ttl"))
    ttl_note = f" ({ttl_reaps} via ttl/age)" if ttl_reaps else ""
    enum_summary = "" if enumeration_ok else " (live enumeration incomplete — results may be partial)"
    print(f"\nsummary: {len(reaped)} {verb}{ttl_note}, {len(skipped)} skipped, {len(failed)} failed{enum_summary}",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
