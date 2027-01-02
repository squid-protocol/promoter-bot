"""2027-01-02: PRs that no host would fix (gitgalaxy #12871, #12895, #12899, #12811). In its own file so that branches adding
tests do not all append to test_churn.py and conflict with each other."""

from __future__ import annotations

import argparse
import datetime as dt

import pytest
from test_churn import _focus, _git, _repo_with_conflict, _run, churn, put  # noqa: F401  (churn: the fixture)


def _ago(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_another_worker_on_the_same_issue_does_not_hold_a_prs_fix(churn):
    _run(churn, "11127-1", issue=11127, task="next slice", branch="churn/11127-b")
    live = [{"run_id": "11127-1", "issue": 11127, "task": "next slice"}]
    assert churn.pr_in_hand("9", {"branch": "churn/11127-b"}, live)
    assert not churn.pr_in_hand("8", {"branch": "churn/11127-perl-imports"}, live)
    assert churn.pr_in_hand("8", {"branch": "x"}, [{"task": "Fix PR #8 (x)"}])  # named in the task
    assert churn.pr_in_hand("8", {"branch": "churn/11127-a"}, [{"issue": 11127}])  # no branch on record: as before


def test_a_pr_fix_off_the_focus_runs_once_it_has_waited(churn, monkeypatch):
    st = {"focus": _focus(churn, monkeypatch)}
    fix = {"issue": 11127, "pr": 12871, "auto": "pr-fix", "queued": _ago(churn.STRANDED_FIX_H - 1)}
    assert not churn.in_focus(st, fix)
    fix["queued"] = _ago(churn.STRANDED_FIX_H + 1)
    assert churn.in_focus(st, fix)
    assert not churn.in_focus(st, {**fix, "auto": None}) and not churn.in_focus(st, {"issue": 11127, "queued": _ago(99)})
    assert churn.launches_pr_fix({"queue": [fix]}, "Fix PR #12871 (churn/x): conflicts")
    assert not churn.launches_pr_fix({"queue": [fix]}, "Fix PR #128710 (churn/x)")


def test_a_stuck_golden_groups_fix_runs_at_once_under_any_focus(churn, monkeypatch):
    focus = _focus(churn, monkeypatch)
    state = {"focus": focus, "prs": [{"number": 12899, "issue": 12899}], "queue": [], "running": []}
    snap = {"12899": {"state": "open", "branch": "golden-group/1-ab", "head": "a" * 12, "labels": [churn.GROUP_FIX],
                      "mergeable_state": "blocked"}}
    churn.queue_pr_fixes(state, snap, triage=lambda n: [], update=lambda n: False, compare=lambda p: {},
                         conflicts=lambda n: [])
    [q] = state["queue"]
    assert q["pr"] == 12899 and churn.in_focus(state, q)
    put(churn, focus=focus, queue=[q], max_workers=1)
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
    off = argparse.Namespace(resume_run=None, issue=555, model="sonnet", task="something else", brief="x", brief_file=None)
    with pytest.raises(SystemExit, match="off the focus"):
        churn.cmd_worker(off)
    assert churn.launches_pr_fix(churn.load_state(), q["task"])


@pytest.mark.parametrize(("change", "taken"), [
    ({}, True),
    ({"updated_at": _ago(1)}, False),  # somebody was on it an hour ago
    ({"draft": True}, False),
    ({"labels": [{"name": "shepherd:merge"}]}, False),  # not broken
    ({"labels": [{"name": "shepherd:needs-fix"}]}, False),  # not approved
    ({"labels": [{"name": x} for x in ("shepherd:merge", "shepherd:needs-fix", "shepherd:hold")]}, False),
    ({"head": {"ref": "fix/x", "repo": {"full_name": "someone/fork"}}}, False),
])
def test_an_approved_broken_pr_nobody_is_on_is_taken_over(churn, monkeypatch, change, taken):
    monkeypatch.setattr(churn, "REPO", "o/r")
    pr = {"number": 12811, "head": {"ref": "fix/x", "repo": {"full_name": "o/r"}}, "created_at": _ago(16),
          "updated_at": _ago(5), "labels": [{"name": "shepherd:merge"}, {"name": "shepherd:needs-fix"}], **change}
    lines = churn.adopt_orphan_prs({"running": []}, lambda path: [pr])
    known = churn.load_state().get("prs") or []
    assert bool(lines) == taken == any(p.get("approved_orphan") for p in known)


def test_precheck_labels_an_owed_pr_and_sends_back_its_own_snapshots(churn, tmp_path, monkeypatch):
    wt = _repo_with_conflict(tmp_path, conflict=False)
    tool = wt / churn.ENGINE_CHECK
    tool.parent.mkdir(parents=True)
    tool.write_text("import sys\nif '--owed' in sys.argv: sys.exit(0)\nprint('this branch changes the engine and has no local pass')\nsys.exit(1)\n")
    labels = []
    monkeypatch.setattr(churn, "gh_label", lambda n, add=None, remove=None: labels.append((n, add)))
    assert churn.engine_check_problem({"worktree": str(wt), "pr": 12895}) == "" and labels == [(12895, "golden:owed")]
    for rel in ("tests/golden_master_audit/a.json", "gitgalaxy/x.py"):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text("{}\n")
        _git(wt, "add", rel)
    _git(wt, "commit", "-q", "-m", "a rule and its snapshot")
    tool.write_text("")  # its own bless passed
    assert "golden:owed" in churn.engine_check_problem({"worktree": str(wt), "pr": 12898})
    assert churn.engine_check_problem({"worktree": str(wt), "task": f"{churn.REBLESS_TITLE} (#5)"}) == ""
