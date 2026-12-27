"""Continuation of a warm session onto the issue's next slice (owner 2026-12-17: "have the agents do more work per PR")."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess

import pytest
from test_churn import (  # noqa: F401  (churn is the fixture)
    GOOD_BODY,
    _run,
    churn,
    item,
    put,
)


def _reap(churn, monkeypatch, result, *, meta=None, running=None, ctx=100_000, pr=5204):
    rd = churn.RUNS / "5092-a"
    rd.mkdir(parents=True)
    (rd / "meta.json").write_text(json.dumps({"run_id": "5092-a", "worktree": str(rd), "branch": "churn/5092-a",
                                              "issue": 5092, "model": "sonnet", **(meta or {})}))
    (rd / "exit").write_text("0\n")
    (rd / "out.json").write_text(json.dumps({"result": result, "session_id": "s",
                                             "usage": {"iterations": [{"cache_read_input_tokens": ctx}]}}))
    monkeypatch.setattr(churn, "worktree_pr", lambda wt, issue=None: ("churn/5092-a", pr))
    st = {"prs": [], "running": [{"run_id": "5092-a", "pid": 0, "issue": 5092, "model": "sonnet", **(running or {})}]}
    churn.reap(st)
    return json.loads((rd / "meta.json").read_text())


REPORT = "PR opened.\n\n**Continue:** now -- add the REWRITE and DELETE arms of the same handler\n"


def test_reap_records_a_continue_line(churn, monkeypatch):
    m = _reap(churn, monkeypatch, REPORT)
    assert m["continue"] == {"mode": "now", "task": "add the REWRITE and DELETE arms of the same handler"}


def test_after_merge_is_read_too(churn, monkeypatch):
    m = _reap(churn, monkeypatch, "x\nContinue: after-merge — wire the new helper into CBACT01C's read loop\n")
    assert m["continue"]["mode"] == "after-merge" and m["continue"]["task"].startswith("wire the new helper")


@pytest.mark.parametrize("kw", [
    {"meta": {"filler": True}},
    {"running": {"lane": "credit"}},
    {"meta": {"continue_depth": 2}},  # default continue_slices = 2: the cap is reached
    {"ctx": 400_000},  # past CONTINUE_MAX_CONTEXT a fresh worker is cheaper
    {"pr": None},  # no PR: nothing to continue after
])
def test_no_continuation_outside_its_bounds(churn, monkeypatch, kw):
    assert "continue" not in _reap(churn, monkeypatch, REPORT, **kw)


def _precheck(churn, monkeypatch, problems, meta):
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": GOOD_BODY})
    monkeypatch.setattr(churn, "precheck_problems", lambda m, body: problems)
    monkeypatch.setattr(churn, "cmd_worker", lambda ns: 0)
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    _run(churn, "r1", pr=7, issue=70, model="sonnet", worktree="/x", precheck_of="r0", **meta)
    put(churn, reports_pending=[{"run_id": "r1", "issue": 70, "status": "done", "report": "x", "precheck": "pending"}])
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    return churn.load_state()["queue"]


def test_a_passed_precheck_queues_the_continuation_at_the_front(churn, monkeypatch):
    q = _precheck(churn, monkeypatch, [], {"continue": {"mode": "now", "task": "next arm"}})
    assert len(q) == 1 and q[0]["continue_of"] == "r1" and "after_prs" not in q[0]
    assert q[0]["task"].startswith("CONTINUE run r1 (continuation 1 of 2, after PR #7)") and q[0]["task"].endswith("next arm")


def test_an_after_merge_continuation_waits_for_the_merge(churn, monkeypatch):
    q = _precheck(churn, monkeypatch, [], {"continue": {"mode": "after-merge", "task": "builds on it"}})
    assert q[0]["after_prs"] == [7] and q[0]["after_merge"] is True


def test_a_failed_precheck_queues_no_continuation(churn, monkeypatch):
    assert _precheck(churn, monkeypatch, ["pr_gates --fast is red"], {"continue": {"mode": "now", "task": "next arm"}}) == []


def test_direct_spec_resumes_the_warm_session_and_falls_back_cold(churn, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    meta = dict(issue=5092, pr=5204, branch="churn/5092-x", worktree=str(wt), session_id="s", status="done",
                model="sonnet", continue_depth=1, **{"continue": {"mode": "now", "task": "next arm"}})
    _run(churn, "5092-a", **meta, finished=churn.iso(churn.now()))
    x = item(5092, continue_of="5092-a", task="CONTINUE run 5092-a: next arm")
    s = churn.direct_spec({}, {}, x)
    assert s["resume_run"] == "5092-a" and s["continue_of"] == "5092-a" and s["worktree"] == str(wt)
    assert "continuation 2 of 2" in s["brief"] and "git switch -c churn/5092-" in s["brief"]
    assert "write no `Continue:` line" in s["brief"] and "File cap" in s["brief"]
    _run(churn, "5092-a", **meta, finished=churn.iso(churn.now() - dt.timedelta(minutes=churn.WARM_RESUME_MIN + 1)))
    s = churn.direct_spec({}, {}, x)
    assert not s or "resume_run" not in s  # cold: a fresh worker (or the tick), never the stale session


def test_direct_launches_passes_the_continuation_to_the_worker(churn, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _run(churn, "5092-a", issue=5092, pr=5204, branch="churn/5092-x", worktree=str(wt), session_id="s", status="done",
         model="sonnet", finished=churn.iso(churn.now()), **{"continue": {"mode": "now", "task": "next arm"}})
    put(churn, max_workers=2, queue=[item(5092, continue_of="5092-a", task="CONTINUE run 5092-a: next arm")],
        usage={"log": [], "pace": "off"})
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "pace_allows", lambda state, m: (True, ""))
    assert churn.direct_launches({"verdict": "GREEN", "free_slots": 3}, {}) == ["#5092 (continuation of 5092-a (warm resume))"]
    assert launched[0].resume_run == "5092-a" and launched[0].continue_of == "5092-a"
    assert churn.load_state()["queue"] == []


def _git(wt, *args):
    return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_ensure_branch_switches_a_clean_tree_back_and_refuses_a_dirty_one(churn, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "one")
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c")
    (wt / "f").write_text("x")
    _git(wt, "add", "f")
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "f")
    _git(wt, "switch", "-q", "-c", "two")
    churn.ensure_branch(wt, "one")
    assert _git(wt, "branch", "--show-current") == "one"
    churn.ensure_branch(wt, "gone")  # a branch that is not here (renamed, pruned): left alone
    assert _git(wt, "branch", "--show-current") == "one"
    _git(wt, "switch", "-q", "two")
    (wt / "f").write_text("dirty")
    with pytest.raises(SystemExit):
        churn.ensure_branch(wt, "one")
    assert _git(wt, "branch", "--show-current") == "two"


def test_the_launch_prompt_offers_continuing_only_where_it_applies(churn):
    assert "Continue: now" in churn.CONTINUE_NOTE and "Fill this PR first" in churn.CONTINUE_NOTE


def test_a_continuation_is_not_held_behind_its_own_sessions_pr(churn, monkeypatch):
    """hold_sibling_slices (2026-11-04) holds new work of an issue behind its open unapproved PR; a `now` continuation
    was chosen by the PR's own worker for a slice sharing none of its files, and must launch while the cache is warm."""
    monkeypatch.setattr(churn, "pr_changed_files", lambda n, head: {"src/a.py"})
    monkeypatch.setattr(churn, "blocked_by", lambda x, snap, state: True)
    st = {"prs": [{"number": 7, "issue": 70}],
          "queue": [item(70, continue_of="r1", task="CONTINUE run r1: next arm"), item(70, task="slice 2 of #70")]}
    out = churn.hold_sibling_slices(st, {"7": {"state": "open", "head": "h"}})
    assert len(out) == 1 and "after_prs" not in st["queue"][0] and st["queue"][1]["after_prs"] == [7]
    assert not churn._foldable(st["queue"][0])


def test_the_continuation_brief_tells_the_worker_to_re_read_the_counts_in_the_slice_text(churn):
    """2026-12-27: a continuation carried 'COACTUPC: 21 unaccounted' from the previous PR; the ledgers already read 0."""
    m = {"issue": 5092, "pr": 5204, "continue_depth": 0, "continue": {"mode": "now", "task": "COACTUPC: 21 unaccounted"}}
    brief = churn.continue_brief(m, {})
    assert "Next slice: COACTUPC: 21 unaccounted" in brief
    assert "can be stale" in brief and "Re-read the current figures" in brief
