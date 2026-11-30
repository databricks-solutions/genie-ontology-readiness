"""Offline tests for the stale-preview backstop reaper (scripts/sweep_previews.py).

No network and no workspace: every databricks/gh/git/preview.sh call is mocked.
These pin the safety contract — only gor-pr- apps, only merged/closed PRs, dry-run
by default, and worktrees/branches removed only when the registry claims them.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sweep_previews as sweep  # noqa: E402


def _cp(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


# --------------------------------------------------------------------------- #
# list_preview_apps: prefix filtering
# --------------------------------------------------------------------------- #
def test_list_preview_apps_keeps_only_prefix(monkeypatch):
    payload = [
        {"name": "gor-pr-159"},
        {"name": "gor-pr-feature"},
        {"name": "genie-ontology-readiness"},       # prod — dropped
        {"name": "genie-ontology-readiness-dev"},    # dev — dropped
        {"name": "some-other-app"},                  # unrelated — dropped
        {"no_name": True},
    ]
    monkeypatch.setattr(sweep, "_run", lambda cmd, cwd=sweep.ROOT: _cp(stdout=json.dumps(payload)))
    assert sweep.list_preview_apps() == ["gor-pr-159", "gor-pr-feature"]


def test_list_preview_apps_accepts_object_shape(monkeypatch):
    payload = {"apps": [{"name": "gor-pr-1"}, {"name": "other"}]}
    monkeypatch.setattr(sweep, "_run", lambda cmd, cwd=sweep.ROOT: _cp(stdout=json.dumps(payload)))
    assert sweep.list_preview_apps() == ["gor-pr-1"]


def test_list_preview_apps_raises_on_cli_failure(monkeypatch):
    monkeypatch.setattr(sweep, "_run", lambda cmd, cwd=sweep.ROOT: _cp(returncode=1, stderr="nope"))
    with pytest.raises(RuntimeError):
        sweep.list_preview_apps()


# --------------------------------------------------------------------------- #
# Name safety
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name, sweepable", [
    ("gor-pr-159", True),
    ("gor-pr-feature", True),
    ("genie-ontology-readiness", False),       # prod
    ("genie-ontology-readiness-dev", False),   # dev
    ("genie-ontology-readiness-stg", False),   # stg
    ("gor-no-target-selected", False),         # placeholder
    ("some-other-app", False),
    (None, False),
])
def test_is_sweepable_name(name, sweepable):
    assert sweep.is_sweepable_name(name) is sweepable


def test_fixed_name_sharing_prefix_is_never_sweepable(monkeypatch):
    # Even if a fixed app name somehow shared the gor-pr- prefix, the denylist wins.
    monkeypatch.setattr(sweep, "FIXED_APP_NAMES", frozenset({"gor-pr-999"}))
    assert sweep.is_sweepable_name("gor-pr-999") is False
    assert sweep.is_sweepable_name("gor-pr-159") is True


# --------------------------------------------------------------------------- #
# Candidate building
# --------------------------------------------------------------------------- #
def _empty_registry():
    return sweep.Registry(Path("/nonexistent/registry.json"), None, False)


def test_build_candidates_prefix_and_pr_from_numeric_slug():
    cands = sweep.build_candidates(["gor-pr-159", "gor-pr-feat"], _empty_registry())
    by_slug = {c.slug: c for c in cands}
    assert set(by_slug) == {"159", "feat"}
    assert by_slug["159"].pr == "159" and by_slug["159"].app_live is True
    assert by_slug["feat"].pr is None  # non-numeric slug needs a registry PR number


def test_build_candidates_merges_registry_metadata():
    reg = sweep.Registry(Path("x"), [
        {"slug": "feat", "pr": 42, "worktree": "/wt/feat", "branch": "feat/x"},
    ], True)
    cands = sweep.build_candidates(["gor-pr-feat"], reg)
    cand = cands[0]
    assert cand.pr == "42" and cand.in_registry is True
    assert cand.worktree == "/wt/feat" and cand.branch == "feat/x" and cand.app_live is True


def test_build_candidates_includes_registry_only_entry():
    reg = sweep.Registry(Path("x"), [{"app_name": "gor-pr-77", "pr": 77}], True)
    cands = sweep.build_candidates([], reg)  # app already gone
    assert len(cands) == 1 and cands[0].slug == "77" and cands[0].app_live is False


def test_build_candidates_scope_filter():
    cands = sweep.build_candidates(["gor-pr-159", "gor-pr-160"], _empty_registry(), scope_slug="160")
    assert [c.slug for c in cands] == ["160"]


# --------------------------------------------------------------------------- #
# decide()
# --------------------------------------------------------------------------- #
def _cand(**kw):
    kw.setdefault("slug", "159")
    kw.setdefault("app_name", f"gor-pr-{kw['slug']}")
    kw.setdefault("pr", kw["slug"] if str(kw["slug"]).isdigit() else None)
    return sweep.Candidate(**kw)


@pytest.mark.parametrize("state, action", [
    ("MERGED", "reap"),
    ("CLOSED", "reap"),
    ("OPEN", "skip"),
    ("DRAFT", "skip"),   # unexpected state is not reaped
])
def test_decide_by_pr_state(state, action):
    assert sweep.decide(_cand(), state)[0] == action


def test_decide_unknown_state_is_failure():
    assert sweep.decide(_cand(), None)[0] == "fail"


def test_decide_no_pr_is_skipped():
    assert sweep.decide(_cand(slug="feat"), "MERGED")[0] == "skip"


def test_decide_protected_name_is_skipped():
    cand = _cand(slug="159", app_name="genie-ontology-readiness", pr="159")
    assert sweep.decide(cand, "MERGED")[0] == "skip"


# --------------------------------------------------------------------------- #
# Registry shapes
# --------------------------------------------------------------------------- #
def test_registry_absent(tmp_path):
    reg = sweep.Registry.load(tmp_path)
    assert reg.present is False and reg.entries() == []


def test_registry_corrupt_degrades_to_absent(tmp_path):
    (tmp_path / ".polly").mkdir()
    (tmp_path / ".polly" / "registry.json").write_text("{ not json")
    reg = sweep.Registry.load(tmp_path)
    assert reg.present is False and reg.entries() == []


def test_registry_list_shape_remove(tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    path.write_text(json.dumps([
        {"slug": "159", "worktree": "/wt/159", "branch": "pr-159"},
        {"slug": "160", "worktree": "/wt/160"},
    ]))
    reg = sweep.Registry.load(tmp_path)
    assert len(reg.entries()) == 2
    assert reg.remove_slugs({"159"}) is True
    reg.save()
    remaining = json.loads(path.read_text())
    assert [e["slug"] for e in remaining] == ["160"]


def test_registry_keyed_dict_shape_remove(tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    path.write_text(json.dumps({
        "159": {"worktree": "/wt/159", "branch": "pr-159"},
        "feat": {"pr": 42, "worktree": "/wt/feat"},
    }))
    reg = sweep.Registry.load(tmp_path)
    assert len(reg.entries()) == 2
    # slug for the "159" entry falls back to its dict key
    cands = sweep.build_candidates(["gor-pr-159", "gor-pr-feat"], reg)
    assert {c.slug for c in cands} == {"159", "feat"}
    assert reg.remove_slugs({"159"}) is True
    reg.save()
    assert set(json.loads(path.read_text())) == {"feat"}


# --------------------------------------------------------------------------- #
# plan_actions / reap: worktree + branch only when registry-tracked
# --------------------------------------------------------------------------- #
def _wire_reap(monkeypatch, destroy_ok=True, wt_ok=True, br_ok=True):
    calls = {"destroy": [], "worktree": [], "branch": []}

    def destroy(slug, profile=None, cwd=sweep.ROOT):
        calls["destroy"].append(slug)
        return destroy_ok, _cp(0 if destroy_ok else 1, stderr="boom")

    def wt(path, cwd=sweep.ROOT):
        calls["worktree"].append(path)
        return wt_ok, _cp(0 if wt_ok else 1, stderr="wt-boom")

    def br(branch, cwd=sweep.ROOT):
        calls["branch"].append(branch)
        return br_ok, _cp(0 if br_ok else 1, stderr="br-boom")

    monkeypatch.setattr(sweep, "destroy_preview", destroy)
    monkeypatch.setattr(sweep, "remove_worktree", wt)
    monkeypatch.setattr(sweep, "delete_branch", br)
    return calls


def test_reap_not_in_registry_only_destroys(monkeypatch):
    calls = _wire_reap(monkeypatch)
    cand = _cand(slug="159", in_registry=False, worktree="/wt/159", branch="pr-159")
    ok, errors = sweep.reap(cand, profile=None)
    assert ok and not errors
    assert calls["destroy"] == ["159"]
    assert calls["worktree"] == [] and calls["branch"] == []  # never touch untracked paths


def test_reap_registry_tracked_removes_worktree_and_branch(monkeypatch):
    calls = _wire_reap(monkeypatch)
    cand = _cand(slug="feat", app_name="gor-pr-feat", pr="42",
                 in_registry=True, worktree="/wt/feat", branch="feat/x")
    ok, errors = sweep.reap(cand, profile=None)
    assert ok and not errors
    assert calls["destroy"] == ["feat"]
    assert calls["worktree"] == ["/wt/feat"] and calls["branch"] == ["feat/x"]


def test_reap_registry_entry_without_worktree_skips_git(monkeypatch):
    calls = _wire_reap(monkeypatch)
    cand = _cand(slug="159", in_registry=True, worktree=None, branch=None)
    ok, _ = sweep.reap(cand, profile=None)
    assert ok and calls["worktree"] == [] and calls["branch"] == []


def test_reap_destroy_failure_short_circuits(monkeypatch):
    calls = _wire_reap(monkeypatch, destroy_ok=False)
    cand = _cand(slug="feat", app_name="gor-pr-feat", pr="42",
                 in_registry=True, worktree="/wt/feat", branch="feat/x")
    ok, errors = sweep.reap(cand, profile=None)
    assert ok is False and errors
    assert calls["worktree"] == [] and calls["branch"] == []  # don't touch git if app teardown failed


# --------------------------------------------------------------------------- #
# main() end-to-end (mocked seams)
# --------------------------------------------------------------------------- #
def _wire_main(monkeypatch, apps, states, registry=None, destroy_ok=True):
    calls = {"state": [], "destroy": [], "worktree": [], "branch": []}
    monkeypatch.setattr(sweep, "list_preview_apps", lambda profile=None: list(apps))

    def state(pr, cwd=sweep.ROOT):
        calls["state"].append(str(pr))
        return states.get(str(pr))

    def destroy(slug, profile=None, cwd=sweep.ROOT):
        calls["destroy"].append(slug)
        return destroy_ok, _cp(0 if destroy_ok else 1, stderr="boom")

    def wt(path, cwd=sweep.ROOT):
        calls["worktree"].append(path)
        return True, _cp()

    def br(branch, cwd=sweep.ROOT):
        calls["branch"].append(branch)
        return True, _cp()

    monkeypatch.setattr(sweep, "get_pr_state", state)
    monkeypatch.setattr(sweep, "destroy_preview", destroy)
    monkeypatch.setattr(sweep, "remove_worktree", wt)
    monkeypatch.setattr(sweep, "delete_branch", br)
    reg = registry if registry is not None else _empty_registry()
    monkeypatch.setattr(sweep.Registry, "load", classmethod(lambda cls, root: reg))
    return calls


def test_main_dry_run_performs_no_deletions(monkeypatch, capsys):
    calls = _wire_main(monkeypatch, ["gor-pr-159"], {"159": "MERGED"})
    rc = sweep.main([])  # no --apply
    out = capsys.readouterr().out
    assert rc == 0
    assert calls["destroy"] == [] and calls["worktree"] == [] and calls["branch"] == []
    assert "WOULD REAP gor-pr-159" in out


def test_main_apply_triggers_destroy_for_merged(monkeypatch, capsys):
    calls = _wire_main(monkeypatch, ["gor-pr-159"], {"159": "MERGED"})
    rc = sweep.main(["--apply"])
    assert rc == 0 and calls["destroy"] == ["159"]
    assert "REAP   gor-pr-159" in capsys.readouterr().out


def test_main_apply_reaps_closed(monkeypatch):
    calls = _wire_main(monkeypatch, ["gor-pr-200"], {"200": "CLOSED"})
    assert sweep.main(["--apply"]) == 0
    assert calls["destroy"] == ["200"]


def test_main_open_pr_is_skipped_even_with_apply(monkeypatch, capsys):
    calls = _wire_main(monkeypatch, ["gor-pr-159"], {"159": "OPEN"})
    rc = sweep.main(["--apply"])
    assert rc == 0 and calls["destroy"] == []
    assert "SKIP   gor-pr-159 — PR still OPEN" in capsys.readouterr().out


def test_main_unknown_state_fails_nonzero_but_continues(monkeypatch):
    # First PR state unknown (gh failed) -> failure; second is merged -> still reaped.
    calls = _wire_main(monkeypatch, ["gor-pr-159", "gor-pr-160"],
                       {"159": None, "160": "MERGED"})
    rc = sweep.main(["--apply"])
    assert rc == 1                      # a failure makes the overall run non-zero
    assert calls["destroy"] == ["160"]  # but the healthy candidate is still reaped


def test_main_never_touches_protected_app(monkeypatch, capsys):
    # Simulate a fixed app name that somehow carries the prefix; it must be skipped
    # and its PR state must never even be queried.
    monkeypatch.setattr(sweep, "FIXED_APP_NAMES", frozenset({"gor-pr-999"}))
    calls = _wire_main(monkeypatch, ["gor-pr-999", "gor-pr-159"],
                       {"999": "MERGED", "159": "MERGED"})
    rc = sweep.main(["--apply"])
    assert rc == 0
    assert "999" not in calls["state"]   # never queried
    assert calls["destroy"] == ["159"]   # only the genuine preview reaped


def test_main_absent_registry_is_fine(monkeypatch):
    calls = _wire_main(monkeypatch, ["gor-pr-159"], {"159": "MERGED"})
    assert sweep.main(["--apply"]) == 0 and calls["destroy"] == ["159"]


def test_main_apply_removes_registry_tracked_and_updates_file(monkeypatch, tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    path.write_text(json.dumps([
        {"slug": "feat", "pr": 42, "worktree": "/wt/feat", "branch": "feat/x"},
    ]))
    reg = sweep.Registry.load(tmp_path)
    calls = _wire_main(monkeypatch, ["gor-pr-feat"], {"42": "MERGED"}, registry=reg)
    rc = sweep.main(["--apply"])
    assert rc == 0
    assert calls["destroy"] == ["feat"]
    assert calls["worktree"] == ["/wt/feat"] and calls["branch"] == ["feat/x"]
    assert json.loads(path.read_text()) == []  # entry dropped after a clean reap


def test_main_scope_to_single_pr(monkeypatch):
    calls = _wire_main(monkeypatch, ["gor-pr-159", "gor-pr-160"],
                       {"159": "MERGED", "160": "MERGED"})
    assert sweep.main(["--pr", "159", "--apply"]) == 0
    assert calls["destroy"] == ["159"]  # the other preview is out of scope


def test_main_rejects_both_pr_and_slug(monkeypatch):
    _wire_main(monkeypatch, [], {})
    with pytest.raises(SystemExit) as exc:
        sweep.main(["--pr", "1", "--slug", "x"])
    assert exc.value.code != 0


def test_main_rejects_empty_profile(monkeypatch):
    _wire_main(monkeypatch, [], {})
    with pytest.raises(SystemExit) as exc:
        sweep.main(["--profile", "  "])
    assert exc.value.code != 0


# --------------------------------------------------------------------------- #
# Blocking #1: registry PR must never override a numeric slug's authoritative PR
# --------------------------------------------------------------------------- #
def test_valid_pr_accepts_positive_ints_only():
    assert sweep._valid_pr(42) == "42"
    assert sweep._valid_pr("042") == "42"
    assert sweep._valid_pr(" 7 ") == "7"
    for bad in (None, "abc", "1.0", 0, -3, "", True, False, "12x"):
        assert sweep._valid_pr(bad) is None


def test_build_candidates_numeric_slug_vs_registry_pr_conflict_is_disqualified():
    reg = sweep.Registry(Path("x"), {"159": {"pr": 42}}, True)
    cand = sweep.build_candidates(["gor-pr-159"], reg)[0]
    assert cand.pr == "159"                 # the slug stays authoritative
    assert cand.disqualified and "conflicts" in cand.disqualified
    assert sweep.decide(cand, "MERGED")[0] == "skip"   # merged PR #42 cannot authorize reaping slug 159


def test_main_conflicting_registry_pr_skips_without_querying_or_destroying(monkeypatch, capsys):
    reg = sweep.Registry(Path("x"), {"159": {"pr": 42}}, True)
    calls = _wire_main(monkeypatch, ["gor-pr-159"], {"159": "MERGED", "42": "MERGED"}, registry=reg)
    rc = sweep.main(["--apply"])
    assert rc == 0
    assert calls["destroy"] == []            # nothing torn down
    assert calls["state"] == []              # a disqualified candidate is never even queried
    assert "conflicts" in capsys.readouterr().out


def test_build_candidates_malformed_pr_disqualifies_non_numeric_slug():
    reg = sweep.Registry(Path("x"), [{"slug": "feat", "pr": "abc"}], True)
    cand = sweep.build_candidates(["gor-pr-feat"], reg)[0]
    assert cand.pr is None and cand.disqualified and "positive integer" in cand.disqualified


@pytest.mark.parametrize("bad_pr", ["abc", 0, -1, "1.5"])
def test_build_candidates_malformed_pr_ignored_when_numeric_slug_stands_in(bad_pr):
    reg = sweep.Registry(Path("x"), [{"slug": "159", "pr": bad_pr}], True)
    cand = sweep.build_candidates(["gor-pr-159"], reg)[0]
    assert cand.pr == "159" and cand.disqualified is None   # slug is its own authoritative PR


# --------------------------------------------------------------------------- #
# Blocking #2: the denylist-checked name is exactly the teardown target
# --------------------------------------------------------------------------- #
def test_build_candidates_inconsistent_registry_app_name_is_disqualified():
    # registry claims app_name gor-pr-42 for slug 999 — teardown would destroy
    # gor-pr-999, so the mismatch must disqualify the candidate.
    reg = sweep.Registry(Path("x"), [{"slug": "999", "app_name": "gor-pr-42"}], True)
    cand = sweep.build_candidates([], reg)[0]
    assert cand.slug == "999" and cand.app_name == "gor-pr-999"   # name derived from slug, not registry
    assert cand.disqualified and "inconsistent" in cand.disqualified
    assert sweep.decide(cand, "MERGED")[0] == "skip"


def test_main_inconsistent_app_name_never_destroys_wrong_app(monkeypatch, capsys):
    reg = sweep.Registry(Path("x"), [{"slug": "999", "app_name": "gor-pr-42", "pr": 999}], True)
    calls = _wire_main(monkeypatch, [], {"999": "MERGED", "42": "MERGED"}, registry=reg)
    rc = sweep.main(["--apply"])
    assert rc == 0
    assert calls["destroy"] == []            # neither gor-pr-999 nor gor-pr-42 is torn down
    assert "inconsistent" in capsys.readouterr().out


def test_reap_revalidates_target_against_denylist(monkeypatch):
    # Even if a protected name reached reap(), the last-chance guard refuses it and
    # never calls destroy.
    calls = _wire_reap(monkeypatch)
    monkeypatch.setattr(sweep, "FIXED_APP_NAMES", frozenset({"gor-pr-42"}))
    cand = _cand(slug="42", app_name="gor-pr-42", pr="42")
    ok, errors = sweep.reap(cand, profile=None)
    assert ok is False and any("refusing" in e for e in errors)
    assert calls["destroy"] == []


# --------------------------------------------------------------------------- #
# Blocking #3: subprocess / save exceptions become per-item failures, not aborts
# --------------------------------------------------------------------------- #
def test_main_subprocess_exception_is_recorded_and_sweep_continues(monkeypatch, capsys):
    calls = _wire_main(monkeypatch, ["gor-pr-159", "gor-pr-160"], {"160": "MERGED"})

    def exploding_state(pr, cwd=sweep.ROOT):
        if str(pr) == "159":
            raise FileNotFoundError("gh: command not found")
        calls["state"].append(str(pr))
        return "MERGED"

    monkeypatch.setattr(sweep, "get_pr_state", exploding_state)
    rc = sweep.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 1                           # a failure forces non-zero exit
    assert calls["destroy"] == ["160"]       # the healthy candidate still reaped
    assert "unexpected error" in out and "summary:" in out   # summary always prints


def test_main_destroy_exception_is_recorded_and_sweep_continues(monkeypatch, capsys):
    calls = _wire_main(monkeypatch, ["gor-pr-159", "gor-pr-160"],
                       {"159": "MERGED", "160": "MERGED"})
    real_destroy = calls  # closure marker

    def exploding_destroy(slug, profile=None, cwd=sweep.ROOT):
        real_destroy["destroy"].append(slug)
        if slug == "159":
            raise OSError("preview.sh not executable")
        return True, _cp()

    monkeypatch.setattr(sweep, "destroy_preview", exploding_destroy)
    rc = sweep.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 1
    assert calls["destroy"] == ["159", "160"]   # it still attempted the second candidate
    assert "unexpected error" in out and "summary:" in out


def test_main_registry_save_failure_is_recorded(monkeypatch, capsys, tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    path.write_text(json.dumps([{"slug": "feat", "pr": 42, "worktree": "/wt/feat"}]))
    reg = sweep.Registry.load(tmp_path)

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(reg, "save", boom)
    _wire_main(monkeypatch, ["gor-pr-feat"], {"42": "MERGED"}, registry=reg)
    rc = sweep.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "registry save" in out and "summary:" in out


# --------------------------------------------------------------------------- #
# Dry-run must never save the registry or make a destructive call
# --------------------------------------------------------------------------- #
def test_main_dry_run_with_registry_tracked_touches_nothing(monkeypatch, capsys, tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    original = json.dumps([{"slug": "feat", "pr": 42, "worktree": "/wt/feat", "branch": "feat/x"}])
    path.write_text(original)
    reg = sweep.Registry.load(tmp_path)
    saved = {"called": False}
    monkeypatch.setattr(reg, "save", lambda: saved.__setitem__("called", True))
    calls = _wire_main(monkeypatch, ["gor-pr-feat"], {"42": "MERGED"}, registry=reg)
    rc = sweep.main([])  # dry-run
    out = capsys.readouterr().out
    assert rc == 0
    assert calls["destroy"] == [] and calls["worktree"] == [] and calls["branch"] == []
    assert saved["called"] is False                   # registry never saved
    assert json.loads(path.read_text()) == json.loads(original)   # file untouched
    assert "WOULD REAP gor-pr-feat" in out


# --------------------------------------------------------------------------- #
# Blocking #3 (remaining): a failed live enumeration must not bypass the summary
# --------------------------------------------------------------------------- #
def test_run_converts_missing_command_to_failed_result():
    # A missing/non-executable command raises OSError inside subprocess.run; _run
    # must turn that into a non-zero CompletedProcess rather than propagate.
    res = sweep._run(["definitely-not-a-real-binary-xyz-123", "--help"])
    assert isinstance(res, subprocess.CompletedProcess)
    assert res.returncode != 0 and res.stdout == ""
    assert "definitely-not-a-real-binary-xyz-123" in res.stderr


def test_main_enumeration_failure_still_sweeps_registry_and_prints_summary(monkeypatch, capsys, tmp_path):
    (tmp_path / ".polly").mkdir()
    path = tmp_path / ".polly" / "registry.json"
    path.write_text(json.dumps([{"slug": "feat", "pr": 42, "worktree": "/wt/feat", "branch": "feat/x"}]))
    reg = sweep.Registry.load(tmp_path)
    calls = _wire_main(monkeypatch, [], {"42": "MERGED"}, registry=reg)

    def boom(profile=None):
        raise RuntimeError("databricks: command not found")

    monkeypatch.setattr(sweep, "list_preview_apps", boom)
    rc = sweep.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 1                                    # non-zero despite no per-candidate failure
    assert "live app enumeration" in out              # the enumeration failure is reported
    assert "LIVE ENUMERATION INCOMPLETE" in out       # header flags the partial list
    assert "live enumeration incomplete" in out       # summary flags it too
    assert "summary:" in out                          # the summary always prints
    assert calls["destroy"] == ["feat"]               # registry-only candidate still considered + reaped
    assert json.loads(path.read_text()) == []         # and its entry dropped after a clean reap
