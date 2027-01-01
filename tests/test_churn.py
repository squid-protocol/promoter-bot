"""Tests for churn's state schema, reconcile rules, CLI state edits and scorecard (owner 2026-10-13, items 2-6).

Every test loads a fresh copy of the script with CHURN_HOME pointing at a tmp dir, so nothing touches the live state.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.machinery
import importlib.util
import json
import types
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "promoter-bot"


@pytest.fixture
def churn(tmp_path, monkeypatch):
    monkeypatch.setenv("CHURN_HOME", str(tmp_path))
    monkeypatch.setenv("PROMOTER_BOT_CONFIG", str(tmp_path / "no-config.json"))  # defaults, never the host's config
    loader = importlib.machinery.SourceFileLoader("churn_under_test", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("churn_under_test", loader))
    loader.exec_module(mod)
    monkeypatch.setattr(mod, "pid_alive", lambda pid: bool(pid) and pid > 0)
    monkeypatch.setitem(mod.SCRATCH_DEFAULT, "path", str(tmp_path / "scratch"))  # never sweep a host's real scratch
    mod.real_issue_meta = mod.issue_meta
    monkeypatch.setattr(mod, "issue_meta", lambda n: None)
    mod.real_worktree_pr = mod.worktree_pr
    monkeypatch.setattr(mod, "worktree_pr", lambda wt, issue=None: ("", None))
    monkeypatch.setattr(mod, "run_sync_pulse", lambda force=False: None)  # never fetch or update this checkout
    mod.real_sync_units = mod.sync_units
    monkeypatch.setattr(mod, "sync_units", lambda src: "")  # never touch ~/.config/systemd from a test
    mod._TICK_PERIOD[:] = [1800]  # never read the host's timer; the older idle / limits cases were written at 30 min
    monkeypatch.setattr(mod, "PRIVATE_DIR", tmp_path / "private")  # nor the private checkout or ~/.claude/skills
    monkeypatch.setattr(mod, "SKILLS_DIR", tmp_path / "claude-skills")
    monkeypatch.setattr(mod, "ci_triage", lambda n: None)  # unreadable triage: queue as before
    monkeypatch.setattr(mod, "ci_in_flight", lambda head: False)  # no check runs in flight, without asking GitHub
    mod.real_checklist_note = mod.checklist_note
    monkeypatch.setattr(mod, "checklist_note", lambda n: "")
    monkeypatch.setattr(mod, "update_branch", lambda n: False)  # a real conflict: queue the Claude fix as before
    mod.real_in_focus = mod.in_focus
    monkeypatch.setattr(mod, "in_focus", lambda state, x: True)  # tests of other behaviour run as if all were focus work
    mod.real_behind_main = mod.behind_main
    monkeypatch.setattr(mod, "behind_main", lambda entry, n, head, compare=None: 0)  # not stale, without asking GitHub
    monkeypatch.setattr(mod, "conflict_files", lambda n: None)  # never fetch into the host's checkout
    monkeypatch.setattr(mod, "start_precheck", lambda rid: None)
    monkeypatch.setitem(mod.CLAIMS_DEFAULT, "enabled", False)  # claim tests turn it on with a fake GitHub
    monkeypatch.setattr(mod, "open_issues", lambda: [])
    mod.real_focus_preflight = mod.focus_preflight
    monkeypatch.setattr(mod, "focus_preflight", lambda state, issues, gh=None: [])  # never read GitHub on `focus set`
    monkeypatch.setitem(mod.WT_GC_DEFAULT, "enabled", False)  # gc tests call gc_worktrees directly; it reads GitHub
    mod.real_unreachable = mod.unreachable
    monkeypatch.setattr(mod, "unreachable", lambda hosts=mod.NET_HOSTS: [])  # online, without asking the network
    mod.STATE.write_text(json.dumps({"prs": [], "queue": [], "running": [], "reports_pending": [], "usage": {"log": []}}))
    return mod


def put(churn, **state):
    base = {"prs": [], "queue": [], "running": [], "reports_pending": [], "usage": {"log": []}}
    churn.STATE.write_text(json.dumps({**base, **state}))


def item(issue, **kw):
    return {"issue": issue, "model": "sonnet", "task": f"do #{issue}", "needs_owner": False, **kw}


def pr(state="open", head="aaaa11112222", labels=(), ms="clean", branch="churn/1-x", merged=False, closes=False):
    return {"state": state, "merged": merged, "head": head, "mergeable_state": ms, "labels": sorted(labels),
            "branch": branch, "closes": closes}


# ---------------------------------------------------------------- item 2: schema
class TestNormalize:
    def test_the_5019_slip_is_repaired_not_fatal(self, churn):
        st = {"prs": [4937, {"pr": 5019, "issue": 4965}, "5020", {"number": "#5021"}]}
        notes = churn.normalize_state(st)
        assert [churn.pr_num(p) for p in st["prs"]] == [4937, 5019, 5020, 5021]
        assert st["prs"][1] == {"number": 5019, "issue": 4965}
        assert any("repaired prs[1]" in n for n in notes)

    def test_duplicate_prs_keep_the_entry_with_review_facts(self, churn):
        st = {"prs": [5038, {"number": 5038, "reviewed_head": "b3c8"}]}
        churn.normalize_state(st)
        assert st["prs"] == [{"number": 5038, "reviewed_head": "b3c8"}]

    @pytest.mark.parametrize("bad, why", [
        ({"model": "sonnet", "task": "x"}, "not an int"),
        ({"issue": 1, "task": ""}, "no task"),
        ({"issue": 1, "task": "x", "model": "gpt"}, "model"),
        ({"issue": 1, "task": "x", "backend": "gemini"}, "backend"),
        ("not a dict", "not an object"),
    ])
    def test_bad_queue_items_are_quarantined_and_the_rest_survive(self, churn, bad, why):
        st = {"queue": [item(1), bad, item(2)]}
        churn.normalize_state(st)
        assert [q["issue"] for q in st["queue"]] == [1, 2]
        assert why in st["quarantine"][-1]["why"]
        assert st["quarantine"][-1]["value"] == bad

    def test_queue_fields_are_coerced(self, churn):
        st = {"queue": [{"issue": "#7", "task": "x", "backend": "claude", "after_prs": "5038", "pr": "12"}]}
        churn.normalize_state(st)
        assert st["queue"] == [{"issue": 7, "task": "x", "model": "sonnet", "needs_owner": False, "after_prs": [5038], "pr": 12}]

    def test_bad_scalars(self, churn):
        st = {"max_workers": "lots", "paused_until": "soon"}
        churn.normalize_state(st)
        assert st["max_workers"] == 2 and st["paused_until"] is None
        assert {q["where"] for q in st["quarantine"]} == {"max_workers", "paused_until"}

    def test_clean_state_is_untouched_and_idempotent(self, churn):
        st = {"prs": [1, {"number": 2}], "queue": [item(3)], "running": [], "reports_pending": [], "usage": {"log": []}}
        assert churn.normalize_state(st) == []
        assert "quarantine" not in st

    def test_a_malformed_file_loads_and_the_save_logs_the_repair(self, churn):
        put(churn, prs=[{"pr": 5019}], queue=[item(1), {"task": "no issue"}])
        st = churn.load_state()
        assert st["prs"] == [{"number": 5019}]
        with churn.edit_state():
            pass
        log = churn.LOG.read_text()
        assert "STATE repaired prs[0]" in log and "STATE quarantined queue[1]" in log
        assert json.loads(churn.STATE.read_text())["prs"] == [{"number": 5019}]


# ---------------------------------------------------------------- item 3: reconcile
class TestReconcile:
    def test_merged_fixes_needs_no_followup_part_of_does(self, churn):
        st = {"prs": [1, {"number": 2, "issue": 20}, 3, 4], "followups": []}
        snap = {"1": pr("closed", merged=True, closes=True), "2": pr("closed", merged=True), "3": pr("closed"), "4": pr()}
        notes = churn.settle_closed(st, snap)
        assert [churn.pr_num(p) for p in st["prs"]] == [4]
        assert [(f["pr"], f["kind"], f["issue"]) for f in st["followups"]] == [(2, "merged", 20), (3, "closed", None)]
        assert any("closes its issue" in n for n in notes)

    def test_reviews_follow_the_head_not_a_seen_cache(self, churn):
        st = {"prs": [{"number": 1, "reviewed_head": "aaaa11112222"}, {"number": 2, "reviewed_head": "old"}, 3, 4, 5, 6]}
        snap = {
            "1": pr(labels=["shepherd:reapprove"]),          # reviewed at this head: done
            "2": pr(labels=["shepherd:reapprove"]),          # head moved since the review: needs one
            "3": pr(labels=["shepherd:merge"]),              # approved, waiting for CI/shepherd: nothing to do
            "4": pr(labels=[]),                              # no merge label, never reviewed
            "5": pr(labels=["shepherd:merge"], ms="dirty"),  # conflicts: a fix item, not a review
            "6": pr(labels=["shepherd:merge", "shepherd:needs-fix"]),
        }
        assert set(churn.reviews_needed(st, snap, live=[])) == {"2", "4"}

    def test_a_pr_a_live_worker_is_on_needs_nothing(self, churn):
        snap = {"5041": pr(labels=["shepherd:reapprove"], branch="churn/4771-pointer-lane")}
        live = [{"run_id": "r", "pid": 1, "issue": 4770, "task": "Unblock #5038/#5041"}]
        assert churn.reviews_needed({"prs": [5041]}, snap, live) == {}

    def test_pr_fix_items_are_queued_once_for_unattended_conflicts(self, churn):
        st = {"prs": [{"number": 5041, "issue": 4771}], "queue": [], "running": []}
        snap = {"5041": pr(labels=["shepherd:merge", "shepherd:needs-fix"], ms="dirty", branch="churn/4771-pointer-lane")}
        assert churn.queue_pr_fixes(st, snap) == ["#5041"]
        assert churn.queue_pr_fixes(st, snap) == []  # already queued
        q = st["queue"][0]
        assert (q["issue"], q["pr"], q["auto"]) == (4771, 5041, "pr-fix") and "conflicts with main" in q["task"]

    def test_needs_stall_after_three_model_ticks(self, churn):
        st = {}
        for _ in range(churn.STALL_AFTER):
            active, stalled = churn.count_attempts(st, ["review #1@a"])
            assert active == ["review #1@a"] and not stalled
            churn.bump_attempts(st, active)
        active, stalled = churn.count_attempts(st, ["review #1@a"])
        assert active == [] and stalled == ["review #1@a"] and st["stalled"] == ["review #1@a"]
        assert churn.count_attempts(st, ["review #1@a"]) == ([], [])  # reported once
        churn.count_attempts(st, [])  # the need went away: counts and the stall clear
        assert st["attempts"] == {} and st["stalled"] == []


# ---------------------------------------------------------------- item 4: rules in code
class TestGateRules:
    GREEN = {"verdict": "GREEN", "free_slots": 3}

    def test_after_prs_holds_a_claude_launch(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        st = {"queue": [item(10, after_prs=[5038]), item(11)], "running": [], "max_workers": 2}
        reasons, _ = churn.gate(st, self.GREEN, [], {}, {"5038": pr()})
        assert any("#11 (" in r for r in reasons)
        reasons, _ = churn.gate(st, self.GREEN, [], {}, {"5038": pr("closed", merged=True)})
        assert any("#10 (" in r for r in reasons)

    def test_unwatched_after_pr_is_looked_up_once(self, churn, monkeypatch):
        calls = []
        monkeypatch.setattr(churn, "gh_json", lambda path: calls.append(path) or {"state": "closed"})
        assert churn.blocked_by(item(1, after_prs=[9]), {}) == []
        assert churn.blocked_by(item(1, after_prs=[9]), {}) == []
        assert len(calls) == 1

    def test_three_broken_prs_hold_new_work_but_not_their_own_fix(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        snap = {str(n): pr(labels=["shepherd:needs-fix"]) for n in (1, 2, 3)}
        st = {"queue": [item(10)], "running": [], "max_workers": 2}
        reasons, _ = churn.gate(st, self.GREEN, [], {}, snap)
        assert not any("launch slot" in r for r in reasons)
        st["queue"].insert(0, item(1, pr=1))
        reasons, _ = churn.gate(st, self.GREEN, [], {}, snap)
        assert any("PR fix for #1" in r for r in reasons)

    def test_the_cap_comes_from_max_workers(self, churn):
        assert churn.worker_slots(self.GREEN, 0, 1) == 1
        assert churn.worker_slots(self.GREEN, 1, 1) == 0
        assert churn.worker_slots(self.GREEN, 1, 2) == 1
        assert churn.worker_slots({"verdict": "YELLOW", "free_slots": 3}, 0, 2) == 0
        assert churn.worker_slots({"verdict": "GREEN", "free_slots": 2}, 2, 3) == 1  # the third worker
        assert churn.worker_slots({"verdict": "GREEN", "free_slots": 0}, 2, 3) == 1  # slots are not pressure (2026-10-27)
        assert churn.worker_slots({"verdict": "GREEN", "free_slots": 1}, 0, 3) == 1

    def test_held_heavy_slots_alone_do_not_hold_a_launch(self, churn):
        """Owner 2026-10-27: heavy steps queue for the slot in heavy-run.sh; the launch gate judges measured pressure."""
        held = {"verdict": "YELLOW", "free_slots": 0, "reasons": ["all 1 heavy slots held"]}
        assert churn.worker_slots(held, 1, 3) == 1  # one per gate pass: the next pass re-measures
        assert churn.worker_slots(held, 3, 3) == 0  # max_workers still caps
        noted = {"verdict": "YELLOW", "free_slots": 0, "reasons": [
            "load1 4.2 not judged: no CPU or I/O pressure behind it", "all 1 heavy slots held",
            "probable stray (kill it if nobody owns it): pid 9, 50 min, find /"]}
        assert churn.worker_slots(noted, 0, 3) == 1
        for real in ("load1 4.5 >= 70% of 6 cores", "CPU pressure 31%", "memory pressure 12% (swap 2.0 GB)",
                     "disk I/O pressure 22% (tasks stalled on disk)", "free space low on /: 40 GB"):
            assert churn.worker_slots({"verdict": "YELLOW", "free_slots": 0,
                                       "reasons": [real, "all 1 heavy slots held"]}, 0, 3) == 0, real
        assert churn.worker_slots({"verdict": "RED", "free_slots": 0, "reasons": ["all 1 heavy slots held"]}, 0, 3) == 0

    def test_a_slot_held_only_by_heavy_bookkeeping_is_free_for_the_quiet_line(self, churn):
        """2026-10-28: the quiet line tested GREEN, so a starved queue on nyx read as "all 1 heavy slots held"."""
        held = {"verdict": "YELLOW", "free_slots": 0, "reasons": ["all 1 heavy slots held"]}
        two = {"max_workers": 3, "running": [{"run_id": f"r{n}", "pid": n} for n in (1, 2)]}
        assert churn.slot_free(two, held) and churn.slot_free(two, self.GREEN)
        assert not churn.slot_free({**two, "max_workers": 2}, held)
        assert not churn.slot_free(two, {"verdict": "YELLOW", "free_slots": 0, "reasons": ["CPU pressure 31%"]})

    def test_unapplied_owner_answers_wake_the_model(self, churn):
        st = {"queue": [], "running": []}
        rows = [{"id": "o1", "question": "Close #1?", "applied": True},
                {"id": "o2", "question": "Close #2?", "applied": False},
                {"id": "o3", "question": "Close #3?", "applied": False, "applied_note": "no such queue item"}]
        (churn.H / "owner-answers.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
        reasons, _ = churn.gate(st, self.GREEN, [], {}, {})
        assert len(reasons) == 1 and "o2 (Close #2?)" in reasons[0] and "o1" not in reasons[0] and "o3" not in reasons[0]
        (churn.H / "owner-answers.jsonl").unlink()
        assert churn.gate(st, self.GREEN, [], {}, {})[0] == []

    def test_needs_wake_the_model_and_daily_summary_does_not(self, churn):
        st = {"queue": [], "running": [], "last_daily_summary": "2000-01-01"}
        assert churn.gate(st, self.GREEN, [], {}, {})[0] == []
        assert churn.gate(st, self.GREEN, [], {"review #1@a": "PR needs review: #1"}, {})[0] == ["PR needs review: #1"]

    def test_two_rejects_at_a_step_route_it_back_to_claude(self, churn):
        put(churn, queue=[item(1, backend="agy", agy_step=2), item(2, backend="agy", agy_step=3),
                          item(3, backend="agy", agy_step=1)])
        ns = lambda v: argparse.Namespace(issue=9, step=2, verdict=v, pr=None, denials=0, notes="")  # noqa: E731
        churn.cmd_agy_result(ns("REJECT"))
        assert all(q.get("backend") == "agy" for q in churn.load_state()["queue"])
        churn.cmd_agy_result(ns("REJECT"))
        st = churn.load_state()
        assert {q["issue"]: q.get("backend") for q in st["queue"]} == {1: None, 2: None, 3: "agy"}

    def test_pr_reviewed_merge_records_the_head_and_labels(self, churn, monkeypatch):
        labels = []
        monkeypatch.setattr(churn, "gh_label", lambda n, add=None, remove=None: labels.append((n, add, remove)))
        _pr_files(churn, monkeypatch, ["churn"])
        put(churn, prs=[5038])
        churn.cmd_pr(argparse.Namespace(action="reviewed", number=5038, issue=4770, head="b3c81f31", verdict="merge", note=None))
        assert churn.load_state()["prs"] == [{"number": 5038, "issue": 4770, "reviewed_head": "b3c81f31", "verdict": "merge",
                                              "reviewed_at": churn.load_state()["prs"][0]["reviewed_at"]}]
        assert labels == [(5038, "shepherd:merge", "shepherd:reapprove")]

    def test_followup_and_review_done(self, churn):
        put(churn, followups=[{"pr": 7, "kind": "merged"}],
            reports_pending=[{"run_id": "r1", "issue": 1, "status": "done", "report": "x"}])
        churn.cmd_followup(argparse.Namespace(number=7, note="acceptance met; closed #1"))
        churn.cmd_review(argparse.Namespace(run_id="r1", note=None))
        st = churn.load_state()
        assert st["followups"] == [] and st["reports_pending"] == []
        with pytest.raises(SystemExit):
            churn.cmd_review(argparse.Namespace(run_id="r1", note=None))

    def test_a_followup_that_leaves_the_issue_open_queues_the_next_slice(self, churn, monkeypatch):
        # #37: #5648 / #5649 slices merged, the followups left the issues open, and nothing queued the next slice
        monkeypatch.setattr(churn, "CLOSEOUT", False)  # the old chain, kept behind features.closeout
        issues = {5648: {"number": 5648, "state": "open", "title": "Shared COBOL preprocessor",
                         "labels": [{"name": "scope:core"}, {"name": "lane:nyx"}]},
                  5700: {"number": 5700, "state": "open", "title": "a sweep", "labels": [{"name": "scope:sweep"}]},
                  5701: {"number": 5701, "state": "closed", "title": "done", "labels": [{"name": "scope:core"}]}}
        monkeypatch.setattr(churn, "gh_json", lambda path: issues[int(path.rsplit("/", 1)[1])])
        monkeypatch.setattr(churn, "host_skips", lambda i: None)
        monkeypatch.setattr(churn, "foreign_claim", lambda i: None)
        def done(pr, **kw):
            churn.cmd_followup(argparse.Namespace(number=pr, note=None, **kw))
            return churn.load_state()["queue"]
        put(churn, queue=[item(1)], followups=[{"pr": 5893, "kind": "merged", "issue": 5648},
                                               {"pr": 5894, "kind": "merged", "issue": 5648}])
        q = done(5893, next="move the translator's COPY/REPLACING onto the core expander", closed=False)
        assert [x["issue"] for x in q] == [5648, 1] and q[0]["auto"] == "followup-next" and q[0]["scope"] == "core"
        assert q[0]["task"].startswith("Next slice of #5648 after PR #5893: move the translator's")
        assert len(done(5894)) == 2  # already queued: no second item
        put(churn, queue=[], followups=[{"pr": 1, "kind": "merged", "issue": 5648}, {"pr": 2, "kind": "merged", "issue": 5700},
                                        {"pr": 3, "kind": "merged", "issue": 5701}, {"pr": 4, "kind": "closed", "issue": 5648},
                                        {"pr": 5, "kind": "merged", "issue": 5648}])
        assert done(2) == [] and done(3) == [] and done(4) == []  # not core without --next; closed issue; unmerged PR
        assert done(5, closed=True) == []
        q = done(1)  # no --next: an open core issue still gets a generic next slice
        assert q == []  # ... but only under a focus (2026-10-25: no focus, nothing generic is queued)
        put(churn, queue=[], focus={"name": "t", "issues": [5648]}, followups=[{"pr": 1, "kind": "merged", "issue": 5648}])
        q = done(1)
        assert len(q) == 1 and "continue after PR #1" in q[0]["task"]
        assert any("queued the next slice of #5648 (generic: no --next)" in ln for ln in churn.LOG.read_text().splitlines())
        # 2026-10-30: a sweep/infra focus issue gets the generic next slice too (it was core-only; the box idled overnight)
        put(churn, queue=[], focus={"name": "t", "issues": [5700]}, followups=[{"pr": 2, "kind": "merged", "issue": 5700}])
        q = done(2)
        assert len(q) == 1 and q[0]["issue"] == 5700 and q[0]["scope"] == "sweep"

    def test_review_done_without_pr_comments_the_outcome(self, churn, monkeypatch):
        calls = []
        monkeypatch.setattr(churn, "run", lambda cmd, **kw: calls.append(cmd) or argparse.Namespace(returncode=0, stderr=""))
        put(churn, reports_pending=[{"run_id": "r1", "issue": 5521, "status": "done", "report": "x"},
                                    {"run_id": "r2", "issue": 9, "status": "done", "report": "x", "pr": 77},
                                    {"run_id": "r3", "issue": 9, "status": "done", "report": "x", "repo": "o/other"},
                                    {"run_id": "r4", "issue": 9, "status": "done", "report": "x"},
                                    {"run_id": "r5", "issue": 9, "status": "done", "report": "x"}])
        churn.cmd_review(argparse.Namespace(run_id="r1", note="no-op: slice 1 already merged (#5532)"))
        churn.cmd_review(argparse.Namespace(run_id="r2", note="merge"))
        churn.cmd_review(argparse.Namespace(run_id="r3", note="no PR"))
        churn.cmd_review(argparse.Namespace(run_id="r4", note="no PR", no_comment=True))
        churn.cmd_review(argparse.Namespace(run_id="r5", note=None))
        assert len(calls) == 1
        assert calls[0][:4] == ["gh", "issue", "comment", "5521"]
        assert "run=r1" in calls[0][-1] and "slice 1 already merged" in calls[0][-1]


# ---------------------------------------------------------------- item 6: scorecard
def test_scorecard_counts_the_day(churn):
    day = dt.date(2026, 10, 13)
    t = lambda h: f"2026-10-13T{h:02d}:00:00Z"  # noqa: E731
    pulls = [
        {"number": 1, "head": {"ref": "churn/1-a"}, "merged_at": t(3), "created_at": t(1), "updated_at": t(3),
         "body": "Part of #1. Checklist: done [c:0123abcd]\nChecklist: partial [c:4567abcd] -- rest"},
        {"number": 2, "head": {"ref": "dependabot/x"}, "merged_at": t(4), "created_at": "2026-10-10T00:00:00Z", "updated_at": t(4)},
        {"number": 3, "head": {"ref": "churn/3-b"}, "merged_at": None, "created_at": t(5), "updated_at": t(5)},
        {"number": 4, "head": {"ref": "churn/4-c"}, "merged_at": "2026-10-12T23:00:00Z", "created_at": "2026-10-12T20:00:00Z",
         "updated_at": "2026-10-12T23:00:00Z"},
    ]

    def gh(path):
        if path.startswith(f"repos/{churn.REPO}/pulls"):
            return pulls if "page=1" in path else []
        if path.startswith("search/issues"):
            return {"total_count": 5 if "created" in path else 7}
        return [{"number": 50, "title": "main is red: Full Suite", "created_at": "2026-10-12T22:00:00Z", "closed_at": t(6)}]

    state = {"usage": {"log": [
        {"t": t(2), "model": "sonnet", "cost_usd": 3.0}, {"t": t(2), "model": "orchestrator-opus", "cost_usd": 1.0},
        {"t": t(2), "model": "agy-gemini", "tokens": 0}, {"t": "2026-10-12T02:00Z", "model": "sonnet", "cost_usd": 99.0}]},
        "queue": [item(1), item(2, needs_owner=True)]}
    log_text = ("- 2026-10-13T03:00Z [churn] reaped r1 (#1 sonnet): done\n"
                "- 2026-10-13T04:00Z [churn] reaped r2 (#2 sonnet): crashed\n"
                "- 2026-10-12T04:00Z [churn] reaped r0 (#0 sonnet): done\n")
    c = churn.scorecard(day, state, gh=gh, log_text=log_text)
    assert c["merged"] == [1, 2] and c["churn_merged"] == [1] and (c["opened"], c["churn_opened"]) == (2, 2)
    assert c["total_usd"] == 4.0 and c["usd_per_merged_churn_pr"] == 4.0 and c["runs"] == {"workers": 1, "ticks": 1, "agy": 1}
    assert (c["issues_created"], c["issues_closed"], c["issues_net"]) == (5, 7, -2)
    assert c["red_main_hours"] == 6.0 and c["statuses"] == {"done": 1, "crashed": 1}
    assert (c["queue"], c["queue_owner"]) == (2, 1)
    assert (c["slices_merged"], c["items_done"]) == (1, 1)  # #20: epic progress, not only issues closed
    md = churn.scorecard_md(c)
    assert "burning down" in md and "$4.00 per merged churn PR" in md and "1 crashed" in md
    assert "1 reported checklist slices, 1 lines done" in md


def test_scorecard_pages_back_to_an_older_day(churn):
    """2026-10-26: a backfill day sits under many pages of PRs updated since; the page cap of 5 lost it."""
    day = dt.date(2026, 10, 13)
    seen = []

    def gh(path):
        if path.startswith(f"repos/{churn.REPO}/pulls"):
            page = int(path.rsplit("page=", 1)[1])
            seen.append(page)
            if page < 7:  # 6 pages of PRs updated after the day
                return [{"number": 100 * page + i, "head": {"ref": "x"}, "merged_at": None, "created_at": "2026-10-20T00:00:00Z",
                         "updated_at": "2026-10-20T00:00:00Z"} for i in range(100)]
            if page == 7:
                return [{"number": 7, "head": {"ref": "churn/7-a"}, "merged_at": "2026-10-13T05:00:00Z",
                         "created_at": "2026-10-13T01:00:00Z", "updated_at": "2026-10-12T05:00:00Z"}]
            return [{"number": 8}]  # never fetched: page 7 already reached past the day
        if path.startswith("search/issues"):
            return {"total_count": 0}
        return []

    c = churn.scorecard(day, {"usage": {"log": []}, "queue": []}, gh=gh, log_text="")
    assert c["churn_merged"] == [7] and seen == list(range(1, 8))


def test_scorecard_is_written_once_a_day_on_top_of_the_log(churn, monkeypatch):
    monkeypatch.setattr(churn, "scorecard", lambda day, state: {
        "day": str(day), "merged": [], "churn_merged": [], "opened": 0, "churn_opened": 0,
        "spend": {"workers": 0, "ticks": 0}, "runs": {"workers": 0, "ticks": 0, "agy": 0}, "total_usd": 0,
        "usd_per_merged_churn_pr": None, "issues_created": 0, "issues_closed": 0, "issues_net": 0, "red_main_hours": 0,
        "red_main": [], "statuses": {}, "agy_trial": {"PASS": 0, "FIXED": 0, "REJECT": 0}, "queue": 0, "queue_owner": 0,
        "stalled": [], "quarantined": 0})
    churn.LOG.write_text("# Churn log\n- old line\n")
    assert churn.write_scorecard_if_due() is True
    assert churn.write_scorecard_if_due() is False
    text = churn.LOG.read_text()
    assert text.startswith("# Scorecard ") and text.count("# Scorecard") == 1 and text.endswith("- old line\n")


def _catch_up_setup(churn, monkeypatch, at, have, last=None):
    """A host whose factory record holds the days `have`, with fake scorecards and no GitHub."""
    monkeypatch.setattr(churn, "now", lambda: at)
    written = []

    def fake(day, state):
        written.append(str(day))
        return {"day": str(day), "factory": {"x": 1}, "churn_merged": [], "total_usd": 0, "usd_per_merged_churn_pr": None}
    monkeypatch.setattr(churn, "scorecard", fake)
    monkeypatch.setattr(churn, "scorecard_md", lambda c: f"# Scorecard {c['day']} (UTC day; written by the gate)\n- n\n\n")
    monkeypatch.setattr(churn, "push_factory", lambda data: True)
    churn.FACTORY.write_text(json.dumps({"days": {d: {"x": 1} for d in have}}))
    if last:
        with churn.edit_state() as st:
            st["last_daily_summary"] = last
    return written


def test_a_host_that_slept_through_days_writes_every_missed_scorecard(churn, monkeypatch):
    """2026-12-01: nyx slept 11-06 00:06Z .. 11-10 02:06Z and the gate wrote only 11-09, losing 11-06..11-08."""
    at = dt.datetime(2026, 11, 10, 2, 6, tzinfo=dt.timezone.utc)
    have = [f"2026-11-0{d}" for d in range(1, 6)]
    written = _catch_up_setup(churn, monkeypatch, at, have, last="2026-11-06")
    churn.LOG.write_text("# Scorecard 2026-11-05 (UTC day; written by the gate)\n- n\n\n- log line\n")
    assert churn.write_scorecard_if_due() is True
    assert written == ["2026-11-09", "2026-11-06", "2026-11-07", "2026-11-08"]  # yesterday first, then oldest first
    heads = re.findall(r"^# Scorecard (\S+)", churn.LOG.read_text(), re.MULTILINE)
    assert heads == ["2026-11-09", "2026-11-08", "2026-11-07", "2026-11-06", "2026-11-05"]  # newest first, in order
    assert sorted(json.loads(churn.FACTORY.read_text())["days"])[-4:] == ["2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09"]
    assert churn.load_state()["last_daily_summary"] == "2026-11-10"
    assert churn.write_scorecard_if_due() is False  # all caught up


def test_old_holes_in_the_factory_record_are_backfilled_a_few_at_a_time_hourly(churn, monkeypatch):
    at = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    holes = {"2026-11-06", "2026-11-07", "2026-11-08", "2026-11-11", "2026-11-14", "2026-11-15"}
    days = [str(dt.date(2026, 11, 1) + dt.timedelta(days=i)) for i in range(30)]
    written = _catch_up_setup(churn, monkeypatch, at, [d for d in days if d not in holes], last="2026-12-01")
    assert churn.write_scorecard_if_due() is True
    assert written == ["2026-11-06", "2026-11-07", "2026-11-08"]  # SCORECARD_BACKFILL_PER_PASS
    assert churn.write_scorecard_if_due() is False and len(written) == 3  # the next pass waits an hour
    monkeypatch.setattr(churn, "now", lambda: at + dt.timedelta(hours=1, minutes=1))
    assert churn.write_scorecard_if_due() is True
    assert written[3:] == ["2026-11-11", "2026-11-14", "2026-11-15"]
    assert "written late" in churn.LOG.read_text()


def test_no_backfill_before_the_hosts_first_day_or_past_the_lookback(churn, monkeypatch):
    at = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    today = at.date()
    assert churn.scorecard_days_due(today, {"last_daily_summary": "2026-12-01"}, {"2026-11-29", "2026-11-30"}) == []
    far = {str(today - dt.timedelta(days=i)) for i in range(1, 80) if i != 60}  # a hole older than the lookback
    assert churn.scorecard_days_due(today, {"last_daily_summary": "2026-12-01"}, far) == []
    assert churn.scorecard_days_due(today, {}, set()) == [today - dt.timedelta(days=1)]


def test_a_backfilled_card_is_never_written_twice(churn):
    text = "# Scorecard 2026-11-09 (x)\n\n# Scorecard 2026-11-05 (x)\n"
    once = churn.insert_scorecard(text, dt.date(2026, 11, 7), "# Scorecard 2026-11-07 (x)\n")
    assert once.index("2026-11-09") < once.index("2026-11-07") < once.index("2026-11-05")
    assert churn.insert_scorecard(once, dt.date(2026, 11, 7), "# Scorecard 2026-11-07 (x)\n") == once


def test_a_scorecard_failure_never_stops_the_gate(churn, monkeypatch):
    monkeypatch.setattr(churn, "scorecard", lambda day, state: (_ for _ in ()).throw(RuntimeError("gh down")))
    assert churn.write_scorecard_if_due() is False
    assert "scorecard for" in churn.LOG.read_text()


@pytest.mark.parametrize("tool, payload, want", [
    ("RunCommand", '{"CommandLine":"gcc -Wall -c x.c","Cwd":"/w"}', "RunCommand: gcc -Wall -c x.c"),
    ("ReadUrlContent", 'see https://json-schema.org/x {"Url":"https://www.ibm.com/docs/a?b=c","toolAction":1}',
     "ReadUrlContent: https://www.ibm.com/docs/a?b=c"),
])
def test_a_denied_agy_run_names_the_refused_call(churn, tmp_path, monkeypatch, tool, payload, want):
    import sqlite3
    conv = "944e2ff1-d222-4be9-8ed1-8cdd3cf66287"
    monkeypatch.setattr(churn, "AGY_CONV", tmp_path)
    con = sqlite3.connect(tmp_path / f"{conv}.db")
    con.execute("CREATE TABLE steps (id INTEGER, data BLOB)")
    con.execute("INSERT INTO steps VALUES (1, ?)", (payload.encode(),))
    con.commit()
    con.close()
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "agy.log").write_text(f'tool_confirmation_manager.go:212] Print mode: soft-denying tool confirmation "{tool}" at step 80\n'
                                f"server.go:2513] Tool confirmation for conversation {conv} step 80 (approved=false)\n")
    assert churn.agy_denied_call(rd) == want


def test_owner_holds_do_not_block_launches_and_merge_labels_come_back(churn, monkeypatch):
    """2026-10-14: three PRs on hold for the owner + one with drifted labels held every launch for ~3 h."""
    monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
    labels = []
    monkeypatch.setattr(churn, "gh_label", lambda n, add=None, remove=None: labels.append((n, add, remove)))
    h = "aaaa11112222"
    st = {"queue": [item(10)], "running": [], "max_workers": 3,
          "prs": [{"number": n, "reviewed_head": h, "verdict": "hold"} for n in (1, 2, 3)]
          + [{"number": 4, "reviewed_head": h, "verdict": "merge"}, {"number": 5, "reviewed_head": "old", "verdict": "merge"}]}
    snap = {**{str(n): pr(head=h, labels=[]) for n in (1, 2, 3)}, "4": pr(head=h, labels=["shepherd:reapprove"]),
            "5": pr(head=h, labels=["shepherd:reapprove"])}
    assert churn.owner_holds(st, snap) == ["1", "2", "3"]
    assert churn.prs_needing_work(snap, [], st) == ["5"]  # 5 changed since its review: a real need
    reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 3}, [], {}, snap)
    assert any("#10 (" in r for r in reasons)
    assert churn.fix_merge_labels(st, snap) == ["#4"] and labels == [(4, "shepherd:merge", "shepherd:reapprove")]


# ---------------------------------------------------------------- CI pressure load balancer (owner 2026-10-14)
class TestCiLoadBalancer:
    def test_mode_follows_ci_admission(self, churn):
        # #38 step 3: busy only when admission has no room for one launch, whatever the queued-run count says
        q = {"queued": 31, "median_wait_min": 24}
        assert churn.ci_mode({}, q, {"admit": 3, "room_rm": 300, "per_launch_rm": 90})[0] == "calm"
        mode, why = churn.ci_mode({}, {"queued": 3, "median_wait_min": 0.5}, {"admit": 0, "room_rm": -40})
        assert mode == "busy" and "room -40 runner-min" in why
        assert churn.ci_mode({"ci_admission": {"admit": 0}}, q)[0] == "busy"  # read from state by default
        assert churn.ci_mode({"ci_mode": "busy"}, {"error": "gh down"}, {"admit": 5})[0] == "busy"
        assert churn.ci_mode({"ci_mode": "busy"}, q)[0] == "busy"  # no admission reading yet: stays

    def test_retired_busy_calm_overrides_are_removed_loudly(self, churn):
        st = {"ci_pressure": {"busy_queued": 40, "backfill_cores": 6}}
        notes = churn.retire_ci_pressure(st)
        assert st["ci_pressure"] == {"backfill_cores": 6} and "busy_queued=40" in notes[0]
        assert churn.retire_ci_pressure(st) == [] and churn.retire_ci_pressure({}) == []

    def test_admission_caps_ci_priced_picks_in_one_tick(self, churn):
        st = {"max_workers": 4, "running": [], "ci_admission": {"admit": 1},
              "queue": [item(1), item(2), item(3, pr=33), item(4, lane="ci"), item(5, repo="cics-crucible")]}
        got = [x["issue"] for _, x in churn.budget_picks(st, {}, "calm", 4, None)]
        assert got.count(1) + got.count(2) == 1 and {3, 4, 5} <= set(got)  # one normal launch; the rest are unpriced
        st["ci_admission"] = {"admit": 3}
        assert {1, 2} <= {x["issue"] for _, x in churn.budget_picks(st, {}, "calm", 5, None)}

    def test_live_pr_job_waits_and_the_fast_cut(self, churn):
        t0 = churn.now()
        def ago(m):
            return churn.iso(t0 - churn.dt.timedelta(minutes=m))
        calls = []
        def gh(path):
            calls.append(path)
            k = 10 * int(path.split("/")[-2])
            return {"jobs": [{"id": k + 1, "status": "completed", "created_at": ago(20), "started_at": ago(11)},
                             {"id": k + 2, "status": "queued", "created_at": ago(12), "started_at": ago(12)},
                             {"id": k + 3, "conclusion": "skipped", "created_at": ago(9)}]}
        runs = [{"id": 10, "event": "pull_request", "created_at": ago(30)},
                {"id": 11, "event": "push", "created_at": ago(5)},
                {"id": 12, "event": "pull_request", "created_at": ago(25)},
                {"id": 13, "event": "pull_request", "created_at": ago(40)}]
        live = churn.live_pr_job_waits({}, runs, gh=gh)
        assert [c.split("/")[-2] for c in calls] == ["12", "10"]  # the newest 2 PR runs only
        ws = sorted(w for _, w in live)  # started: its wait; queued: so far (iso() keeps minutes, so up to 1 more)
        assert ws[:2] == [9.0, 9.0] and all(12 <= w <= 13.1 for w in ws[2:]) and len(ws) == 4
        st = {"ci_profile": {"target_util": 1.0}}
        assert churn.fast_cut(st, live) is None  # 4 waits: under min_waits
        note = churn.fast_cut(st, live + [[4, 10.0], [4, 10.0]])  # one job read twice: once  # p50 10 > 1.5 x 5
        assert "fast cut" in note and st["ci_profile"]["target_util"] == 0.8
        assert churn.fast_cut(st, [[5, 30.0]]) is None and st["ci_profile"]["target_util"] == 0.8  # once per 20 min
        st = {"ci_profile": {"target_util": 1.0}}
        assert churn.fast_cut(st, [[k, 2.0] for k in range(6)]) is None  # under target: nothing
        # 2026-10-23: no started job shows a long queue; the queued runs' median wait does, and cuts on its own
        assert churn.fast_cut(st, [], queued_wait=7.0) is None  # under 1.5 x 5
        note = churn.fast_cut(st, [], queued_wait=14.4)
        assert "queued runs' median wait 14.4 min over 7.5" in note and st["ci_profile"]["target_util"] == 0.8

    def test_the_fast_climb_raises_target_util_when_live_and_queued_waits_are_calm(self, churn):
        calm = [[k, 1.0] for k in range(6)]
        st = {"ci_profile": {"target_util": 0.3}}
        churn.fast_cut(st, calm)  # folds the live waits; nothing over the limit, no cut
        note = churn.fast_climb(st, 0.9)
        assert "fast climb" in note and st["ci_profile"]["target_util"] == 0.375  # mirrors the cut: / 0.8
        assert churn.fast_climb(st, 0.9) is None  # once per climb_every_min
        st["ci_profile"]["fast_climb_at"] = churn.iso(churn.now() - churn.dt.timedelta(minutes=21))
        assert churn.fast_climb(st, 0.9) and st["ci_profile"]["target_util"] == 0.469
        st["ci_profile"]["fast_climb_at"] = None
        assert churn.fast_climb(st, 4.0) is None  # queued runs wait 4 min: not calm (60% of 5 = 3)
        assert churn.fast_climb(st, None) is None  # queue unread: hold
        st2 = {"ci_profile": {"target_util": 0.3, "live_waits": [[k, churn.iso(churn.now()), 3.5] for k in range(6)]}}
        assert churn.fast_climb(st2, 0.5) is None  # live PR waits 3.5 min: not calm
        st3 = {"ci_profile": {"target_util": 0.3, "fast_cut_at": churn.iso(churn.now())}}
        churn.fast_cut(st3, calm)
        assert churn.fast_climb(st3, 0.5) is None  # just cut: no climb in the same window
        st4 = {"ci_profile": {"target_util": 1.0}}
        churn.fast_cut(st4, calm)
        assert churn.fast_climb(st4, 0.5) is None  # at util_max
        st5 = {"ci_profile": {"target_util": 0.3}, "ci_admission_cfg": {"util_step": 0.2}}
        churn.fast_cut(st5, calm)
        assert churn.fast_climb(st5, 0.5) and st5["ci_profile"]["target_util"] == 0.5  # `churn config ci.util_step 0.2`

    def test_a_cut_at_the_floor_is_no_cut_and_does_not_block_the_climb(self, churn):
        """2026-11-03: "0.30 -> 0.30 (fast cut)" every 20 min stamped fast_cut_at and held target_util at the floor."""
        st = {"ci_profile": {"target_util": 0.3}}
        assert churn.fast_cut(st, [], queued_wait=40.0) is None  # nothing to cut
        assert "fast_cut_at" not in st["ci_profile"] and st["ci_profile"]["target_util"] == 0.3
        st["ci_profile"]["live_waits"] = [[k, churn.iso(churn.now()), 1.0] for k in range(6)]
        assert churn.fast_climb(st, 0.5) and st["ci_profile"]["target_util"] == 0.375  # calm again: climbs at once

    def test_the_climb_mirrors_the_cut_back_to_the_start(self, churn):
        """x0.8 cuts against +0.05 climbs needed 10 calm windows from 0.3 to 0.8; / 0.8 needs 5."""
        st = {"ci_profile": {"target_util": 0.3}}
        steps = 0
        while st["ci_profile"]["target_util"] < 0.8:
            st["ci_profile"]["fast_climb_at"] = None
            assert churn.fast_climb(st, 0.0)  # an empty queue and no live PR runs: a quiet CI is calm
            steps += 1
        assert steps == 5 and st["ci_profile"]["target_util"] <= 1.0
        st = {"ci_profile": {"target_util": 0.98}}
        assert churn.fast_climb(st, 0.0) and st["ci_profile"]["target_util"] == 1.0  # capped at util_max

    def test_a_quiet_ci_climbs_only_while_its_queue_is_calm(self, churn):
        few = {"ci_profile": {"target_util": 0.3, "live_waits": [[1, churn.iso(churn.now()), 9.0]]}}
        assert churn.fast_climb(few, 0.5) is not None  # one live wait is no p50: the queue decides
        assert "(quiet)" in churn.fast_climb({"ci_profile": {"target_util": 0.3}}, 0.0)
        assert churn.fast_climb({"ci_profile": {"target_util": 0.3}}, 4.0) is None  # queue waits 4 min: not calm
        assert churn.fast_climb({"ci_profile": {"target_util": 0.3}}, 0.0, queued_job_age=6.0) is None

    def test_lane_order_follows_the_mode(self, churn):
        st = {"running": [], "queue": [item(1), item(2, lane="backfill"), item(3, lane="ci"), item(4, pr=44)]}
        assert churn.pick_item(st, {}, "calm")[1]["issue"] == 4   # PR fixes first, always
        st["queue"].pop()
        assert churn.pick_item(st, {}, "calm")[1]["issue"] == 3   # then the ci lane, always
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 3
        st["queue"].pop()
        assert churn.pick_item(st, {}, "calm")[1]["issue"] == 1   # calm: normal work, never backfill
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 2   # busy: backfill, never normal
        st["queue"] = [item(1)]
        assert churn.pick_item(st, {}, "busy") == (None, None)
        st["queue"] = [item(2, lane="backfill")]
        assert churn.pick_item(st, {}, "calm") == (None, None)

    def test_stamp_scopes_reads_each_issue_once(self, churn, monkeypatch):
        reads = []
        metas = {7: {"title": "Siblings of #3", "labels": [{"name": "scope:core"}]}, 8: {"title": "x", "labels": []}}
        monkeypatch.setattr(churn, "issue_meta", lambda n: reads.append(n) or metas.get(n))
        st = {"queue": [item(7, pr=70), item(8), item(9), item(10, scope="infra")]}
        assert churn.stamp_scopes(st) == ["#7 core"]
        assert st["queue"][0]["scope"] == "core" and "tier" not in st["queue"][0]
        assert st["queue"][1]["scope_checked"] and "scope" not in st["queue"][1]
        assert "scope_checked" not in st["queue"][2]  # #9 unreadable: tried again next tick
        churn.stamp_scopes(st)
        assert reads == [7, 8, 9, 9]

    def test_backfill_is_capped_and_ignores_the_broken_pr_hold(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        snap = {str(n): pr(labels=["shepherd:needs-fix"]) for n in (1, 2, 3)}
        st = {"queue": [item(9, lane="backfill")], "running": [], "max_workers": 3, "ci_mode": "busy"}
        reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 3}, [], {}, snap)
        assert any("queue[0] #9" in r and "lane backfill" in r for r in reasons)
        st["running"] = [{"run_id": "r", "pid": 5, "lane": "backfill", "issue": 4628}]
        assert churn.pick_item(st, snap, "busy") == (None, None)

    def test_ci_queue_measures_count_and_median_wait(self, churn, monkeypatch):
        t0 = churn.now()
        runs = [{"created_at": churn.iso(t0 - churn.dt.timedelta(minutes=m))} for m in (5, 20, 60)]
        q = churn.ci_queue(gh=lambda path: {"total_count": 31, "workflow_runs": runs})
        assert q["queued"] == 31 and 19 <= q["median_wait_min"] <= 21
        def boom(path):
            raise RuntimeError("rate limited")
        assert "error" in churn.ci_queue(gh=boom)

    def test_ci_queue_leaves_out_lightweight_workflows(self, churn):
        # #35: the 2026-10-21 19:00Z mix -- 35 one-job shepherd label-event runs held both hosts busy at "53 queued"
        t0 = churn.now()
        def run(path, m):
            return {"path": f".github/workflows/{path}", "created_at": churn.iso(t0 - churn.dt.timedelta(minutes=m))}
        runs = [run("shepherd-event.yml", 40)] * 35 + [run("det-sweep.yml", 6)] * 18
        q = churn.ci_queue(gh=lambda path: {"total_count": 53, "workflow_runs": runs},
                           ignore=churn.CI_PRESSURE_DEFAULT["ignore_workflows"])
        assert q["queued"] == 18 and q["ignored"] == 35 and 5 <= q["median_wait_min"] <= 7
        mode, why = churn.ci_mode({"ci_mode": "calm"}, q, {"admit": 2})
        assert mode == "calm" and "18 runs queued (35 lightweight ignored)" in why
        assert churn.ci_queue(gh=lambda path: {"total_count": 53, "workflow_runs": runs})["queued"] == 53

    def test_ci_queue_medians_every_page_read_and_scales_the_unseen_rest(self, churn):
        # #35: the median came from the newest 100 only; older pages hold the long waits
        t0 = churn.now()
        def page(m, n):
            return [{"path": ".github/workflows/smoke-test.yml",
                     "created_at": churn.iso(t0 - churn.dt.timedelta(minutes=m))}] * n
        pages = {1: page(2, 100), 2: page(30, 100), 3: page(50, 100)}
        seen = []
        def gh(path):
            n = int(path.split("&page=")[1]) if "&page=" in path else 1
            seen.append(n)
            return {"total_count": 450, "workflow_runs": pages[n]}
        q = churn.ci_queue(gh=gh)
        assert seen == [1, 2, 3] and q["queued"] == 450 and q["unseen"] == 150 and 29 <= q["median_wait_min"] <= 31
        def flaky(path):
            if "&page=" in path:
                raise RuntimeError("rate limited")
            return {"total_count": 450, "workflow_runs": pages[1]}
        q = churn.ci_queue(gh=flaky)  # a later page failing keeps the first page's reading
        assert q["queued"] == 450 and q["unseen"] == 350 and q["median_wait_min"] <= 3  # iso() drops seconds: 2-3 min

    def test_lane_is_validated_and_copied_to_the_running_entry(self, churn):
        st = {"queue": [item(1, lane="fast")]}
        churn.normalize_state(st)
        assert st["queue"] == [] and "lane" in st["quarantine"][-1]["why"]
        st = {"queue": [item(1, lane="normal")]}
        churn.normalize_state(st)
        assert "lane" not in st["queue"][0]


def test_a_declared_flake_stops_the_fix_requeue_until_the_head_moves(churn):
    h = "aaaa11112222"
    st = {"prs": [{"number": 5105, "flake_head": h, "flake_at": churn.iso(churn.now())}], "queue": [], "running": []}
    snap = {"5105": pr(head=h, labels=["shepherd:merge", "shepherd:needs-fix"], branch="churn/5104-x")}
    assert churn.queue_pr_fixes(st, snap) == []
    snap["5105"]["head"] = "bbbb22223333"
    assert churn.queue_pr_fixes(st, snap) == ["#5105"]
    st["queue"] = []
    snap["5105"]["head"] = h
    st["prs"][0]["flake_at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=3))
    assert churn.queue_pr_fixes(st, snap) == ["#5105"]


def test_red_main_issues_become_ci_work_once(churn):
    st = {"queue": [item(1)], "running": []}
    reds = [{"number": 5091, "title": "main is red: Full Suite Gate"}, {"number": 5094, "title": "main is red: Evidence Refresh"}]
    assert churn.queue_main_red(st, reds) == ["#5091", "#5094"]
    assert churn.queue_main_red(st, reds) == []
    q = {x["issue"]: x for x in st["queue"]}
    assert q[5091]["lane"] == "ci" and q[5091]["allow_workflows"] and "Full Suite" in q[5091]["task"]
    assert churn.pick_item(st, {}, "calm")[1]["issue"] in (5091, 5094)
    st2 = {"queue": [], "running": [{"run_id": "r", "pid": 3, "issue": 5091}]}
    assert churn.queue_main_red(st2, reds[:1]) == []  # a live worker is on it


def test_a_red_main_issue_open_two_hours_raises_a_phone_alert(churn):
    """Owner 2026-12-02: main sat red ~6.5 h behind an owner question that auto-held; any red-main issue older than
    RED_MAIN_ALERT_H alerts the phone, a young one does not, and the alert carries the issue number and age."""
    calls = []

    def send(key, title, msg, **kw):
        calls.append((key, title, msg, kw))
        return True

    old = churn.iso(churn.now() - dt.timedelta(hours=3))
    young = churn.iso(churn.now() - dt.timedelta(minutes=30))
    issues = [
        {"number": 9906, "title": "main is red: rosetta-audit", "created_at": old},
        {"number": 9907, "title": "main is red: CI cap report", "created_at": young},
        {"number": 9908, "title": "main is red: no date"},
    ]
    assert churn.alert_stale_red_main(issues, notifier=send) == ["#9906"]
    key, title, msg, kw = calls[0]
    assert key == "red-main-9906" and "3 h" in title and "#9906" in msg and "rosetta-audit" in msg
    assert kw["priority"] == "high" and kw["cooldown_h"] == 6.0
    assert len(calls) == 1  # the young issue and the undated one raise nothing
    assert churn.alert_stale_red_main([], notifier=send) == []


def test_a_slow_ci_issue_does_not_ring_the_phone_until_three_days(churn):
    """gitgalaxy's CI time watch reports a slowdown, not a break; its fix is proved by the next nightly."""
    def at(hours):
        return [{"number": 1, "title": "main is red: CI time watch", "created_at": churn.iso(churn.now() - dt.timedelta(hours=hours))}]

    assert churn.alert_stale_red_main(at(30), notifier=lambda *a, **k: True) == []
    assert churn.alert_stale_red_main(at(80), notifier=lambda *a, **k: True) == ["#1"]


def test_a_suppressed_alert_is_not_reported_as_sent(churn):
    old = churn.iso(churn.now() - dt.timedelta(hours=5))
    issues = [{"number": 9906, "title": "main is red: rosetta-audit", "created_at": old}]
    assert churn.alert_stale_red_main(issues, notifier=lambda *a, **k: False) == []  # `notify` cooldown or no topic


def test_an_approved_pr_no_longer_blocks_its_after_items(churn):
    h = "aaaa11112222"
    st = {"prs": [{"number": 5095, "reviewed_head": h, "verdict": "merge"}]}
    q = item(5082, after_prs=[5095])
    assert churn.blocked_by(q, {"5095": pr(head=h, labels=["shepherd:merge"], ms="behind")}, st) == []
    assert churn.blocked_by(q, {"5095": pr(head=h, labels=["shepherd:merge", "shepherd:needs-fix"])}, st) == [5095]
    assert churn.blocked_by(q, {"5095": pr(head="bbbb22223333", labels=["shepherd:merge"])}, st) == [5095]
    assert churn.blocked_by(q, {"5095": pr(head=h, labels=["shepherd:merge"])}) == [5095]  # no state: strict


class TestBackfillPreemption:
    """Owner 2026-10-14: backfill exists only while the pipeline is clogged; it never slows normal churn."""

    def test_backfill_takes_no_claude_slot(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        run = lambda i, lane=None: {"run_id": f"{i}-x", "pid": i, "issue": i, **({"lane": lane} if lane else {})}  # noqa: E731
        st = {"max_workers": 3, "ci_mode": "calm", "queue": [item(10)],
              "running": [run(1), run(2), run(4628, "backfill")]}
        assert len(churn.claude_slot_holders(st)) == 2
        reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 1}, [], {}, {})
        assert any("#10 (" in r for r in reasons)          # the third Claude slot is free for normal work
        st.update(ci_mode="busy", queue=[item(10), item(11, lane="backfill")], running=[run(1), run(2), run(3)])
        reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 1}, [], {}, {})
        assert any("#11 (" in r and "lane backfill" in r for r in reasons)  # busy + 3/3 Claude: backfill still fits

    def test_calm_preempts_and_requeues_a_resume(self, churn):
        stopped = []
        st = {"running": [{"run_id": "4628-x", "pid": 7, "issue": 4628, "lane": "backfill", "model": "opus", "task": "L5"},
                          {"run_id": "5091-y", "pid": 8, "issue": 5091}],
              "queue": [item(1), item(2, lane="backfill")]}
        (churn.RUNS / "4628-x").mkdir(parents=True)
        (churn.RUNS / "4628-x" / "meta.json").write_text('{"worktree": "/w/churn-4628", "branch": "churn/4628-x"}')
        assert churn.preempt_backfill(st, "busy", stopped.append) == [] and stopped == []
        notes = churn.preempt_backfill(st, "calm", stopped.append)
        assert stopped == ["churn-4628-x.service"] and notes
        assert [q["issue"] for q in st["queue"]] == [1, 4628, 2]   # resume goes first in the backfill lane
        r = st["queue"][1]
        assert r["lane"] == "backfill" and r["model"] == "opus" and "/w/churn-4628" in r["task"] and "RESUME" in r["task"]
        assert (churn.RUNS / "4628-x" / "preempted").exists()

    def test_a_preempted_run_is_not_a_crash_and_needs_no_review(self, churn):
        rd = churn.RUNS / "4628-x"
        rd.mkdir(parents=True)
        (rd / "meta.json").write_text('{"worktree": "/w", "branch": "b", "issue": 4628}')
        (rd / "exit").write_text("143\n")
        (rd / "preempted").write_text("t\n")
        st = {"running": [{"run_id": "4628-x", "pid": 0, "issue": 4628, "model": "opus", "lane": "backfill"}]}
        done = churn.reap(st)
        assert done[0]["status"] == "preempted" and not st.get("reports_pending") and st["running"] == []


class TestBackfillCapAndDwell:
    """Owner 2026-10-14 17:50Z: uncapped backfill held the box RED 4 h and was preempted/resumed 5 times in 5 h."""

    def ago(self, churn, minutes):
        return churn.iso(churn.now() - dt.timedelta(minutes=minutes))

    def test_backfill_unit_gets_a_hard_cpu_quota(self, churn, monkeypatch):
        calls = []

        class R:
            returncode, stdout, stderr = 0, "4242", ""

        monkeypatch.setattr(churn, "use_systemd", lambda: True)
        monkeypatch.setattr(churn, "run", lambda cmd, **kw: calls.append(cmd) or R())
        assert churn.spawn_detached("churn-x", ["true"], Path("/"), Path("/dev/null"), ["CPUQuota=400%"]) == 4242
        assert calls[0][calls[0].index("CPUQuota=400%") - 1] == "-p"
        calls.clear()
        churn.spawn_detached("churn-y", ["true"], Path("/"), Path("/dev/null"))
        assert not any("CPUQuota" in x for x in calls[0])
        assert churn.ci_cfg({})["backfill_cores"] == 4 and churn.ci_cfg({"ci_pressure": {"backfill_cores": 2}})["backfill_cores"] == 2

    def test_calm_keeps_a_young_backfill_and_preempts_an_old_one(self, churn):
        stopped = []
        (churn.RUNS / "4628-x").mkdir(parents=True)
        (churn.RUNS / "4628-x" / "meta.json").write_text('{"worktree": "/w", "branch": "b"}')
        st = {"running": [{"run_id": "4628-x", "pid": 7, "issue": 4628, "lane": "backfill", "started": self.ago(churn, 10)}],
              "queue": []}
        notes = churn.preempt_backfill(st, "calm", stopped.append)
        assert stopped == [] and "draining" in notes[0] and st["queue"] == []
        st["running"][0]["started"] = self.ago(churn, 50)
        assert churn.preempt_backfill(st, "calm", stopped.append)[0].startswith("preempted") and stopped

    def test_priority_work_still_preempts_a_young_backfill(self, churn):
        stopped = []
        (churn.RUNS / "4628-x").mkdir(parents=True)
        (churn.RUNS / "4628-x" / "meta.json").write_text('{"worktree": "/w", "branch": "b"}')
        st = {"max_workers": 3, "ci_mode": "busy", "queue": [item(5048, pr=5111)],
              "running": [{"run_id": "4628-x", "pid": 7, "issue": 4628, "lane": "backfill", "started": self.ago(churn, 2)}]}
        assert churn.yield_backfill(st, {}, {"verdict": "RED", "free_slots": 0}, stopped.append) and stopped

    def test_backfill_waits_for_a_sustained_busy_spell(self, churn):
        st = {"ci_mode": "busy", "ci_mode_since": self.ago(churn, 5), "running": [], "queue": [item(4628, lane="backfill")]}
        assert churn.pick_item(st, {}, "busy") == (None, None)
        st["ci_mode_since"] = self.ago(churn, 25)
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 4628
        del st["ci_mode_since"]  # state from before the field existed
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 4628

    def test_runnable_tasks_counts_threads_in_state_r(self, churn, tmp_path):
        import threading
        cg = tmp_path / "cg" / "sub"
        cg.mkdir(parents=True)
        (cg / "cgroup.threads").write_text(f"{threading.get_native_id()}\n999999999\n")
        assert churn.runnable_tasks(tmp_path / "cg") == 1  # this thread is running; the dead tid is skipped


class TestCrucibleBackfill:
    """Owner 2026-10-14: crucible-repo steps are the preferred backfill; L5 mutation is last."""

    def test_crucible_steps_go_first_and_mutation_last(self, churn):
        st = {"ci_mode": "busy", "running": [],
              "queue": [item(4628, lane="backfill", task="RESUME backfill run ... L5 det-port mutation"),
                        item(5000, lane="backfill", task="research"),
                        item(5118, lane="backfill", repo="estate-crucible", task="S1 era-1 BLL strata")]}
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 5118
        st["queue"].pop()
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 5000
        st["queue"].pop()
        assert churn.pick_item(st, {}, "busy")[1]["issue"] == 4628

    def test_repo_is_a_valid_queue_key_and_named_at_launch(self, churn, monkeypatch):
        assert churn._norm_queue(item(4770, repo="cics-crucible", lane="backfill"))["repo"] == "cics-crucible"
        with pytest.raises(ValueError):
            churn._norm_queue(item(1, repo="language-crucible"))
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        st = {"max_workers": 3, "ci_mode": "busy", "ci_mode_since": churn.iso(churn.now() - dt.timedelta(hours=1)),
              "running": [], "queue": [item(4770, repo="cics-crucible", lane="backfill")]}
        reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 1}, [], {}, {})
        assert any("churn worker --repo cics-crucible" in r for r in reasons)

    def test_repo_of_an_issue_only_when_its_items_agree(self, churn):
        put(churn, queue=[item(5118, repo="estate-crucible", lane="backfill"), item(5118, repo="estate-crucible")])
        assert churn.crucible_repo_of(5118) == "estate-crucible"
        put(churn, queue=[item(4770, repo="cics-crucible", lane="backfill"), item(4770)])
        assert churn.crucible_repo_of(4770) is None


def test_after_merge_items_wait_for_the_merge_not_the_approval(churn):
    """Owner 2026-10-14: #5133 (after #5140) and #5143 (after #5149) were offered every tick once their PRs were
    approved; the tick refused them (they branch off main after the merge) and the starved backfill never launched."""
    v = pr(head="aaaa11112222", labels=["shepherd:merge"])
    st = {"prs": [{"number": 5140, "reviewed_head": "aaaa11112222", "verdict": "merge"}]}
    snap = {"5140": v}
    plain, strict = item(5133, after_prs=[5140]), item(5133, after_prs=[5140], after_merge=True)
    assert churn.blocked_by(plain, snap, st) == [] and churn.blocked_by(strict, snap, st) == [5140]
    assert churn._norm_queue(strict)["after_merge"] is True
    q = {"ci_mode": "busy", "ci_mode_since": churn.iso(churn.now() - dt.timedelta(hours=1)), "running": [],
         "prs": st["prs"], "queue": [strict, item(5118, lane="backfill", repo="estate-crucible")]}
    assert churn.pick_item(q, snap, "busy")[1]["issue"] == 5118  # the blocked ci item no longer starves backfill


def test_stale_gitgalaxy_containers_are_removed(churn):
    old = (churn.now() - dt.timedelta(hours=52)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    new = (churn.now() - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.1Z")
    started = {"a1": old, "b2": new, "c3": old}
    removed = []

    class R:
        def __init__(self, out="", rc=0):
            self.stdout, self.returncode = out, rc

    def docker(*args):
        if args[0] == "ps":
            return R("a1\tgitgalaxy-gnucobol:3\tfervent_matsumoto\nb2\tgitgalaxy-gnucobol:3\tfresh\n"
                     "c3\ticr.io/db2_community/db2\tgitgalaxy-db2\n")
        if args[0] == "inspect":
            return R(started[args[-1]])
        removed.append(args[-1])
        return R()

    notes = churn.reap_containers(4, docker)
    assert removed == ["a1"] and "fervent_matsumoto" in notes[0]


def test_reap_containers_without_docker_is_a_no_op(churn, monkeypatch):
    monkeypatch.setattr(churn.shutil, "which", lambda name: None)
    assert churn.reap_containers(4) == []


def test_agy_lane_is_off_on_a_host_without_the_wrapper(churn, monkeypatch):
    monkeypatch.setattr(churn, "agy_installed", lambda: True)
    assert churn.agy_cfg({"agy": {"enabled": True}})["enabled"] is True
    monkeypatch.setattr(churn, "agy_installed", lambda: False)
    cfg = churn.agy_cfg({"agy": {"enabled": True}})
    assert cfg["enabled"] is False and "not installed" in cfg["off_why"]
    put(churn)
    with pytest.raises(SystemExit, match="agy lane unavailable"):
        churn.cmd_agy(argparse.Namespace(issue=1, task="t", model=None, brief_file=None, force=True))


def test_free_slots_are_filled_in_one_tick(churn, monkeypatch):
    monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
    st = {"max_workers": 3, "ci_mode": "calm", "running": [],
          "queue": [item(1, lane="ci"), item(2, after_prs=[9]), item(3), item(4, lane="backfill"), item(5)]}
    reasons, _ = churn.gate(st, {"verdict": "GREEN", "free_slots": 3}, [], {}, {"9": pr()})
    r = next(r for r in reasons if r.startswith("launch"))
    assert "launch 3" in r and "queue[0] #1" in r and "queue[2] #3" in r and "queue[4] #5" in r and "#4 (" not in r


def test_red_main_with_a_fix_in_flight_is_not_requeued(churn):
    reds = [{"number": 5091, "title": "main is red: Full Suite"}, {"number": 5094, "title": "main is red: Evidence"}]
    st = {"queue": [], "running": [], "prs": [{"number": 5108, "issue": 5091}],
          "reports_pending": [{"run_id": "5094-x", "issue": 5094, "status": "done", "report": "r"}]}
    assert churn.queue_main_red(st, reds) == []
    st = {"queue": [], "running": [], "prs": [5110]}
    assert churn.queue_main_red(st, reds[:1], {"5110": pr(branch="churn/5091-20261014T1322Z")}) == []


def test_queue_add_before_an_issue(churn, capsys):
    put(churn, queue=[item(1), item(5117), item(5118)])
    ns = argparse.Namespace(action="add", issue=7, task="cics blocker", model="sonnet", needs_owner=False, backend=None,
                            front=False, pr=None, after_pr=None, allow_workflows=False, agy_step=None, lane=None,
                            before_issue=5117, index=None, note=None)
    churn.cmd_queue(ns)
    assert [q["issue"] for q in churn.load_state()["queue"]] == [1, 7, 5117, 5118]


def test_a_workers_self_requeue_behind_a_pr_waits_for_the_merge(churn, monkeypatch):
    """#8121 (2026-11-09): blocked runs requeued themselves --after-pr 8157; the approval released them every tick."""
    put(churn, queue=[])
    ns = lambda issue: argparse.Namespace(action="add", issue=issue, task="blocked", model="sonnet", needs_owner=False,
                                          backend=None, front=False, pr=None, after_pr=[8157], allow_workflows=False,
                                          agy_step=None, lane=None, before_issue=None, index=None, note=None)
    monkeypatch.setenv("CHURN_RUN_ID", "8121-20261109T0653Z")
    churn.cmd_queue(ns(8121))  # its own issue: wait for the merge
    churn.cmd_queue(ns(8122))  # another issue it queues: a plain after_pr, released on approval as before
    monkeypatch.delenv("CHURN_RUN_ID")
    churn.cmd_queue(ns(8121))  # the owner or a tick: unchanged
    q = churn.load_state()["queue"]
    assert [bool(x.get("after_merge")) for x in q] == [True, False, False]
    assert all(x["after_prs"] == [8157] for x in q)


def test_priority_work_evicts_a_box_hogging_backfill(churn):
    stopped = []
    (churn.RUNS / "4628-x").mkdir(parents=True)
    (churn.RUNS / "4628-x" / "meta.json").write_text('{"worktree": "/w", "branch": "b"}')
    st = {"max_workers": 3, "ci_mode": "busy",
          "running": [{"run_id": "4628-x", "pid": 7, "issue": 4628, "lane": "backfill", "model": "opus"}],
          "queue": [item(5048, pr=5111), item(10)]}
    full = {"verdict": "RED", "free_slots": 0}
    assert churn.yield_backfill(st, {}, full, stopped.append) and stopped == ["churn-4628-x.service"]
    stopped.clear()
    st["running"][0].update(pid=8)
    st["queue"] = [item(10)]  # busy mode: normal work waits anyway, so no eviction for it
    assert churn.yield_backfill(st, {}, full, stopped.append) == [] and not stopped
    st["queue"] = [item(5048, pr=5111)]
    assert churn.yield_backfill(st, {}, {"verdict": "GREEN", "free_slots": 1}, stopped.append) == []  # room already


def _picks(churn, st, n):
    """pick_item applied n times, each pick removed: the launch order (pick_items was removed as unused)."""
    q, out = list(st["queue"]), []
    for _ in range(n):
        _, x = churn.pick_item({**st, "queue": q}, {}, "calm")
        if x is None:
            break
        out.append((None, x))
        q.remove(x)
    return out


# ---------------------------------------------------------------- rate pace + opus cap (owner 2026-10-16)
T0 = dt.datetime(2026, 10, 16, 12, 15, tzinfo=dt.timezone.utc)  # a reset: the block runs T0 .. T0+5h
H1 = dt.timedelta(hours=1)


def spend(at, usd, model="legacy"):
    """A ledger entry that counts toward the block but not toward any model's typical cost or rate."""
    return {"t": at.strftime("%Y-%m-%dT%H:%MZ"), "model": model, "cost_usd": usd, "issue": 0}


def rated(churn, monkeypatch, at, queue=(), running=(), log=(), **kw):
    monkeypatch.setattr(churn, "now", lambda: at)
    return {"prs": [], "reports_pending": [], "queue": list(queue), "running": list(running), "max_workers": 2,
            "max_opus": 1, "usage": {"pace": "rate", "learned_budget_usd": 130.0, "log": list(log),
                                     "limit_hits": [{"t": "2026-10-16T09:11Z", "resets_at": churn.iso(T0)}]}, **kw}


def live(n, model, started):
    return {"agent": f"churn r{n}", "run_id": f"r{n}", "pid": 100 + n, "issue": n, "model": model,
            "started": started.strftime("%Y-%m-%dT%H:%MZ")}


def launched(reasons):
    """Queue indexes named by the gate's launch line, in order."""
    line = next((r for r in reasons if r.startswith("launch slot")), "")
    return [int(k) for k in __import__("re").findall(r"queue\[(\d+)\]", line)]


class TestRatePace:
    GREEN = {"verdict": "GREEN", "free_slots": 3}

    def test_a_new_block_starts_at_the_first_use_after_the_last_one_ends(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + 9 * H1)
        assert churn.block_bounds(st) == (T0 + 9 * H1, T0 + 14 * H1)  # idle since the block ended: one starts now
        st["usage"]["launches"] = [churn.iso(T0 + H1), churn.iso(T0 + 7 * H1)]  # 2026-10-16: churn woke 07:15Z
        assert churn.block_bounds(st) == (T0 + 7 * H1, T0 + 12 * H1)
        assert churn.block_bounds(st, T0 + 4 * H1) == (T0, T0 + 5 * H1)
        assert churn.block_bounds({"usage": {}}) is None

    def test_a_run_that_straddles_the_reset_counts_pro_rata(self, churn, monkeypatch):
        e = {**spend(T0 + H1, 10.0, "sonnet"), "started": churn.iso(T0 - H1)}
        st = rated(churn, monkeypatch, T0 + 2 * H1, log=[e])
        assert churn.block_spend(st, T0, T0 + 2 * H1) == pytest.approx(5.0)

    def test_rates_come_from_timed_runs(self, churn, monkeypatch):
        e = {**spend(T0 + H1, 12.0, "sonnet"), "started": churn.iso(T0 + H1 * 0.5)}  # $12 over 30 min
        st = rated(churn, monkeypatch, T0 + 2 * H1, log=[e])
        assert churn.model_rate(st, "sonnet") == pytest.approx(24.0)
        assert churn.model_rate(st, "opus") == churn.DEFAULT_RATE_USD_H["opus"]

    @pytest.mark.parametrize("at,spent,mode,cap", [
        (T0 + H1, 0, "steady", 1),
        (T0 + H1, 112, "tight", 1),            # room $5 < one sonnet run ($6)
        (T0 + 4 * H1, 30, "surplus", 2),       # 1 h left, $87 would go unused at the reset
        (T0 + 4 * H1, 90, "steady", 1),        # 1 h left but only $27 left: no burst
    ])
    def test_modes(self, churn, monkeypatch, at, spent, mode, cap):
        st = rated(churn, monkeypatch, at, log=[spend(at - H1 * 0.5, spent)] if spent else [])
        plan = churn.rate_plan(st)
        assert (plan["mode"], plan["opus_cap"]) == (mode, cap)

    def test_live_workers_commit_their_remaining_cost(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1, running=[live(1, "opus", T0 + H1 * 0.5)])
        plan = churn.rate_plan(st)
        assert plan["committed"] == pytest.approx(20.0)  # $15 so far at $30/h + $5 more to a typical $20 run
        assert plan["room"] == pytest.approx(117.0 - 20.0) and plan["live_opus"] == 1

    def test_pace_other_than_rate_has_no_plan(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1)
        st["usage"]["pace"] = "off"
        assert churn.rate_plan(st) is None

    def test_opus_cap_one_lets_the_next_sonnet_through(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1, queue=[item(1, model="opus"), item(2, model="opus"), item(3)])
        reasons, _ = churn.gate(st, self.GREEN, [], {}, {})
        assert launched(reasons) == [0, 2]
        assert any("pace rate steady" in r for r in reasons)

    def test_opus_cap_holds_without_rate_pace_too(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        st = rated(churn, monkeypatch, T0 + H1, queue=[item(1, model="opus"), item(2)],
                   running=[live(9, "opus", T0)])
        st["usage"]["pace"] = "off"
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == [1]

    def test_tight_block_keeps_to_the_cheap_items(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1, queue=[item(1), item(2, model="haiku")], log=[spend(T0, 113)])
        reasons, _ = churn.gate(st, self.GREEN, [], {}, {})
        assert launched(reasons) == [1] and any("pace rate tight" in r for r in reasons)

    def test_room_is_spent_down_pick_by_pick(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1, queue=[item(1), item(2), item(3, model="haiku")], log=[spend(T0, 107)])
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == [0, 2]  # room $10: sonnet $6, then only haiku fits

    def test_nothing_fits_logs_a_hold(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + H1, queue=[item(1)], log=[spend(T0, 117)])
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == []
        assert "launch held by pace: next #1" in churn.QUIET_LOG.read_text()

    def test_surplus_puts_opus_first_and_bursts_to_two(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + 4 * H1, queue=[item(1), item(2, model="opus"), item(3, model="opus")])
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == [1, 2]  # two Opus, and no third worker beside them

    def test_max_workers_still_caps(self, churn, monkeypatch):
        st = rated(churn, monkeypatch, T0 + 4 * H1, queue=[item(1), item(2), item(3)])
        st["usage"]["rate"] = {"workers_burst_extra": 0}
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == [0, 1]
        st["usage"]["rate"] = {}
        assert launched(churn.gate(st, {"verdict": "GREEN", "free_slots": 1}, [], {}, {})[0]) == [0]  # the box too

    # owner 2026-10-16: 2 Sonnet, sometimes 3, or 1 Sonnet + 1 Opus
    @pytest.mark.parametrize("at,running,queue,want", [
        (T0 + 2 * H1, ["sonnet", "sonnet"], ["sonnet"], [0]),          # $117 over 3 h carries 3 x $10/h: a third
        (T0 + H1, ["sonnet", "sonnet"], ["sonnet"], []),               # 4 h left: $29/h < 3 x $10/h, stay at 2
        (T0 + 2 * H1, ["sonnet", "sonnet"], ["opus"], []),             # never an Opus as the third
        (T0 + 2 * H1, ["opus", "sonnet"], ["haiku"], []),              # an Opus in the set: 2 is the cap
        (T0 + 2 * H1, ["opus"], ["opus", "sonnet"], [1]),              # 1 Opus + 1 Sonnet
        (T0 + 2 * H1, [], ["sonnet", "sonnet", "sonnet"], [0, 1, 2]),
    ])
    def test_worker_mix(self, churn, monkeypatch, at, running, queue, want):
        st = rated(churn, monkeypatch, at, queue=[item(i, model=m) for i, m in enumerate(queue)],
                   running=[live(10 + i, m, at - H1 * 0.2) for i, m in enumerate(running)])
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == want

    def test_without_rate_pace_max_workers_is_the_cap(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "pace_allows", lambda s, m: (True, "pace off"))
        st = rated(churn, monkeypatch, T0 + 2 * H1, queue=[item(1)], running=[live(10, "sonnet", T0), live(11, "sonnet", T0)])
        st["usage"]["pace"] = "off"
        assert launched(churn.gate(st, self.GREEN, [], {}, {})[0]) == []

    def worker_ns(self, **kw):
        return argparse.Namespace(**{"resume_run": None, "issue": 5, "model": "opus", "task": "t", "brief": "b",
                                     "brief_file": None, "worktree": None, "repo": None, "force": False, "lane": None,
                                     "plan": False, "check_of": None, **kw})

    def test_worker_refuses_a_second_opus(self, churn, monkeypatch, tmp_path):
        monkeypatch.setattr(churn, "make_worktree", lambda i, s: (tmp_path, "b"))
        monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
        monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
        put(churn, running=[live(9, "opus", T0)], max_workers=3)
        with pytest.raises(SystemExit, match="Opus worker"):
            churn.cmd_worker(self.worker_ns())
        assert churn.cmd_worker(self.worker_ns(force=True)) == 0

    @pytest.mark.parametrize("status,capped", [("done", False), ("plan-held", True)])
    def test_send_backs_skip_the_cap_but_a_plan_approval_does_not(self, churn, monkeypatch, tmp_path, status, capped):
        monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
        rd = churn.RUNS / "r5"
        rd.mkdir(parents=True)
        (rd / "meta.json").write_text(json.dumps({"run_id": "r5", "issue": 5, "model": "opus", "worktree": str(tmp_path),
                                                  "branch": "b", "session_id": "s", "status": status}))
        put(churn, running=[live(9, "opus", T0)], max_workers=3)
        ns = argparse.Namespace(resume_run="r5", message="fix it", force=False, plan=False)
        if capped:
            with pytest.raises(SystemExit, match="Opus worker"):
                churn.cmd_worker(ns)
        else:
            assert churn.cmd_worker(ns) == 0

    def _launch(self, churn, monkeypatch, tmp_path, **kw):
        monkeypatch.setattr(churn, "make_worktree", lambda i, s: (tmp_path, "b"))
        monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
        monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
        assert churn.cmd_worker(self.worker_ns(model="sonnet", **kw)) == 0
        return json.loads(next(churn.RUNS.glob("5-*/meta.json")).read_text())

    def test_the_workflow_grant_survives_the_queue_rm(self, churn, monkeypatch, tmp_path):  # 2026-10-23 #4726 / #5501
        put(churn, queue=[item(5, allow_workflows=True)], max_workers=3)
        churn.cmd_queue(argparse.Namespace(action="rm", index=0))
        assert churn.load_state()["queue"] == []
        assert self._launch(churn, monkeypatch, tmp_path, allow_workflows=True)["allow_workflows"] is True

    def test_allow_workflows_on_the_worker_never_grants(self, churn, monkeypatch, tmp_path):
        monkeypatch.setattr(churn, "make_worktree", lambda i, s: (tmp_path, "b"))
        monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
        put(churn, queue=[item(5)], max_workers=3)
        with pytest.raises(SystemExit, match="has not allowed workflow edits for #5"):
            churn.cmd_worker(self.worker_ns(model="sonnet", allow_workflows=True))
        assert self._launch(churn, monkeypatch, tmp_path)["allow_workflows"] is False

    def test_a_workflow_grant_lapses_after_a_day(self, churn, monkeypatch):
        put(churn, workflow_grants={"5": "2026-10-16T12:15Z"})
        monkeypatch.setattr(churn, "now", lambda: T0 + dt.timedelta(hours=23))
        assert churn.owner_allows_workflows(churn.load_state(), 5)
        monkeypatch.setattr(churn, "now", lambda: T0 + dt.timedelta(hours=25))
        assert not churn.owner_allows_workflows(churn.load_state(), 5)


class TestConfig:
    def ns(self, key=None, value=None):
        return argparse.Namespace(key=key, value=value, note="test")

    def test_sets_validates_and_logs(self, churn, capsys):
        assert churn.cmd_config(self.ns("pace", "rate")) == 0
        assert churn.cmd_config(self.ns("max_opus", "2")) == 0
        assert churn.cmd_config(self.ns("rate.headroom", "0.85")) == 0
        assert churn.cmd_config(self.ns("block_start", "2026-10-16T12:15Z")) == 0
        st = churn.load_state()
        assert (st["usage"]["pace"], st["max_opus"], st["usage"]["rate"]["headroom"]) == ("rate", 2, 0.85)
        assert st["usage"]["block_start"] == "2026-10-16T12:15Z"
        assert "[owner] config max_opus 1 -> 2 (test)" in churn.LOG.read_text()
        for k, v in [("pace", "fast"), ("max_opus", "9"), ("rate.headroom", "2"), ("nope", "1"), ("block_start", "soon")]:
            with pytest.raises(SystemExit):
                churn.cmd_config(self.ns(k, v))
        capsys.readouterr()
        churn.cmd_config(self.ns())
        assert "max_opus = 2" in capsys.readouterr().out

    def test_bad_max_opus_is_quarantined(self, churn):
        put(churn, max_opus="lots")
        st = churn.load_state()
        assert st["max_opus"] == 1 and st["quarantine"][-1]["where"] == "max_opus"


# ---------------------------------------------------------------- a resumed worker updates its existing PR (#5237)
def _git_wt(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    for cmd in (["init", "-q", "-b", "churn/4174-20261016T0835Z"], ["commit", "-q", "--allow-empty", "-m", "a"]):
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", *cmd], check=True)
    sha = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return wt, sha


def test_worktree_pr_finds_a_pr_pushed_from_the_worktree_under_another_branch_name(churn, tmp_path, monkeypatch):
    wt, sha = _git_wt(tmp_path)
    prs = [{"number": 9, "head": {"ref": "churn/77-other", "sha": sha}},  # another issue: never matched by ancestry
           {"number": 5237, "head": {"ref": "churn/4174-lgipvs01-linked", "sha": sha}}]
    monkeypatch.setattr(churn, "gh_json", lambda path: prs)
    assert churn.real_worktree_pr(str(wt), 4174) == ("churn/4174-20261016T0835Z", 5237)
    prs[1]["head"]["sha"] = "0" * 40  # not this worktree's commit
    assert churn.real_worktree_pr(str(wt), 4174) == ("churn/4174-20261016T0835Z", None)
    prs.append({"number": 7, "head": {"ref": "churn/4174-20261016T0835Z", "sha": "1" * 40}})  # the branch itself
    assert churn.real_worktree_pr(str(wt), 4174)[1] == 7


def test_a_worker_launched_in_a_worktree_with_an_open_pr_is_told_to_update_it(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(churn, "worktree_pr", lambda wt, issue=None: ("churn/4174-x", 5237))
    monkeypatch.setattr(churn, "gh_json", lambda path: {"head": {"ref": "churn/4174-lgipvs01-linked"}})
    ns = argparse.Namespace(resume_run=None, issue=4174, model="sonnet", task="RESUME", brief="carry on", brief_file=None,
                            worktree=str(tmp_path), branch=None, repo=None, force=True, lane=None, plan=False,
                            check_of=None)
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "churn/4174-x\n", ""))
    assert churn.cmd_worker(ns) == 0
    prompt = next(churn.RUNS.iterdir()).joinpath("prompt.md").read_text()
    assert prompt.startswith("THIS WORK IS ALREADY OPEN AS PR #5237") and "HEAD:churn/4174-lgipvs01-linked" in prompt
    assert "never rebase" in prompt and prompt.endswith("carry on" + churn.FILE_CAP_LAUNCH_NOTE)


# ---------------------------------------------------------------- CI noise never becomes a PR-fix item (2026-10-16)
SNAP_RED = {"7": {"state": "open", "head": "h7", "branch": "churn/70-x", "labels": ["shepherd:needs-fix"],
                  "mergeable_state": "blocked"},
            "8": {"state": "open", "head": "h8", "branch": "churn/80-x", "labels": [], "mergeable_state": "dirty"}}


@pytest.mark.parametrize("kinds,queued", [(["infra", "main"], False), (["flake", "real"], True), ([], False), (None, True)])
def test_a_red_pr_gets_a_fix_item_only_for_a_real_failure(churn, kinds, queued):
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    calls = []
    added = churn.queue_pr_fixes(st, SNAP_RED, triage=lambda n: calls.append(n) or kinds)
    prs = {q["pr"] for q in st["queue"]}
    assert (7 in prs) == queued and 8 in prs and calls == [7]  # a conflict is always a worker's job, no triage
    if kinds == ["infra", "main"]:
        assert st["prs"][0]["flake_head"] == "h7" and "noise:#7 (infra, main)" in added
        assert churn.queue_pr_fixes(st, SNAP_RED, triage=lambda n: 1 / 0) == []  # marked: not re-judged every tick
    if queued:
        assert next(q for q in st["queue"] if q["pr"] == 7)["head"] == "h7"


def test_a_pr_fix_item_is_dropped_once_its_pr_moves_on(churn):
    st = {"queue": [{"issue": 70, "pr": 7, "auto": "pr-fix", "head": "h7"}, {"issue": 80, "pr": 8, "auto": "pr-fix"},
                    {"issue": 90, "pr": 7, "task": "owner item"}]}
    snap = {"7": {"state": "open", "head": "NEW"}, "8": {"state": "open", "head": "h8"}}
    assert churn.prune_pr_fixes(st, snap) == ["#7"]
    assert [q["issue"] for q in st["queue"]] == [80, 90]  # no recorded head: kept; a hand-queued item: kept


# ---------------------------------------------------------------- small re-reviews go to Sonnet (2026-10-16)
def _git(wt, *args):
    return subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_small_delta_counts_only_the_prs_own_code_since_the_reviewed_head(churn, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "pr")
    (wt / "mod.py").write_text("x = 1\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "base")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    reviewed = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "-b", "main-side", "origin/main")  # main moves on: a big change PR didn't write
    (wt / "big.py").write_text("y = 2\n" * 500)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "main work")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(wt, "checkout", "-q", "pr")
    _git(wt, "merge", "-q", "--no-edit", "origin/main")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_mod.py").write_text("def test_x():\n    assert True\n" * 20)
    (wt / "mod.py").write_text("x = 2\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "fix")
    why = churn.small_delta(str(wt), reviewed)
    assert why and "2 code + 40 test/data lines" in why  # main's 500 lines are not the PR's change
    (wt / "mod.py").write_text("x = 3\n" * 40)
    _git(wt, "commit", "-q", "-am", "big")
    assert churn.small_delta(str(wt), reviewed) is None
    assert churn.small_delta(str(wt), "0" * 40) is None  # an unknown head: Opus


def test_the_tick_runs_on_sonnet_when_every_pending_report_is_a_small_re_review(churn):
    put(churn, reports_pending=[{"run_id": "r1", "issue": 7, "model": "sonnet", "status": "done", "report": "x",
                                 "review_model": "sonnet", "review_why": "small delta since reviewed head ab: 2 code"}],
        workers_paused=True)
    reasons, model = churn.gate(churn.load_state(), {"verdict": "GREEN", "free_slots": 0}, [], {}, {})
    assert model == "sonnet" and "small delta since reviewed head" in reasons[-1]


# ---------------------------------------------------------------- model-free pre-review check (2026-10-16)
GOOD_BODY = "Part of #1.\n\n## Class\n| member | status |\n|---|---|\n| a | handled |\n\n**Sibling gaps**: none, every member handled here." + " ." * 40


def _repo_with_conflict(tmp_path, conflict=True, workflow=False):
    wt = tmp_path / "wt"
    wt.mkdir(parents=True)
    _git(wt, "init", "-q", "-b", "pr")
    (wt / "f.txt").write_text("base\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "base")
    _git(wt, "checkout", "-q", "-b", "m")
    (wt / "f.txt").write_text("main\n" if conflict else "base\n")
    (wt / "g.txt").write_text("main only\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "main")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(wt, "checkout", "-q", "pr")
    (wt / "f.txt").write_text("pr\n" if conflict else "base\n")
    if workflow:
        (wt / ".github" / "workflows").mkdir(parents=True)
        (wt / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (wt / "h.txt").write_text("pr work\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "pr")
    return wt


def test_precheck_finds_the_mechanical_send_back_reasons(churn, tmp_path):
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    wt = _repo_with_conflict(tmp_path, conflict=True, workflow=True)
    red = lambda: subprocess.CompletedProcess([], 1, "PASS  lint 0s\nFAIL  audits 5s\n", "")  # noqa: E731
    probs = churn.precheck_problems({"worktree": str(wt), "allow_workflows": False}, "", gates=red)
    assert len(probs) == 4
    assert "conflicts with main in f.txt" in probs[0] and ".github/workflows/ci.yml" in probs[1]
    assert "PR body" in probs[2] and "FAIL  audits" in probs[3]
    clean = _repo_with_conflict(tmp_path / "b", conflict=False, workflow=True)
    assert churn.precheck_problems({"worktree": str(clean), "allow_workflows": True}, GOOD_BODY, gates=ok) == []
    assert churn.precheck_problems({"worktree": str(clean)}, GOOD_BODY, gates=ok) == []  # launched before the flag: unknown


def test_precheck_sends_back_an_engine_change_without_its_local_pass(churn, tmp_path, monkeypatch):
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    monkeypatch.setattr(churn, "RUNS", tmp_path / "runs")
    wt = _repo_with_conflict(tmp_path, conflict=False)

    def probs(**meta):
        return churn.precheck_problems({"worktree": str(wt), **meta}, GOOD_BODY, gates=ok)

    assert probs() == []  # a branch older than the tool
    tool = wt / churn.ENGINE_CHECK
    tool.parent.mkdir(parents=True)
    refuse = "import sys\nassert sys.argv[1:] == ['--status']\nprint('this branch changes the engine and has no local pass')\nsys.exit(1)\n"
    tool.write_text(refuse)
    assert probs(task="slice 1") == ["this branch changes the engine and has no local pass"]
    # a branch with no snapshots may leave them to its golden group; one that commits them may not
    tool.write_text("import sys\nif '--owed' in sys.argv: sys.exit(0)\nprint('this branch changes the engine and has no local pass')\nsys.exit(1)\n")
    assert probs(task="slice 1") == []
    snapshot = wt / "tests/golden_master_audit/a.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("{}\n")
    _git(wt, "add", "tests/golden_master_audit/a.json")
    _git(wt, "commit", "-q", "-m", "a snapshot")
    assert len(probs(task="slice 1")) == 1
    tool.write_text(refuse)
    # a fix on an open PR is not held to it, nor is that fix's own send-back; a new PR's send-back is
    fix = "Fix PR #9 (churn/7-a): conflicts with main"
    for rid, task in (("7-fix", fix), ("7-new", "slice 1")):
        (tmp_path / "runs" / rid).mkdir(parents=True)
        (tmp_path / "runs" / rid / "meta.json").write_text(json.dumps({"run_id": rid, "task": task}))
    assert probs(task=fix) == [] and probs(task="again", precheck_of="7-fix") == []
    assert len(probs(task="again", precheck_of="7-new")) == 1 and len(probs(task="again", resume_of="7-new")) == 1
    assert len(probs(task="next slice", continue_of="7-fix", resume_of="7-fix")) == 1  # new work in a warm session
    assert probs(task="RESCUE (Fix PR #9, Opus): back again") == [] and probs(task="PR-fix #9: conflicts with main") == []
    for new_pr in ("Fold companion PRs (#5): conflicts", "Rebless batch (#5): conflicts", "REGRAFT (PR #9): conflicts"):
        assert len(probs(task=new_pr)) == 1
    monkeypatch.setitem(churn.HOST, "engine_check", False)
    assert probs(task="slice 1") == []  # a host that cannot run the check
    monkeypatch.delitem(churn.HOST, "engine_check")
    tool.write_text("raise SystemExit('broken')\n")
    assert probs(task="slice 1") == []  # a broken tool is logged, not blamed on the PR
    assert "engine check status could not be read" in churn.LOG.read_text()
    tool.write_text("print('ok: nothing to check')\n")
    assert probs(task="slice 1") == []


def test_precheck_holds_the_file_cap_unless_the_body_states_an_exception(churn, tmp_path):
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    wt = _repo_with_conflict(tmp_path, conflict=False)  # h.txt is data: regenerated, not counted
    for name in ("a.py", "b.py", "c.py", "d.py", "tests/test_a.py", "docs/a.md"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x\n")
    for name in ("tests/golden_master_audit/x.py", "tests/equivalence/det_sweep_coverage/c.json", "ledger.md"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("generated\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "six hand-written files")
    probs = churn.precheck_problems({"worktree": str(wt)}, GOOD_BODY, gates=ok)
    assert len(probs) == 1 and "touches 6 hand-written files, over the 5-file rule" in probs[0]
    assert "golden_master" not in probs[0] and "ledger" not in probs[0]
    # the worker's own exception line no longer counts (2026-11-13): 15 of 16 large PRs wrote it for themselves
    stated = GOOD_BODY + "\n\n**File-cap exception:** atomic rename"
    own = churn.precheck_problems({"worktree": str(wt), "task": "slice 3"}, stated, gates=ok)
    assert len(own) == 1 and "counts only when the task granted one" in own[0]
    # ... it counts when the launcher granted it in the task, and the body still has to state it
    granted = {"worktree": str(wt), "task": "rename the module." + churn.FILE_CAP_GRANT_NOTE}
    assert churn.precheck_problems(granted, stated, gates=ok) == []
    assert len(churn.precheck_problems(granted, GOOD_BODY, gates=ok)) == 1
    # ... and a fix run on the same branch keeps the first run's grant
    runs = tmp_path / "runs"
    (runs / "7-a").mkdir(parents=True)
    (runs / "7-a" / "meta.json").write_text(json.dumps({"issue": 7, "branch": "churn/7-a", "task": granted["task"]}))
    fix = {"worktree": str(wt), "task": "Fix PR #9: conflicts with main", "issue": 7, "branch": "churn/7-a"}
    assert churn.file_cap_granted(fix, runs) and not churn.file_cap_granted({**fix, "branch": "churn/7-b"}, runs)
    (wt / "docs/a.md").unlink()
    _git(wt, "commit", "-qam", "five")
    assert churn.precheck_problems({"worktree": str(wt)}, GOOD_BODY, gates=ok) == []


def test_doc_refs_fixes_are_listed_inline_or_as_bullets(churn):
    """gitgalaxy#7625: the PR body names the doc-refs fixes under `Doc-refs fixes:`."""
    assert churn.doc_refs_listed("x\n\nDoc-refs fixes: `README.md`, docs/ci.md\n") == ["README.md", "docs/ci.md"]
    body = "**Doc-refs fixes:**\n- `docs/agents/a.md` (renamed path)\n* CLAUDE.md\n\nRemaining slices: x.py"
    assert churn.doc_refs_listed(body) == ["docs/agents/a.md", "CLAUDE.md"]  # the list ends at the first non-bullet
    assert churn.doc_refs_listed("## Doc-refs fixes:\n- a.md\n- a.md") == ["a.md"]
    assert churn.doc_refs_listed("no such section; Doc-refs fixes mentioned mid-line: a.md") == []


def test_doc_refs_exemption_is_markdown_only_small_and_all_or_nothing(churn):
    num = {"README.md": 3, "docs/ci.md": 10, "docs/big.md": 11, "a.py": 2}
    assert churn.doc_refs_exempt(["README.md", "docs/ci.md"], num) == ({"README.md", "docs/ci.md"}, None)
    got, why = churn.doc_refs_exempt(["README.md", "a.py"], num)  # one .py: nothing is exempt
    assert got == set() and "non-markdown a.py" in why
    got, why = churn.doc_refs_exempt(["README.md", "docs/big.md"], num)
    assert got == set() and "docs/big.md (11 lines)" in why
    got, why = churn.doc_refs_exempt(["docs/other.md"], num)
    assert got == set() and "does not change" in why
    assert churn.doc_refs_exempt([], num) == (set(), None)


def test_precheck_skips_listed_doc_refs_fixes_in_the_file_cap(churn, tmp_path):
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    wt = _repo_with_conflict(tmp_path, conflict=False)
    for name in ("a.py", "b.py", "c.py", "d.py", "tests/test_a.py", "docs/a.md"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "five plus a one-line doc fix")
    assert churn.precheck_problems({"worktree": str(wt)}, GOOD_BODY + "\n\nDoc-refs fixes: `docs/a.md`", gates=ok) == []
    probs = churn.precheck_problems({"worktree": str(wt)}, GOOD_BODY + "\n\nDoc-refs fixes: `docs/a.md`, `a.py`",
                                    gates=ok)
    assert len(probs) == 1 and "touches 6 hand-written files" in probs[0] and "non-markdown a.py" in probs[0]
    (wt / "docs/a.md").write_text("".join(f"line {k}\n" for k in range(12)))
    _git(wt, "commit", "-qam", "the doc edit grows past a doc-refs fix")
    probs = churn.precheck_problems({"worktree": str(wt)}, GOOD_BODY + "\n\nDoc-refs fixes: `docs/a.md`", gates=ok)
    assert len(probs) == 1 and "docs/a.md (12 lines)" in probs[0]


def test_precheck_fails_an_internal_only_name_without_echoing_it(churn, tmp_path, monkeypatch, capsys):
    # promoter-bot-private#2. Made-up names only: the real list lives in the private repo and never in this one.
    lst = tmp_path / "names.txt"
    lst.write_text("# internal only\nzorkport\nmy-fake-doom\n\n")
    monkeypatch.setitem(churn._CFG, "internal_names", str(lst))
    assert churn.internal_names() == ["zorkport", "my-fake-doom"]
    assert churn.internal_names(tmp_path / "missing.txt") == []  # no private checkout: no check
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    wt = _repo_with_conflict(tmp_path / "a", conflict=False)
    (wt / "docs.md").write_text("intro\nPorts like ZorkPort show it.\nmy-fake-doom-cc is public\n")
    (wt / "t.py").write_text('X = "zorkport/src"\n')
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "names")
    body = GOOD_BODY + "\nseen in my-fake-doom too"
    probs = churn.precheck_problems({"worktree": str(wt)}, body, gates=ok)
    assert len(probs) == 2 and "docs.md:2, t.py:1" in probs[0] and "PR body line 9" in probs[1]
    assert not any(n in p.lower() for p in probs for n in ("zorkport", "my-fake-doom"))  # GitHub-visible: name-free
    assert "docs.md:2: ZorkPort" in capsys.readouterr().out  # the local precheck.log has the detail
    clean = _repo_with_conflict(tmp_path / "b", conflict=False)
    assert churn.precheck_problems({"worktree": str(clean)}, GOOD_BODY, gates=ok) == []


def test_added_lines_keeps_new_file_line_numbers(churn):
    diff = ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -3,0 +4,2 @@\n+one\n+two\n@@ -9 +11 @@\n-old\n+new\n"
            "diff --git a/y b/y\n--- a/y\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n")
    assert churn.added_lines(diff) == [("x", 4, "one"), ("x", 5, "two"), ("x", 11, "new")]


def test_a_failed_precheck_sends_the_run_back_once_then_goes_to_review(churn, monkeypatch):
    sent, nudged = [], []
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": GOOD_BODY})
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, body: ["pr_gates --fast is red: FAIL  audits"])
    monkeypatch.setattr(churn, "cmd_worker", lambda ns: sent.append(ns) or 0)
    monkeypatch.setattr(churn, "nudge_tick", lambda: nudged.append(1))
    for rid, lineage in (("r1", None), ("r2", "r1")):
        (churn.RUNS / rid).mkdir(parents=True)
        (churn.RUNS / rid / "meta.json").write_text(json.dumps({"run_id": rid, "pr": 7, "worktree": "/x", "precheck_of": lineage}))
    put(churn, reports_pending=[{"run_id": "r1", "issue": 7, "status": "done", "report": "x", "precheck": "pending"},
                                {"run_id": "r2", "issue": 7, "status": "done", "report": "x", "precheck": "pending"}])
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    assert [ns.resume_run for ns in sent] == ["r1"] and sent[0].precheck_of == "r1" and "FAIL  audits" in sent[0].message
    assert [e["run_id"] for e in churn.load_state()["reports_pending"]] == ["r2"]  # r1 left for its resumed run
    churn.cmd_precheck(argparse.Namespace(run_id="r2"))  # the resumed run failed again: review, not another loop
    e = churn.load_state()["reports_pending"][0]
    assert len(sent) == 1 and e["precheck"] == "fail" and "FAIL  audits" in e["precheck_problems"] and nudged


def test_a_precheck_that_ends_after_the_review_sends_nothing_back(churn, monkeypatch):
    sent = []
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": GOOD_BODY})
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, body: ["pr_gates --fast is red: FAIL  derived"])
    monkeypatch.setattr(churn, "cmd_worker", lambda ns: sent.append(ns) or 0)
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    (churn.RUNS / "r1").mkdir(parents=True)
    (churn.RUNS / "r1" / "meta.json").write_text(json.dumps({"run_id": "r1", "pr": 7, "worktree": "/x"}))
    put(churn, reports_pending=[])  # `review done r1` ran while the check waited for the heavy slot
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    assert sent == []


REPORT_LIST = """## Worker's final report

**What changed:** one paragraph.

**Sibling gaps:**
- No burned crucible program needs a LENGERR scenario beyond slice 1.
- GenApp `LGUCVS01`: LENGERR on READ UPDATE is still refused by name.

The handoff note was not written.
"""
REPORT_INLINE = """**Remaining slices:** none.

**Sibling gaps:** none beyond those two.

**Class** (paragraph-dispatch shape)
| Member | Status |
|---|---|
| A | fixed |

I saved a handoff note.
"""


def test_report_class_sections_takes_the_workers_own_paragraphs(churn):
    sec = churn.report_class_sections(REPORT_LIST)
    assert sec.startswith("**Sibling gaps:**\n- No burned") and "LGUCVS01" in sec and "handoff" not in sec
    sec = churn.report_class_sections(REPORT_INLINE)
    assert sec == ("**Sibling gaps:** none beyond those two.\n\n**Class** (paragraph-dispatch shape)\n| Member | Status |"
                   "\n|---|---|\n| A | fixed |")
    assert churn.report_class_sections("**What changed:** x\n\nNo sections here.\n") == ""
    assert churn.report_class_sections("**Classification:** y\n") == ""  # another word, not the class


def test_the_precheck_fills_the_class_section_from_the_report_instead_of_a_send_back(churn, monkeypatch):
    body = "Part of #7.\n\n## What\n" + "A real change description. " * 8
    assert not churn.body_has_class_section(body)
    new = churn.body_with_report_sections(body, REPORT_LIST)
    assert new.startswith(body.rstrip()) and "## Class / Sibling gaps" in new and churn.body_has_class_section(new)
    assert churn.body_with_report_sections(body, "no sections") is None
    edits = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: edits.append((cmd, kw)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert churn.fill_class_section({"pr": 7}, body, REPORT_LIST, names=[])
    assert edits[0][0][:4] == ["gh", "api", "-X", "PATCH"] and edits[0][0][4].endswith("/pulls/7")
    assert json.loads(edits[0][1]["input"])["body"] == new
    assert not churn.fill_class_section({"pr": 7}, body, REPORT_LIST, names=["lgucvs01"])  # a copied internal name: no
    assert len(edits) == 1
    # end to end: the only problem was the class table, so no send-back run starts and the review gets it as a pass
    sent = []
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": body})
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, b: [churn.NO_CLASS_TABLE])
    monkeypatch.setattr(churn, "internal_names", lambda: [])
    monkeypatch.setattr(churn, "cmd_worker", lambda ns: sent.append(ns) or 0)
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    (churn.RUNS / "r1").mkdir(parents=True)
    (churn.RUNS / "r1" / "meta.json").write_text(json.dumps({"run_id": "r1", "pr": 7, "worktree": "/x"}))
    (churn.RUNS / "r1" / "report.md").write_text(REPORT_LIST)
    put(churn, reports_pending=[{"run_id": "r1", "issue": 7, "status": "done", "report": "x", "precheck": "pending"}])
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    assert not sent and churn.load_state()["reports_pending"][0]["precheck"] == "pass"
    assert json.loads((churn.RUNS / "r1" / "precheck.json").read_text())["filled"]
    # no sections in the report: the send-back stands
    (churn.RUNS / "r2").mkdir(parents=True)
    (churn.RUNS / "r2" / "meta.json").write_text(json.dumps({"run_id": "r2", "pr": 8, "worktree": "/x"}))
    (churn.RUNS / "r2" / "report.md").write_text("nothing")
    put(churn, reports_pending=[{"run_id": "r2", "issue": 8, "status": "done", "report": "x", "precheck": "pending"}])
    churn.cmd_precheck(argparse.Namespace(run_id="r2"))
    assert len(sent) == 1 and churn.NO_CLASS_TABLE in sent[0].message


def test_a_pending_precheck_holds_its_review_until_the_fuse(churn):
    e = {"run_id": "r1", "issue": 7, "status": "done", "report": "x", "precheck": "pending", "precheck_at": churn.iso(churn.now())}
    put(churn, reports_pending=[e], workers_paused=True)
    assert churn.gate(churn.load_state(), {"verdict": "GREEN", "free_slots": 0}, [], {}, {})[0] == []
    e["precheck_at"] = churn.iso(churn.now() - churn.dt.timedelta(minutes=churn.PRECHECK_FUSE_MIN + 1))
    put(churn, reports_pending=[e], workers_paused=True)
    assert "review: r1" in churn.gate(churn.load_state(), {"verdict": "GREEN", "free_slots": 0}, [], {}, {})[0][0]


# ---------------------------------------------------------------- a declined launch waits without a model (2026-10-16)
def test_a_waiting_item_is_skipped_until_its_run_completes_or_its_time_passes(churn, monkeypatch):
    status = {"s": "in_progress"}
    monkeypatch.setattr(churn, "gh_json", lambda path: {"status": status["s"]})
    put(churn, queue=[item(5133, lane="ci"), item(7)])
    churn.cmd_queue(argparse.Namespace(action="wait", index=0, run=38911788855, minutes=None, note="needs main's artifacts"))
    q = churn.load_state()["queue"]
    assert q[0]["wait_run"] == 38911788855 and churn.waiting(q[0]) == "run 38911788855"
    assert churn.pick_item(churn.load_state(), {}, "calm")[1]["issue"] == 7  # the gate offers the next item instead
    status["s"] = "completed"
    churn._RUN_DONE.clear()  # a new gate pass
    assert churn.waiting(q[0]) is None and churn.pick_item(churn.load_state(), {}, "calm")[1]["issue"] == 5133
    x = {"wait_until": churn.iso(churn.now() + churn.dt.timedelta(minutes=30)), "wait_set": churn.iso(churn.now())}
    assert churn.waiting(x).startswith("until")
    x["wait_set"] = churn.iso(churn.now() - churn.dt.timedelta(hours=churn.WAIT_MAX_H + 1))
    assert churn.waiting(x) is None  # never stranded
    with pytest.raises(SystemExit, match="queue wait needs"):
        churn.cmd_queue(argparse.Namespace(action="wait", index=0, run=None, minutes=None, note="x"))


# ---------------------------------------------------------------- factory metrics (owner 2026-10-16)
def _card():
    return {"day": "2026-10-15", "merged": [], "churn_merged": [], "opened": 0, "churn_opened": 0,
            "spend": {"workers": 0.0, "ticks": 0.0}, "runs": {"workers": 0, "ticks": 0, "agy": 0}, "total_usd": 0.0,
            "usd_per_merged_churn_pr": None, "issues_created": 0, "issues_closed": 0, "issues_net": 0, "red_main_hours": 0,
            "red_main": [], "statuses": {}, "agy_trial": {"PASS": 0, "FIXED": 0, "REJECT": 0}, "queue": 0, "queue_owner": 0,
            "stalled": [], "quarantined": 0, "owner_holds": []}


def test_factory_splits_worker_hours_and_reads_holds_pauses_and_latency(churn, tmp_path):
    runs = tmp_path / "runs"
    def meta(rid, start, end, **kw):
        (runs / rid).mkdir(parents=True)
        (runs / rid / "meta.json").write_text(json.dumps({"run_id": rid, "started": start, "finished": end, "task": "t", **kw}))
    meta("a", "2026-10-15T00:00Z", "2026-10-15T04:00Z")                                  # new work 4h
    meta("b", "2026-10-15T05:00Z", "2026-10-15T06:00Z", task="Fix PR #7: conflicts")       # PR fix 1h
    meta("c", "2026-10-15T07:00Z", "2026-10-15T08:00Z", resume_of="a")                     # send-back 1h
    meta("d", "2026-10-14T23:00Z", "2026-10-15T01:00Z", resume_of="a", precheck_of="a")    # precheck retry, 1h inside the day
    meta("e-agy", "2026-10-15T00:00Z", "2026-10-15T09:00Z", backend="agy")                 # agy: not a Claude slot
    log = "\n".join([
        "- 2026-10-15T01:00Z [churn] reaped a (#1 sonnet): done",
        "- 2026-10-15T01:20Z [churn] review done a: merge",
        "- 2026-10-15T02:00Z [churn] CI mode calm -> busy (x)",
        "- 2026-10-15T03:30Z [churn] CI mode busy -> calm (x)",
        "- 2026-10-15T09:00Z [churn] precheck sent back b (PR #7): conflicts",
        "- 2026-10-15T10:00Z [churn] precheck c (PR #7): pass"])
    quiet = "\n".join([
        "- 2026-10-15T10:00Z [churn] paused until 2026-10-15T12:00Z",
        "- 2026-10-15T10:10Z [churn] paused until 2026-10-15T12:00Z",
        "- 2026-10-15T13:00Z [churn] launch held by pace: next #5",
        "- 2026-10-15T14:00Z [churn] quiet (box GREEN: headroom; 1 running, window $3)",
        "- 2026-10-15T14:10Z [churn] quiet (box GREEN: headroom; 2 running, window $3)"])
    merged = [{"created_at": "2026-10-15T00:00:00Z", "merged_at": "2026-10-15T02:00:00Z"}]
    fa = churn.factory(churn.dt.date(2026, 10, 15), {"max_workers": 2}, log, quiet, merged, runs_dir=runs)
    assert fa["worker_hours"] == {"new_work": 4.0, "pr_fix": 1.0, "send_back": 1.0, "precheck_retry": 1.0}
    assert fa["new_work_share"] == round(4 / 7, 3) and fa["slot_use"] == round(7 / 48, 3)
    assert fa["loops_per_merged_pr"] == 2.0  # b and c started that day; d started the day before
    assert fa["precheck"] == {"sent_back": 1, "passed": 1, "failed_again": 0}
    assert fa["paused_hours"] == 2.0 and fa["ci_busy_hours"] == 1.5 and fa["holds"]["pace"] == 1
    assert fa["idle_ticks"] == 1 and fa["review_wait_min_median"] == 20.0 and fa["pr_open_to_merge_h_median"] == 2.0
    md = churn.scorecard_md({**_card(), "factory": fa})
    assert "Factory: 7.0 worker-hours, 57% new work" in md and "1 idle ticks" in md


def test_factory_history_keeps_its_days_and_publishes_one_file(churn, monkeypatch):
    puts = []
    monkeypatch.setattr(churn, "FACTORY_DAYS", 30)
    monkeypatch.setattr(churn, "gh_json", lambda path: {"sha": "abc"})
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: puts.append([*cmd, json.loads(kw["input"])]) or subprocess.CompletedProcess(cmd, 0, "", ""))
    fa = {"worker_hours": {"new_work": 1.0}, "new_work_share": 1.0}
    for i in range(32):
        day = (churn.dt.date(2026, 9, 1) + churn.dt.timedelta(days=i)).isoformat()
        churn.record_factory({"day": day, "factory": fa, "churn_merged": [1, 2], "total_usd": 9.0,
                              "usd_per_merged_churn_pr": 4.5}, push=(i == 31))
    data = json.loads(churn.FACTORY.read_text())
    assert len(data["days"]) == 30 and min(data["days"]) == "2026-09-03" and data["days"]["2026-10-02"]["churn_merged"] == 2
    assert len(puts) == 1 and puts[0][:4] == ["gh", "api", "-X", "PUT"] and puts[0][-1]["sha"] == "abc"
    assert puts[0][-1]["branch"] == "dashboard" and puts[0][4] == f"repos/{churn.DASH_REPO}/contents/factory.json"


def _published(cmd):
    import base64
    return json.loads(base64.b64decode(cmd[-1]["content"]))


def _day(merged, usd, new, fix, mw, slot, wait):
    return {"churn_merged": merged, "usd": usd, "loop_runs": 1, "max_workers": mw, "slot_use": slot,
            "worker_hours": {"new_work": new, "pr_fix": fix}, "precheck": {"passed": 2}, "ci_busy_hours": 1.0,
            "review_wait_min_median": wait, "pr_open_to_merge_h_median": 1.0, "idle_causes": {"owner": 3}}


def test_factory_days_of_two_hosts_add_up_and_one_host_stays_exact():
    import importlib.machinery as m, importlib.util as u  # noqa: E401
    loader = m.SourceFileLoader("churn_combine", str(SCRIPT))
    mod = u.module_from_spec(u.spec_from_loader("churn_combine", loader))
    loader.exec_module(mod)
    a, b = _day(6, 12.0, 3.0, 1.0, 2, 0.5, 10.0), _day(2, 8.0, 1.0, 1.0, 1, 0.25, 30.0)
    out = mod.combine_factory_days({"melek": {"d1": a, "d2": a}, "nyx": {"d2": b}})
    assert out["d1"] == a  # one host: unchanged
    c = out["d2"]
    assert c["churn_merged"] == 8 and c["usd"] == 20.0 and c["usd_per_merged_churn_pr"] == 2.5
    assert c["worker_hours"] == {"new_work": 4.0, "pr_fix": 2.0} and c["new_work_share"] == round(4 / 6, 3)
    assert c["max_workers"] == 3 and c["slot_use"] == round((0.5 * 2 + 0.25) / 3, 3) and c["loops_per_merged_pr"] == 0.25
    assert c["precheck"] == {"passed": 4} and c["idle_causes"] == {"owner": 6} and c["ci_busy_hours"] == 1.0
    assert c["review_wait_min_median"] == 15.0 and c["hosts"] == 2


def test_a_day_two_hosts_reported_keeps_its_api_numbers(churn):
    """The dashboard's GitHub API panel lost its bar on every day the second host published: `api` was not combined."""
    a = {**_day(6, 12.0, 3.0, 1.0, 2, 0.5, 10.0), "api": {
        "used_by_hour": {"00": 900, "01": 4444}, "peak_hour": 4444, "readings": 10, "readings_at_zero": 0,
        "churn_calls": 100, "churn_writes": 7, "churn_writes_busiest_hour": 5, "worker_calls": 30, "worker_writes": 2,
        "churn_by_caller": {"ci_occupancy": 60, "cmd_pr": 40}, "worker_top_runs": {"worker:1": 30}}}
    b = {**_day(2, 8.0, 1.0, 1.0, 1, 0.25, 30.0), "api": {
        "used_by_hour": {"00": 1200, "02": 50}, "peak_hour": 1200, "readings": 4, "readings_at_zero": 2,
        "churn_calls": 20, "churn_writes": 1, "churn_writes_busiest_hour": 1, "worker_calls": 0, "worker_writes": 0,
        "churn_by_caller": {"ci_occupancy": 20}, "worker_top_runs": {}}}
    api = churn.combine_factory_days({"melek": {"d": a}, "nyx": {"d": b}})["d"]["api"]
    assert api["used_by_hour"] == {"00": 1200, "01": 4444, "02": 50} and api["peak_hour"] == 4444
    assert api["readings"] == 14 and api["readings_at_zero"] == 2 and api["churn_calls"] == 120
    assert api["churn_by_caller"] == {"ci_occupancy": 80, "cmd_pr": 40} and api["churn_writes_busiest_hour"] == 5
    # a host with no readings that day (paused, or an older build) leaves the other host's numbers as they are
    quiet = churn.combine_factory_days({"melek": {"d": a}, "nyx": {"d": _day(2, 8.0, 1.0, 1.0, 1, 0.25, 30.0)}})["d"]
    assert quiet["api"]["peak_hour"] == 4444 and quiet["api"]["churn_calls"] == 100
    none = churn.combine_factory_days({"melek": {"d": _day(1, 1.0, 1.0, 1.0, 1, 0.5, 1.0)}, "nyx": {"d": _day(1, 1.0, 1.0, 1.0, 1, 0.5, 1.0)}})
    assert "api" not in none["d"]


def test_publishing_replaces_only_this_hosts_days(churn, monkeypatch):
    import base64
    remote = {"hosts": {"melek": {"d1": _day(6, 12.0, 3.0, 1.0, 2, 0.5, 10.0)}}, "days": {}}
    cur = {"sha": "s1", "content": base64.b64encode(json.dumps(remote).encode()).decode()}
    puts = []
    monkeypatch.setattr(churn, "HOST_ID", "nyx")
    monkeypatch.setattr(churn, "gh_json", lambda path: cur)
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: puts.append([*cmd, json.loads(kw["input"])]) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert churn.push_factory({"updated": "t", "days": {"d1": _day(2, 8.0, 1.0, 1.0, 1, 0.25, 30.0)}})
    out = _published(puts[0])
    assert set(out["hosts"]) == {"melek", "nyx"} and out["hosts"]["melek"] == remote["hosts"]["melek"]
    assert out["days"]["d1"]["churn_merged"] == 8 and puts[0][-1]["sha"] == "s1"


def test_a_factory_file_over_the_argument_limit_goes_on_stdin(churn, monkeypatch):
    calls = []
    monkeypatch.setattr(churn, "gh_json", lambda path: {"sha": "s1", "content": ""})
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: calls.append((cmd, kw)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert churn.push_factory({"updated": "t", "days": {"d1": {"note": "x" * 200_000}}})
    cmd, kw = calls[0]
    assert max(map(len, cmd)) < 1000 and len(kw["input"]) > 200_000  # 2026-10-30: `limits` took it past Linux's 128 KB


def test_a_pre_host_file_is_kept_as_legacy_and_a_lost_race_is_retried(churn, monkeypatch):
    import base64
    flat = {"days": {"d0": _day(1, 1.0, 1.0, 0.0, 2, 0.1, 5.0)}}
    reads = iter([{"sha": "s1", "content": base64.b64encode(json.dumps(flat).encode()).decode()}] * 2)
    puts = []
    monkeypatch.setattr(churn, "HOST_ID", "nyx")
    monkeypatch.setattr(churn, "gh_json", lambda path: next(reads))
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: puts.append([*cmd, json.loads(kw["input"])]) or subprocess.CompletedProcess(
        cmd, 1 if len(puts) == 1 else 0, "", "HTTP 409: factory.json does not match s1"))
    assert churn.push_factory({"updated": "t", "days": {}})
    assert len(puts) == 2 and _published(puts[1])["hosts"]["_legacy"] == flat["days"]


def test_with_a_host_id_the_scorecard_counts_only_this_hosts_churn_prs(churn, monkeypatch, tmp_path):
    (tmp_path / "churn-runs" / "1-a").mkdir(parents=True)
    (tmp_path / "churn-runs" / "1-a" / "meta.json").write_text(json.dumps({"branch": "churn/1-a"}))
    monkeypatch.setattr(churn, "RUNS", tmp_path / "churn-runs")
    monkeypatch.setitem(churn._CFG, "host_id", "nyx")
    t = "2026-10-13T03:00:00Z"
    pulls = [{"number": n, "head": {"ref": ref}, "merged_at": t, "created_at": t, "updated_at": t}
             for n, ref in ((1, "churn/1-a"), (2, "churn/2-other-host"))]
    gh = lambda path: (pulls if path.endswith("&page=1") else []) if "/pulls" in path else (  # noqa: E731
        {"total_count": 0} if path.startswith("search") else [])
    c = churn.scorecard(dt.date(2026, 10, 13), {"usage": {"log": []}}, gh=gh, log_text="")
    assert c["merged"] == [1, 2] and c["churn_merged"] == [1]


def test_a_send_back_at_the_current_head_requeues_its_fix_until_the_head_moves(churn):
    # 2026-10-16: #5204 was sent back, its fix item was dropped as "clean", the head never moved -> 5 items idled ~20 h
    st = {"prs": [{"number": 5204, "issue": 5092, "reviewed_head": "97b44ae8a6f1aa", "verdict": "send-back",
                   "note": "fix the X22 typo"}], "queue": [], "running": []}
    snap = {"5204": pr(head="97b44ae8a6f1", branch="churn/5092-x")}
    assert churn.queue_pr_fixes(st, snap) == ["#5204"]
    q = st["queue"][0]
    assert q["pr"] == 5204 and "review sent it back" in q["task"] and "X22 typo" in q["task"]
    st["queue"] = []
    snap["5204"]["head"] = "0123456789ab"  # pushed: the next review judges the new head
    assert churn.queue_pr_fixes(st, snap) == []


def test_idle_causes_name_why_each_queue_item_could_not_launch(churn):
    st = {"prs": [], "running": [], "queue": [
        {"issue": 1, "after_prs": [5204]}, {"issue": 2, "after_prs": [5204, 5211]}, {"issue": 3, "lane": "backfill"},
        {"issue": 4, "needs_owner": True}, {"issue": 5, "backend": "agy"},
        {"issue": 6, "wait_until": "2999-01-01T00:00Z", "wait_set": churn.iso(churn.now())}]}
    snap = {"5204": {"state": "open", "head": "a"}, "5211": {"state": "closed", "head": "b"}}
    out = churn.idle_causes(st, snap, "calm")
    assert out.startswith("idle: blocked 2 (#5204x2)") and "backfill-calm 1" in out and "owner 1" in out
    assert "agy 1" in out and "wait 1" in out
    assert churn.idle_causes({**st, "queue": [{"issue": 7}]}, snap, "busy") == "idle: ci-admission 1"
    assert churn.idle_causes({**st, "queue": [{"issue": 7}], "ci_admission": {"admit": 0, "room_rm": -40}}, snap,
                             "busy") == "idle: ci-admission 1 (room -40 runner-min)"
    assert churn.idle_causes({**st, "queue": []}, snap, "calm") == "idle: empty"


def test_factory_totals_idle_hours_causes_and_blockers(churn, tmp_path):
    quiet = "\n".join([
        "- 2026-10-15T10:00Z [churn] quiet (box GREEN: headroom; 0 running, window $3) idle: blocked 5 (#5204x5 #5236x2), backfill-calm 9",
        "- 2026-10-15T10:10Z [churn] quiet (box GREEN: headroom; 0 running, window $3) idle: blocked 4 (#5204x4), wait 1",
        "- 2026-10-15T11:30Z [churn] quiet (box GREEN: headroom; 0 running, window $3) idle: empty",
        "- 2026-10-15T12:00Z [churn] quiet (box GREEN: headroom; 0 running, window $3)"])
    fa = churn.factory(churn.dt.date(2026, 10, 15), {"max_workers": 2}, "", quiet, [], runs_dir=tmp_path)
    assert fa["idle_ticks"] == 4 and fa["idle_hours"] == round((10 + 30 + 30 + 30) / 60, 2)
    assert fa["idle_causes"] == {"blocked": 2, "backfill-calm": 1, "wait": 1, "empty": 1}
    assert fa["idle_blockers"] == {"#5204": 2, "#5236": 1}
    md = churn.scorecard_md({**_card(), "factory": {**fa, "worker_hours": {"new_work": 0.0, "pr_fix": 0.0, "send_back": 0.0,
                                                                            "precheck_retry": 0.0}}})
    assert "~1.7h; blocked 2" in md and "blocked behind #5204 2" in md


def test_ci_busy_hours_keep_a_flip_inside_one_minute_in_log_order(churn, tmp_path):
    log = "\n".join(["- 2026-10-15T10:00Z [churn] CI mode calm -> busy (held)",
                     "- 2026-10-15T10:00Z [churn] CI mode busy -> calm (room)"])
    fa = churn.factory(churn.dt.date(2026, 10, 15), {"max_workers": 2}, log, "", [], runs_dir=tmp_path)
    assert fa["ci_busy_hours"] == 0  # sorted on the text, the second line came first and read as busy since midnight


def _limits(churn, quiet, max_workers=2, log=""):
    lo = churn.dt.datetime(2026, 10, 15, tzinfo=churn.dt.timezone.utc)
    return churn.limits_day(lo, lo + churn.dt.timedelta(hours=2), churn._log_events(log, quiet), max_workers)


def _at(minute, rest):
    return f"- 2026-10-15T{minute // 60:02d}:{minute % 60:02d}Z [churn] {rest}"


def test_limits_take_the_first_thing_that_would_start_a_worker(churn):
    green = "quiet (box GREEN: headroom; {} running, window $3)"
    assert _limits(churn, _at(0, green.format(2)))["minutes"] == {"code-gen": 31, "unknown": 89}  # a reading lasts 30 min
    both = green.format(1) + " idle: ci-admission 3 (room 5 runner-min), owner 2"
    assert _limits(churn, _at(0, both))["minutes"]["ci"] == 31  # CI first: work is ready behind it
    assert _limits(churn, _at(0, green.format(1) + " idle: owner 2"))["minutes"]["owner"] == 31
    assert _limits(churn, _at(0, green.format(1) + " idle: blocked 5 (#1x5), wait 1"))["minutes"]["no-work"] == 31
    assert _limits(churn, _at(0, green.format(1) + " idle: empty"))["minutes"]["no-work"] == 31
    assert _limits(churn, _at(0, "quiet (box RED: load; 1 running, window $3) idle: owner 2"))["minutes"]["box"] == 31
    assert _limits(churn, _at(0, green.format(1)))["minutes"]["unknown"] == 120  # a free slot and no reason logged
    busy = _limits(churn, _at(0, green.format(1)), log=_at(0, "CI mode calm -> busy (held)"))
    assert busy["minutes"]["ci"] == 31


def test_limits_put_a_pause_first_and_a_pace_hold_after_full_slots(churn):
    paused = _limits(churn, "", log=_at(30, "paused until 2026-10-15T01:00Z"))
    assert paused["minutes"] == {"unknown": 90, "tokens": 30}  # no quiet lines while paused: the pause still counts
    assert paused["hours"]["00"] == {"unknown": 30, "tokens": 30} and paused["hosts"] == 1
    quiet = _at(0, "quiet (box GREEN: headroom; 1 running, window $3) idle: owner 2")
    held = _limits(churn, quiet, log=_at(0, "launch held by pace: next 1 (opus)"))
    assert held["minutes"]["tokens"] == 6 and held["minutes"]["owner"] == 25
    full = _limits(churn, quiet, max_workers=1, log=_at(0, "launch held by pace: next 1 (opus)"))
    assert full["minutes"] == {"code-gen": 31, "unknown": 89}


def test_limits_add_up_across_hosts(churn):
    a = _day(6, 12.0, 3.0, 1.0, 2, 0.5, 10.0)
    limits = {"hosts": 1, "minutes": {"ci": 60}, "hours": {"10": {"ci": 60}}}
    other = {"hosts": 1, "minutes": {"ci": 30, "owner": 30}, "hours": {"10": {"ci": 30, "owner": 30}}}
    both = churn.combine_factory_days({"melek": {"d1": {**a, "limits": limits}}, "nyx": {"d1": {**a, "limits": other}}})
    assert both["d1"]["limits"] == {"hosts": 2, "minutes": {"ci": 90, "owner": 30}, "hours": {"10": {"ci": 90, "owner": 30}}}
    old = churn.combine_factory_days({"melek": {"d1": {**a, "limits": limits}}, "nyx": {"d1": a}})
    assert old["d1"]["limits"]["hosts"] == 1  # a host without the field isn't counted: the bar stays per host


def test_limits_backfill_keeps_each_days_recorded_cap(churn, monkeypatch, capsys):
    pushed = []
    monkeypatch.setattr(churn, "push_factory", lambda d: pushed.append(d) or True)
    churn.FACTORY.write_text(churn.json.dumps({"days": {"2026-10-15": {"max_workers": 1, "usd": 5.0}}}))
    churn.QUIET_LOG.write_text(_at(0, "quiet (box GREEN: headroom; 1 running, window $3)") + "\n")
    days = [churn.dt.date(2026, 10, 15), churn.dt.date(2026, 10, 14)]
    assert churn.backfill_limits(days, True) == 0
    row = churn.json.loads(churn.FACTORY.read_text())["days"]["2026-10-15"]
    assert row["max_workers"] == 1 and row["usd"] == 5.0  # the day's numbers stay as recorded
    assert row["limits"]["minutes"]["code-gen"] == 31 and len(pushed) == 1  # with today's cap of 2 this would be unknown
    assert "2026-10-14: not recorded, skipped" in capsys.readouterr().out


def _ago(churn, minutes):
    return churn.iso(churn.now() - churn.dt.timedelta(minutes=minutes))


def test_calm_offers_backfill_only_after_the_slots_sat_idle(churn):
    # 2026-10-16: 9 backfill items waited ~6 h of calm idle ticks because backfill was busy-mode only
    snap = {"5204": {"state": "open", "head": "a"}}
    st = {"running": [], "queue": [{"issue": 1, "after_prs": [5204]}, {"issue": 2, "lane": "backfill"}]}
    assert churn.pick_item(st, snap, "calm") == (None, None)  # streak 0: a just-unblocked item may still come
    st["idle_streak"] = 2
    assert churn.pick_item(st, snap, "calm")[1]["issue"] == 2
    assert churn.pick_item({**st, "queue": [{"issue": 3}, *st["queue"]]}, snap, "calm")[1]["issue"] == 3  # normal first
    st["running"] = [{"run_id": "b", "pid": 7, "issue": 9, "lane": "backfill"}]
    assert churn.pick_item(st, snap, "calm") == (None, None)  # backfill_max 1


def test_calm_alone_no_longer_stops_backfill_only_waiting_work_does(churn):
    stopped = []
    (churn.RUNS / "4628-x").mkdir(parents=True)
    (churn.RUNS / "4628-x" / "meta.json").write_text('{"worktree": "/w", "branch": "b"}')
    run = {"run_id": "4628-x", "pid": 7, "issue": 4628, "lane": "backfill", "started": _ago(churn, 60)}
    full = {"verdict": "RED", "free_slots": 0}
    st = {"max_workers": 2, "ci_mode": "calm", "running": [run], "queue": [], "prs": []}
    assert churn.yield_backfill(st, {}, full, stopped.append, mode="calm") == [] and not stopped  # nothing waits
    st["queue"] = [{"issue": 10}]
    assert churn.yield_backfill(st, {}, {"verdict": "GREEN", "free_slots": 1}, stopped.append, mode="calm") == []
    run["started"] = _ago(churn, 10)  # normal work waits the drain window
    assert "draining" in churn.yield_backfill(st, {}, full, stopped.append, mode="calm")[0] and not stopped
    run["started"] = _ago(churn, 60)
    assert churn.yield_backfill(st, {}, full, stopped.append, mode="calm")[0].startswith("preempted") and stopped


def _run(churn, rid, **meta):
    (churn.RUNS / rid).mkdir(parents=True, exist_ok=True)
    (churn.RUNS / rid / "meta.json").write_text(json.dumps({"run_id": rid, **meta}))


def test_selfcheck_runs_the_precheck_for_this_worktree_before_a_pr_exists(churn, tmp_path, monkeypatch, capsys):
    """2026-10-28: ~3 send-back runs a day on nyx were the 5-file rule, found only after the PR was open."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _run(churn, "6693-a", issue=6693, worktree=str(wt), started="2026-10-28T10:00Z", allow_workflows=False)
    _run(churn, "6693-b", issue=6693, worktree=str(wt), started="2026-10-28T11:00Z", allow_workflows=True)
    _run(churn, "7-x", issue=7, worktree=str(tmp_path / "other"), started="2026-10-28T12:00Z", allow_workflows=True)
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, f"{wt}\n", ""))
    seen = {}

    def fake(meta, body, gates=None):
        seen.update(meta=meta, body=body, gates=gates() if gates else "pr_gates")
        return [churn.NO_CLASS_TABLE, "touches 7 hand-written files, over the 5-file rule (...)"]
    monkeypatch.setattr(churn, "precheck_problems", fake)
    assert churn.cmd_selfcheck(argparse.Namespace(body=None, gates=False)) == 1
    assert seen["meta"]["allow_workflows"] is True and seen["meta"]["worktree"] == str(wt)  # the newest run here
    assert seen["gates"].returncode == 0  # the slow gates are skipped unless asked
    out = capsys.readouterr().out
    assert "5-file rule" in out and "class table" not in out  # no body given: its check is not judged
    body = tmp_path / "body.md"
    body.write_text("x")
    churn.cmd_selfcheck(argparse.Namespace(body=str(body), gates=True))
    assert seen["body"] == "x" and seen["gates"] == "pr_gates" and "class table" in capsys.readouterr().out
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, body, gates=None: [])
    assert churn.cmd_selfcheck(argparse.Namespace(body=str(body), gates=False)) == 0


def test_a_new_worker_is_told_to_selfcheck_before_opening_its_pr(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(churn, "make_worktree", lambda issue, stamp: (tmp_path, "churn/6693-x"))
    monkeypatch.setattr(churn, "crucible_repo_of", lambda issue: None)
    monkeypatch.setattr(churn, "checklist_note", lambda issue: "")
    ns = argparse.Namespace(resume_run=None, issue=6693, model="sonnet", task="CI", brief="do it", brief_file=None,
                            worktree=None, branch=None, repo=None, force=True, lane=None, plan=False, check_of=None)
    assert churn.cmd_worker(ns) == 0
    assert "churn selfcheck --body" in next(churn.RUNS.iterdir()).joinpath("prompt.md").read_text()


def test_a_held_plan_gates_its_requeued_item_without_a_new_plan_run(churn, tmp_path):
    st = {"held_plans": {"5005-a": {"issue": 5005, "t": churn.iso(churn.now()),
                                    "files": ["det/cics.py", "docs/self_scan/x.md", "docs/ci.md",
                                              "tests/tools/equivalence_cics.py"]}},
          "queue": [item(5005, task="requeued: implement plan of run 5005-a")], "running": [], "prs": []}
    assert churn.held_plan(st, item(5005, task="a later slice of #5005")) == (None, None)  # another slice: not its plan
    churn._INFLIGHT = {"PR #5204": {"det/cics.py", "docs/self_scan/x.md"}, "worker 5005-a": {"tests/tools/equivalence_cics.py"}}
    assert churn.plan_overlap(st, st["queue"][0]) == ["PR #5204: det/cics.py"]  # generated docs ignored, own run ignored
    assert churn.pick_item(st, {}, "calm") == (None, None)
    assert churn.idle_causes(st, {}, "calm") == "idle: plan-overlap 1"
    churn._INFLIGHT = {"PR #5204": {"docs/ci.md"}}  # 2026-11-04: a hand-written doc is a real overlap
    assert churn.plan_overlap(st, st["queue"][0]) == ["PR #5204: docs/ci.md"]
    churn._INFLIGHT = {"PR #5204": {"docs/self_scan/x.md"}}
    assert churn.pick_item(st, {}, "calm")[1]["issue"] == 5005
    assert churn.plan_overlap(st, item(5005, pr=7, task="5005-a")) == []
    assert churn.plan_overlap(st, item(5005, lane="backfill", task="5005-a")) == []
    st["held_plans"]["5005-a"]["t"] = churn.iso(churn.now() - churn.dt.timedelta(hours=49))
    churn._INFLIGHT = {"PR #5204": {"det/cics.py"}}
    assert churn.plan_overlap(st, st["queue"][0]) == []  # aged out


def _impact(churn, monkeypatch, tmp_path, files, live):
    monkeypatch.setattr(churn, "plan_files", lambda text: files)
    monkeypatch.setattr(churn, "inflight_files", lambda rid: live)
    return churn.plan_impact({"run_id": "6072-a", "worktree": str(tmp_path)}, "plan")


@pytest.mark.parametrize("path", ["tests/equivalence/det_sweep_durations.json",
                                  "tests/equivalence/det_sweep_coverage/zecs-zecs001.json",
                                  "tests/equivalence/zecs-zecs001/evidence.json"])
def test_a_regenerated_file_does_not_hold_a_plan(churn, monkeypatch, tmp_path, path):
    """2026-11-01: two ladder plans were held on det_sweep_durations.json alone, and a tick called both harmless."""
    impact = _impact(churn, monkeypatch, tmp_path, [path], {"worker 6072-b": {path}})
    assert impact["hold"] == {} and impact["direct_overlap"] == {"worker 6072-b": [path]}  # the worker is still told


@pytest.mark.parametrize("path", ["tests/equivalence/zecs-zecs001/case.json",  # REGENERATED_RE matches all of these
                                  "tests/equivalence/infeasible_outcomes/zecs-zecs001.json",
                                  "tests/cobol_mainframe/port_blockers.json",
                                  "tests/equivalence/det_sweep_baseline.json",  # takes hand entries with their cause
                                  "tests/tools/equivalence_cics.py"])
def test_a_hand_written_file_still_holds_a_plan(churn, monkeypatch, tmp_path, path):
    impact = _impact(churn, monkeypatch, tmp_path, [path], {"worker 6072-b": {path}})
    assert impact["hold"] == {"worker 6072-b": [path]}


def test_a_mixed_overlap_holds_on_its_hand_written_file_alone(churn, monkeypatch, tmp_path):
    cov, case = "tests/equivalence/det_sweep_coverage/zecs-zecs001.json", "tests/equivalence/zecs-zecs001/case.json"
    impact = _impact(churn, monkeypatch, tmp_path, [cov, case], {"worker 6072-b": {cov, case}, "PR #7": {case}})
    assert impact["hold"] == {"worker 6072-b": [case]}  # an open PR never held a plan


def test_a_regenerated_file_does_not_keep_a_held_plan_waiting(churn):
    cov = "tests/equivalence/det_sweep_coverage/zecs-zecs001.json"
    st = {"held_plans": {"5005-a": {"issue": 5005, "t": churn.iso(churn.now()), "files": [cov]}},
          "queue": [item(5005, task="requeued: implement plan of run 5005-a")], "running": [], "prs": []}
    churn._INFLIGHT = {"worker 6072-b": {cov}}
    assert churn.plan_overlap(st, st["queue"][0]) == []


def _ladder(*tasks, focus=()):
    """A queue of one ladder item; `tasks` are live workers' tasks."""
    return {"queue": [item(7434, task="[ladder:cics-crucible/commarea-mismatch] ladder slice of #7434")], "prs": [],
            "running": [{"run_id": f"r{i}", "pid": 1, "task": t} for i, t in enumerate(tasks)],
            "focus": {"ladder_queued": dict.fromkeys(focus, "2026-11-01T00:00Z")}}


FAMILIES = ("cics-crucible", "cics-crucible/commarea-mismatch", "cics-crucible/ghost-tasks", "zecs")


@pytest.mark.parametrize("label", ["[ladder:cics-crucible/commarea-mismatch] ladder slice of #7434",
                                   "ladder slice commarea-mismatch",  # the tick's own labels, seen 2026-11-01
                                   "ladder slice of #7434, estate cics-crucible/commarea-mismatch"])
def test_a_ladder_slice_waits_for_a_live_worker_on_its_estate(churn, label):
    st = _ladder(label, focus=FAMILIES)
    assert churn.estate_wait(st, st["queue"][0]) == "r0"
    assert churn.pick_item(st, {}, "calm") == (None, None)
    assert churn.idle_causes(st, {}, "calm") == "idle: estate-wait 1"


def test_the_estate_wait_ends_with_the_worker(churn):
    st = _ladder("ladder slice commarea-mismatch", focus=FAMILIES)
    st["running"][0]["pid"] = -1  # dead
    assert churn.estate_wait(st, st["queue"][0]) is None and churn.pick_item(st, {}, "calm")[0] == 0


@pytest.mark.parametrize("label", ["[ladder:cics-crucible/ghost-tasks] ladder slice",  # the owner's families: side by side
                                   "ladder slice ghost-tasks",
                                   "[ladder:zecs] ladder slice of #7434",  # another estate
                                   "ladder slice 3",  # names none: fails open, the plan check still guards it
                                   "ladder_refresh.py for commarea-mismatch",  # the tool, not a ladder slice
                                   "#6876 cics-crucible programs that do not translate"])
def test_a_ladder_slice_does_not_wait_on_another_estate_or_any_other_work(churn, label):
    st = _ladder(label, focus=FAMILIES)
    assert churn.estate_wait(st, st["queue"][0]) is None and churn.pick_item(st, {}, "calm")[0] == 0


def test_a_family_name_does_not_read_as_its_parent_estate(churn):
    assert churn.ladder_estate("ladder slice cics-crucible/ghost-tasks", FAMILIES) == "cics-crucible/ghost-tasks"
    assert churn.ladder_estate("ladder slice cics-crucible/unknown-family", FAMILIES) is None


def test_a_pr_fix_on_a_busy_estate_does_not_wait(churn):
    st = _ladder("[ladder:zecs] slice")
    x = item(7434, pr=7, task="[ladder:zecs] fix PR #7")
    assert churn.estate_wait(st, x) is None


def test_the_estate_wait_can_be_turned_off(churn, monkeypatch):
    monkeypatch.setattr(churn, "LADDER_ESTATE_WAIT", False)
    st = _ladder("[ladder:cics-crucible/commarea-mismatch] slice")
    assert churn.estate_wait(st, st["queue"][0]) is None


def test_direct_spec_covers_pr_fixes_backfill_resumes_and_cleared_held_plans(churn, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _run(churn, "5092-a", issue=5092, branch="churn/5092-x", worktree=str(wt), started="2026-10-15T19:07Z")
    _run(churn, "4628-x", issue=4628, branch="b", worktree=str(wt))
    _run(churn, "5005-a", issue=5005, branch="churn/5005-a", worktree=str(wt))
    (churn.RUNS / "5005-a" / "prompt.md").write_text("ORIGINAL BRIEF")
    snap = {"5204": {"state": "open", "branch": "churn/5092-x"}}
    st = {"held_plans": {"5005-a": {"issue": 5005, "t": churn.iso(churn.now()), "files": []}}}
    s = churn.direct_spec(st, snap, item(5092, pr=5204))
    assert s["worktree"] == str(wt) and s["branch"] == "churn/5092-x" and not s["plan"]
    assert churn.direct_spec(st, {"5204": {"branch": "other"}}, item(5092, pr=5204)) is None  # no tree on that branch
    s = churn.direct_spec(st, snap, item(4628, lane="backfill", task="RESUME backfill run 4628-x (preempted ...)"))
    assert s["lane"] == "backfill" and s["worktree"] == str(wt)
    s = churn.direct_spec(st, snap, item(5005, task="implement held run 5005-a"))
    assert s["held_plan"] == "5005-a" and "plan.md" in s["brief"] and "ORIGINAL BRIEF" in s["brief"] and not s["plan"]
    assert churn.direct_spec(st, snap, item(77)) is None  # a new item: the model tick writes its brief


def test_direct_launches_go_in_pick_order_and_stop_at_a_model_item(churn, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    _run(churn, "5092-a", issue=5092, branch="churn/5092-x", worktree=str(wt))
    snap = {"5204": {"state": "open", "head": "h", "branch": "churn/5092-x", "labels": ["shepherd:merge"], "mergeable_state": "clean"}}
    put(churn, max_workers=2, queue=[item(5092, pr=5204), item(77), item(5092, pr=5205)], usage={"log": [], "pace": "off"})
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append((a.issue, a.worktree, a.plan)))
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "pace_allows", lambda state, m: (True, ""))
    did = churn.direct_launches({"verdict": "GREEN", "free_slots": 3}, snap)
    assert did == ["#5092 (PR fix #5204)"] and launched == [(5092, str(wt), False)]
    assert [q["issue"] for q in churn.load_state()["queue"]] == [77, 5092]  # PR fixes pick first; #5205 has no tree on a branch, so the tick takes it and #77


def test_a_held_plan_approval_is_new_work_not_a_fix_loop(churn):
    _run(churn, "5078-a", status="plan-held")
    _run(churn, "5078-b", status="done")
    assert churn.run_kind({"resume_of": "5078-a"}) == "new_work"
    assert churn.run_kind({"resume_of": "5078-b"}) == "send_back"
    assert churn.run_kind({"resume_of": "5078-b", "continue_of": "5078-b"}) == "new_work"  # the next slice, warm


def _fix_runs(churn, k, rescue=False, expect="#5180"):
    for i in range(k):
        _run(churn, f"5176-{i}", issue=5176, task="Fix PR #5180 (b): shepherd:needs-fix", started=churn.iso(churn.now()))
    if rescue:
        _run(churn, "5176-r", issue=5176, task=churn.rescue_task(5180, "b", 5176, k, []), started=churn.iso(churn.now()))
    st = {"prs": [{"number": 5180, "issue": 5176}], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, {"5180": pr(ms="dirty", branch="churn/5176-x")}) == [expect]
    return st["queue"][0]


def test_one_fix_run_stays_on_sonnet(churn):
    q = _fix_runs(churn, 1)
    assert q["model"] == "sonnet" and not q["needs_owner"] and "rescue" not in q


def test_two_sonnet_fix_runs_bring_one_opus_rescue_that_judges_first(churn):
    q = _fix_runs(churn, 2)
    assert q["model"] == "opus" and q["rescue"] and not q["needs_owner"]
    assert q["task"].startswith("RESCUE (Fix PR #5180") and "Rescue verdict: SAVE|SLICE|RESTART|OWNER" in q["task"]
    assert "edit issue #5176" in q["task"] and "Sonnet-sized" in q["task"] and "Owner OK (2026-10-17)" in q["task"]
    assert churn.run_kind({"task": q["task"]}) == "pr_fix"  # the rescue counts as a fix run
    st = {"queue": [dict(q)]}
    churn.normalize_state(st)
    assert st["queue"][0].get("rescue") is True and not st.get("quarantine")  # the validator keeps the key


def test_a_pr_that_fails_after_its_rescue_is_regrafted_not_parked_for_the_owner(churn):
    q = _fix_runs(churn, 2, rescue=True, expect="#5180 (regraft)")
    assert q["regraft"] and not q["needs_owner"] and q["model"] == "opus"  # conflicts unknown: Opus
    assert q["task"].startswith("REGRAFT (PR #5180)") and "an Opus rescue already ran" in q["task"]
    assert "do NOT rebase" in q["task"] and "REGRAFT VERDICT:" in q["task"] and "Supersedes #5180" in q["task"]
    st = {"queue": [dict(q, also_prs=["5181"])]}
    churn.normalize_state(st)
    assert st["queue"][0]["regraft"] is True and st["queue"][0]["also_prs"] == [5181] and not st.get("quarantine")


# ---------------------------------------------------------------- the #5859 loop (2026-10-28)
def _red_after_rescue(churn, verdict="## Rescue verdict: SAVE\nThe red is main's DOOM-rosetta, not this diff."):
    for i in range(2):
        _run(churn, f"5176-{i}", issue=5176, task="Fix PR #5180 (b): shepherd:needs-fix", started=churn.iso(churn.now()))
    _run(churn, "5176-r", issue=5176, status="done", task=churn.rescue_task(5180, "b", 5176, 2, []),
         started=churn.iso(churn.now()))
    (churn.RUNS / "5176-r" / "out.json").write_text(json.dumps({"result": verdict}))
    return {"prs": [{"number": 5180, "issue": 5176}], "queue": [], "running": []}


def test_a_red_pr_past_its_rescue_that_merges_cleanly_goes_to_the_owner_not_a_regraft(churn):
    st = _red_after_rescue(churn)
    snap = {"5180": pr(labels=["shepherd:needs-fix"], branch="churn/5176-x")}
    added = churn.queue_pr_fixes(st, snap, triage=lambda n: ["real"])
    assert added == ["#5180 (owner: red after its rescue)"]
    q = st["queue"][0]
    assert q["needs_owner"] and not q.get("regraft") and "5176-r" in q["note"] and "SAVE" in q["note"]
    assert "main's DOOM-rosetta" in q["note"] and churn.expire_owner_parks(st) == []  # a noted park does not expire
    assert churn.queue_pr_fixes(st, snap, triage=lambda n: ["real"]) == []  # parked: no second item


def test_a_conflicting_pr_past_its_rescue_is_still_regrafted(churn):
    st = _red_after_rescue(churn)
    snap = {"5180": pr(ms="dirty", labels=["shepherd:needs-fix"], branch="churn/5176-x")}
    added = churn.queue_pr_fixes(st, snap, triage=lambda n: ["real"], conflicts=lambda n: None)
    assert added == ["#5180 (regraft)"] and st["queue"][0]["regraft"]


def test_another_prs_precheck_retries_do_not_count_as_this_prs_fix_runs(churn):
    for i, other in enumerate((6832, 6843)):
        _run(churn, f"5859-p{i}", issue=5859, precheck_of=f"5859-x{i}", pr=other, started=churn.iso(churn.now()))
    assert churn.recent_fix_runs(6901, 5859) == 0
    _run(churn, "5859-p2", issue=5859, precheck_of="5859-x2", pr=6901, started=churn.iso(churn.now()))
    assert churn.recent_fix_runs(6901, 5859) == 1


def _hold_args(**kw):
    base = {"action": "add", "issue": 5859, "task": "hold #6905", "model": "sonnet", "needs_owner": True, "backend": None,
            "front": False, "pr": 6905, "after_pr": None, "allow_workflows": False, "agy_step": None, "lane": None,
            "before_issue": None, "index": None, "note": "wait for #6908"}
    return argparse.Namespace(**{**base, **kw})


def test_the_owners_hold_on_a_pr_keeps_its_note_and_only_the_owner_lifts_it(churn, monkeypatch):
    monkeypatch.delenv("CHURN_RUN", raising=False)
    put(churn, queue=[])
    churn.cmd_queue(_hold_args())
    q = churn.load_state()["queue"][0]
    assert q["owner_hold"] and q["note"] == "wait for #6908" and q["pr"] == 6905
    monkeypatch.setenv("CHURN_RUN", "1")  # a tick or worker
    with pytest.raises(SystemExit, match="owner only"):
        churn.cmd_queue(argparse.Namespace(action="rm", index=0))
    assert churn.load_state()["queue"][0]["owner_hold"]
    churn.cmd_queue(_hold_args(pr=6906, note=None))  # a tick's park is not an owner hold
    assert not churn.load_state()["queue"][1].get("owner_hold")
    monkeypatch.delenv("CHURN_RUN")
    churn.cmd_queue(argparse.Namespace(action="rm", index=0))
    assert [x["pr"] for x in churn.load_state()["queue"]] == [6906]


def test_the_owners_hold_survives_a_new_head_and_ends_when_the_pr_closes(churn):
    st = {"queue": [{**item(5859, pr=6905, needs_owner=True), "owner_hold": True, "head": "aaaa11112222"}]}
    assert churn.prune_pr_fixes(st, {"6905": pr(head="bbbb33334444")}) == [] and st["queue"]
    assert churn.prune_pr_fixes(st, {"6905": pr(state="closed")}) == ["#6905"] and st["queue"] == []


REPORT = """I merged origin/main again and pushed it.

- **Cause:** CI proves the case at the pinned tag, which lacks it.
- **Blocker:** squid-protocol/cics-crucible#48 is still open and no newer tag exists.
- **CI:** not re-read.
"""


class TestFixLoopStop:
    """2026-11-01: #7389 merged main again and again, its `det` red until a crucible release."""
    RED = {"7389": pr(labels=("shepherd:needs-fix",), branch="churn/5119-x")}

    @pytest.fixture(autouse=True)
    def quiet(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "recently_settling", lambda *a: False)
        monkeypatch.setattr(churn, "recent_fix_runs", lambda *a: 0)

    def state(self):
        return {"prs": [{"number": 7389, "issue": 5119}], "queue": [], "running": []}

    def round(self, churn, st, i, checks=("det",), report=REPORT, status="done", **meta):
        """Finish fix run i on the PR, drop any queued fix, then one gate pass with `checks` red."""
        _run(churn, f"5119-{i}", issue=5119, pr=7389, started=f"2026-11-01T0{i}:00Z", status=status,
             finished=churn.iso(churn.now()), **meta)
        (churn.RUNS / f"5119-{i}" / "out.json").write_text(json.dumps({"result": report}))
        return self.gate(churn, st, checks)

    def gate(self, churn, st, checks):
        st["queue"] = []
        churn.CI_CHECKS[7389] = list(checks)
        return churn.queue_pr_fixes(st, self.RED, triage=lambda n: ["test"])

    def test_a_loop_with_one_cause_and_no_hand_change_stops_after_two_rounds(self, churn):
        st = self.state()
        assert self.round(churn, st, 0, code_changed=True) == ["#7389"]  # the first red after the PR's own run
        assert self.round(churn, st, 1, code_changed=False) == ["#7389"]  # round 1
        assert self.round(churn, st, 2, code_changed=False) == ["hold:#7389 (fix loop on det)"]  # round 2: no third
        assert st["queue"] == [] and churn.on_hold(st, "7389")
        assert st["prs"][0]["reviewed_head"] == "aaaa11112222"
        assert "cics-crucible#48" in st["prs"][0]["note"] and "`" not in st["prs"][0]["note"]

    def test_the_hold_pages_the_owner_with_the_blocker_in_view(self, churn):
        st = self.state()
        for i, changed in enumerate((True, False, False)):
            self.round(churn, st, i, code_changed=changed)
        (line,) = churn.owner_items(st, self.RED)
        assert line.startswith("PR #7389 on hold: fix loop on det: squid-protocol/cics-crucible#48 is still open")
        assert churn.queue_pr_fixes(st, self.RED, triage=lambda n: ["test"]) == []  # and the PR takes no more fixes

    def test_no_op_rounds_at_one_head_count(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        assert self.round(churn, st, 2, code_changed=False)[0].startswith("hold:")  # RED's head never moved

    def test_a_pass_with_no_new_run_is_not_a_round(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        for _ in range(3):
            assert self.gate(churn, st, ("det",)) == ["#7389"]

    @pytest.mark.parametrize("meta", [{"code_changed": True, "hand_changed": True}, {"code_changed": True},
                                      {"code_changed": None}, {}])
    def test_a_hand_written_or_unknown_change_keeps_the_loop_going(self, churn, meta):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        assert self.round(churn, st, 2, **meta) == ["#7389"]  # progress: the count starts again
        assert self.round(churn, st, 3, code_changed=False) == ["#7389"]
        assert self.round(churn, st, 4, code_changed=False)[0].startswith("hold:")

    def test_a_round_that_only_regenerates_files_is_no_progress(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=True, hand_changed=False)
        assert self.round(churn, st, 2, code_changed=True, hand_changed=False)[0].startswith("hold:")

    def test_a_new_failing_check_keeps_the_loop_going(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        assert self.round(churn, st, 2, checks=("det", "test"), code_changed=False) == ["#7389"]
        assert self.round(churn, st, 3, checks=("test",), code_changed=False) == ["#7389"]

    def test_a_crashed_run_is_no_round(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        assert self.round(churn, st, 2, status="crashed") == ["#7389"]

    def test_unread_checks_never_stop_a_loop(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        churn.CI_CHECKS.clear()
        _run(churn, "5119-2", issue=5119, pr=7389, started="2026-11-01T02:00Z", status="done", code_changed=False,
             finished=churn.iso(churn.now()))
        st["queue"] = []
        assert churn.queue_pr_fixes(st, self.RED, triage=lambda n: None) == ["#7389"]

    def test_a_conflict_still_gets_its_fix(self, churn):
        st = self.state()
        self.round(churn, st, 0)
        self.round(churn, st, 1, code_changed=False)
        _run(churn, "5119-2", issue=5119, pr=7389, started="2026-11-01T02:00Z", status="done", code_changed=False,
             finished=churn.iso(churn.now()))
        st["queue"] = []
        snap = {"7389": pr(labels=("shepherd:needs-fix",), branch="churn/5119-x", ms="dirty")}
        assert churn.queue_pr_fixes(st, snap, update=lambda n: False) == ["#7389"]

    def test_a_later_verdict_lifts_the_hold_and_gets_fresh_rounds(self, churn):
        st = self.state()
        for i, changed in enumerate((True, False, False)):
            self.round(churn, st, i, code_changed=changed)
        st["prs"][0]["verdict"] = "send-back"  # as `churn pr reviewed` replaces it
        st["prs"][0]["reviewed_head"] = "other"
        assert self.gate(churn, st, ("det",)) == ["#7389"]
        assert self.round(churn, st, 3, code_changed=False) == ["#7389"]

    def test_it_can_be_turned_off(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "FIX_LOOP_STOP", 0)
        st = self.state()
        for i in range(5):
            assert self.round(churn, st, i, code_changed=False) == ["#7389"]

    def test_the_workflow_grant_does_not_release_a_fix_loop_hold(self, churn, monkeypatch):
        monkeypatch.setattr(churn, "standing_workflows", lambda state: True)
        st = {"prs": [{"number": 7389, "verdict": "hold", "reviewed_head": "aaaa11112222",
                       "note": "fix loop on det: the workflow file needs a release"}]}
        assert churn.release_workflow_holds(st, self.RED) == [] and churn.on_hold(st, "7389")


@pytest.mark.parametrize("report,want", [
    (REPORT, "squid-protocol/cics-crucible#48 is still open and no newer tag exists."),
    ("I merged main.\n\n- **What clears it:** merge `x#48`, cut a tag.\n- **Cause:** the pin.", "merge x#48, cut a tag."),
    ("- **What\u2019s needed:** a pin bump.", "a pin bump."),
    ("- **Cause:** the pin lacks the case.\n- **CI:** red.", "the pin lacks the case."),
    ("I merged main. The det check stays red until the pin moves. CI is pending.", "The det check stays red until the pin moves."),
    ("I merged main and pushed it.", "no blocker named: read run 1-a"),
])
def test_run_blocker_reads_the_report_by_rule(churn, report, want):
    _run(churn, "1-a")
    (churn.RUNS / "1-a" / "out.json").write_text(json.dumps({"result": report}))
    assert churn.run_blocker("1-a") == want


def test_run_blocker_without_a_report_names_the_run(churn):
    assert churn.run_blocker("1-gone") == "no blocker named: read run 1-gone"


def test_own_hand_commits_tells_real_fixes_from_regenerated_files(churn, monkeypatch):
    def fake(files):
        monkeypatch.setattr(churn, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "\n".join(files) + "\n", ""))
        return churn.own_hand_commits("/wt", "abc")
    assert fake(["tests/equivalence/zecs-zecs001/case.json"]) is True  # data by hand: REGENERATED_RE would pass it
    assert fake(["tests/tools/det_coverage_ledger.py"]) is True  # a tool GENERATED_RE's `ledger` matches
    assert fake(["tests/equivalence/det_sweep_coverage/a.json", "docs/ci.md"]) is False


def _held(reviewed_head="aaaa11112222", verdict="hold", queue=()):
    return {"prs": [{"number": 7389, "issue": 5119, "reviewed_head": reviewed_head, "verdict": verdict}],
            "queue": list(queue), "running": []}


def test_a_held_pr_gets_no_fix_at_its_head_or_after_a_new_head(churn):
    red = {"7389": pr(labels=("shepherd:needs-fix",), branch="churn/5119-x")}
    assert churn.queue_pr_fixes(_held(), red) == []
    moved = _held(reviewed_head="ffff00001111")  # main was merged in after the hold: still held
    assert churn.queue_pr_fixes(moved, red) == [] and moved["queue"] == []
    assert churn.queue_pr_fixes(_held(), {"7389": pr(ms="dirty", branch="churn/5119-x")}) == []  # no branch update


def test_a_later_verdict_lifts_the_hold_and_the_fix_comes_back(churn, monkeypatch):
    monkeypatch.setattr(churn, "recent_fix_runs", lambda *a: 0)
    monkeypatch.setattr(churn, "ci_triage", lambda n: ["test"])
    st = _held(verdict="send-back")
    assert churn.queue_pr_fixes(st, {"7389": pr(labels=("shepherd:needs-fix",), branch="churn/5119-x")}) == ["#7389"]


def test_a_fix_queued_before_the_hold_is_dropped_but_an_owner_park_stays(churn):
    fix = {**item(5119, pr=7389), "auto": "pr-fix", "head": "aaaa11112222"}
    st = _held(queue=[fix])
    assert churn.prune_pr_fixes(st, {"7389": pr()}) == ["#7389"] and st["queue"] == []
    parked = _held(queue=[{**fix, "needs_owner": True}])
    assert churn.prune_pr_fixes(parked, {"7389": pr()}) == [] and parked["queue"]


def test_a_held_pr_stays_listed_as_held_after_a_new_head(churn):
    st = _held(reviewed_head="ffff00001111")
    assert churn.owner_holds(st, {"7389": pr()}) == ["7389"]
    assert churn.prs_needing_work({"7389": pr()}, state=st) == []


# ---------------------------------------------------------------- stale PRs: regraft (owner 2026-10-24)
def _stale(churn, monkeypatch, behind=560, files=("tests/equivalence/det_sweep_coverage/a.json",)):
    monkeypatch.setattr(churn, "behind_main", lambda entry, n, head, compare=None: behind)
    monkeypatch.setattr(churn, "conflict_files", lambda n: list(files) if files is not None else None)


def test_a_far_behind_conflicting_pr_is_regrafted_on_sonnet_when_only_generated_files_conflict(churn, monkeypatch):
    _stale(churn, monkeypatch)
    st = {"prs": [{"number": 5900, "issue": 5252}], "queue": [], "running": []}
    snap = {"5900": pr(ms="dirty", branch="churn/5252-b"), "5898": pr(ms="dirty", branch="churn/5252-a"),
            "6000": pr(ms="dirty", branch="churn/77-x")}
    added = churn.queue_pr_fixes(st, snap)
    assert "#5900 (regraft, with #5898)" in added and "#6000 (regraft)" in added and len(added) == 2
    q = next(q for q in st["queue"] if q["pr"] == 5900)
    assert q["model"] == "sonnet" and q["also_prs"] == [5898] and "560 commits behind" in q["task"]
    assert "pull/5898/head" in q["task"] and "ONE new PR" in q["task"] and "hand-written: none" in q["task"]
    assert churn.queue_pr_fixes(st, snap) == []  # both PRs are queued now


def test_a_hand_written_conflict_takes_opus_and_a_near_pr_still_gets_a_plain_fix(churn, monkeypatch):
    _stale(churn, monkeypatch, files=["tests/tools/equivalence_cics.py", "docs/x.md"])
    st = {"prs": [{"number": 5900, "issue": 5252}], "queue": [], "running": []}
    churn.queue_pr_fixes(st, {"5900": pr(ms="dirty", branch="churn/5252-b")})
    assert st["queue"][0]["model"] == "opus" and "equivalence_cics.py" in st["queue"][0]["task"]
    _stale(churn, monkeypatch, behind=20)
    st = {"prs": [{"number": 5900, "issue": 5252}], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, {"5900": pr(ms="dirty", branch="churn/5252-b")}) == ["#5900"]
    assert not st["queue"][0].get("regraft")


def test_behind_is_cached_per_head(churn):
    calls = []
    e = {"number": 1}
    compare = lambda path: calls.append(path) or {"ahead_by": 321}
    assert churn.real_behind_main(e, 1, "h1", compare) == 321 == churn.real_behind_main(e, 1, "h1", compare)
    assert len(calls) == 1 and calls[0].endswith("/compare/h1...main")
    def down(path):
        raise RuntimeError("gh: 502")
    assert churn.real_behind_main(e, 1, "h2", down) == 0  # new head, unreadable: unknown
    assert churn.real_behind_main(None, 1, "h1", compare) == 0


def test_an_auto_held_owner_park_expires_and_the_pr_is_regrafted(churn, monkeypatch):
    _stale(churn, monkeypatch)
    parked = {"issue": 5252, "pr": 5900, "model": "sonnet", "task": "Fix PR #5900: owner decides", "needs_owner": True,
              "auto": "pr-fix"}
    (churn.H / "owner-answers.jsonl").write_text(json.dumps(
        {"id": "o39", "item": "queue #5252 (PR #5900): Fix", "answer": "hold", "note": "auto-hold: no owner answer"}) + "\n")
    st = {"prs": [], "queue": [dict(parked), dict(parked, pr=6116, note="owner: wait for the release"),
                               dict(parked, pr=6157)], "running": []}
    (churn.H / "owner-answers.jsonl").write_text((churn.H / "owner-answers.jsonl").read_text() + json.dumps(
        {"id": "o50", "item": "queue #1 (PR #6157): Fix", "answer": "hold", "note": "", "source": "phone"}) + "\n")
    added = churn.queue_pr_fixes(st, {"5900": pr(ms="dirty", branch="churn/5252-b")})
    assert added == ["expired:#5900", "#5900 (regraft)"]
    assert [q["pr"] for q in st["queue"]] == [5900, 6116, 6157] and st["queue"][0]["regraft"]  # noted / real holds stay


def _regraft_run(churn, result, status="done"):
    rid = "5252-20261024T2300Z"
    _run(churn, rid, issue=5252, status=status, started=churn.iso(churn.now() - churn.dt.timedelta(hours=2)),
         finished=churn.iso(churn.now() - churn.dt.timedelta(hours=1)),
         task=churn.regraft_task([5900, 5898], 5252, 560, None, ["conflicts with main"]))
    (churn.RUNS / rid / "out.json").write_text(json.dumps({"result": result}))
    return rid


def test_after_its_regraft_a_still_open_pr_is_closed_and_its_slice_queued_afresh(churn, monkeypatch):
    _stale(churn, monkeypatch)
    rid = _regraft_run(churn, "ran out of ideas")
    closed = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: closed.append(cmd) or churn.subprocess.CompletedProcess(cmd, 0, "", ""))
    st = {"prs": [{"number": 5900, "issue": 5252}], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, {"5900": pr(ms="dirty", branch="churn/5252-b")}) == ["restart:#5900"]
    assert closed[0][:4] == ["gh", "pr", "close", "5900"] and rid in closed[0][-1]
    q = st["queue"][0]
    assert q["auto"] == "restart" and "pr" not in q and q["task"].startswith("RESTART the slice of closed PR #5900")


def test_a_regraft_verdict_decides_what_happens_to_the_old_pr(churn, monkeypatch):
    _stale(churn, monkeypatch)
    closed = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: closed.append(cmd) or churn.subprocess.CompletedProcess(cmd, 0, "", ""))
    snap = {"5898": pr(ms="dirty", branch="churn/5252-a")}
    _regraft_run(churn, "pushed.\nREGRAFT VERDICT: REGRAFTED #6600")
    st = {"prs": [], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, snap) == ["closed:#5898 (regraft regrafted)"] and st["queue"] == []
    _regraft_run(churn, "REGRAFT VERDICT: OWNER: keep the X6 assumption or drop it?")
    assert churn.queue_pr_fixes(st, snap) == ["#5898 (owner: the regraft asks)"]
    assert st["queue"][0]["needs_owner"] and "X6 assumption" in st["queue"][0]["note"]
    assert churn.expire_owner_parks(st) == []  # a regraft's owner question does not expire


def test_a_crashed_regraft_does_not_count_and_a_regraft_item_launches_on_a_fresh_branch(churn):
    _regraft_run(churn, "", status="crashed")
    assert churn.was_regrafted(5900, 5252) is None
    spec = churn.direct_spec({}, {}, item(5252, pr=5900, regraft=True, task="REGRAFT (PR #5900): x"))
    assert spec["fresh"] and spec["worktree"] is None and spec["brief"] == "REGRAFT (PR #5900): x"


# ---------------------------------------------------------------- liveness (2026-10-16 audit, step 1)
def test_a_run_queued_for_hours_does_not_hold_ci_busy(churn):
    old = churn.iso(churn.now() - churn.dt.timedelta(hours=5))
    new = churn.iso(churn.now() - churn.dt.timedelta(minutes=2))
    q = churn.ci_queue(lambda path: {"total_count": 3, "workflow_runs": [{"created_at": old}, {"created_at": new},
                                                                          {"created_at": new}]})
    assert q["queued"] == 2 and q["median_wait_min"] < 5 and q["stale"] == 1
    assert churn.ci_mode({"ci_mode": "busy"}, q, {"admit": 4})[0] == "calm"


def test_every_tick_logs_a_ci_snapshot_and_status_summarizes_them(churn, monkeypatch):
    # #36: only mode switches were logged, so busy time had to be rebuilt from switch lines
    monkeypatch.setattr(churn, "pid_alive", lambda pid: pid == 7)
    st = {"ci_mode": "busy", "ci_mode_since": "2026-10-21T13:31Z", "queue": [item(1), item(2)],
          "running": [{"run_id": "a", "pid": 7, "lane": "backfill"}, {"run_id": "b", "pid": 8}]}
    churn.log_ci_snapshot(st, {"queued": 21, "median_wait_min": 4.0, "ignored": 19, "t": "x"})
    st.update(ci_mode="calm", running=[])
    churn.log_ci_snapshot(st, {"queued": 5, "median_wait_min": 1.0})
    churn.log_ci_snapshot(st, {"error": "rate limited"})
    rows = [json.loads(ln) for ln in churn.CI_SNAPSHOTS.read_text().splitlines()]
    assert len(rows) == 3 and rows[0]["host"] == churn.HOST_ID and rows[0]["t"] != "x"
    assert (rows[0]["queued"], rows[0]["ignored"], rows[0]["mode"], rows[0]["running"], rows[0]["running_backfill"],
            rows[0]["queue_len"]) == (21, 19, "busy", 1, 1, 2)
    s = churn.ci_snapshot_summary()
    assert "busy 50% of 2 ticks (0 with 0 running)" in s and "median queued 21" in s  # the error row is left out


def test_the_ci_snapshot_log_trims_to_its_keep_window(churn, monkeypatch):
    old = json.dumps({"t": churn.iso(churn.now() - churn.dt.timedelta(days=40)), "queued": 1})
    churn.CI_SNAPSHOTS.write_text(old + "\nnot json\n")
    monkeypatch.setattr(churn, "CI_SNAPSHOTS_MAX_BYTES", 10)
    churn.log_ci_snapshot({"queue": [], "running": []}, {"queued": 3, "median_wait_min": 0.5})
    rows = churn.CI_SNAPSHOTS.read_text().splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["queued"] == 3
    assert churn.ci_snapshot_summary(path=churn.H / "missing.jsonl") == "no CI snapshots yet"


def _job(churn, created_ago, wait, took, conclusion="success"):
    t = churn.now() - churn.dt.timedelta(minutes=created_ago)
    return {"created_at": churn.iso(t), "started_at": churn.iso(t + churn.dt.timedelta(minutes=wait)),
            "completed_at": churn.iso(t + churn.dt.timedelta(minutes=wait + took)), "conclusion": conclusion}


def test_ci_run_cost_counts_runner_minutes_of_jobs_that_ran(churn):
    c = churn.ci_run_cost([_job(churn, 30, 2, 10), _job(churn, 30, 4, 6), _job(churn, 30, 0, 0, "skipped")])
    assert (c["runner_min"], c["jobs"], sorted(c["waits"])) == (16, 2, [2, 4]) and c["wall_min"] == 12
    assert churn.ci_run_cost([_job(churn, 5, 0, 0, "skipped")]) is None


def test_the_ci_profile_learns_workflow_costs_and_pr_job_waits(churn):
    # #38 step 1: a learned cost per workflow file, so a faster or bigger CI changes the numbers with no retuning
    wf = ".github/workflows/"
    runs = [{"id": 1, "path": wf + "docs.yml", "event": "push", "conclusion": "success"},
            {"id": 2, "path": wf + "docs.yml", "event": "push", "conclusion": "success"},
            {"id": 3, "path": wf + "shepherd-event.yml", "event": "pull_request_target", "conclusion": "success"},
            {"id": 4, "path": wf + "audit.yml", "event": "pull_request", "conclusion": "cancelled"}]
    smoke = [{"id": 9, "path": wf + "smoke-test.yml", "event": "pull_request", "conclusion": "cancelled"},
             {"id": 10, "path": wf + "smoke-test.yml", "event": "pull_request", "conclusion": "success",
              "updated_at": churn.iso(churn.now())}]
    jobs = {1: [_job(churn, 20, 1, 2)], 2: [_job(churn, 20, 1, 4)],
            10: [_job(churn, 30, 3, 10), _job(churn, 30, 5, 10), _job(churn, 30, 0, 0, "skipped")]}
    calls = []
    def gh(path):
        calls.append(path)
        if "/workflows/smoke-test.yml/runs" in path:
            return {"workflow_runs": smoke}
        if path.endswith("/jobs?per_page=100"):
            return {"jobs": jobs[int(path.split("/runs/")[1].split("/")[0])]}
        return {"workflow_runs": runs}
    st = {}
    notes = churn.ci_profile_sample(st, gh=gh, ignore=["shepherd-event.yml"],
                                    want=["smoke-test.yml", "smoke-test.yml", "pages-build-deployment"])
    w = st["ci_profile"]["workflows"]
    assert set(w) == {"smoke-test.yml", "docs.yml"} and notes == ["ci profile: sampled 2 of 2 runs, 2 workflows known"]
    assert (w["smoke-test.yml"]["runner_min"], w["smoke-test.yml"]["jobs"]) == (20, 2)  # skipped job left out
    assert sorted(x[1] for x in st["ci_profile"]["waits"]) == [3, 5]  # pull_request runs only
    assert not any("/runs/3/" in p or "/runs/4/" in p for p in calls)  # ignored workflow, cancelled run
    assert churn.ci_profile_sample(st, gh=gh) == []  # not due again for every_h
    st["ci_profile"]["sampled_at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=2))
    churn.ci_profile_sample(st, gh=gh, ignore=["shepherd-event.yml"])  # docs run 1 seen; run 2 new: 0.7 * 2 + 0.3 * 4
    assert w["docs.yml"] == {**w["docs.yml"], "n": 2, "runner_min": 2.6}


def test_ci_backlog_is_minutes_of_work_over_the_pool(churn):
    t = churn.now()
    st = {"ci_profile": {"workflows": {"smoke-test.yml": {"n": 3, "runner_min": 12, "wall_min": 20, "jobs": 7},
                                       "det-sweep.yml": {"n": 2, "runner_min": 40, "wall_min": 30, "jobs": 12},
                                       "audit.yml": {"n": 1, "runner_min": 2, "wall_min": 2, "jobs": 1}},
                         "waits": [[churn.iso(t), 1.0], [churn.iso(t), 3.0], [churn.iso(t), 9.0],
                                   [churn.iso(t - churn.dt.timedelta(hours=5)), 60.0]]}}
    q = {"queued": 7, "by_workflow": {"smoke-test.yml": 4, "det-sweep.yml": 2, "new.yml": 1}}
    started = churn.iso(t - churn.dt.timedelta(minutes=15))
    ip = [{"path": ".github/workflows/det-sweep.yml", "run_started_at": started}]  # half of its 30 min wall time
    b = churn.ci_backlog(st, q, ip)
    # queued 4*12 + 2*40 + 12 (unknown: the median known cost) = 140; in progress 40 * 0.5 = 20; over 40 runners
    assert (b["queued_rm"], b["pool"], b["in_progress"]) == (140, 40, 1)
    assert 19 <= b["active_rm"] <= 20 and b["backlog_min"] == 4.0  # iso() keeps minutes: a few seconds more done
    assert (b["job_wait_p50"], b["job_wait_n"]) == (3.0, 3)  # the 5 h old wait is outside wait_window_h
    st["ci_profile_cfg"] = {"pool": 20}
    assert churn.ci_backlog(st, {**q, "unseen": 7}, None)["backlog_min"] == 14.0  # unseen doubles queued; no in-progress
    assert churn.ci_backlog({}, {"by_workflow": {"x.yml": 2}}, [])["backlog_min"] == 0.2  # default 5 runner-min
    st["ci_backlog"] = b
    churn.log_ci_snapshot(st, {**q, "median_wait_min": 1.0})
    row = json.loads(churn.CI_SNAPSHOTS.read_text().splitlines()[-1])
    assert row["backlog_min"] == b["backlog_min"] and row["job_wait_p50"] == 3.0 and "by_workflow" not in row


def _backwards_job(churn):
    return {**_job(churn, 30, 2, 0), "name": "tested-tree", "completed_at": churn.iso(churn.now() - churn.dt.timedelta(hours=2))}


def test_a_job_finishing_before_it_started_never_counts_as_negative_time(churn):
    # 2026-11-01: GitHub showed a retried run's job finishing 47 min before it started; learned costs went negative
    c = churn.ci_run_cost([_job(churn, 30, 2, 10), _backwards_job(churn)])
    assert c["runner_min"] == 10 and "tested-tree" in c["bad_jobs"][0]
    only = churn.ci_run_cost([_backwards_job(churn)])
    assert only["runner_min"] == 0 and only["bad_jobs"] and only["wall_min"] == 0


def test_the_profile_skips_a_run_with_impossible_job_times_and_says_which(churn):
    run = {"id": 7, "path": ".github/workflows/smoke-test.yml", "conclusion": "success", "run_attempt": 2}
    def gh(path):
        if "/jobs" in path:
            return {"jobs": [_job(churn, 30, 2, 10), _backwards_job(churn)]}
        return {"workflow_runs": [run] if "status=completed" in path else []}
    st = {"ci_profile": {"workflows": {"smoke-test.yml": {"runner_min": 12.0, "wall_min": 9.0, "jobs": 2, "n": 4}}, "waits": []}}
    notes = churn.ci_profile_sample(st, gh=gh)
    assert st["ci_profile"]["workflows"]["smoke-test.yml"]["runner_min"] == 12.0  # untouched: 7's cost is unknown
    assert any("skipped run 7" in n and "attempt 2" in n and "tested-tree" in n for n in notes)


@pytest.mark.parametrize("bad", [-51.5, 0, 0.0, -1e9, 1e9, float("nan"), float("inf"), float("-inf"), "x", [], {}, True - 2])
def test_no_stored_price_can_stop_admission_on_an_empty_pool(churn, bad):
    # The invariant: only room and the queue wait refuse launches. Whatever the store holds, an empty pool admits.
    prof = {"per_push_rm": bad, "target_util": 0.55, "workflows": {}}
    adm = churn.ci_admission({"ci_profile": prof}, {"pool": 20, "queued_rm": 0, "active_rm": 0}, {})
    assert adm["admit"] > 0 and adm["per_launch_rm"] > 0 and adm["cost_fallback"]


@pytest.mark.parametrize("bad", [-1, 0, 5, float("nan"), "x", None])
def test_no_stored_target_util_can_stop_admission_on_an_empty_pool(churn, bad):
    st = {"ci_profile": {"per_push_rm": 40, "target_util": bad}}
    assert churn.ci_admission(st, {"pool": 20, "queued_rm": 0, "active_rm": 0}, {})["admit"] > 0


def test_healing_drops_what_cannot_be_real_and_keeps_the_rest(churn):
    good = {"runner_min": 12.0, "wall_min": 9.0, "n": 4}
    st = {"ci_profile": {"per_push_rm": -51.5, "target_util": 7, "workflows": {
        "smoke-test.yml": good, "ruff.yml": {"runner_min": 0.0, "n": 1}, "ground.yml": {"runner_min": -63.5, "n": 95},
        "det.yml": {"runner_min": float("nan")}, "huge.yml": {"runner_min": 1e9}, "gone.yml": {},
        "wall.yml": {"runner_min": 3.0, "wall_min": -2.0}}}}
    notes = churn.heal_ci_profile(st)
    assert set(st["ci_profile"]["workflows"]) == {"smoke-test.yml", "ruff.yml"} and len(notes) == 7
    assert "per_push_rm" not in st["ci_profile"] and "target_util" not in st["ci_profile"]
    assert churn.heal_ci_profile(st) == [] and churn.heal_ci_profile({}) == []


def test_healing_lets_the_dropped_workflow_be_sampled_first(churn):
    st = {"ci_profile": {"workflows": {"ground.yml": {"runner_min": -63.5, "n": 95}}}}
    churn.heal_ci_profile(st)
    assert churn.workflow_cost(st["ci_profile"], "ground.yml", churn.ci_profile_cfg(st))["runner_min"] == 5.0


def test_a_negative_workflow_cost_never_reaches_the_per_push_price(churn):
    prof = {"workflows": {"a.yml": {"runner_min": -63.5}, "b.yml": {"runner_min": 12}}}
    runs = [{"event": "pull_request", "path": ".github/workflows/a.yml", "head_sha": s, "conclusion": "success",
             "status": "completed"} for s in "abc"]
    assert churn.per_push_cost(runs, prof, churn.ci_profile_cfg({})) == 12


def test_the_last_guard_admits_one_and_says_so_when_admission_refuses_an_empty_ci(churn):
    empty = {"queued": 0, "median_wait_min": 0}
    st = {"queue": [{"issue": 1}], "ci_admission": {"admit": 0, "room_rm": 763}, "ci_backlog": {"backlog_min": 0.0}}
    assert churn.admission_stall(st, empty) is None and st["ci_admission"]["admit"] == 0  # not yet
    st["ci_admission_idle_since"] = churn.iso(churn.now() - churn.dt.timedelta(minutes=31))
    note = churn.admission_stall(st, empty)
    assert "empty CI" in note and st["ci_admission"]["admit"] == 1 and st["ci_admission"]["failopen"]
    assert churn.ci_mode(st, empty)[0] == "calm"


@pytest.mark.parametrize("st_over, q", [
    ({"ci_admission": {"admit": 2}}, {"queued": 0}),                # admitting
    ({}, {"queued": 40, "median_wait_min": 12}),                    # a real queue
    ({"ci_backlog": {"backlog_min": 30.0}}, {"queued": 0}),         # real work in hand
    ({"queue": []}, {"queued": 0}),                                 # nothing to launch
    ({}, {"queued": 0, "error": "gh down"}),                        # can't see CI: not known empty
])
def test_the_last_guard_leaves_a_real_hold_alone(churn, st_over, q):
    old = churn.iso(churn.now() - churn.dt.timedelta(hours=3))
    st = {"queue": [{"issue": 1}], "ci_admission": {"admit": 0}, "ci_backlog": {"backlog_min": 0.0},
          "ci_admission_idle_since": old, **st_over}
    want = st["ci_admission"]["admit"]
    assert churn.admission_stall(st, q) is None and st["ci_admission"]["admit"] == want
    assert "ci_admission_idle_since" not in st


def test_per_push_cost_counts_finished_runs_per_pushed_sha(churn):
    # #38 step 2: the newest completed runs read 9 runner-min a push (heavy runs still going); a closed window doesn't
    prof = {"workflows": {"smoke-test.yml": {"runner_min": 12}, "det-sweep.yml": {"runner_min": 30},
                          "ruff-audit.yml": {"runner_min": 1}}}
    def run(wf, sha, conclusion="success", status="completed"):
        return {"event": "pull_request", "path": f".github/workflows/{wf}", "head_sha": sha,
                "conclusion": conclusion, "status": status}
    runs = [run("ruff-audit.yml", s) for s in "abcd"] + [run("smoke-test.yml", s) for s in "abcd"] + \
           [run("det-sweep.yml", "a"), run("det-sweep.yml", "b"), run("det-sweep.yml", "c", "cancelled"),
            run("det-sweep.yml", "d", None, "in_progress"), run("other.yml", "e", "skipped"),
            {**run("ruff-audit.yml", "f"), "event": "push"}]
    cfg = churn.ci_profile_cfg({})
    assert churn.per_push_cost(runs, prof, cfg) == 1 + 12 + 2 / 4 * 30  # 4 pushes; 2 finished det sweeps among them
    assert churn.per_push_cost(runs[:2], prof, cfg) is None  # under 3 pushes in view


def test_target_util_follows_pr_job_wait_by_aimd(churn):
    t = churn.iso(churn.now())
    def util(waits, start=None):
        st = {"ci_profile": {"waits": [[t, w] for w in waits], **({"target_util": start} if start else {})}}
        note = churn.adjust_target_util(st)
        return st["ci_profile"]["target_util"], note
    assert util([9] * 5, 0.8)[0] == 0.64 and "0.80 -> 0.64" in util([9] * 5, 0.8)[1]  # over 5 min: cut x0.8
    assert util([1] * 5, 0.8)[0] == 0.85  # under 3 min (60% of target): +0.05
    assert util([4] * 5, 0.8) == (0.8, None)  # between: hold
    assert util([9] * 4, 0.6) == (0.6, None)  # too few waits to judge
    assert util([1] * 5, 0.98)[0] == 1.0 and util([9] * 5, 0.32)[0] == 0.3  # util_max / util_min
    assert util([1] * 5)[0] == 0.85  # starts from util_init 0.8


def test_ci_admission_prices_launches_against_room_in_the_pool(churn, monkeypatch):
    monkeypatch.setattr(churn, "pid_alive", lambda pid: True)
    st = {"ci_profile": {"per_push_rm": 40, "target_util": 0.5},
          "running": [{"run_id": "a", "pid": 1}, {"run_id": "b", "pid": 2, "repo": "cics-crucible"},
                      {"run_id": "c", "pid": 3, "lane": "backfill"}]}
    ad = churn.ci_admission(st, {"queued_rm": 100, "active_rm": 20, "pool": 20})
    # 0.5 x 20 x 60 = 600; minus 120 in hand, minus 80 for the one live gitgalaxy-CI worker = 400; 80 a launch
    assert ad == {"target_util": 0.5, "per_launch_rm": 80, "committed_rm": 80, "room_rm": 400, "admit": 5}
    assert churn.ci_admission(st, {"queued_rm": 900, "active_rm": 0, "pool": 20})["admit"] == 0  # no room: holds
    assert churn.ci_admission({}, {"pool": 20})["per_launch_rm"] == 20  # nothing learned: 2 x default 5 a push, 2 pushes
    # 2026-10-23 storm: room for 5, but the queued runs' median wait is 14.4 min -> held, and ci_mode says why
    ad = churn.ci_admission(st, {"queued_rm": 100, "active_rm": 20, "pool": 20}, {"queued": 80, "median_wait_min": 14.4})
    assert ad["admit"] == 0 and ad["room_rm"] == 400 and "14.4 min over 10" in ad["held"]
    mode, why = churn.ci_mode({}, {"queued": 80, "median_wait_min": 14.4}, ad)
    assert mode == "busy" and "held (queued runs' median wait 14.4" in why
    for q in ({"queued": 5, "median_wait_min": 9.9}, {"error": "gh down", "median_wait_min": 30}, None):
        assert churn.ci_admission(st, {"queued_rm": 100, "active_rm": 20, "pool": 20}, q)["admit"] == 5


def test_the_ci_summary_counts_admission_holds_and_whether_waits_earned_them(churn):
    for admit, wait in ((3, 1.0), (0, 7.5), (0, 2.0), (2, 9.0)):
        churn.log_ci_snapshot({"ci_mode": "busy" if admit < 1 else "calm", "ci_admission": {"admit": admit},
                               "ci_backlog": {"job_wait_p50": wait}, "queue": [], "running": []},
                              {"queued": 1, "median_wait_min": 1.0})
    s = churn.ci_snapshot_summary()
    assert "busy 50% of 4 ticks" in s and "admission held 2 ticks, 1 of them with PR job wait p50 over 5 min" in s


def test_a_refused_precheck_send_back_keeps_the_report(churn, monkeypatch):
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": GOOD_BODY})
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, body: ["PR body lacks Sibling gaps"])
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)

    def refuse(ns):
        raise FileExistsError("run dir exists")
    monkeypatch.setattr(churn, "cmd_worker", refuse)
    (churn.RUNS / "r1").mkdir(parents=True)
    (churn.RUNS / "r1" / "meta.json").write_text(json.dumps({"run_id": "r1", "pr": 7, "worktree": "/x"}))
    put(churn, reports_pending=[{"run_id": "r1", "issue": 7, "status": "done", "report": "x", "precheck": "pending"}])
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    e = churn.load_state()["reports_pending"][0]
    assert e["precheck"] == "fail" and "could not launch" in e["precheck_problems"]


def test_reap_watches_the_workers_pr(churn, monkeypatch):
    rd = churn.RUNS / "5092-a"
    rd.mkdir(parents=True)
    (rd / "meta.json").write_text(json.dumps({"worktree": str(rd), "branch": "churn/5092-a", "issue": 5092, "model": "sonnet"}))
    (rd / "exit").write_text("0\n")
    (rd / "out.json").write_text(json.dumps({"result": "done", "session_id": "s"}))
    monkeypatch.setattr(churn, "worktree_pr", lambda wt, issue=None: ("churn/5092-a", 5204))
    st = {"prs": [], "running": [{"run_id": "5092-a", "pid": 0, "issue": 5092, "model": "sonnet"}]}
    churn.reap(st)
    assert st["prs"] == [{"number": 5204, "issue": 5092}]
    churn.reap({**st, "running": [{"run_id": "5092-a", "pid": 0, "issue": 5092, "model": "sonnet"}]})
    assert len(st["prs"]) == 1  # already watched


def _reaped_cost(churn, rid, meta, out, held=False):
    rd = churn.RUNS / rid
    rd.mkdir(parents=True)
    (rd / "meta.json").write_text(json.dumps({"run_id": rid, "worktree": str(rd), "branch": "b", "issue": 1,
                                              "model": "sonnet", **meta}))
    (rd / "exit").write_text("0\n")
    (rd / "out.json").write_text(json.dumps({"result": "done", "session_id": "s", **out}))
    if held:
        (rd / "plan_held").write_text("{}")
    st = {"prs": [], "running": [{"run_id": rid, "pid": 0, "issue": 1, "model": "sonnet"}]}
    churn.reap(st)
    return st["usage"]["log"][-1]["cost_usd"], json.loads((rd / "meta.json").read_text())


def test_a_resumed_session_logs_only_its_own_cost(churn):
    """2026-10-18: `claude -p --resume` reports the session's total, so a send-back logged the whole session again."""
    cost, meta = _reaped_cost(churn, "1-a", {}, {"total_cost_usd": 0.69})
    assert cost == 0.69 and meta["session_cost_usd"] == 0.69
    assert churn.session_cost_at(meta) == 0.69
    cost, meta = _reaped_cost(churn, "1-b", {"resume_base_usd": 0.69}, {"total_cost_usd": 0.95})
    assert cost == 0.26 and meta["session_cost_usd"] == 0.95
    assert churn.session_cost_at({"run_id": "1-a"}) == 0.69  # a run from before the fix: its out.json


def test_a_plan_first_run_counts_its_plan_once(churn):
    cost, _ = _reaped_cost(churn, "1-p", {"plan": True, "plan_cost_usd": 0.4}, {"total_cost_usd": 1.5})
    assert cost == 1.5  # phase 2 resumed the plan session: its total already holds the plan
    cost, _ = _reaped_cost(churn, "1-h", {"plan": True, "plan_cost_usd": 0.4}, {"total_cost_usd": 0.4}, held=True)
    assert cost == 0.4
    cost, _ = _reaped_cost(churn, "1-c", {"plan": True, "plan_cost_usd": 0.4}, {})  # phase 2 crashed: no out total
    assert cost == 0.4


def test_parked_flaked_and_clean_prs_do_not_hold_normal_churn(churn):
    snap = {str(n): pr(head=f"h{n}", labels=["shepherd:needs-fix"]) for n in (1, 2, 3)}
    st = {"prs": [{"number": 1}, {"number": 2, "flake_head": "h2", "flake_at": churn.iso(churn.now())},
                  {"number": 3, "clean_head": "h3"}], "queue": [], "stalled": []}
    assert churn.prs_needing_work(snap, [], st) == ["1"]
    st["queue"] = [item(9, pr=1, needs_owner=True)]
    assert churn.prs_needing_work(snap, [], st) == []
    st["queue"], st["stalled"] = [], ["orphan PR #1"]
    assert churn.prs_needing_work(snap, [], st) == []


def test_nothing_failing_marks_the_head_clean_and_a_later_failure_queues_a_fix(churn):
    st = {"prs": [{"number": 7, "issue": 3}], "queue": [], "running": []}
    snap = {"7": pr(head="h1", labels=["shepherd:needs-fix"], branch="churn/3-x")}
    assert churn.queue_pr_fixes(st, snap, triage=lambda n: []) == [] and st["prs"][0]["clean_head"] == "h1"
    assert churn.queue_pr_fixes(st, snap, triage=lambda n: ["real"]) == ["#7"]


def test_orphans_name_what_has_no_next_step(churn, monkeypatch):
    monkeypatch.setattr(churn, "pr_is_open", lambda n, snap: True)
    snap = {"10": pr(head="h10", labels=["shepherd:merge"]),            # approved, waits on CI: fine
            "11": pr(head="h11", labels=["shepherd:merge", "shepherd:needs-fix"]),  # red, nothing queued: orphan
            "12": pr(head="h12"),                                         # unreviewed: a review need, fine
            "13": pr(head="h13", labels=["shepherd:merge"])}              # held for the owner: fine
    st = {"prs": [{"number": 10, "reviewed_head": "h10", "verdict": "merge"},
                  {"number": 11, "reviewed_head": "h11", "verdict": "merge"}, {"number": 12},
                  {"number": 13, "reviewed_head": "h13", "verdict": "hold", "note": "workflow edit"}],
          "queue": [item(5, after_prs=[99])], "running": [], "reports_pending": [], "followups": []}
    out = churn.orphans(st, snap, [])
    assert set(out) == {"orphan PR #11", "orphan blocker #99"}
    monkeypatch.setattr(churn, "ci_in_flight", lambda head: head == "h11")  # 2026-10-21: CI still running at this head
    assert "orphan PR #11" not in churn.orphans(st, snap, [])
    monkeypatch.setattr(churn, "ci_in_flight", lambda head: False)
    st["queue"].append(item(5, pr=11))
    assert "orphan PR #11" not in churn.orphans(st, snap, [])
    st["queue"].append(item(6, pr=11, needs_owner=True))
    lines = churn.owner_items(st, snap)
    assert lines[0].startswith("PR #13 on hold: workflow edit") and any("queue #6 (PR #11)" in x for x in lines)


def test_an_owner_workflow_ok_on_the_pr_survives_new_heads(churn, monkeypatch):
    put(churn, prs=[{"number": 5228, "issue": 4725}])
    churn.cmd_pr(argparse.Namespace(action="allow-workflows", number=5228, issue=None, head=None, verdict=None, note=None))
    assert churn.pr_allows_workflows(churn.load_state(), 5228) and not churn.pr_allows_workflows(churn.load_state(), 7)
    seen = []
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": GOOD_BODY})
    monkeypatch.setattr(churn, "precheck_problems", lambda meta, body: seen.append(meta.get("allow_workflows")) or [])
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    (churn.RUNS / "r1").mkdir(parents=True)
    (churn.RUNS / "r1" / "meta.json").write_text(json.dumps({"run_id": "r1", "pr": 5228, "allow_workflows": False}))
    churn.cmd_precheck(argparse.Namespace(run_id="r1"))
    assert seen == [True]


# ---------------------------------------------------------------- scope (owner 2026-10-16, rollout step 3)


def test_unknown_queue_keys_pass_through_and_quarantine_can_be_restored(churn):
    # 2026-10-16: a process on the previous code quarantined every item with the new `scope` key, emptying the queue
    st = {"queue": [item(1, colour="red")]}
    churn.normalize_state(st)
    assert st["queue"][0]["colour"] == "red" and not st.get("quarantine")
    st = {"queue": [item(2)], "quarantine": [
        {"t": "x", "where": "queue[1]", "why": "unknown keys", "value": item(3, scope="core")},
        {"t": "x", "where": "queue[2]", "why": "dup", "value": item(2)},
        {"t": "x", "where": "queue[3]", "why": "bad", "value": "not a dict"},
        {"t": "x", "where": "usage.log", "why": "not a list", "value": 7}]}
    notes = churn.restore_quarantine(st)
    assert [q["issue"] for q in st["queue"]] == [2, 3] and st["queue"][1]["scope"] == "core"
    assert any("already present" in n for n in notes)
    assert [e["where"] for e in st["quarantine"]] == ["queue[3]", "usage.log"]


def test_fresh_items_launch_from_the_skill_brief_only_with_plan_first(churn, tmp_path, monkeypatch):
    skill = tmp_path / "SKILL.md"
    skill.write_text("# x\n## Worker brief (fill in)\n- First: read the worker doc.\n- Draft PR only.\n\n## status\nother\n")
    monkeypatch.setattr(churn, "SKILL_MD", skill)
    st = {"features": {"plan_first": True}, "running": []}
    s = churn.direct_spec(st, {}, item(77, task="Owner OK (2026-10-16): tag it. Do #77", allow_workflows=True))
    assert s["worktree"] is None and s["plan"] is None
    assert "Issue #77" in s["brief"] and "Draft PR only." in s["brief"] and "## status" not in s["brief"]
    assert "## Owner decisions`: Owner OK (2026-10-16): tag it. Do #77" in s["brief"] and "allow_workflows" in s["brief"]
    assert churn.direct_spec({"features": {}}, {}, item(77)) is None  # no plan phase: the tick checks overlap
    assert churn.direct_spec(st, {}, item(77, repo="cics-crucible")) is None
    assert churn.direct_spec(st, {}, item(77, needs_owner=True)) is None
    assert churn.direct_spec(st, {}, item(77, lane="backfill")) is None
    assert churn.direct_spec(st, {"9": {"state": "open", "branch": "churn/77-x"}}, item(77)) is None
    assert churn.direct_spec({**st, "running": [{"issue": 77, "pid": 5}]}, {}, item(77)) is None
    monkeypatch.setattr(churn, "SKILL_MD", tmp_path / "missing.md")
    assert churn.direct_spec(st, {}, item(77)) is None


def test_ticks_run_on_sonnet_unless_an_opus_workers_pr_waits(churn):
    b = {"verdict": "RED", "free_slots": 0}
    def model(pending):
        return churn.gate({"reports_pending": pending, "running": [], "queue": [], "workers_paused": True}, b, [])[1]
    assert model([{"run_id": "1-a", "issue": 1, "model": "sonnet", "status": "done", "pr": 9}]) == "sonnet"
    assert model([{"run_id": "1-a", "issue": 1, "model": "opus", "status": "limit"}]) == "sonnet"
    assert model([{"run_id": "1-a", "issue": 1, "model": "opus", "status": "done", "pr": 9}]) == "opus"
    assert model([{"run_id": "1-a", "issue": 1, "model": "opus", "status": "done", "pr": 9, "review_model": "sonnet"}]) == "sonnet"


def _iss(n, *labels, title="t"):
    return {"number": n, "title": title, "labels": [{"name": x} for x in labels], "milestone": None}


# --- checklists (owner 2026-10-18) ------------------------------------------------------------------------------------

BODY = "## Acceptance criteria\n- [ ] first part\n- [x] already done\n* [ ]  second   part \n\ntext [ ] not a box\n"


def test_checklist_parses_keys_and_ticks_one_line(churn):
    items = churn.checklist(BODY)
    assert [(c["done"], c["text"]) for c in items] == [(False, "first part"), (True, "already done"), (False, "second   part")]
    assert items[2]["key"] == churn.check_key("Second part")  # whitespace and case do not change the key
    new = churn.tick_line(BODY, items[2]["key"], 77)
    assert "* [x] second   part (#77)\n" in new and "- [ ] first part" in new
    assert churn.tick_line(BODY, churn.check_key("already done"), 77) is None  # only an unchecked line ticks
    assert churn.PR_CHECK_RE.search("## Notes\n**Checklist:** done [c:0123abcd] -- all of it").groups()[:2] == ("done", "0123abcd")
    assert churn.PR_CHECK_RE.search("Checklist: partial [c:0123abcd] -- WEB SEND left").group(1) == "partial"


def test_pr_checks_reads_mid_line_and_several_markers(churn):  # #20: #5587's marker followed "Part of #4047."
    body = ("Part of #4047. Checklist: partial [c:0f9790f1] -- default not flipped\n"
            "- Checklist: done [c:b1335d47]\nno marker [c:deadbeef]\n")
    c = churn.pr_checks(body)
    assert c["checks"] == [["partial", "0f9790f1", "default not flipped"], ["done", "b1335d47", ""]]
    assert c["check"] == ["partial", "0f9790f1"] and churn.pr_checks("Part of #1.") == {}


def test_a_merged_pr_settles_every_line_and_without_an_issue_on_its_entry(churn, monkeypatch):
    gh = _Gh(churn, monkeypatch, BODY)
    k1, k2 = churn.check_key("first part"), churn.check_key("second part")
    st = {"prs": [9], "queue": [], "running": []}  # a legacy int entry: the issue comes from churn/4-
    snap = {"9": {**pr(state="closed", merged=True, branch="churn/4-x"), "checks": [["done", k1, ""], ["partial", k2, "b"]]}}
    notes = churn.settle_closed(st, snap)
    assert len(gh.sent) == 1 and len(gh.comments) == 1 and not st.get("followups")
    assert f"[c:{k1}] of #4 done, ticked" in notes[0] and f"[c:{k2}] of #4 partial" in notes[0]


def test_checklist_note_lists_unticked_keys(churn, monkeypatch):
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": BODY})
    note = churn.real_checklist_note(4)
    assert f"[c:{churn.check_key('first part')}] first part" in note and "already done" not in note
    assert "Checklist: done [c:<key>]" in note
    monkeypatch.setattr(churn, "gh_json", lambda path: {"body": "no list"})
    assert churn.real_checklist_note(4) == ""


class _Gh:
    """A GitHub stand-in for settle_check: one issue, and the PATCHed body it was sent."""
    def __init__(self, churn, monkeypatch, body, labels=("scope:core",)):
        self.issue = {"number": 4, "state": "open", "title": "t", "body": body, "labels": [{"name": x} for x in labels]}
        self.sent, self.comments = [], []
        monkeypatch.setattr(churn, "gh_json", lambda path: dict(self.issue))
        monkeypatch.setattr(churn, "run", lambda cmd, **kw: (self.comments.append(cmd[-1]) if "POST" in cmd else
                                                             self.sent.append(kw.get("input")))
                            or subprocess.CompletedProcess(cmd, 0, "{}", ""))


def test_a_merged_done_pr_ticks_its_line_and_queues_the_focus_issues_next(churn, monkeypatch):
    gh = _Gh(churn, monkeypatch, BODY)
    k = churn.check_key("first part")
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": []}
    snap = {"9": {**pr(state="closed", merged=True), "check": ["done", k]}}
    notes = churn.settle_closed(st, snap)
    assert gh.sent and "- [x] first part (#9)" in json.loads(gh.sent[0])["body"]
    assert "ticked, 1 left" in notes[0] and not st.get("followups") and st["prs"] == []
    assert len(st["queue"]) == 1 and f"[c:{churn.check_key('second part')}]" in st["queue"][0]["task"]


def test_partial_requeues_the_same_line_and_a_finished_list_goes_to_the_tick(churn, monkeypatch):
    k = churn.check_key("first part")
    gh = _Gh(churn, monkeypatch, BODY)
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": []}
    notes = churn.settle_closed(st, {"9": {**pr(state="closed", merged=True), "checks": [["partial", k, "WEB SEND"]]}})
    assert not gh.sent and f"[c:{k}]" in st["queue"][0]["task"]  # nothing ticked; the same line goes on
    assert gh.comments == [f'body=#9 merged: a partial slice of [c:{k}] "first part"; left: WEB SEND (promoter-bot)']
    assert "commented" in notes[0]  # #20: the issue says what the slice delivered
    gh = _Gh(churn, monkeypatch, "- [ ] only part\n- [x] other\n")
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": []}
    churn.settle_closed(st, {"9": {**pr(state="closed", merged=True), "check": ["done", churn.check_key("only part")]}})
    assert gh.sent and st["followups"][0]["pr"] == 9 and st["queue"] == []  # all ticked: the tick closes the issue
    gh = _Gh(churn, monkeypatch, BODY, labels=("scope:infra",))
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": []}
    notes = churn.settle_closed(st, {"9": {**pr(state="closed", merged=True), "check": ["done", k]}})
    assert gh.sent and "1 left" in notes[0] and len(st["queue"]) == 1  # any focus issue queues its next line, any scope
    monkeypatch.setattr(churn, "in_focus", churn.real_in_focus)
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": [], "focus": {"issues": [77]}}
    notes = churn.settle_closed(st, {"9": {**pr(state="closed", merged=True), "check": ["done", k]}})
    assert gh.sent and st["queue"] == []  # off the focus: ticked, nothing queued


def test_core_parts_counts_lines_and_core_linked_merges(churn):
    lo = churn.dt.datetime(2026, 10, 13, tzinfo=churn.dt.timezone.utc)

    def gh(path):
        if path.startswith(f"repos/{churn.REPO}/issues?labels=scope:core"):
            return [{"number": 4, "body": BODY}, {"number": 5, "body": "no list"}] if "page=1" in path else []
        return {"items": [{"number": 6}]}  # closed today
    merged = [{"number": 1, "head": {"ref": "churn/4-a"}}, {"number": 2, "head": {"ref": "x"}, "body": "Part of #6"},
              {"number": 3, "head": {"ref": "churn/7-a"}, "title": "infra"}]
    c = churn.core_parts(gh, merged, lo, lo + churn.dt.timedelta(hours=4))
    assert (c["parts"], c["parts_done"], c["parts_left"], c["merged_core"]) == (4, 1, 3, 2)
    assert c["core_per_hour"] == 0.5 and c["eta_hours"] == 6


def test_core_counts_follow_this_hosts_lane(churn, monkeypatch):  # owner 2026-10-18: DOOM is the other box's core
    lo = churn.dt.datetime(2026, 10, 13, tzinfo=churn.dt.timezone.utc)
    doom = {"title": "DOOM Port Speedrun"}

    def gh(path):
        if path.startswith(f"repos/{churn.REPO}/issues?labels=scope:core"):
            return [{"number": 4, "body": BODY}, {"number": 8, "body": "x", "milestone": doom}] if "page=1" in path else []
        return {"items": [{"number": 9, "milestone": doom}]}
    merged = [{"number": 1, "head": {"ref": "churn/8-a"}}, {"number": 2, "head": {"ref": "churn/9-a"}},
              {"number": 3, "head": {"ref": "churn/4-a"}}]
    monkeypatch.setattr(churn, "HOST", {"exclude_milestones": ["DOOM Port Speedrun"]})
    c = churn.core_parts(gh, merged, lo, lo + churn.dt.timedelta(hours=4))
    assert (c["parts"], c["parts_left"], c["merged_core"]) == (3, 2, 1)  # #8 / #9 and their PRs are not this host's
    assert churn.host_search() == ' -milestone:"DOOM Port Speedrun"'
    monkeypatch.setattr(churn, "HOST", {"milestones": ["DOOM Port Speedrun"]})
    assert churn.host_search() == ' milestone:"DOOM Port Speedrun"'
    assert churn.core_parts(gh, merged, lo, lo + churn.dt.timedelta(hours=4))["merged_core"] == 2


# --- worktree gc (owner 2026-10-17) -----------------------------------------------------------------------------------

def test_gc_removes_only_finished_unused_worktrees_and_keeps_dirty_ones(churn, tmp_path, monkeypatch):
    wt = tmp_path / "wts"
    monkeypatch.setattr(churn, "WT", wt)
    monkeypatch.setattr(churn, "TOOLS", wt / "churn-tools")
    old, fresh = churn.now() - churn.dt.timedelta(hours=72), churn.now() - churn.dt.timedelta(hours=2)
    trees = [(str(wt / n), b) for n, b in [("done", "churn/1-a"), ("dirty", "churn/2-a"), ("recent", "churn/3-a"),
                                           ("open", "churn/4-a"), ("busy", "churn/5-a"), ("churn-tools", "churn/6-a"),
                                           ("_shared-scratch", "churn/7-a"), ("detached", "")]]
    trees.append(("/elsewhere/done", "churn/8-a"))
    closed = {"churn/1-a": old, "churn/2-a": old, "churn/3-a": fresh, "churn/5-a": old, "churn/6-a": old,
              "churn/7-a": old, "churn/8-a": old}
    _run(churn, "5-x", worktree=str(wt / "busy"))
    st = {"running": [{"run_id": "5-x", "pid": 1}], "queue": [], "reports_pending": []}
    removed = []

    class R:
        def __init__(self, rc):
            self.returncode = rc

    def remove(path):
        removed.append(Path(path).name)
        return R(1 if path.endswith("dirty") else 0)

    monkeypatch.setattr(churn, "run", lambda *a, **k: R(0))  # the prune
    notes = churn.gc_worktrees(st, worktrees=trees, closed=closed, remove=remove)
    assert sorted(removed) == ["dirty", "done"]
    assert notes[0].startswith("removed 1 finished worktree") and "done" in notes[0]
    assert "kept 1" in notes[1] and "dirty" in notes[1]


def test_scrub_deletes_only_sqlite_side_files_and_refuses_real_changes(churn, tmp_path):  # 2026-12-07
    import subprocess
    repo = tmp_path / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a"], check=True)
    (repo / "docs").mkdir()
    for junk in ("docs/m.db-wal", "docs/m.db-shm"):
        (repo / junk).write_text("j")
    assert churn.scrub_worktree(str(repo)) is True
    assert not (repo / "docs" / "m.db-wal").exists() and not (repo / "docs" / "m.db-shm").exists()
    (repo / "docs" / "m.db-wal").write_text("j")
    (repo / "notes.md").write_text("mine")  # real work beside the junk: nothing is deleted
    assert churn.scrub_worktree(str(repo)) is False and (repo / "docs" / "m.db-wal").exists()
    (repo / "notes.md").unlink()
    (repo / "a.txt").write_text("edited")
    assert churn.scrub_worktree(str(repo)) is False
    assert churn.scrub_worktree(str(tmp_path / "missing")) is False


def test_gc_dirty_trees_do_not_use_up_the_limit_and_are_skipped_next_run(churn, tmp_path, monkeypatch):  # 2026-12-07
    monkeypatch.setattr(churn, "WT", tmp_path)
    old = churn.now() - churn.dt.timedelta(hours=72)
    names = ["d1", "d2", "c1", "c2", "c3"]  # oldest first: the two dirty trees used to block a limit of 2 forever
    trees = [(str(tmp_path / n), f"churn/{i}-a") for i, n in enumerate(names)]
    closed = {f"churn/{i}-a": old + churn.dt.timedelta(minutes=i) for i in range(len(names))}
    removed, scrubbed = [], []

    class R:
        returncode = 0

    def scrub(path):
        scrubbed.append(Path(path).name)
        return not Path(path).name.startswith("d")

    monkeypatch.setattr(churn, "run", lambda *a, **k: R())  # the prune
    st = {"queue": []}
    notes = churn.gc_worktrees(st, limit=2, worktrees=trees, closed=closed,
                               remove=lambda p: removed.append(Path(p).name) or R(), scrub=scrub)
    assert removed == ["c1", "c2"] and scrubbed == ["d1", "d2", "c1", "c2"]
    assert "kept 2" in notes[1] and notes[-1].startswith("1 more")
    dirty = churn.load_state()["worktree_gc_dirty"]
    assert sorted(Path(p).name for p in dirty) == ["d1", "d2"]
    removed.clear(), scrubbed.clear()
    churn.gc_worktrees({"queue": [], "worktree_gc_dirty": dirty}, limit=2, worktrees=trees[:2] + trees[4:],
                       closed=closed, remove=lambda p: removed.append(Path(p).name) or R(), scrub=scrub)
    assert scrubbed == ["c3"] and removed == ["c3"]  # d1 / d2 not looked at again within the week


def test_gc_dry_run_lists_and_the_limit_leaves_the_rest(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "WT", tmp_path)
    old = churn.now() - churn.dt.timedelta(hours=72)
    trees = [(str(tmp_path / f"t{i}"), f"b{i}") for i in range(5)]
    closed = {f"b{i}": old for i in range(5)}
    calls = []
    notes = churn.gc_worktrees({"queue": []}, dry_run=True, limit=2, worktrees=trees, closed=closed,
                               remove=lambda p: calls.append(p))
    assert not calls and len([n for n in notes if n.startswith("would remove")]) == 2 and notes[-1].startswith("3 more")


def test_gc_runs_every_six_hours_and_not_on_red(churn, monkeypatch):
    monkeypatch.setitem(churn.WT_GC_DEFAULT, "enabled", True)
    calls = []
    monkeypatch.setattr(churn, "gc_worktrees", lambda st: calls.append(1) or ["removed 1"])
    assert churn.gc_worktrees_if_due({"verdict": "RED"}) == [] and not calls
    assert churn.gc_worktrees_if_due({"verdict": "GREEN"}) == ["removed 1"]
    assert churn.gc_worktrees_if_due({"verdict": "GREEN"}) == [] and len(calls) == 1  # within every_h


def test_disk_pressure_runs_the_gc_hourly_with_a_short_grace_even_on_red(churn, monkeypatch):  # #31
    monkeypatch.setitem(churn.WT_GC_DEFAULT, "enabled", True)
    calls = []
    monkeypatch.setattr(churn, "gc_worktrees", lambda st, **kw: calls.append(kw) or ["removed 1"])
    yellow = {"verdict": "YELLOW", "reasons": ["disk filling, /: 42 GB free of 491 GB (8%)"]}
    assert churn.gc_worktrees_if_due({"verdict": "GREEN"}) == ["removed 1"] and calls == [{}]
    assert churn.gc_worktrees_if_due(yellow) == []  # within disk_every_h (1 h)
    with churn.edit_state() as st:
        st["worktree_gc_at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=2))  # < every_h 6, > disk_every_h 1
    assert churn.gc_worktrees_if_due(yellow) == ["removed 1"] and calls[-1] == {"limit": 100, "grace_h": 1}
    with churn.edit_state() as st:
        st["worktree_gc_at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=2))
    assert churn.gc_worktrees_if_due({"verdict": "RED", "reasons": ["load1 9 >= 6 cores"]}) == []  # RED, not disk
    assert churn.gc_worktrees_if_due({"verdict": "RED", "reasons": ["disk almost full, /: 9 GB free"]}) == ["removed 1"]


def test_gc_takes_an_idle_worker_tree_that_never_had_a_pr(churn, tmp_path, monkeypatch):  # #31
    monkeypatch.setattr(churn, "WT", tmp_path)
    old, fresh = churn.now() - churn.dt.timedelta(hours=3), churn.now()
    trees = [(str(tmp_path / "nopr-old"), "churn/5623-20261020T0736Z"), (str(tmp_path / "nopr-live"), "churn/7-x"),
             (str(tmp_path / "has-open-pr"), "churn/8-x"), (str(tmp_path / "hand"), "feature/mine"),
             (str(tmp_path / "busy"), "churn/9-x")]
    _run(churn, "9-x", worktree=str(tmp_path / "busy"))
    st = {"running": [{"run_id": "9-x", "pid": 1}], "queue": [], "reports_pending": []}
    seen = {str(tmp_path / "nopr-live"): fresh}
    notes = churn.gc_worktrees(st, dry_run=True, grace_h=1, worktrees=trees, closed={}, pr_heads={"churn/8-x"},
                               activity=lambda p: seen.get(p, old))
    assert notes == [f"would remove nopr-old (churn/5623-20261020T0736Z, no PR, idle since {churn.iso(old)})"]
    assert not [n for n in churn.gc_worktrees(st, dry_run=True, grace_h=1, worktrees=trees, closed={},
                                               activity=lambda p: old) if "would remove" in n]  # no PR list: skipped


def test_a_box_held_two_hours_with_work_queued_and_nothing_running_pages_once(churn, monkeypatch):  # #31
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: sent.append(key) or True)
    put(churn, queue=[item(1)], running=[])
    yellow = {"verdict": "YELLOW", "reasons": ["disk filling, /: 42 GB free of 491 GB (8%)"]}
    churn.note_box(churn.load_state(), yellow)
    assert sent == []  # just turned YELLOW
    with churn.edit_state() as st:
        st["box_streak"]["since"] = churn.iso(churn.now() - churn.dt.timedelta(hours=3))
    churn.note_box(churn.load_state(), yellow)
    assert len(sent) == 1 and sent[0].startswith("box-held-YELLOW-")
    _run(churn, "2-x", issue=2, worktree="/x")
    with churn.edit_state() as st:
        st["running"] = [{"run_id": "2-x", "pid": 1, "issue": 2, "agent": "churn"}]
    sent.clear()
    churn.note_box(churn.load_state(), yellow)  # a worker is running: the box is busy, not stuck
    assert sent == []
    churn.note_box(churn.load_state(), {"verdict": "GREEN", "reasons": []})
    assert "since" in churn.load_state()["box_streak"] and churn.load_state()["box_streak"]["verdict"] == "GREEN"


def test_closed_branches_drops_a_branch_with_an_open_pr(churn, monkeypatch):
    out = json.dumps([{"headRefName": "a", "state": "MERGED", "closedAt": "2026-10-10T00:00:00Z"},
                      {"headRefName": "b", "state": "CLOSED", "closedAt": "2026-10-10T00:00:00Z"},
                      {"headRefName": "b", "state": "OPEN", "closedAt": None}])

    class R:
        returncode, stdout, stderr = 0, out, ""

    monkeypatch.setattr(churn, "run", lambda *a, **k: R())
    assert set(churn.closed_branches()) == {"a"}


# --- phone alerts via ntfy (owner 2026-10-17) -------------------------------------------------------------------------

def _topic(churn, **kw):
    churn.NOTIFY.write_text(json.dumps({"topic": "churn-test", **kw}))


def test_notify_sends_once_per_cooldown_and_never_without_a_topic(churn):
    sent = []
    assert not churn.notify("k", "t", "m", post=sent.append) and not sent  # no topic file: silent
    _topic(churn)
    assert churn.notify("k", "churn: t \u2014 x", "m", priority="urgent", post=sent.append)
    assert sent[0].full_url == "https://ntfy.sh/churn-test" and sent[0].headers["Priority"] == "urgent"
    assert sent[0].headers["Title"] == "churn: t ? x"  # HTTP headers are latin-1
    assert not churn.notify("k", "t", "m", post=sent.append) and len(sent) == 1
    assert churn.notify("other", "t", "m", post=sent.append) and len(sent) == 2


def test_notify_titles_name_the_configured_host(churn, monkeypatch):
    """#11: two hosts post to one ntfy topic, so an alert says which box sent it; the cooldown key is unchanged."""
    _topic(churn)
    sent = []
    assert churn.notify("k", "watchdog: tick gate stopped", "m", post=sent.append)
    assert sent[-1].headers["Title"] == "watchdog: tick gate stopped"  # hashed default host_id: no prefix
    monkeypatch.setitem(churn._CFG, "host_id", "nyx")
    assert churn.notify("k2", "watchdog: tick gate stopped", "m", post=sent.append)
    assert sent[-1].headers["Title"] == "nyx: watchdog: tick gate stopped"
    assert set(churn.notify_cfg()["sent"]) == {"k", "k2"}


def test_notify_failure_never_raises(churn):
    _topic(churn)

    def boom(req):
        raise churn.urllib.error.URLError("offline")

    assert churn.notify("k", "t", "m", post=boom) is False
    assert "sent" not in churn.notify_cfg()  # not recorded, so the next tick retries


def test_two_failed_ticks_in_a_row_page_and_a_good_tick_resets(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)

    def bad():
        raise ValueError("state broke")

    for _ in range(2):
        with pytest.raises(ValueError):
            churn.guarded_tick(bad)
    assert pages == ["gate-crash"] and not churn.HEARTBEAT.exists()
    assert churn.guarded_tick(lambda: 0) == 0 and churn.HEARTBEAT.exists() and not churn.GATE_FAILS.exists()


def test_claude_login_failure_pages(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, kw["priority"])) or True)
    churn.auth_alert("API Error: 401 Invalid bearer token. Please run /login", "worker 1-x")
    churn.auth_alert("ordinary failure: tests red", "worker 2-x")
    assert pages == [("claude-auth", "urgent")]


def test_work_stop_pages_once_per_idle_spell_with_reasons_then_says_resumed(churn, monkeypatch):
    _topic(churn)
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, title, msg)) or True)
    last = churn.iso(churn.now() - churn.dt.timedelta(hours=2))
    st = {"queue": [item(7)], "running": [], "usage": {"log": [{"t": last, "model": "sonnet", "issue": 7},
                                                               {"t": churn.iso(churn.now()), "model": "orchestrator-sonnet", "issue": 0}]}}
    yellow = {"verdict": "YELLOW", "free_slots": 0, "reasons": ["disk filling, /: 49 GB free of 491 GB (10%)"]}
    assert churn.work_stop_check(st, yellow, {}).startswith("no workers for 2.0 h")
    assert len(pages) == 1 and pages[0][0] == f"work-stopped-{last}" and "disk filling" in pages[0][2]
    assert churn.work_stop_check(st, yellow, {}) is None  # same spell: once
    st["running"] = [{"run_id": "r1", "issue": 7, "pid": 123}]
    assert churn.work_stop_check(st, {"verdict": "GREEN", "free_slots": 1}, {}) == "work resumed"
    assert pages[-1][1] == "churn: working again" and "work_stopped" not in churn.notify_cfg()
    st["running"] = []
    churn.STOP.touch()  # stopped on purpose: no page
    assert churn.work_stop_check(st, yellow, {}) is None and len(pages) == 2


def test_work_stop_waits_out_short_gaps_and_starts_a_clock_without_history(churn, monkeypatch):
    _topic(churn)
    monkeypatch.setattr(churn, "notify", lambda *a, **kw: pytest.fail("paged"))
    recent = {"queue": [], "running": [], "usage": {"log": [{"t": churn.iso(churn.now()), "model": "opus", "issue": 3}]}}
    assert churn.work_stop_check(recent, None, {}) is None
    assert churn.work_stop_check({"queue": [], "running": []}, None, {}) is None
    assert churn.notify_cfg()["idle_seen"]


def test_gate_alerts_disk_red_and_owner_waits_past_twelve_hours(churn, monkeypatch):
    _topic(churn)
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)
    st = {"queue": [item(7, needs_owner=True)], "prs": []}
    monkeypatch.setattr(churn, "owner_holds", lambda s, snap: [])
    monkeypatch.setattr(churn, "HOST", {"owner_pings": True})
    churn.gate_alerts(st, {"reasons": ["disk almost full, /: 20 GB free of 1900 GB (1%)"]}, {})
    assert pages == ["disk-red", "owner-new:queue #7"]  # #29: pinged as soon as it appears
    churn.gate_alerts(st, {"reasons": []}, {})
    assert pages == ["disk-red", "owner-new:queue #7"]  # nothing more until the reminder
    cfg = churn.notify_cfg()
    cfg["owner_seen"]["queue #7"] = churn.iso(churn.now() - churn.dt.timedelta(hours=13))
    churn.NOTIFY.write_text(json.dumps(cfg))
    churn.gate_alerts(st, {"reasons": []}, {})
    assert pages == ["disk-red", "owner-new:queue #7", "owner:queue #7"]
    churn.gate_alerts({"queue": [], "prs": []}, {"reasons": []}, {})  # answered: forgotten
    assert churn.notify_cfg()["owner_seen"] == {}


def test_owner_ping_carries_the_question_and_an_answered_item_stays_quiet(churn, monkeypatch, capsys):
    _topic(churn)
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: sent.append((key, msg)) or True)
    monkeypatch.setattr(churn, "owner_holds", lambda s, snap: [])
    churn.gate_alerts({"queue": [item(6, needs_owner=True)], "prs": []}, {"reasons": []}, {})
    assert sent == []  # no host.owner_pings (melek: comms-bot pushes the call): only the 12 h reminder
    monkeypatch.setattr(churn, "HOST", {"owner_pings": True})
    (churn.H / "owner-questions").mkdir()
    (churn.H / "owner-questions" / "q.md").write_text(
        "## Owner question\nItem: queue #7\nQuestion: Count lambdas as functions?\nContext: c\n"
        "yes: Count them -- I will ...\nno: Do not count -- I will ...\nhold: Wait -- I leave it\n")
    st = {"queue": [item(7, needs_owner=True), item(8, needs_owner=True)], "prs": []}
    (churn.H / "owner-answers.jsonl").write_text(json.dumps({"id": "o1", "item": "queue #8: x", "applied": False}) + "\n")
    churn.gate_alerts(st, {"reasons": []}, {})
    assert sent == [("owner-new:queue #7", "Count lambdas as functions?\nyes: Count them\nno: Do not count\nhold: Wait")]
    cfg = churn.notify_cfg()
    cfg["owner_seen"]["queue #8"] = churn.iso(churn.now() - churn.dt.timedelta(hours=13))
    churn.NOTIFY.write_text(json.dumps(cfg))
    churn.gate_alerts(st, {"reasons": []}, {})
    assert [k for k, _ in sent] == ["owner-new:queue #7"]  # #28: answered, so no reminder either
    assert churn.owner_ref("PR #12 on hold: x") == ("PR", "12") and churn.owner_ref("stalled: review #3@a") == ("stalled", "review")
    assert churn.owner_ref("none") is None


def test_watchdog_flags_a_stale_gate_a_dead_timer_and_gh_auth_but_not_a_stop(churn):
    import os
    churn.HEARTBEAT.touch()
    assert churn.watchdog_checks(gh_ok=True, timer_active=True) == []
    old = churn.time.time() - 2 * 3600
    os.utime(churn.HEARTBEAT, (old, old))
    keys = [k for k, _, _ in churn.watchdog_checks(gh_ok=False, timer_active=False)]
    assert keys == ["stale", "timer", "gh-auth"]
    churn.STOP.touch()
    assert churn.watchdog_checks(gh_ok=False, timer_active=False) == []


def test_boot_alert_names_workers_lost_to_the_reboot(churn, monkeypatch):
    put(churn, running=[{"run_id": "5060-x", "pid": 1}])
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: sent.append((title, msg)) or True)
    assert churn.cmd_notify(argparse.Namespace(action="boot")) == 0
    assert sent[0][0] == "churn: box rebooted" and "5060-x" in sent[0][1]


# --- internet outage (owner 2026-10-17) -------------------------------------------------------------------------------

def _offline_run(churn, rid, issue, **meta):
    _run(churn, rid, issue=issue, worktree=f"/nonexistent/churn-{issue}", branch=f"churn/{issue}-x", **meta)
    rd = churn.RUNS / rid
    (rd / "out.json").write_text(json.dumps({"is_error": True, "terminal_reason": "api_error",
                                             "result": "API Error: Can't reach the API server (ENOTFOUND)"}))
    (rd / "exit").write_text("1")


def test_a_worker_that_lost_the_network_is_requeued_at_the_front_without_a_review(churn):
    _offline_run(churn, "77-x", 77)
    st = {"running": [{"run_id": "77-x", "issue": 77, "model": "sonnet", "task": "fix it", "lane": "ci"}],
          "queue": [item(1)], "reports_pending": [], "prs": [], "usage": {"log": []}}
    done = churn.reap(st)
    assert done[0]["status"] == "offline" and st["reports_pending"] == [] and st["running"] == []
    q = st["queue"][0]
    assert q["issue"] == 77 and q["lane"] == "ci" and q["task"].startswith("RESUME run 77-x") and "fix it" in q["task"]
    assert st["offline"]["requeued"] == 1 and st["queue"][1]["issue"] == 1


def test_an_offline_tick_holds_everything_and_recovery_pages_once(churn, monkeypatch):
    monkeypatch.setattr(churn, "unreachable", lambda hosts=churn.NET_HOSTS: ["api.github.com"])
    monkeypatch.setattr(churn, "refresh_tools", lambda: (_ for _ in ()).throw(AssertionError("no work offline")))
    a = argparse.Namespace(dry_run=False, force=False, reason=[])
    assert churn.cmd_tick(a) == 0 and churn.cmd_tick(a) == 0
    off = churn.load_state()["offline"]
    assert off["ticks"] == 2 and off["since"]
    with churn.edit_state() as st:
        st["offline"]["since"] = churn.iso(churn.now() - churn.dt.timedelta(hours=2))
        st["offline"]["requeued"] = 3
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((title, msg)) or True)
    churn.back_online()
    assert "offline" not in churn.load_state()
    assert pages[0][0] == "churn: back online" and "2.0 h" in pages[0][1] and "3 worker" in pages[0][1]


def test_a_short_blip_is_logged_not_paged(churn, monkeypatch):
    with churn.edit_state() as st:
        st["offline"] = {"since": churn.iso(churn.now() - churn.dt.timedelta(minutes=5)), "ticks": 1}
    pages = []
    monkeypatch.setattr(churn, "notify", lambda *a, **kw: pages.append(a) or True)
    churn.back_online()
    assert not pages and "back online after " in churn.LOG.read_text()  # iso() keeps minutes


def test_urgent_alerts_that_fail_offline_are_delivered_later(churn, monkeypatch):
    _topic(churn)

    def boom(req):
        raise churn.urllib.error.URLError("offline")

    assert not churn.notify("disk-red", "churn: disk almost full", "m", priority="urgent", post=boom)
    assert not churn.notify("disk-red", "churn: disk almost full", "m", priority="urgent", post=boom)  # deduped
    assert not churn.notify("low", "t", "m", post=boom)  # default priority: dropped
    assert [m["key"] for m in churn.notify_cfg()["outbox"]] == ["disk-red"]
    sent = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(churn.urllib.request, "urlopen", lambda req, timeout: sent.append(req) or Resp())
    assert churn.flush_outbox() == 1 and churn.notify_cfg()["outbox"] == []
    assert sent[0].headers["Title"].startswith("churn: disk almost full (delayed, raised ")


def test_watchdog_skips_the_gh_login_check_while_offline(churn, monkeypatch):
    monkeypatch.setattr(churn, "unreachable", lambda hosts=churn.NET_HOSTS: list(hosts))
    assert churn.watchdog_checks(timer_active=True) == []


def test_unreachable_reports_hosts_whose_connect_fails(churn, monkeypatch):
    def connect(addr, timeout):
        if addr[0] == "api.github.com":
            raise OSError("ENOTFOUND")
        return type("S", (), {"close": lambda self: None})()

    monkeypatch.setattr(churn.socket, "create_connection", connect)
    assert churn.real_unreachable() == ["api.github.com"]


# --- weekly limits and failure streaks (owner 2026-10-17) -------------------------------------------------------------

def test_limit_reset_reads_a_dated_weekly_reset(churn):
    local = churn.dt.datetime.now().astimezone()
    day = local + churn.dt.timedelta(days=4)
    r = churn.limit_reset(f"You've hit your weekly limit · resets {day.strftime('%b')} {day.day}, 9pm (Europe/Berlin)")
    got = r.astimezone()
    assert (got.month, got.day, got.hour, got.minute) == (day.month, day.day, 21, 5)
    wd = local + churn.dt.timedelta(days=3)
    got = churn.limit_reset(f"weekly limit reached, resets {wd.strftime('%A')} at 9:30am").astimezone()
    assert (got.day, got.hour, got.minute) == (wd.day, 9, 35)
    soon = churn.limit_reset("You've hit your session limit · resets 11:59pm")  # the 5-hour form still works
    assert churn.dt.timedelta(0) < soon - churn.now() <= churn.dt.timedelta(hours=24, minutes=5)
    assert churn.limit_reset("tests failed") is None


def test_a_session_reset_read_after_it_passed_is_not_tomorrow(churn, monkeypatch):
    """2026-11-13: a worker hit the limit at 13:01 and was reaped at 13:11; its "resets 1:10pm" had already passed and
    rolled to the next day, so churn sat paused 24 h. A stated time under SESSION_LIMIT_H ago has reset."""
    import time
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()

    def at(h, m):
        class Frozen(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                wall = cls(2026, 11, 13, h, m)
                return wall if tz is None else wall.astimezone(tz)
        return Frozen

    try:
        monkeypatch.setattr(churn.dt, "datetime", at(13, 11))
        got = churn.limit_reset("You've hit your 5-hour limit · resets 1:10pm (America/Detroit)").astimezone()
        assert (got.day, got.hour, got.minute) == (13, 13, 16)  # now + the 5-minute margin, not tomorrow
        monkeypatch.setattr(churn.dt, "datetime", at(13, 1))  # read in time: still the stated reset
        got = churn.limit_reset("You've hit your 5-hour limit · resets 1:10pm (America/Detroit)").astimezone()
        assert (got.day, got.hour, got.minute) == (13, 13, 15)
        monkeypatch.setattr(churn.dt, "datetime", at(19, 0))  # more than 5 h past: tomorrow's 1:10pm, as before
        got = churn.limit_reset("You've hit your session limit · resets 1:10pm").astimezone()
        assert (got.day, got.hour, got.minute) == (14, 13, 15)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_start_clear_pause_lifts_a_limit_pause_and_logs_it(churn, monkeypatch):
    monkeypatch.delenv("CHURN_RUN", raising=False)
    with churn.edit_state() as st:
        st["paused_until"] = "2026-11-14T18:15Z"
    churn.cmd_start(type("A", (), {"clear_pause": True})())
    assert churn.load_state().get("paused_until") is None
    assert "limit pause lifted by the owner (was until 2026-11-14T18:15Z)" in churn.LOG.read_text()
    with churn.edit_state() as st:
        st["paused_until"] = "2026-11-14T18:15Z"
    churn.cmd_start(type("A", (), {"clear_pause": False})())  # a plain start leaves a limit pause alone
    assert churn.load_state().get("paused_until") == "2026-11-14T18:15Z"


def test_limit_reset_keeps_the_wall_clock_across_a_dst_change(churn, monkeypatch):
    """Read on Wed Oct 28 (EDT), a reset on or after Sun Nov 1 (EST) is still at its stated local time."""
    import time
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()

    class Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 28, 17, 0) if tz is None else cls(2026, 10, 28, 21, 0, tzinfo=tz)

    monkeypatch.setattr(churn.dt, "datetime", Frozen)
    try:
        for text, day, hour, minute in (("weekly limit · resets Nov 1, 9pm", 1, 21, 5),
                                        ("weekly limit, resets Monday at 9:30am", 2, 9, 35)):
            got = churn.limit_reset(text).astimezone()
            assert (got.month, got.day, got.hour, got.minute) == (11, day, hour, minute), text
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_long_limit_pause_and_a_limit_loop_page(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)
    st = {"usage": {"log": []}}
    churn.record_limit(st, churn.now() + churn.dt.timedelta(days=3), "tick", "weekly limit · resets Oct 21, 9pm")
    assert pages[0].startswith("long-limit-") and st["paused_until"]
    st = {"usage": {"log": [], "limit_hits": [{"t": churn.iso(churn.now() - churn.dt.timedelta(hours=h)), "resets_at": "x"}
                                              for h in (1, 2, 3)]}}
    churn.record_limit(st, churn.now() + churn.dt.timedelta(hours=1), "tick")
    assert "limit-loop" in pages


def test_four_failed_workers_in_a_row_page_and_hold_launches(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, msg)) or True)
    monkeypatch.setattr(churn, "claude_version_note", lambda: "Claude Code 9.9.9.")
    st = {}
    for i, status in enumerate(["error", "crashed", "limit", "offline", "error"]):  # limit/offline do not count
        churn.track_failures(st, status, f"r{i}", "boom")
    assert st["fail_streak"]["n"] == 3 and not pages and "paused_until" not in st
    churn.track_failures(st, "error", "r9", "Unknown option --permission-mode")
    assert pages[0][0] == "fail-streak" and "9.9.9" in pages[0][1] and "--permission-mode" in pages[0][1]
    assert churn.parse_iso(st["paused_until"]) > churn.now()
    churn.track_failures(st, "done", "r10", "")
    assert "fail_streak" not in st


def test_claude_version_note_names_the_version_and_a_recent_install(churn, tmp_path, monkeypatch):
    v = tmp_path / "versions" / "2.1.302"
    v.parent.mkdir()
    v.write_text("")
    monkeypatch.setattr(churn, "CLAUDE", str(v))
    note = churn.claude_version_note()
    assert note.startswith("Claude Code 2.1.302, installed ") and "recent update" in note


def test_host_settings_come_from_the_config_file(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"project_root": "/data/proj", "repo": "acme/widget", "python": "/opt/venv/bin/python"}))
    monkeypatch.setenv("PROMOTER_BOT_CONFIG", str(cfg))
    monkeypatch.delenv("CHURN_HOME", raising=False)
    loader = importlib.machinery.SourceFileLoader("churn_cfg", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("churn_cfg", loader))
    loader.exec_module(mod)
    assert (mod.REPO, mod.ORG, str(mod.H), str(mod.V6), str(mod.WT)) == (
        "acme/widget", "acme", "/data/proj/handoffs", "/data/proj/repo", "/data/proj-worktrees")
    assert mod.DASH_REPO == "acme/squid-bot" and mod.SELFSCAN_PY == "/opt/venv/bin/python"
    brief = mod.AGY_BRIEF.format(issue=1, wt="w", branch="b", task="t", repo=mod.REPO, repo_dir=mod.V6, python=mod.SELFSCAN_PY)
    assert "/data/proj/repo" in brief and "/opt/venv/bin/python -m pytest" in brief


def _procs(loop_age=55, target=False):
    loop = "/bin/bash -c source snap.sh && eval 'until ! pgrep -f \"evidence.py prove\" >/dev/null; do sleep 15; done'"
    p = {100: (1, "python3 churn _run 5053-x", 300), 101: (100, "/usr/bin/claude -p go", 300),
         102: (101, loop, loop_age), 103: (102, "sleep 15", 0.1)}
    if target:
        p[200] = (1, "python3 tools/evidence.py prove", 10)
    return p


def test_stuck_workers_flags_a_wait_loop_that_matches_only_itself(churn):
    st = {"running": [{"run_id": "5053-x", "pid": 100}]}
    [(key, _, msg)] = churn.stuck_workers(st, _procs(), transcript=lambda pid: None)
    assert key == "stuck-5053-x" and "kill 102" in msg
    assert churn.stuck_workers(st, _procs(target=True), transcript=lambda pid: None) == []  # really waiting
    assert churn.stuck_workers(st, _procs(loop_age=5), transcript=lambda pid: None) == []  # too young to judge
    assert churn.stuck_workers({"running": [{"pid": 100}]}, _procs(), transcript=lambda pid: None) == []  # agy/legacy


def test_stuck_workers_flags_a_silent_transcript(churn, tmp_path):
    import os
    t = tmp_path / "s.jsonl"
    t.write_text("{}")
    st = {"running": [{"run_id": "5053-x", "pid": 100}]}
    procs = _procs(target=True)
    assert churn.stuck_workers(st, procs, transcript=lambda pid: t) == []
    old = churn.time.time() - 50 * 60
    os.utime(t, (old, old))
    [(_, _, msg)] = churn.stuck_workers(st, procs, transcript=lambda pid: t)
    assert "50 min" in msg and "evidence.py prove" in msg


def test_gate_ends_a_dead_wait_loop_on_its_second_sighting_only(churn, monkeypatch):
    st = {"running": [{"run_id": "5053-x", "pid": 100}]}
    killed, clock = [], [1_000_000.0]
    monkeypatch.setattr(churn.time, "time", lambda: clock[0])
    end = lambda procs: churn.end_dead_wait_loops(st, procs, kill=lambda pid, sig: killed.append(pid))
    assert end(_procs(loop_age=12)) == [] and killed == []  # first sighting: remembered
    clock[0] += 9 * 60
    [line] = end(_procs(loop_age=21))
    assert killed == [102] and "5053-x" in line and "evidence.py prove" in line
    assert end(_procs(loop_age=5)) == []  # too young
    killed.clear()
    end(_procs(loop_age=12))
    clock[0] += 9 * 60
    assert end(_procs(loop_age=21, target=True)) == [] and killed == []  # the job came back: a real wait


def test_gate_treats_a_reused_pid_as_a_new_loop(churn, monkeypatch):
    st = {"running": [{"run_id": "5053-x", "pid": 100}]}
    killed, clock = [], [1_000_000.0]
    monkeypatch.setattr(churn.time, "time", lambda: clock[0])
    churn.end_dead_wait_loops(st, _procs(loop_age=12), kill=lambda pid, sig: killed.append(pid))
    clock[0] += 9 * 60
    churn.end_dead_wait_loops(st, _procs(loop_age=11), kill=lambda pid, sig: killed.append(pid))  # started 8 min later
    assert killed == []


def test_every_churn_session_gets_the_self_wait_hook(churn):
    cmd = churn.claude_cmd("go", "sonnet", 1.0)
    hooks = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["PreToolUse"]
    assert hooks[0]["matcher"] == "Bash" and str(churn.SELF_WAIT_HOOK) in hooks[0]["hooks"][0]["command"]
    assert churn.SELF_WAIT_HOOK.exists()


@pytest.mark.parametrize(("cmd", "blocked"), [
    ('until ! pgrep -f "evidence.py prove" >/dev/null; do sleep 15; done; tail ev.log', True),
    ('while pgrep -f "det_mutation.py run" >/dev/null; do sleep 30; done', True),
    ("while pgrep -af det_mutation.py; do sleep 30; done", True),
    ('while ps aux | grep -q "heavy-run"; do sleep 5; done', True),
    ('until ! pgrep -f "[e]vidence.py prove" >/dev/null; do sleep 15; done', False),
    ("while kill -0 $pid 2>/dev/null; do sleep 15; done", False),
    ('pgrep -af "evidence.py prove"', False),
    ("while pgrep -x java >/dev/null; do sleep 5; done", False),
    ('until ! pgrep -f "evidence.py prove"; do sleep 15; done # self-wait-ok', False),
])
def test_self_wait_hook_blocks_only_loops_that_match_themselves(cmd, blocked):
    hook = SCRIPT.parent / "tools" / "block-self-wait.py"
    out = subprocess.run(["python3", str(hook)], input=json.dumps({"tool_input": {"command": cmd}}),
                         capture_output=True, text=True, check=True).stdout
    assert ('"deny"' in out) is blocked


class _BotGH:
    """A fake GitHub for tend_bot_prs: one bot PR, its merge state, its workflow runs."""

    def __init__(self, state="blocked", age_h=2, runs=(), busy=False, head="aaa111", labels=()):
        self.state, self.runs, self.busy, self.head = state, list(runs), busy, head
        self.labels = [{"name": lb} for lb in labels]
        self.created = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.calls = []

    def gh(self, path):
        if path.startswith("repos/o/r/pulls?"):
            return [{"number": 5317, "head": {"ref": "auto/evidence-refresh-full", "sha": self.head},
                     "created_at": self.created, "labels": self.labels},
                    {"number": 9, "head": {"ref": "churn/1-x", "sha": "b"}, "created_at": self.created}]
        if path == "repos/o/r/pulls/5317":
            return {"mergeable_state": self.state}
        if "/workflows/" in path:
            return {"workflow_runs": [{"id": 1}] if self.busy else []}
        return {"workflow_runs": self.runs}

    def sh(self, cmd):
        self.calls.append(cmd[:3])
        return subprocess.CompletedProcess(cmd, 0)


@pytest.fixture
def bot(churn, monkeypatch):
    monkeypatch.setattr(churn, "REPO", "o/r")
    monkeypatch.setitem(churn._CFG, "bot_prs", {"auto/evidence-refresh": "evidence-refresh.yml"})
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, *a, **k: pages.append(key))
    return churn, pages


def test_bot_pr_that_conflicts_is_rebuilt_once_per_head(bot):
    churn, _ = bot
    g = _BotGH(state="dirty")
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "#5317 conflicts with main" in line and g.calls == [["gh", "workflow", "run"]]
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and len(g.calls) == 1  # dispatched: wait for the new head
    g.head = "bbb222"
    churn.tend_bot_prs(g.gh, g.sh)
    assert len(g.calls) == 2  # a new head that conflicts again gets its own rebuild


def test_bot_pr_rebuild_waits_for_a_running_refresh_and_old_prs_are_rebuilt(bot):
    churn, _ = bot
    g = _BotGH(state="dirty", busy=True)
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and g.calls == []
    g = _BotGH(age_h=30)
    churn.BOT_PRS.write_text(json.dumps({"5317": {"head": g.head, "seen_at": g.created}}))
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "open 30 h" in line
    # A rebuilt head on a >24h-old PR gets a fresh 24h clock instead of immediately looping (#6428)
    g.head = "bbb222"
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and len(g.calls) == 1


def test_bot_pr_red_check_is_rerun_once_then_pages(bot):
    churn, pages = bot
    g = _BotGH(runs=[{"id": 7, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1},
                     {"id": 8, "name": "lint", "conclusion": "success"}])
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "reran" in line and g.calls == [["gh", "run", "rerun"]]
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and pages == []  # the rerun has not finished
    g.runs[0]["run_attempt"] = 2
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "paged" in line and pages == ["bot-pr-5317"] and len(g.calls) == 1
    assert churn.tend_bot_prs(g.gh, g.sh) == []  # paged once per head


def _group_gh(g, labels=()):
    """The same fake, with its bot PR on a golden-group branch."""
    def gh(path):
        got = g.gh(path)
        if path.startswith("repos/o/r/pulls?"):
            got[0]["head"]["ref"] = "golden-group/1-2-abc"
            got[0]["labels"] = [{"name": x} for x in labels]
        return got
    return gh


def test_a_red_golden_group_gets_a_rerun_then_a_worker_told_to_fix_the_member(bot):
    churn, pages = bot
    g = _BotGH(runs=[{"id": 7, "name": "full-suite", "conclusion": "failure", "run_attempt": 1}])
    [line] = churn.tend_bot_prs(_group_gh(g), g.sh)
    assert "reran" in line
    g.runs[0]["run_attempt"] = 2
    [line] = churn.tend_bot_prs(_group_gh(g), g.sh, open_issue=lambda n, ref, names: 77)
    assert "fix issue #77" in line and pages == ["bot-pr-5317"]
    state = {}
    churn.queue_bot_pr_red(state)
    [item] = state["queue"]
    assert item["issue"] == 77 and "member" in item["task"] and "commit no snapshots" in item["task"]


def test_a_golden_group_that_already_has_a_worker_is_left_to_it(bot):
    churn, _ = bot
    g = _BotGH(state="dirty")
    assert churn.tend_bot_prs(_group_gh(g, [churn.GROUP_FIX]), g.sh) == [] and g.calls == []


def test_bot_prs_off_without_config_and_churn_prs_are_ignored(bot, monkeypatch):
    churn, _ = bot
    g = _BotGH(state="dirty")
    monkeypatch.setitem(churn._CFG, "bot_prs", {})
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and g.calls == []


def test_bot_pr_with_an_uncomputed_merge_state_waits_a_tick(bot):
    churn, _ = bot
    g = _BotGH(state="unknown", runs=[{"id": 7, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1}])
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and g.calls == []  # no rerun of a PR that may conflict
    g.state = "dirty"
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "conflicts with main" in line and g.calls == [["gh", "workflow", "run"]]


def test_bot_pr_with_shepherd_merge_defers_reruns_to_shepherd_but_still_rebuilds_conflicts(bot):
    churn, pages = bot
    g = _BotGH(labels=("shepherd:merge",),
               runs=[{"id": 7, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1}])
    assert churn.tend_bot_prs(g.gh, g.sh) == [] and g.calls == [] and pages == []
    g.state = "dirty"
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "conflicts with main" in line and g.calls == [["gh", "workflow", "run"]]


def _red_rerun(g):
    g.runs = [{"id": 7, "name": "ground-truth", "conclusion": "failure", "run_attempt": 2}]
    churn_mem = {"5317": {"head": g.head, "seen_at": g.created, "rerun": "2026-12-01T00:00:00Z"}}
    return churn_mem


def test_red_bot_pr_opens_one_fix_issue_kept_across_rebuilt_heads(bot):
    """2026-12-06: #8564 sat red 19 days; its blocker #9122 was never given to a worker. One issue per bot PR."""
    churn, pages = bot
    g, opened = _BotGH(), []
    churn.BOT_PRS.write_text(json.dumps(_red_rerun(g)))
    open_issue = lambda n, ref, names: opened.append((n, ref, names)) or 9122
    [line] = churn.tend_bot_prs(g.gh, g.sh, open_issue=open_issue)
    assert "fix issue #9122" in line and opened == [(5317, "auto/evidence-refresh-full", "ground-truth")]
    assert pages == ["bot-pr-5317"]
    g.head = "bbb222"  # the PR is rebuilt: the first pass on the new head reruns its failed jobs
    churn.tend_bot_prs(g.gh, g.sh, open_issue=open_issue)
    assert json.loads(churn.BOT_PRS.read_text())["5317"]["issue"] == 9122  # carried to the new head
    book = json.loads(churn.BOT_PRS.read_text())
    book["5317"]["rerun"] = "x"
    churn.BOT_PRS.write_text(json.dumps(book))
    churn.tend_bot_prs(g.gh, g.sh, open_issue=open_issue)
    assert len(opened) == 1  # still the one issue


def test_a_gone_bot_pr_closes_its_fix_issue(bot):
    churn, _ = bot
    g = _BotGH()
    churn.BOT_PRS.write_text(json.dumps({"8564": {"head": "old", "issue": 9122, "ref": "auto/evidence-refresh-full"}}))
    lines = churn.tend_bot_prs(g.gh, g.sh)
    assert "bot PR #8564 is gone: closed its fix issue #9122" in lines
    assert ["gh", "issue", "close"] in g.calls and "8564" not in json.loads(churn.BOT_PRS.read_text())


def test_queue_bot_pr_red_queues_each_fix_issue_once(bot):
    churn, _ = bot
    book = {"5317": {"issue": 9122, "ref": "auto/evidence-refresh-full"}, "77": {"head": "x"}}
    st = {"queue": [], "running": [], "prs": []}
    assert churn.queue_bot_pr_red(st, {}, book) == ["#9122 (bot PR #5317)"]
    [item] = st["queue"]
    assert item["lane"] == "ci" and item["auto"] == "bot-pr-red" and "Fixes #9122" in item["task"]
    assert "Never push to the bot branch" in item["task"]
    assert churn.queue_bot_pr_red(st, {}, book) == []  # already queued
    st = {"queue": [], "running": [], "prs": [{"issue": 9122}]}
    assert churn.queue_bot_pr_red(st, {}, book) == []  # a worker PR has it


def test_stuck_evidence_refresh_pages_daily_with_the_release_gate_verdict(bot, monkeypatch):
    churn, _ = bot
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **k: sent.append((key, msg, k.get("cooldown_h"))))
    g = _BotGH(age_h=30)
    churn.BOT_PRS.write_text(json.dumps({"5317": {"head": g.head, "seen_at": g.created, "dispatched": "x", "issue": 9122}}))
    churn.tend_bot_prs(g.gh, g.sh, gate_probe=lambda: "Releases are BLOCKED: FAIL: 8.0 days")
    [(key, msg, cool)] = sent
    assert key == "bot-pr-stuck-5317" and cool == 24.0
    assert "open 30 h" in msg and "#9122" in msg and "Releases are BLOCKED" in msg


def test_stuck_alert_asks_the_release_gate_only_for_the_evidence_refresh(bot, monkeypatch):
    churn, _ = bot
    monkeypatch.setattr(churn, "notify", lambda *a, **k: True)
    asked = []
    assert churn.alert_stuck_bot_pr(1, "auto/other", "other.yml", 30, None, lambda: asked.append(1) or "x")
    assert asked == []
    churn.alert_stuck_bot_pr(1, "auto/evidence-refresh-full", "evidence-refresh.yml", 30, None,
                             lambda: asked.append(1) or "x")
    assert asked == [1]


def test_release_gate_status_reads_the_gate_script(churn, tmp_path):
    assert churn.release_gate_status(tmp_path) is None  # no gate in the checkout: say nothing
    script = tmp_path / churn.RELEASE_GATE
    script.parent.mkdir(parents=True)
    script.write_text("import sys\nprint('evidence as of commit abc')\nprint('FAIL: 9.0 days, limit 7')\nsys.exit(1)\n")
    assert churn.release_gate_status(tmp_path) == "Releases are BLOCKED: FAIL: 9.0 days, limit 7"
    script.write_text("print('evidence as of commit abc')\n")
    assert churn.release_gate_status(tmp_path) == "Releases can still publish: evidence as of commit abc"


# ---------------------------------------------------------------- credit lane (owner 2026-10-17)
@pytest.fixture
def credit(churn, tmp_path, monkeypatch):
    key = tmp_path / "credit.key"
    key.write_text("sk-ant-test\n")
    monkeypatch.setitem(churn.CREDIT_DEFAULT, "key_file", str(key))
    pages = []
    monkeypatch.setattr(churn, "notify", lambda k, *a, **kw: pages.append(k))
    return churn, key, pages


def _later(churn, **kw):
    return churn.iso(churn.now() + dt.timedelta(**kw))


def test_credit_balance_spends_the_earliest_expiry_first_and_drops_what_expires(churn):
    st = {"credit": {"grants": [{"t": "2026-10-01T00:00Z", "usd": 100}, {"t": "2026-10-01T00:00Z", "usd": 20,
                                                                         "expires": _later(churn, days=2)}],
                     "log": [{"t": churn.iso(churn.now()), "cost_usd": 30}]}}
    b = churn.credit_balance(st)
    assert b["balance"] == 90 and b["spent"] == 30 and b["next_expiry"] is None  # the expiring $20 went first
    st["credit"]["log"] = [{"t": churn.iso(churn.now()), "cost_usd": 5}]
    b = churn.credit_balance(st, at=churn.now() + dt.timedelta(days=3))
    assert b["expired"] == 15 and b["balance"] == 100  # $15 of the short grant lapsed unspent


def test_credit_ready_needs_grant_key_balance_and_a_plan_pause(credit):
    churn, key, _ = credit
    st = {"running": [], "credit": {}}
    assert churn.credit_ready(st, True) == (False, "no credit recorded (`churn credit add USD`)")
    st["credit"]["grants"] = [{"t": "2026-10-01T00:00Z", "usd": 100}]
    assert churn.credit_ready(st, False)[1].startswith("waiting for a plan limit pause")
    assert churn.credit_ready(st, True) == (True, "ready")
    st["credit"]["when"] = "always"
    assert churn.credit_ready(st, False)[0]
    st["credit"].update(when="paused", log=[{"t": churn.iso(churn.now()), "cost_usd": 97}])
    assert "below floor" in churn.credit_ready(st, True)[1]  # $3 left: not a whole run above the $1 floor
    st["credit"]["log"] = []
    key.unlink()
    assert "no API key" in churn.credit_ready(st, True)[1]


def test_expiring_credit_launches_without_a_plan_pause(credit):
    churn, _, _ = credit
    st = {"running": [], "credit": {"grants": [{"t": "2026-10-01T00:00Z", "usd": 50, "expires": _later(churn, days=1)}]}}
    assert churn.credit_ready(st, False) == (True, "expiring credit")


def test_credit_lane_launches_a_sonnet_item_outside_the_plan_slots(credit, monkeypatch):
    churn, _, _ = credit
    put(churn, queue=[item(9, model="opus"), item(5)], credit={"grants": [{"t": "2026-10-01T00:00Z", "usd": 10}]},
        features={"plan_first": True})
    monkeypatch.setattr(churn, "worker_brief_template", lambda: "BRIEF")
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    assert churn.credit_lane({"verdict": "GREEN", "free_slots": 1}, {}, False) == []  # plan not paused
    did = churn.credit_lane({"verdict": "GREEN", "free_slots": 1}, {}, True)
    [a] = launched
    assert did == ["credit worker for #5 (sonnet, cap $9.00)"] and a.lane == "credit" and a.budget_usd == 9.0
    assert a.queue_item["issue"] == 5 and [q["issue"] for q in churn.load_state()["queue"]] == [9]  # Opus stays with the plan
    assert churn.credit_lane({"verdict": "YELLOW", "free_slots": 1}, {}, True) == []
    assert churn.claude_slot_holders({"running": [{"run_id": "5-x", "pid": 4, "lane": "credit"}]}) == []


def test_only_credit_runs_get_the_key_and_plan_runs_drop_a_stray_one(credit, tmp_path, monkeypatch):
    churn, _, _ = credit
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stray")
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    envs = []
    monkeypatch.setattr(churn, "_claude", lambda cmd, cwd, env, o, e: envs.append((cmd, env)) or (0, {}))
    for rid, extra in (("1-plan", {"budget_usd": 4.0}), ("2-credit", {"lane": "credit", "budget_usd": 7.5})):
        _run(churn, rid, issue=1, model="sonnet", worktree=str(tmp_path), branch="b", **extra)
        (churn.RUNS / rid / "prompt.md").write_text("go")
        churn.cmd_run(argparse.Namespace(run_id=rid))
    (pcmd, penv), (ccmd, cenv) = envs
    assert pcmd[pcmd.index("--max-budget-usd") + 1] == "4.0"  # a plan run's own cap (the retro)
    assert "ANTHROPIC_API_KEY" not in penv and cenv["ANTHROPIC_API_KEY"] == "sk-ant-test"
    assert ccmd[ccmd.index("--max-budget-usd") + 1] == "7.5"


def _credit_run(churn, tmp_path, rid, out, cost=0.4):
    _run(churn, rid, issue=5, model="sonnet", worktree=str(tmp_path / "gone"), branch="churn/5-x", lane="credit",
         queue_item=item(5, task="the original task"))
    (churn.RUNS / rid / "out.json").write_text(json.dumps({**out, "total_cost_usd": cost}))
    (churn.RUNS / rid / "exit").write_text("1\n")
    return {"running": [{"run_id": rid, "pid": 0, "issue": 5, "model": "sonnet", "lane": "credit"}], "queue": [item(8)],
            "usage": {"log": []}}


def test_credit_ran_out_blocks_only_the_credit_lane_and_requeues_the_item(credit, tmp_path):
    churn, _, pages = credit
    st = _credit_run(churn, tmp_path, "5-a", {"is_error": True, "result": "Credit balance is too low to access the API"})
    [e] = churn.reap(st)
    assert e["status"] == "credit-out" and not st.get("reports_pending") and not st.get("paused_until")
    assert "ran out" in st["credit"]["blocked"] and pages == ["credit-lane"]
    assert st["usage"]["log"] == [] and st["credit"]["log"][0]["cost_usd"] == 0.4  # never in the plan's pacing ledger
    assert [q["issue"] for q in st["queue"]] == [5, 8] and st["queue"][0]["task"] == "the original task"


def test_a_credit_rate_limit_pauses_the_lane_not_the_plan(credit, tmp_path):
    churn, _, pages = credit
    st = _credit_run(churn, tmp_path, "5-b", {"is_error": True, "api_error_status": 429, "result": "rate_limit_error"})
    [e] = churn.reap(st)
    assert e["status"] == "credit-limit" and st["credit"]["paused_until"] and not st.get("paused_until") and pages == []
    st = _credit_run(churn, tmp_path, "5-c", {"is_error": True, "result": "Invalid API key"})
    assert churn.reap(st)[0]["status"] == "credit-auth" and "refused" in st["credit"]["blocked"]


def test_credit_cli_add_sync_and_unblock(credit, capsys):
    churn, _, _ = credit
    ns = lambda action, value=None, **kw: argparse.Namespace(action=action, value=value, expires=kw.get("expires"),  # noqa: E731
                                                              note=kw.get("note"))
    churn.cmd_credit(ns("add", "100", note="monthly"))
    with churn.edit_state() as st:
        st["credit"].update(blocked="API credit ran out", log=[{"t": churn.iso(churn.now()), "cost_usd": 12.5}])
    churn.cmd_credit(ns("sync", "80"))  # the Console says $80 left; the ledger said $87.50
    st = churn.load_state()
    assert churn.credit_balance(st)["balance"] == 80 and st["credit"]["blocked"]
    churn.cmd_credit(ns("add", "25", expires=str((churn.now() + dt.timedelta(days=30)).date())))  # was a fixed 2026-12-01: red from that day on
    st = churn.load_state()
    assert "blocked" not in st["credit"] and churn.credit_balance(st)["balance"] == 105
    assert "balance $105.00" in capsys.readouterr().out


# ---------------------------------------------------------------- weekly retro (owner 2026-10-18)
def test_retro_is_due_weekly_only_with_a_standing_issue(churn):
    st = {"running": [], "retro": {}}
    assert churn.retro_due(st) == (False, "no standing issue (`churn retro set issue N`)")
    st["retro"]["issue"] = 5399
    assert churn.retro_due(st) == (True, "due")
    st["retro"]["last"] = churn.iso(churn.now() - dt.timedelta(days=2))
    assert churn.retro_due(st)[1].startswith("next after")
    st["retro"]["last"] = churn.iso(churn.now() - dt.timedelta(days=8))
    st["running"] = [{"run_id": "5399-x", "pid": 7, "lane": "rsi"}]
    assert churn.retro_due(st) == (False, "an RSI job is running")


def test_retro_data_gathers_the_weeks_facts_without_a_model(churn, tmp_path):
    t = churn.iso(churn.now() - dt.timedelta(days=1))
    _run(churn, "1-a", issue=1, started=t, status="budget", cost_usd=15.0, task="slow one")
    _run(churn, "1-b", issue=1, started=t, status="done", cost_usd=2.0, resume_of="1-a")
    (churn.RUNS / "1-b" / "prompt.md").write_text("Send-back: the PR body has no class table")
    (churn.RUNS / "1-b" / "out.json").write_text(json.dumps({"permission_denials": [
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}]}))
    _run(churn, "2-old", issue=2, started="2026-01-01T00:00Z", status="done", cost_usd=99.0)
    inbox = tmp_path / "inbox.md"
    inbox.write_text("- [x] old (PR #1)\n- [ ] new lesson (PR #2)\n")
    day = str((churn.now() - dt.timedelta(days=1)).date())  # relative: a fixed date ages out and blocks every self-sync
    log_text = (f"# Scorecard {day} (UTC day)\n- Spend: $7\n- Merged: 3 PRs\n\n- {day}T01:00Z [churn] noise\n"
                "# Scorecard 2025-01-01 (UTC day)\n- Spend: $1\n")
    d = churn.retro_data({}, churn.now() - dt.timedelta(days=7), log_text=log_text, inbox=inbox)
    assert d["runs"] == 2 and d["cost_usd"] == 17.0 and d["statuses"] == {"budget": 1, "done": 1}
    assert d["kinds"] == {"new_work": 1, "send_back": 1} and d["budget_hits"][0]["run"] == "1-a"
    assert "class table" in d["send_backs"][0]["message"] and d["denials"]["Bash"]["n"] == 1
    assert d["scorecards"] == {day: ["Spend: $7", "Merged: 3 PRs"]}
    assert d["unticked_lessons"] == ["- [ ] new lesson (PR #2)"]


def test_retro_lane_launches_once_a_week_with_its_cap_and_a_deep_audit_every_fourth(churn, monkeypatch):
    put(churn, retro={"issue": 5399, "count": 2}, max_workers=2)
    monkeypatch.setattr(churn, "worker_brief_template", lambda: "TEMPLATE")
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    green = {"verdict": "GREEN", "free_slots": 2}
    assert churn.retro_lane(green, {}) == ["weekly retro #3 (sonnet, cap $4.0)"]
    [a] = launched
    assert a.issue == 5399 and a.lane == "rsi" and a.budget_usd == 4.0 and not a.plan
    assert "Part of #5399" in a.brief and "TEMPLATE" in a.brief and "Deep audit" not in a.brief
    assert json.loads((churn.H / "retro" / f"retro-{churn.now():%Y-%m-%d}.json").read_text())["runs"] == 0
    assert churn.retro_lane(green, {}) == []  # done for the week
    with churn.edit_state() as st:
        st["retro"]["last"] = churn.iso(churn.now() - dt.timedelta(days=8))
    churn.retro_lane(green, {})
    assert "Deep audit" in launched[-1].brief and churn.load_state()["retro"]["count"] == 4


def test_retro_cli_sets_issue_and_size_budgets(churn, capsys):
    ns = lambda action, key=None, value=None: argparse.Namespace(action=action, key=key, value=value)  # noqa: E731
    churn.cmd_retro(ns("set", "issue", "5399"))
    churn.cmd_retro(ns("size", ".claude/agents/gitgalaxy-pr-worker.md", "16"))
    churn.cmd_retro(ns("size", "CLAUDE.md", "0"))
    cfg = churn.retro_cfg(churn.load_state())
    assert cfg["issue"] == 5399 and cfg["size_budget_kb"] == {".claude/agents/gitgalaxy-pr-worker.md": 16.0}
    assert "now: due" in capsys.readouterr().out


def _conflict_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (repo / "hot.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n" + "# pad\n" * 200)
    (repo / "small.py").write_text("x = 1\n")
    (repo / "notes.md").write_text("one\n")
    git("add", ".")
    git("commit", "-qm", "base")
    for n in range(3):
        src = (repo / "hot.py").read_text().replace(f"return {n + 1}\n", f"return {n + 10}\n")
        (repo / "hot.py").write_text(src if n != 2 else src.replace("return 11", "return 12"))
        (repo / "small.py").write_text(f"x = {n + 2}\n")
        git("add", ".")
        git("commit", "-qm", f"edit {n}")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _plan_held(runs, run, files):
    (runs / run).mkdir(parents=True)
    (runs / run / "plan_held").write_text(json.dumps({"worker x": files}))


def test_conflict_data_ranks_a_big_held_file_and_skips_docs_small_files_and_old_runs(churn, tmp_path):
    repo, runs = _conflict_repo(tmp_path), tmp_path / "runs"
    stamp = churn.now().strftime("%Y%m%dT%H%M")
    _plan_held(runs, f"1-{stamp}Z", ["hot.py", "notes.md"])
    _plan_held(runs, f"2-{stamp}Z", ["hot.py", "small.py"])
    _plan_held(runs, "3-20200101T0000Z", ["hot.py"])  # before the window
    put(churn, conflicts={"min_lines": 100})
    facts = churn.conflict_data(churn.load_state(), churn.now() - dt.timedelta(days=7), runs_dir=runs, repo=repo)
    assert facts["runs_held"] == 2 and facts["holds_by_class"] == {"code": 3, "doc": 1}
    [row] = facts["candidates"]
    assert (row["file"], row["holds"], row["commits"]) == ("hot.py", 2, 4)  # the base commit is inside the window
    assert set(row["regions"]) >= {"a", "b"} and all(v >= 1 for v in row["regions"].values())


def test_conflict_class_splits_only_code_and_tests(churn):
    assert [churn.conflict_class(p) for p in ("a/b.py", "tests/test_x.py", "docs/m.md", "c/case.json")] == [
        "code", "test", "doc", "data"]


def test_a_week_with_no_candidate_launches_nothing_and_waits_a_week(churn, monkeypatch):
    put(churn, conflicts={"issue": 9}, max_workers=2)
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "conflict_data", lambda *a, **k: {"runs_held": 0, "candidates": []})
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    green = {"verdict": "GREEN", "free_slots": 2}
    assert churn.conflict_lane(green, {}) == ["weekly conflict check: 0 held runs, 0 candidate(s)"]
    assert launched == [] and churn.conflict_lane(green, {}) == []
    assert churn.conflict_due(churn.load_state())[1].startswith("next after")


def test_a_candidate_launches_the_capped_opus_session_in_the_rsi_lane(churn, monkeypatch):
    put(churn, conflicts={"issue": 9}, max_workers=2, max_opus=1)
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "worker_brief_template", lambda: "TEMPLATE")
    facts = {"runs_held": 4, "candidates": [{"file": "hot.py", "holds": 4, "commits": 9, "lines": 5000}]}
    monkeypatch.setattr(churn, "conflict_data", lambda *a, **k: facts)
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    did = churn.conflict_lane({"verdict": "GREEN", "free_slots": 2}, {})
    [a] = launched
    assert did[-1].endswith("hot.py") and a.model == "opus" and a.lane == "rsi" and a.budget_usd == 20.0
    assert "hot-file-split" in a.brief and "Part of #9" in a.brief and "TEMPLATE" in a.brief
    assert churn.load_state()["conflicts"]["count"] == 1
    assert json.loads(next((churn.H / "rsi").glob("conflicts-*.json")).read_text())["runs_held"] == 4


def test_the_rsi_lane_runs_one_job_and_stays_outside_the_focus(churn, monkeypatch):
    monkeypatch.setattr(churn, "pid_alive", lambda pid: True)
    st = {"running": [{"run_id": "x", "pid": 7, "lane": "rsi"}], "retro": {"issue": 1}, "conflicts": {"issue": 2}}
    assert churn.retro_due(st)[1] == churn.conflict_due(st)[1] == "an RSI job is running"
    assert "rsi" in churn.FOCUS_EXEMPT_LANES and churn.claim_exempt({"conflicts": {"issue": 2}}, 2)


def test_the_conflict_job_waits_for_a_free_opus_slot_and_never_counts_the_try(churn, monkeypatch):
    put(churn, conflicts={"issue": 9}, max_workers=2, max_opus=1)
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "live_opus_count", lambda state: 1)
    monkeypatch.setattr(churn, "conflict_data", lambda *a, **k: pytest.fail("measured with no Opus slot"))
    assert churn.conflict_lane({"verdict": "GREEN", "free_slots": 2}, {}) == []
    assert churn.conflict_due(churn.load_state()) == (True, "due")


def test_rsi_cli_status_and_settings(churn, capsys):
    ns = lambda action, job=None, key=None, value=None: argparse.Namespace(action=action, job=job, key=key, value=value)  # noqa: E731
    churn.cmd_rsi(ns("set", "conflicts", "issue", "9"))
    churn.cmd_rsi(ns("off", "conflicts"))
    assert churn.conflict_due(churn.load_state())[0] is False
    churn.cmd_rsi(ns("on", "conflicts"))
    out = capsys.readouterr().out
    assert "issue #9" in out and "RSI lane" in out
    with pytest.raises(SystemExit):
        churn.cmd_rsi(ns("set", "retro", "issue", "9"))


class FakeGH:
    """GitHub issues, labels, label events and comments for the claim tests."""

    def __init__(self, churn, monkeypatch):
        self.churn, self.issues, self.events, self.comments, self.calls, self.next_id = churn, {}, {}, {}, [], 100
        monkeypatch.setattr(churn, "gh_json", self.gh_json)
        monkeypatch.setattr(churn, "gh_pages", self.gh_pages)
        monkeypatch.setattr(churn, "gh_label", self.gh_label)
        monkeypatch.setattr(churn, "gh_comment", self.gh_comment)
        monkeypatch.setattr(churn, "gh_uncomment", self.gh_uncomment)
        monkeypatch.setattr(churn, "claimed_here", lambda: {n for n, i in self.issues.items() if i["state"] == "open"
                                                           and churn.claim_label() in self.labels(n)})
        monkeypatch.setattr(churn, "multi_host_issues", lambda: {n for n, i in self.issues.items() if i["state"] == "open"
                                                                and churn.MULTI_HOST_LABEL in self.labels(n)})

    def issue(self, n, labels=(), assignees=(), state="open"):
        self.issues[n] = {"number": n, "state": state, "labels": [{"name": x} for x in labels],
                          "assignees": [{"login": x} for x in assignees]}
        for x in labels:
            self.events.setdefault(n, []).append({"event": "labeled", "label": {"name": x}, "created_at": "2026-10-18T00:00:00Z"})

    def labels(self, n):
        return [lab["name"] for lab in self.issues[n]["labels"]]

    def gh_json(self, path):
        self.calls.append(path)
        return self.issues[int(path.rsplit("/", 1)[1])]

    def gh_pages(self, path):
        n = int(path.split("/issues/")[1].split("/")[0])
        return list(self.events.get(n, [])) if path.endswith("/events") else list(self.comments.get(n, {}).values())

    def gh_label(self, n, add=None, remove=None):
        if add and add not in self.labels(n):
            self.issues[n]["labels"].append({"name": add})
            self.events.setdefault(n, []).append({"event": "labeled", "label": {"name": add},
                                                  "created_at": "2026-10-18T12:00:00Z"})
        if remove:
            self.issues[n]["labels"] = [lab for lab in self.issues[n]["labels"] if lab["name"] != remove]

    def gh_comment(self, n, body, cid=None):
        if cid is None:
            cid, self.next_id = self.next_id, self.next_id + 1
        n = next((k for k, cs in self.comments.items() if cid in cs), n)
        self.comments.setdefault(n, {})[cid] = {"id": cid, "body": body, "updated_at": "2026-10-18T12:00:00Z"}
        return cid

    def gh_uncomment(self, cid):
        for cs in self.comments.values():
            cs.pop(cid, None)


@pytest.fixture
def gh(churn, monkeypatch):
    monkeypatch.setitem(churn.CLAIMS_DEFAULT, "enabled", True)
    return FakeGH(churn, monkeypatch)


def test_foreign_claim_sees_people_and_other_hosts_but_not_this_host(churn):
    assert churn.foreign_claim({"assignees": [{"login": "ann"}], "labels": []}) == "assigned to ann"
    assert churn.foreign_claim({"labels": [{"name": "claim:box2"}]}) == "claimed by box2"
    assert churn.foreign_claim({"labels": [{"name": churn.claim_label()}, {"name": "bug"}]}) is None
    assert churn.HOST_ID.startswith("h") and len(churn.HOST_ID) == 7  # a hash: the hostname never reaches a public repo


def test_claim_labels_and_comments_a_free_issue(churn, gh):
    gh.issue(7)
    ok, why, lease = churn.claim(churn.load_state(), 7)
    assert (ok, why) == (True, "claimed") and lease["comment"] in gh.comments[7]
    assert gh.labels(7) == [churn.claim_label()]
    assert churn.CLAIM_MARK.format(churn.HOST_ID) in gh.comments[7][lease["comment"]]["body"]


def test_claim_refuses_assigned_claimed_and_closed_issues(churn, gh):
    gh.issue(1, assignees=["ann"])
    gh.issue(2, labels=["claim:box2"])
    gh.issue(3, state="closed")
    st = churn.load_state()
    assert [churn.claim(st, n)[:2] for n in (1, 2, 3)] == [
        (False, "assigned to ann"), (False, "claimed by box2"), (False, "closed")]
    assert all(churn.claim_label() not in gh.labels(n) for n in (1, 2, 3)) and not gh.comments


def test_claim_race_goes_to_the_earliest_label_and_the_loser_backs_off(churn, gh, monkeypatch):
    gh.issue(9)
    # box2 labels the issue between our check and our add, but its label went on first
    real = gh.gh_label

    def racing(n, add=None, remove=None):
        if add:
            gh.issues[n]["labels"].append({"name": "claim:box2"})
            gh.events.setdefault(n, []).append({"event": "labeled", "label": {"name": "claim:box2"},
                                                "created_at": "2026-10-18T00:00:00Z"})
        real(n, add, remove)
    monkeypatch.setattr(churn, "gh_label", racing)
    assert churn.claim(churn.load_state(), 9) == (False, "lost the claim race to box2", None)
    assert gh.labels(9) == ["claim:box2"] and not gh.comments


def test_claim_skips_standing_issues_and_disabled_claims(churn, gh, monkeypatch):
    put(churn, retro={"issue": 5399})
    assert churn.claim(churn.load_state(), 5399) == (True, "", None)  # the retro's standing issue
    monkeypatch.setitem(churn.CLAIMS_DEFAULT, "enabled", False)
    gh.issue(5, assignees=["ann"])
    assert churn.claim(churn.load_state(), 5) == (True, "", None) and not gh.calls


def test_sync_claims_takes_wanted_issues_and_drops_queue_items_someone_else_holds(churn, gh):
    put(churn, queue=[item(10), item(11)], running=[{"run_id": "12-x", "pid": 1, "issue": 12}],
        prs=[{"number": 500, "issue": 13}])
    gh.issue(10)
    gh.issue(11, assignees=["ann"])
    gh.issue(12, labels=["claim:box2"])
    gh.issue(13)
    notes = churn.sync_claims()
    st = churn.load_state()
    assert sorted(st["claims"]["held"]) == ["10", "13"]
    assert [x["issue"] for x in st["queue"]] == [10]  # 11 is ann's now
    assert "dropped #11 from the queue: assigned to ann" in notes
    assert any(n.startswith("CLAIM #12: claimed by box2") for n in notes)  # a running worker is never pulled
    assert [x["issue"] for x in st["running"]] == [12]
    gh.calls.clear()
    churn.sync_claims()
    assert not gh.calls  # held needs no read; 11 and 12 wait refresh_h before they are asked about again


def test_sync_claims_renews_old_leases_and_releases_dropped_issues(churn, gh):
    gh.issue(20, labels=[churn.claim_label()])
    gh.issue(21, labels=[churn.claim_label()])
    gh.comments[20] = {1: {"id": 1, "body": "x", "updated_at": "2026-10-18T00:00:00Z"}}
    gh.comments[21] = {2: {"id": 2, "body": churn.CLAIM_MARK.format(churn.HOST_ID), "updated_at": "2026-10-18T00:00:00Z"}}
    put(churn, queue=[item(20)], claims={"held": {"20": {"comment": 1, "t": "2026-10-17T00:00Z"},
                                                   "21": {"comment": 2, "t": "2026-10-17T00:00Z"}}})
    assert churn.sync_claims() == ["released #21"]
    st = churn.load_state()
    assert list(st["claims"]["held"]) == ["20"] and st["claims"]["held"]["20"]["t"] != "2026-10-17T00:00Z"
    assert gh.labels(21) == [] and not gh.comments[21]
    assert churn.claim_body(st).split("\n")[0] in gh.comments[20][1]["body"]


def test_sync_claims_reclaims_when_a_person_removed_the_label(churn, gh):
    gh.issue(30)
    put(churn, queue=[item(30)], claims={"held": {"30": {"comment": 5, "t": churn.iso(churn.now())}}})
    assert churn.sync_claims() == ["#30 claimed"] and churn.claim_label() in gh.labels(30)


def test_expire_claims_takes_off_only_leases_past_the_ttl(churn, gh, monkeypatch):
    monkeypatch.setattr(churn, "now", lambda: dt.datetime(2026, 10, 18, 12, 0, tzinfo=dt.timezone.utc))
    gh.issue(40, labels=["claim:old"])
    gh.issue(41, labels=["claim:live"])
    gh.comments[40] = {1: {"id": 1, "body": churn.CLAIM_MARK.format("old"), "updated_at": "2026-10-18T05:00:00Z"}}
    gh.comments[41] = {2: {"id": 2, "body": churn.CLAIM_MARK.format("live"), "updated_at": "2026-10-18T11:00:00Z"}}
    issues = [dict(gh.issues[40], labels=list(gh.issues[40]["labels"])), dict(gh.issues[41], labels=list(gh.issues[41]["labels"]))]
    assert churn.expire_claims(churn.load_state(), issues) == ["expired claim:old on #40 (not renewed for 7 h)"]
    assert gh.labels(40) == [] and gh.labels(41) == ["claim:live"]
    assert churn.foreign_claim(issues[0]) is None and churn.foreign_claim(issues[1]) == "claimed by live"


def _lease(host, keys, t="2026-10-18T12:00:00Z"):
    return {"body": f"<!-- promoter-bot claim host={host} -->\nClaimed.\nShared issue (`multi-host`). "
                    f"Holds checklist lines: " + " ".join(f"[c:{k}]" for k in keys), "updated_at": t}


def _two_lines(churn):
    body = "- [ ] first gap\n- [ ] second gap\n- [ ] third gap\n"
    return body, [c["key"] for c in churn.checklist(body)]


def test_multi_host_issue_is_shared_with_other_hosts_but_not_with_people(churn):
    assert churn.foreign_claim({"labels": [{"name": "claim:nyx"}, {"name": "multi-host"}]}) is None
    assert churn.foreign_claim({"labels": [{"name": "multi-host"}], "assignees": [{"login": "ann"}]}) == "assigned to ann"


def test_claim_of_a_multi_host_issue_another_host_holds_keeps_both_and_lists_lines(churn, gh, monkeypatch):
    monkeypatch.setattr(churn, "now", lambda: dt.datetime(2026, 10, 18, 13, 0, tzinfo=dt.timezone.utc))
    body, keys = _two_lines(churn)
    gh.issue(60, labels=["claim:nyx", "multi-host"])
    put(churn, queue=[item(60, task=f"#60 line [c:{keys[1]}]")])
    ok, why, lease = churn.claim(churn.load_state(), 60)
    assert (ok, why) == (True, "claimed (shared)") and lease["multi"] and lease["lines"] == [keys[1]]
    assert set(gh.labels(60)) == {"claim:nyx", "multi-host", churn.claim_label()}  # no race back-off
    assert f"Holds checklist lines: [c:{keys[1]}]" in gh.comments[60][lease["comment"]]["body"]


def test_next_check_skips_lines_another_hosts_live_lease_holds(churn, gh, monkeypatch):
    monkeypatch.setattr(churn, "now", lambda: dt.datetime(2026, 10, 18, 13, 0, tzinfo=dt.timezone.utc))
    body, keys = _two_lines(churn)
    gh.issue(61, labels=["claim:nyx", "multi-host"])
    gh.comments[61] = {1: {"id": 1, **_lease("nyx", [keys[0]])},
                       2: {"id": 2, **_lease("old", [keys[1]], t="2026-10-17T00:00:00Z")}}  # past the ttl: holds nothing
    i = {**gh.issues[61], "body": body}
    assert churn.next_check(i, churn.load_state())["key"] == keys[1]
    plain = {"number": 62, "labels": [], "body": body}  # no label: other hosts' leases are never read
    gh.calls.clear()
    assert churn.next_check(plain, churn.load_state())["key"] == keys[0] and not gh.calls


def test_next_check_takes_no_shared_line_when_the_leases_cannot_be_read(churn, gh, monkeypatch):
    def down(path):
        raise RuntimeError("gh down")
    monkeypatch.setattr(churn, "gh_pages", down)
    body, _ = _two_lines(churn)
    assert churn.next_check({"number": 63, "labels": [{"name": "multi-host"}], "body": body}, churn.load_state()) is None


def test_publish_lines_updates_the_lease_and_the_later_host_drops_a_raced_line(churn, gh, monkeypatch):
    monkeypatch.setattr(churn, "now", lambda: dt.datetime(2026, 10, 18, 13, 0, tzinfo=dt.timezone.utc))
    monkeypatch.setattr(churn, "HOST_ID", "watcher1")
    body, keys = _two_lines(churn)
    gh.issue(64, labels=["claim:nyx", "claim:watcher1", "multi-host"])
    gh.comments[64] = {1: {"id": 1, **_lease("nyx", [keys[0]])},
                       2: {"id": 2, "body": churn.CLAIM_MARK.format("watcher1"), "updated_at": "2026-10-18T12:00:00Z"}}
    put(churn, queue=[item(64, task=f"#64 [c:{keys[0]}]"), item(65)],
        claims={"held": {"64": {"comment": 2, "t": "2026-10-18T12:00Z", "multi": True, "lines": []}}})
    notes = churn.publish_lines()
    assert f"dropped #64 [c:{keys[0]}] from the queue: another host holds it" in notes
    st = churn.load_state()
    assert [x["issue"] for x in st["queue"]] == [65]
    assert st["claims"]["held"]["64"]["lines"] == [keys[0]]  # published before the overlap was seen
    monkeypatch.setattr(churn, "HOST_ID", "melek")  # sorts before nyx: keeps its copy, nyx drops
    churn._FOREIGN_LINES.clear()
    gh.comments[64][1] = {"id": 1, **_lease("nyx", [keys[1]])}
    put(churn, queue=[item(64, task=f"#64 [c:{keys[1]}]")],
        claims={"held": {"64": {"comment": 3, "t": "2026-10-18T12:00Z", "multi": True, "lines": [keys[1]]}}})
    assert churn.publish_lines() == [f"CLAIM #64 [c:{keys[1]}]: nyx holds it too; nyx drops its copy"]
    assert len(churn.load_state()["queue"]) == 1


def test_sync_claims_marks_a_lease_shared_once_the_label_goes_on(churn, gh, monkeypatch):
    monkeypatch.setattr(churn, "now", lambda: dt.datetime(2026, 10, 18, 13, 0, tzinfo=dt.timezone.utc))
    body, keys = _two_lines(churn)
    gh.issue(66, labels=[churn.claim_label(), "multi-host"])
    gh.comments[66] = {7: {"id": 7, "body": churn.CLAIM_MARK.format(churn.HOST_ID), "updated_at": "2026-10-18T12:30:00Z"}}
    put(churn, queue=[item(66, task=f"#66 [c:{keys[2]}]")],
        claims={"held": {"66": {"comment": 7, "t": "2026-10-18T12:30Z"}}})
    churn.sync_claims()
    lease = churn.load_state()["claims"]["held"]["66"]
    assert lease["multi"] and lease["lines"] == [keys[2]]
    assert f"Holds checklist lines: [c:{keys[2]}]" in gh.comments[66][7]["body"]


def test_worker_will_not_start_on_an_issue_someone_else_holds(churn, gh, monkeypatch):
    gh.issue(50, labels=["claim:box2"])
    monkeypatch.setattr(churn, "make_worktree", lambda *a: pytest.fail("no worktree for a claimed issue"))
    a = argparse.Namespace(resume_run=None, issue=50, model="sonnet", task="", brief_file=None, brief="go", worktree=None,
                           repo=None, force=False)
    monkeypatch.setattr(churn, "crucible_repo_of", lambda n: None)
    with pytest.raises(SystemExit, match="claimed by box2"):
        churn.cmd_worker(a)


def gh_issue(n, labels=(), ms=None):
    return {"number": n, "title": "t", "labels": [{"name": x} for x in ("scope:core", *labels)], "assignees": [],
            "milestone": {"title": ms} if ms else None}


def test_host_without_a_host_section_takes_everything_and_every_role(churn):
    assert churn.HOST == {}
    assert churn.host_skips(gh_issue(1, ["needs:db2"], "Aerospace")) is None
    assert all(churn.host_role(r) for r in churn.HOST_ROLES)


def test_host_lanes_milestones_labels_and_hand_routing(churn, monkeypatch):
    monkeypatch.setattr(churn, "HOST", {"milestones": ["Aerospace"], "labels": ["docs"]})
    assert churn.host_skips(gh_issue(1, ms="Aerospace")) is None
    assert churn.host_skips(gh_issue(2, ["docs"])) is None
    assert churn.host_skips(gh_issue(3, ms="Side Quests")) == "outside this host's lanes"
    assert churn.host_skips(gh_issue(4, [f"lane:{churn.HOST_ID}"], "Side Quests")) is None  # routed here by hand
    assert churn.host_skips(gh_issue(5, ["lane:box2"], "Aerospace")) == "routed to box2"


def test_host_capabilities_and_excluded_milestones(churn, monkeypatch):
    monkeypatch.setattr(churn, "HOST", {"capabilities": ["docker"], "exclude_milestones": ["Aerospace"]})
    assert churn.host_skips(gh_issue(1, ["needs:docker"])) is None
    assert churn.host_skips(gh_issue(2, ["needs:db2", "needs:corpus"])) == "needs corpus, db2"
    assert churn.host_skips(gh_issue(3, ms="Aerospace")) == "milestone Aerospace is another host's"
    assert churn.host_skips(gh_issue(4, [f"lane:{churn.HOST_ID}", "needs:db2"])) == "needs db2"  # routing can't add a box


def test_host_roles_limit_the_one_host_jobs(churn, monkeypatch):
    monkeypatch.setattr(churn, "HOST", {"roles": ["retro"]})
    assert churn.host_role("retro") and not churn.host_role("bot_prs") and not churn.host_role("main_red")
    monkeypatch.setattr(churn, "HOST", {"roles": []})
    monkeypatch.setattr(churn, "retro_due", lambda st: pytest.fail("a host without the retro role never asks"))
    assert churn.retro_lane({"verdict": "GREEN"}, {}) == []


def test_the_tick_prompt_is_the_same_every_tick(churn, monkeypatch):
    """2026-10-18: the status rode in the command args, before the skill body, so no tick ever reused the cache."""
    cmds = []
    monkeypatch.setattr(churn.subprocess, "run", lambda cmd, **kw: cmds.append(cmd))
    box = {"verdict": "GREEN", "free_slots": 1, "reasons": []}
    churn.model_tick(["review: run A"], "sonnet", {}, box)
    assert "review: run A" in churn.TICK_STATUS.read_text()
    churn.model_tick(["PR needs review: #7"], "sonnet", {"usage": {"pace": "off"}}, box)
    assert "PR needs review: #7" in churn.TICK_STATUS.read_text()
    prompts = [c[c.index("-p") + 1] for c in cmds]
    assert prompts[0] == prompts[1] and str(churn.TICK_STATUS) in prompts[0] and "run A" not in prompts[0]
    assert "--strict-mcp-config" in cmds[0]


# --- epic work (#20): update-branch, no overlapping runs, rescue counts real fixes -----------------------------------
def test_a_conflict_is_first_handed_to_update_branch_once_per_head(churn):
    st = {"prs": [{"number": 5180, "issue": 5176}], "queue": [], "running": []}
    snap = {"5180": pr(ms="dirty", head="h1", branch="churn/5176-x")}
    calls = []
    assert churn.queue_pr_fixes(st, snap, update=lambda n: calls.append(n) or True) == ["updated:#5180"]
    assert st["queue"] == [] and st["prs"][0]["updated_from"] == "h1" and calls == [5180]
    assert churn.queue_pr_fixes(st, snap, update=lambda n: 1 / 0) == ["#5180"]  # still dirty at h1: a real conflict
    st = {"prs": [{"number": 5180, "issue": 5176}], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, snap, update=lambda n: False) == ["#5180"]  # GitHub refused (422): Claude fixes it


def test_a_red_from_main_takes_main_instead_of_waiting(churn):
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    added = churn.queue_pr_fixes(st, {"7": SNAP_RED["7"]}, triage=lambda n: ["main"], update=lambda n: True)
    assert added == ["updated:#7"] and "flake_head" not in st["prs"][0]
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    added = churn.queue_pr_fixes(st, {"7": SNAP_RED["7"]}, triage=lambda n: ["main"], update=lambda n: False)
    assert added == ["noise:#7 (main)"]  # update refused: the old flake path


def test_the_review_survives_the_gates_own_update_branch(churn):
    st = {"prs": [{"number": 7, "issue": 70, "reviewed_head": "h1", "verdict": "merge", "updated_from": "h1"}]}
    merge = {"commits": [{"parents": [{}, {}]}]}
    assert churn.carry_reviews(st, {"7": pr(head="h1")}, compare=lambda p: 1 / 0) == []  # head not moved yet
    assert churn.carry_reviews(st, {"7": pr(head="h2")}, compare=lambda p: merge) == ["#7 merge -> h2"]
    assert st["prs"][0]["reviewed_head"] == "h2" and "updated_from" not in st["prs"][0]
    st = {"prs": [{"number": 7, "reviewed_head": "h1", "verdict": "merge", "updated_from": "h1"}]}
    worker = {"commits": [{"parents": [{}]}, {"parents": [{}, {}]}]}  # someone pushed more than GitHub's merge
    assert churn.carry_reviews(st, {"7": pr(head="h3")}, compare=lambda p: worker) == []
    assert st["prs"][0]["reviewed_head"] == "h1"


def test_no_fix_item_while_a_run_on_the_pr_settles(churn):
    snap = {"5180": pr(ms="dirty", branch="churn/5176-x")}
    st = {"prs": [{"number": 5180, "issue": 5176}], "queue": [], "running": [], "reports_pending": [{"issue": 5176}]}
    assert churn.queue_pr_fixes(st, snap) == []  # its report waits for review
    _run(churn, "5176-a", issue=5176, branch="churn/5176-x", finished=churn.iso(churn.now()))
    st["reports_pending"] = []
    assert churn.queue_pr_fixes(st, snap) == []  # finished a minute ago: CI on its push has not reported
    _run(churn, "5176-a", issue=5176, branch="churn/5176-x",
         finished=churn.iso(churn.now() - dt.timedelta(minutes=churn.FIX_SETTLE_MIN + 1)))
    assert churn.queue_pr_fixes(st, snap) == ["#5180"]


def test_a_worker_is_refused_on_a_pr_or_tree_a_live_run_holds(churn, monkeypatch, tmp_path):
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    _run(churn, "4049-a", issue=4049, worktree=str(tmp_path), branch="churn/4049-x")
    put(churn, running=[{"run_id": "4049-a", "pid": 1, "issue": 4049, "model": "opus",
                         "task": "RESCUE (Fix PR #5552, Opus) (churn/4049-x)"}], max_workers=3)
    ns = argparse.Namespace(resume_run=None, issue=4049, model="sonnet", task="Fix PR #5552 (b): needs-fix", brief="b",
                            brief_file=None, worktree=str(tmp_path), branch="churn/4049-x", repo=None, force=False,
                            lane=None, plan=False, check_of=None)
    with pytest.raises(SystemExit, match="4049-a already works"):
        churn.cmd_worker(ns)
    assert churn.held_by_live(churn.load_state(), tmp_path / "other", "Fix PR #5552") == "4049-a"  # by the PR it names
    assert churn.held_by_live(churn.load_state(), tmp_path / "other", "#4049 next slice") is None


def test_merge_only_fix_runs_do_not_bring_the_rescue(churn):
    for i in range(2):
        _run(churn, f"5176-{i}", issue=5176, task="Fix PR #5180 (b): conflicts with main", started=churn.iso(churn.now()),
             code_changed=False)
    assert churn.recent_fix_runs(5180, 5176) == 0
    _run(churn, "5176-1", issue=5176, task="Fix PR #5180 (b): needs-fix", started=churn.iso(churn.now()), code_changed=True)
    _run(churn, "5176-2", issue=5176, task="Fix PR #5180 (b): needs-fix", started=churn.iso(churn.now()))  # legacy: counts
    assert churn.recent_fix_runs(5180, 5176) == 2


def test_own_commits_ignores_merges_of_main(churn, tmp_path):
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "-b", "pr")
    start = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("commit", "-q", "--allow-empty", "-m", "main moved")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "pr")
    git("merge", "-q", "--no-ff", "-m", "merge main", "origin/main")
    assert churn.own_commits(str(tmp_path), start) is False
    git("commit", "-q", "--allow-empty", "-m", "real fix")
    assert churn.own_commits(str(tmp_path), start) is True
    assert churn.own_commits(str(tmp_path), None) is None and churn.own_commits(str(tmp_path), "0" * 40) is None


# --- #19 (reduced): a PR fix resumes its writer's warm session; the fix brief names what is red ----------------------
def test_a_pr_fix_resumes_the_warm_session_that_wrote_the_pr(churn, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    snap = {"5204": {"state": "open", "head": "h", "branch": "churn/5092-x", "labels": [], "mergeable_state": "dirty"}}
    _run(churn, "5092-a", issue=5092, branch="churn/5092-x", worktree=str(wt), session_id="s", status="done",
         model="sonnet", finished=churn.iso(churn.now()))
    s = churn.direct_spec({}, snap, item(5092, pr=5204))
    assert s["resume_run"] == "5092-a" and s["worktree"] == str(wt)
    assert "resume_run" not in churn.direct_spec({}, snap, item(5092, pr=5204, model="opus", rescue=True))
    _run(churn, "5092-a", issue=5092, branch="churn/5092-x", worktree=str(wt), session_id="s", status="done",
         model="sonnet", finished=churn.iso(churn.now() - dt.timedelta(minutes=churn.WARM_RESUME_MIN + 1)))
    assert "resume_run" not in churn.direct_spec({}, snap, item(5092, pr=5204))  # cache cold: a fresh session
    _run(churn, "5092-a", issue=5092, branch="churn/5092-x", worktree=str(wt), session_id="s", status="done",
         model="sonnet", finished=churn.iso(churn.now()))
    put(churn, max_workers=2, queue=[item(5092, pr=5204, task="Fix PR #5204 (churn/5092-x): conflicts with main")],
        usage={"log": [], "pace": "off"})
    launched = []
    monkeypatch.setattr(churn, "cmd_worker", lambda a: launched.append(a))
    monkeypatch.setattr(churn, "rate_plan", lambda state: None)
    monkeypatch.setattr(churn, "pace_allows", lambda state, m: (True, ""))
    assert churn.direct_launches({"verdict": "GREEN", "free_slots": 3}, snap) == ["#5092 (PR fix #5204 (warm resume))"]
    assert launched[0].resume_run == "5092-a" and launched[0].message.startswith("Fix PR #5204")


def test_the_fix_brief_names_the_red_checks(churn):
    churn.CI_RED[7] = "Full Suite (real): tests/test_x.py::t, repro `pytest tests/test_x.py`"
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    churn.queue_pr_fixes(st, {"7": SNAP_RED["7"]}, triage=lambda n: ["real"])
    assert "Red at this head (ci_digest): Full Suite (real): tests/test_x.py::t" in st["queue"][0]["task"]


def _gh_pr(n, sha, *labels):
    return {"number": n, "head": {"sha": sha + "0" * 28}, "labels": [{"name": x} for x in labels]}


def test_poll_sees_only_what_the_gate_has_not(churn):
    snap = {"7": pr(head="aaaa11112222", labels=["shepherd:merge"]), "8": pr(head="bbbb11112222")}
    same = [_gh_pr(7, "aaaa11112222", "shepherd:merge"), _gh_pr(8, "bbbb11112222"), _gh_pr(9, "cccc11112222")]
    assert churn.poll_changes([7, 8], same, snap) == {}  # #9 is not watched
    red = [_gh_pr(7, "aaaa11112222", "shepherd:merge", "shepherd:needs-fix"), _gh_pr(8, "bbbb11112222")]
    assert churn.poll_changes([7, 8], red, snap) == {"7": ["aaaa11112222", ["shepherd:merge", "shepherd:needs-fix"]]}
    assert churn.poll_changes([7, 8], same[:1], snap) == {"8": [None, []]}  # #8 merged or closed
    assert churn.poll_changes([7, 8, 10], same, snap) == {}  # #10 the gate has not seen yet: its own tick picks it up


def test_poll_nudges_the_gate_once_per_change(churn, monkeypatch):
    put(churn, prs=[{"number": 7, "issue": 70}])
    churn.SNAP.write_text(json.dumps({"7": pr(head="aaaa11112222")}))
    nudged = []
    monkeypatch.setattr(churn, "nudge_tick", lambda: nudged.append(1))
    gh = {"prs": [_gh_pr(7, "aaaa11112222")]}
    monkeypatch.setattr(churn, "gh_json", lambda path: gh["prs"])
    monkeypatch.setattr(churn, "gh_json_etag", lambda path: gh["prs"])  # the poll's conditional read (#64)
    assert churn.cmd_poll(None) == 0 and nudged == [] and not churn.DIRTY.exists()
    gh["prs"] = [_gh_pr(7, "aaaa11112222", "shepherd:needs-fix")]
    churn.cmd_poll(None)
    assert nudged == [1] and churn.DIRTY.exists()
    churn.cmd_poll(None)
    assert nudged == [1]  # the gate has not refreshed its snapshot yet (busy, paused): no second nudge
    churn.STOP.touch()
    gh["prs"] = [_gh_pr(7, "dddd11112222")]
    churn.cmd_poll(None)
    assert nudged == [1]  # stopped: the poll stays quiet


def _pr_files(churn, monkeypatch, files, ref="churn/80-20261028T0900Z"):
    monkeypatch.setattr(churn, "gh_json", lambda path: [{"filename": f} for f in files] if "/files" in path
                        else {"head": {"ref": ref}})


def test_a_merge_verdict_needs_the_same_workflow_grant_as_the_precheck(churn, monkeypatch):
    """2026-10-28: nyx had no standing grant; its precheck sent workflow edits back while its review tick merged them."""
    monkeypatch.setattr(churn, "gh_label", lambda n, add=None, remove=None: None)
    _pr_files(churn, monkeypatch, [".github/workflows/cics-crucible.yml", "tests/tools/x.py"])
    ns = argparse.Namespace(number=8, action="reviewed", head="h1", verdict="merge", note=None, issue=None)
    with pytest.raises(SystemExit, match="no workflow grant on this host"):
        churn.cmd_pr(ns)
    assert not churn.load_state().get("prs")  # nothing recorded, no label
    churn.cmd_pr(argparse.Namespace(**{**vars(ns), "verdict": "hold"}))  # hold and send-back need no grant
    with churn.edit_state() as st:
        st["owner_policy"] = {"workflows": churn.iso(churn.now())}
    churn.cmd_pr(ns)
    assert churn.load_state()["prs"][0]["verdict"] == "merge"


def test_workflow_grant_problem_follows_the_precheck_rules(churn):
    wf, shep = ".github/workflows/smoke.yml", ".github/workflows/shepherd-merge.yml"
    assert churn.workflow_grant_problem({}, 1, 5, ["churn"]) is None  # no workflow edit
    assert "smoke.yml" in churn.workflow_grant_problem({}, 1, 5, [wf])
    assert churn.workflow_grant_problem({"prs": [{"number": 1, "allow_workflows": True}]}, 1, 5, [wf, shep]) is None
    assert churn.workflow_grant_problem({"queue": [{"issue": 5, "allow_workflows": True}]}, 1, 5, [wf]) is None
    standing = {"owner_policy": {"workflows": "2026-10-24T00:00Z"}}
    assert churn.workflow_grant_problem(standing, 1, 5, [wf]) is None
    assert "shepherd-merge.yml" in churn.workflow_grant_problem(standing, 1, 5, [wf, shep])  # never the shepherd's own


def test_a_send_back_verdict_makes_the_running_tick_loop_once_more(churn, monkeypatch):
    monkeypatch.setattr(churn, "gh_label", lambda n, add=None, remove=None: None)  # never label a real PR
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    _pr_files(churn, monkeypatch, ["churn"])
    ns =argparse.Namespace(number=7, action="reviewed", head="h1", verdict="send-back", note="fix x", issue=70)
    churn.cmd_pr(ns)
    assert churn.DIRTY.exists()
    churn.DIRTY.unlink()
    churn.cmd_pr(argparse.Namespace(number=8, action="reviewed", head="h1", verdict="merge", note=None, issue=80))
    assert not churn.DIRTY.exists()


# --- sync pulse: the install follows origin/main once its tests pass -----------------------------------------------
def _sync_repos(tmp_path):
    """(origin bare repo, install clone, git helper); the clone starts on origin/main with a systemd/ dir."""
    def git(cwd, *a):
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              capture_output=True, text=True, check=True).stdout.strip()
    origin, seed, install = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "install"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    (seed / "systemd").mkdir()
    (seed / "systemd" / "churn-tick.timer").write_text("[Timer]\nOnCalendar=*:00/10\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "base")
    git(seed, "push", "-q", "origin", "HEAD:main")
    subprocess.run(["git", "clone", "-q", str(origin), str(install)], check=True, capture_output=True)
    return origin, seed, install, git


def _land_on_main(seed, git, name="churn-poll.timer"):
    (seed / "systemd" / name).write_text("[Timer]\nOnUnitActiveSec=2min\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "new timer")
    git(seed, "push", "-q", "origin", "HEAD:main")
    return git(seed, "rev-parse", "HEAD")


def test_sync_fast_forwards_once_main_passes_its_tests(churn, tmp_path, monkeypatch):
    _, seed, install, git = _sync_repos(tmp_path)
    sync = {}
    assert churn.self_sync(sync, 0, src=install, test_cmd=["true"], units=False) is None  # already on main
    assert sync["behind"] == 0 and "checked" in sync
    target = _land_on_main(seed, git)
    assert churn.self_sync(sync, 0, src=install, test_cmd=["true"], units=False) is None  # checked < 1 h ago
    note = churn.self_sync(sync, 0, src=install, force=True, test_cmd=["true"], units=False)
    assert note.startswith("sync: promoter-bot") and "(1 commit(s))" in note
    assert git(install, "rev-parse", "HEAD") == target and sync["behind"] == 0 and "applied" in sync
    assert not list(churn.H.glob("promoter-sync-*"))  # the test worktree is gone


def test_sync_stays_put_when_main_fails_its_tests(churn, tmp_path):
    _, seed, install, git = _sync_repos(tmp_path)
    head = git(install, "rev-parse", "HEAD")
    target = _land_on_main(seed, git)
    sync = {}
    note = churn.self_sync(sync, 0, src=install, force=True, test_cmd=["false"], units=False)
    assert "fails its tests" in note and sync["failed"] == target and git(install, "rev-parse", "HEAD") == head
    assert churn.self_sync(sync, 0, src=install, force=True, test_cmd=["true"], units=False) is None  # not retested


def test_sync_runs_the_tests_twice_before_pinning_main_as_failed(churn, tmp_path):
    _, seed, install, git = _sync_repos(tmp_path)
    target = _land_on_main(seed, git)
    flag = tmp_path / "ran-once"
    sync = {}
    note = churn.self_sync(sync, 0, src=install, force=True, units=False,
                           test_cmd=["sh", "-c", f"test -f {flag} || {{ touch {flag}; exit 1; }}"])
    assert note.startswith("sync: promoter-bot") and "failed" not in sync and git(install, "rev-parse", "HEAD") == target


def test_sync_never_touches_a_dirty_or_diverged_install(churn, tmp_path):
    _, seed, install, git = _sync_repos(tmp_path)
    head = git(install, "rev-parse", "HEAD")
    _land_on_main(seed, git)
    (install / "systemd" / "churn-tick.timer").write_text("hand edit\n")
    note = churn.self_sync({}, 0, src=install, force=True, test_cmd=["true"], units=False)
    assert "uncommitted edits" in note and git(install, "rev-parse", "HEAD") == head
    git(install, "commit", "-q", "-am", "local fix")
    note = churn.self_sync({}, 0, src=install, force=True, test_cmd=["true"], units=False)
    assert "1 local commit(s)" in note


def test_sync_waits_for_workers_but_not_forever(churn, tmp_path):
    _, seed, install, git = _sync_repos(tmp_path)
    head = git(install, "rev-parse", "HEAD")
    _land_on_main(seed, git)
    sync = {}
    assert "waiting for 2 worker(s)" in churn.self_sync(sync, 2, src=install, force=True, test_cmd=["true"], units=False)
    assert git(install, "rev-parse", "HEAD") == head
    sync["behind_since"] = churn.iso(churn.now() - dt.timedelta(hours=churn.SYNC_MAX_DEFER_H + 1))
    assert churn.self_sync(sync, 2, src=install, force=True, test_cmd=["true"], units=False).startswith("sync: promoter-bot")


def test_an_install_already_on_main_still_gets_its_units(churn, tmp_path, monkeypatch):  # a host pulled by hand
    _, seed, install, git = _sync_repos(tmp_path)
    calls = []
    monkeypatch.setattr(churn, "sync_units", lambda src: calls.append(src) or "churn-poll.timer (enabled churn-poll.timer)")
    assert churn.self_sync({}, 0, src=install, force=True) == "sync: units churn-poll.timer (enabled churn-poll.timer)"
    (install / "systemd" / "churn-tick.timer").write_text("hand edit\n")
    assert churn.self_sync({}, 0, src=install, force=True) is None and len(calls) == 1  # dirty: units left alone
    monkeypatch.setattr(churn, "use_systemd", lambda: False)
    assert churn.real_sync_units(install) == ""


def test_install_units_copies_new_and_changed_units_only(churn, tmp_path):
    src, dest = tmp_path / "systemd", tmp_path / "user"
    src.mkdir()
    (src / "churn-tick.service").write_text("a\n")
    (src / "churn-poll.timer").write_text("b\n")
    assert churn.install_units(src, dest) == (["churn-tick.service", "churn-poll.timer"], ["churn-poll.timer"])
    assert churn.install_units(src, dest) == ([], [])  # unchanged: nothing to do
    (src / "churn-poll.timer").write_text("c\n")
    assert churn.install_units(src, dest) == (["churn-poll.timer"], [])  # changed, but not new: no enable


# --- skills follow the private repo (pulse 3) -----------------------------------------------------------------------
def test_skills_are_linked_only_when_missing_or_identical(churn):
    src = churn.PRIVATE_DIR / "skills"
    (src / "night-shift").mkdir(parents=True)
    (src / "night-shift" / "SKILL.md").write_text("v1\n")
    (src / "box" / "SKILL.md").parent.mkdir()
    (src / "box" / "SKILL.md").write_text("box\n")
    (src / "README.md").write_text("not a skill\n")
    dest = churn.SKILLS_DIR
    (dest / "night-shift").mkdir(parents=True)
    (dest / "night-shift" / "SKILL.md").write_text("v1\n")  # the hand copy, identical
    assert churn.link_skills() == (["box/SKILL.md", "night-shift/SKILL.md"], [])
    assert (dest / "night-shift" / "SKILL.md").is_symlink() and (dest / "night-shift" / "SKILL.md").read_text() == "v1\n"
    assert not (dest / "README.md").exists() and churn.link_skills() == ([], [])  # linked: nothing more to do
    (src / "night-shift" / "SKILL.md").write_text("v2\n")
    assert (dest / "night-shift" / "SKILL.md").read_text() == "v2\n"  # a pull updates the installed skill
    (dest / "box" / "SKILL.md").unlink()
    (dest / "box" / "SKILL.md").write_text("a host's own edit\n")
    assert churn.link_skills() == ([], ["box/SKILL.md"])  # differs: left alone, reported
    assert (dest / "box" / "SKILL.md").read_text() == "a host's own edit\n"


def test_the_private_checkout_fast_forwards_but_never_over_local_edits(churn, tmp_path):
    _, seed, _, git = _sync_repos(tmp_path)
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(churn.PRIVATE_DIR)], check=True,
                   capture_output=True)
    assert churn.pull_private() is None  # up to date
    _land_on_main(seed, git, "skill.txt")
    assert churn.pull_private() == "private checkout updated (1 commit(s))"
    _land_on_main(seed, git, "skill2.txt")
    (churn.PRIVATE_DIR / "systemd" / "churn-tick.timer").write_text("edited here\n")
    assert "not updated" in churn.pull_private()
    assert churn.pull_private(tmp_path / "nowhere") is None  # no checkout: nothing to do


def test_skills_note_reports_what_it_did(churn, monkeypatch):
    monkeypatch.setattr(churn, "pull_private", lambda src=None: "private checkout updated (2 commit(s))")
    monkeypatch.setattr(churn, "link_skills", lambda src=None, dest=None: (["night-shift/SKILL.md"], ["box/SKILL.md"]))
    note = churn.skills_note()
    assert note.startswith("private checkout updated") and "linked to the repo: night-shift/SKILL.md" in note
    assert "differ from the repo (left alone): box/SKILL.md" in note


# ---------------------------------------------------------------- goal (owner 2026-10-21)


def test_goal_measure_finds_untracked_programs(churn):
    reports = [{"file": "r/est-a/report.json", "programs": [
        {"program": "src/AAA01.cbl", "level": "L0", "translation": {"hole_count": 5, "gap_classes": ["SET ADDRESS OF"]}},
        {"program": "src/BBB02.cbl", "level": "L0", "translation": {"hole_count": 2, "gap_classes": ["X"]}},
        {"program": "src/CCC.asm", "level": "L0", "translation": {"refused": "refused: Assembler"}},
        {"program": "src/DDD.cbl", "level": "L4*"}, {"program": "src/EEE.cbl", "level": "L5"}]}]
    issues = [{"number": 7, "title": "det: aaa01 pointers", "body": ""},
              {"number": 8, "title": "x", "body": "covers CCC and BBB021"}]
    m = churn.goal_measure(reports, issues)
    assert m["levels"] == {"L0": 3, "L4": 1, "L5": 1} and m["programs"] == 5
    assert [(u["program"], u["issues"]) for u in m["untranslated"]] == [
        ("src/AAA01.cbl", [7]), ("src/BBB02.cbl", []), ("src/CCC.asm", [8])]
    assert m["untracked"] == ["src/BBB02.cbl"]  # a whole-word match only: BBB021 is another program
    assert "3 not translated whole (7 holes), 1 with no open issue" in churn.goal_summary(m)


def test_goal_tick_asks_once_a_day_about_untracked_programs(churn, monkeypatch):
    monkeypatch.setattr(churn, "GOAL_REPORTS", {"ref": "origin/g", "path": "r"})
    monkeypatch.setattr(churn, "goal_reports", lambda: [{"file": "r/e/report.json", "programs": [
        {"program": "Z1.cbl", "level": "L0", "translation": {"hole_count": 1}}]}])
    put(churn, queue=[], running=[])
    assert "1 with no open issue" in churn.goal_tick(churn.load_state())[0]
    g = churn.load_state()["goal"]
    assert g["ask"] == ["Z1.cbl"] and list((churn.H / "progress-snapshots").glob("goal-*.json"))
    assert churn.goal_tick(churn.load_state()) == []  # not due again for measure_every_h
    assert "Z1.cbl (e: 1 holes" in churn.goal_need(churn.load_state())
    with churn.edit_state() as st:
        st["goal"]["asked"] = {"Z1.cbl": churn.iso(churn.now())}
    assert churn.goal_tick(churn.load_state(), force=True) and churn.load_state()["goal"]["ask"] == []


def _scratch(churn, monkeypatch, tmp_path, **cfg):
    """(cfg, mk): mk(rel, idle hours, MB) writes one file under the scratch tree and ages it and its dirs."""
    base = tmp_path / "scratch"
    (base / "claude").mkdir(parents=True)
    monkeypatch.setattr(churn, "paths_in_use", lambda root: set())
    monkeypatch.setattr(churn, "paths_named", lambda root: set())

    def mk(rel, idle_h, mb=0.01):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * int(mb * 1024**2))
        t = churn.time.time() - idle_h * 3600
        q = p
        while q != base:
            churn.os.utime(q, (t, t))
            q = q.parent
        return p

    mb = 1 / 1024
    small = {"path": str(base), "max_gb": 50 * mb, "target_gb": 35 * mb, "evict_min_gb": 0.1 * mb}
    return churn.scratch_cfg({"scratch_watch": {**small, **cfg}}), mk


def test_scratch_clean_removes_idle_work_inside_a_busy_issue_dir(churn, monkeypatch, tmp_path):
    """2026-12-22: one fresh file kept all of claude/11193 (54+ GB), so nothing in it was ever removed."""
    cfg, mk = _scratch(churn, monkeypatch, tmp_path)
    gone = [mk("claude/11193/sib1/a/f", 30), mk("claude/11193/old.json", 30), mk("claude/6166/x/f", 30),
            mk("claude/note.md", 30), mk("loose.log", 30)]
    kept = [mk("claude/11193/live/f", 1), mk("locks/heavy.slot1", 900), mk("bg/job/f", 900), mk("ltc/f", 900)]
    r = churn.scratch_clean(cfg)
    assert not any(p.exists() for p in gone) and all(p.exists() for p in kept) and r["evicted"] == []
    assert {"claude/11193/sib1", "claude/11193/old.json", "claude/6166", "claude/note.md", "loose.log"} == set(r["idle"])
    assert not (tmp_path / "scratch/claude/6166").exists() and "removed 5 idle" in churn.scratch_line(cfg, r)
    r = churn.scratch_clean(cfg)
    assert r["idle"] == [] and churn.scratch_line(cfg, r) is None  # nothing to say


def test_scratch_clean_evicts_the_longest_idle_only_while_over_the_limit(churn, monkeypatch, tmp_path):
    cfg, mk = _scratch(churn, monkeypatch, tmp_path)
    a, b, c = mk("claude/1/a/f", 20, 20), mk("claude/2/b/f", 10, 20), mk("claude/3/c/f", 5, 20)
    tiny, live = mk("claude/2/notes.md", 22), mk("claude/4/run/f", 1, 5)
    other = mk("ltc/f", 23, 5)  # outside sweep_dirs: only after a full idle_h
    r = churn.scratch_clean(cfg)  # 70 MB, limit 50, target 35: a and b go, c is not needed
    assert r["evicted"] == ["claude/1/a", "claude/2/b"] and not a.exists() and not b.exists()
    assert c.exists() and tiny.exists() and live.exists() and other.exists()
    assert "over the limit, removed 2 more" in churn.scratch_line(cfg, r) and "STILL OVER" not in churn.scratch_line(cfg, r)
    assert churn.scratch_clean(cfg)["evicted"] == []  # under the limit: hands off


def test_scratch_clean_never_takes_what_a_process_uses_or_unsaved_git_work(churn, monkeypatch, tmp_path):
    cfg, mk = _scratch(churn, monkeypatch, tmp_path)
    base = cfg["path"]
    held, named, under = mk("claude/a/h/f", 30, 20), mk("claude/b/work/f", 30, 20), mk("claude/c/x/f", 30, 20)
    monkeypatch.setattr(churn, "paths_in_use", lambda root: {str(held), f"{base}/claude"})  # a shell in claude/ holds nothing
    monkeypatch.setattr(churn, "paths_named", lambda root: {f"{base}/claude/b/work/out.json", f"{base}/claude/c"})
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                       check=True, capture_output=True)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    for name in ("pushed", "unpushed", "dirty", "fixture"):
        f = mk(f"claude/{name}/wt/f", 0)
        d = f.parent
        git(d, "init", "-q")
        if name != "fixture":
            git(d, "remote", "add", "origin", str(origin))
        git(d, "add", "f"), git(d, "commit", "-qm", "x")
        if name in ("pushed", "dirty"):
            git(d, "push", "-q", "origin", f"HEAD:{name}"), git(d, "fetch", "-q")
        if name == "dirty":
            (d / "new").write_text("x")
    monkeypatch.setattr(churn, "newer_than", lambda p, cutoff: False)
    real = churn.scratch_entries
    monkeypatch.setattr(churn, "scratch_entries", lambda b, c: (lambda t, u: (t, {k: [v[0], 1.0] for k, v in u.items()}))(*real(b, c)))
    r = churn.scratch_clean(cfg)
    assert held.exists() and named.exists() and under.exists()
    assert set(r["idle"]) == {"claude/pushed", "claude/fixture"}
    left = {p.name for p in (tmp_path / "scratch/claude").iterdir()}
    assert {"unpushed", "dirty"} <= left and r["kept_git"] and "STILL OVER" in churn.scratch_line(cfg, r)


def test_paths_named_reads_command_lines(churn, tmp_path):
    p = subprocess.Popen([churn.sys.executable, "-c", "import time; time.sleep(30)", "--work", f"{tmp_path}/claude/x/work"])
    try:
        churn.time.sleep(0.3)
        assert f"{tmp_path}/claude/x/work" in churn.paths_named(str(tmp_path))
    finally:
        p.kill()
        p.wait()


def test_a_scratch_pass_runs_hourly_or_when_the_disk_drops_and_never_twice_at_once(churn, monkeypatch, tmp_path):
    cfg, _ = _scratch(churn, monkeypatch, tmp_path)
    free, calls, pages = {"gb": 100.0}, [], []
    monkeypatch.setattr(churn, "disk_free_gb", lambda path: free["gb"])
    monkeypatch.setattr(churn, "notify", lambda key, *a, **kw: pages.append(key))
    put(churn, scratch_watch={"path": cfg["path"]})
    kick = lambda: churn.scratch_kick(churn.load_state(), spawn=lambda unit, cmd, *a: calls.append(cmd[2:]) or 7)  # noqa: E731

    def mark(**kw):
        with churn.edit_state() as st:
            st["scratch"].update(kw)

    ago = lambda **kw: churn.iso(churn.now() - churn.dt.timedelta(**kw))  # noqa: E731
    assert kick() == "due" and calls == [["_scratch"]]
    free["gb"] = 10.0
    assert kick() is None  # that pass is still running
    mark(done=ago(minutes=-1))
    assert kick() == "the disk is filling" and calls[-1] == ["_scratch", "--reap"]
    mark(done=ago(minutes=-1))
    assert kick() is None  # one drop, one pass; not due for an hour
    mark(started=ago(hours=2), done=ago(hours=1))
    assert kick() == "due" and pages == []
    mark(started=ago(hours=4), done=ago(hours=9))
    kick()
    assert pages == ["scratch-stuck"]  # 2026-12-21: the old check timed out and nobody was told
    put(churn, scratch_watch={"path": cfg["path"], "idle_h": 0})
    assert kick() is None  # off


def test_a_scratch_pass_reaps_a_runaway_first_and_pages_only_when_still_over(churn, monkeypatch, tmp_path):
    cfg, mk = _scratch(churn, monkeypatch, tmp_path)
    pages, removed = [], []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, kw["priority"])))
    monkeypatch.setattr(churn, "proof_containers", lambda image: [("old1", "gg-eq-1", 240.0), ("new1", "gg-eq-2", 2.0)])
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: removed.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    put(churn, scratch_watch={k: cfg[k] for k in ("path", "max_gb", "target_gb", "evict_min_gb")})
    mk("claude/1/a/f", 30, 60)
    assert churn.cmd_scratch(churn.argparse.Namespace(reap=True, dry_run=False)) == 0
    assert removed == [["docker", "rm", "-f", "old1"]] and pages == []  # cleaned below the limit: no page
    assert churn.load_state()["scratch"]["done"]
    mk("claude/1/a/f", 0, 60)  # being written now: never removed, so the owner hears of it
    churn.cmd_scratch(churn.argparse.Namespace(reap=False, dry_run=False))
    assert len(removed) == 1 and pages == [("scratch-big", "urgent")] and mk("claude/1/a/f", 0).exists()


def test_a_starvation_ask_is_not_repeated_within_its_gap(churn):
    ago = lambda m: {"focus": {"asked": churn.iso(churn.now() - churn.dt.timedelta(minutes=m))}}  # noqa: E731
    need = {"focus starved": "x"}
    assert churn.starve_just_asked(ago(10), need) and not churn.starve_just_asked(ago(40), need)
    assert not churn.starve_just_asked({}, need)  # never asked
    assert not churn.starve_just_asked(ago(10), {**need, "review #1": "y"})  # a model runs anyway: ask along with it


def test_a_scratch_dry_run_removes_nothing(churn, monkeypatch, tmp_path, capsys):
    cfg, mk = _scratch(churn, monkeypatch, tmp_path)
    put(churn, scratch_watch={"path": cfg["path"]})
    f = mk("claude/1/a/f", 30)
    churn.cmd_scratch(churn.argparse.Namespace(reap=False, dry_run=True))
    assert f.exists() and "claude/1" in capsys.readouterr().out and "scratch" not in churn.load_state()


def test_standing_workflow_grant_allows_workflow_edits_but_not_the_shepherds(churn, tmp_path, capsys):
    """Owner 2026-10-24: standing OK for .github/workflows edits; the merge bot's own workflows still need the PR's OK."""
    ok = lambda: subprocess.CompletedProcess([], 0, "6/6 gates pass", "")  # noqa: E731
    wt = _repo_with_conflict(tmp_path, conflict=False, workflow=True)
    assert churn.precheck_problems({"worktree": str(wt), "allow_workflows": "standing"}, GOOD_BODY, gates=ok) == []
    (wt / ".github/workflows/shepherd-event.yml").write_text("on: push\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "shepherd")
    probs = churn.precheck_problems({"worktree": str(wt), "allow_workflows": "standing"}, GOOD_BODY, gates=ok)
    assert len(probs) == 1 and "shepherd-event.yml" in probs[0] and "ci.yml" not in probs[0]
    assert churn.precheck_problems({"worktree": str(wt), "allow_workflows": True}, GOOD_BODY, gates=ok) == []
    assert not churn.standing_workflows(churn.load_state())
    churn.cmd_policy(argparse.Namespace(name="workflows", value="on"))
    assert churn.standing_workflows(churn.load_state())
    churn.cmd_policy(argparse.Namespace(name="workflows", value="off"))
    assert not churn.standing_workflows(churn.load_state())


def _exp_ns(action, *args, **kw):
    return argparse.Namespace(action=action, args=list(args), question=kw.get("question"), change=kw.get("change"),
                              issue=kw.get("issue"), note=kw.get("note"))


@pytest.fixture
def exp_world(churn, monkeypatch):
    """Fake launches (each run finishes at once, cost $1), GitHub writes, worktrees and capacity."""
    calls, gh = [], []

    def launch(e, step, model, budget, brief, issue, **kw):
        rid = f"r{len(calls)}"
        (churn.RUNS / rid).mkdir(parents=True)
        t = churn.iso(churn.now())
        (churn.RUNS / rid / "meta.json").write_text(json.dumps(
            {"task": f"experiment {e['id']} {step}", "status": "done", "started": t, "finished": t, "cost_usd": 1.0,
             "branch": f"br-{rid}", "worktree": f"/wt/{rid}"}))
        calls.append({"step": step, "model": model, "budget": budget, "brief": brief, "issue": issue, **kw})
        return rid

    monkeypatch.setattr(churn, "exp_launch", launch)
    monkeypatch.setattr(churn, "exp_capacity", lambda state, b, need: True)
    monkeypatch.setattr(churn, "exp_tracking_issue", lambda e: 900)
    monkeypatch.setattr(churn, "exp_tc_pr", lambda rid: 44)
    monkeypatch.setattr(churn, "tc_clone", lambda: churn.H / "tc")
    monkeypatch.setattr(churn, "notify", lambda *a, **kw: True)
    monkeypatch.setattr(churn, "exp_arm_worktree", lambda e, arm, base: (churn.H / f"wt-{arm['blind']}", f"exp/{arm['blind']}"))
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: gh.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    return calls, gh


GOOD_DESIGN = {"mode": "replay", "arms": {"db": "query the self-scan DB first", "grep": "grep and Read only"},
               "tasks": [{"issue": 77, "base": "aaa", "reference": "bbb", "brief": "Scans include untracked files"}],
               "replicates": 2, "per_run_usd": 3.0, "rubric": ["R1 reference tests pass", "R2 gates green"],
               "value": {"payoff_usd_per_month": 100, "slot_hours": 4, "basis": "10 PRs a month x $10 saved"}}


def test_experiment_walks_every_stage_blind_logged_and_cleaned(churn, exp_world, capsys):
    """Owner 2026-10-24: experiments in a framework -- Opus design, owner OK, registered in temporal-crucible before any
    arm runs, blind scoring, the result logged there, and the arms cleaned up by churn (the #4479 arms were not)."""
    calls, gh = exp_world
    green = {"verdict": "GREEN"}
    churn.cmd_experiment(_exp_ns("propose", question="Does the self-scan DB improve fixes?", change="worker brief"))
    with pytest.raises(SystemExit, match="E1 is active"):  # one at a time
        churn.cmd_experiment(_exp_ns("propose", question="q2", change="c2"))
    assert churn.experiment_lane(green, {}) == ["experiment E1 design (opus)"]
    assert calls[0]["model"] == "opus" and "_agent_experiment_template.md" in calls[0]["brief"]
    d = churn.H / "experiments" / "E1"
    (d / "design.json").write_text(json.dumps(GOOD_DESIGN))
    assert "designed" in churn.experiment_lane(green, {})[0]
    assert (churn.H / "owner-questions" / "experiment-E1.md").read_text().startswith("## Owner question\nItem: experiment E1")
    assert any(i.startswith("experiment E1 designed") for i in churn.owner_items(churn.load_state(), {}))
    assert churn.experiment_lane(green, {}) == []  # waits for the owner
    churn.cmd_experiment(_exp_ns("approve", "E1"))
    assert churn.experiment_lane(green, {}) == ["experiment E1 registration"]
    assert calls[-1]["repo"] == "temporal-crucible"
    assert "4 arm runs" in churn.experiment_lane(green, {})[0]
    labels = json.loads((d / ".labels.json").read_text())
    assert sorted(labels.values()) == ["db", "db", "grep", "grep"]
    assert churn.experiment_lane(green, {})[0].startswith("experiment E1 run ")  # replay: one run a tick
    real_state = churn.exp_run_state
    churn.exp_run_state = lambda rid: "live"
    assert churn.experiment_lane(green, {}) == []  # max_live 1: no second arm while one runs (owner 2026-10-27)
    churn.exp_run_state = real_state
    for _ in range(3):  # each in a worktree at the task's base
        assert churn.experiment_lane(green, {})[0].startswith("experiment E1 run ")
    arm_briefs = [c["brief"] for c in calls if c["step"].startswith("run ")]
    assert all("open NO PR" in x and "[c:-]" in x and "pr_gates.py` (not --fast)" in x for x in arm_briefs)
    # labels never in a run's name (whole words: a random hex id like 3db91f may contain "db")
    assert not any(label in c["step"].split() for c in calls for label in ("db", "grep"))
    assert "scoring next" in churn.experiment_lane(green, {})[0]
    assert churn.experiment_lane(green, {}) == ["experiment E1 blind scoring"]
    score_brief = calls[-1]["brief"]
    assert ".labels.json" in score_brief and not any(f"{b}: " in score_brief and lab in score_brief.split(b)[1][:40]
                                                      for b, lab in labels.items())
    (d / "scores.json").write_text(json.dumps({b: {"R1": 1, "R2": 1} for b in labels}))
    assert churn.experiment_lane(green, {}) == ["experiment E1 scored and unblinded"]
    results = json.loads((d / "results.json").read_text())
    assert {r["condition"] for r in results.values()} == {"db", "grep"} and all(r["cost_usd"] == 1.0 for r in results.values())
    assert churn.experiment_lane(green, {}) == ["experiment E1 result write-up"]
    assert "logged (tc PR #44)" in churn.experiment_lane(green, {})[0]
    e = churn.load_state()["experiments"][0]
    assert e["stage"] == "closed" and e["result_pr"] == 44 and e["winner"] is None  # replay keeps no arm
    removed = [c for c in gh if c[:4] == ["git", "-C", str(churn.V6), "worktree"]]
    assert len(removed) == 4  # every arm worktree removed
    assert any("repos/" in " ".join(c) and "issues/900" in " ".join(c) and "state=closed" in c for c in gh)
    churn.cmd_experiment(_exp_ns("status"))
    assert '"room": "1 in the last 30 days (per_30d 1)"' in capsys.readouterr().out


def test_experiment_design_checks_refuse_then_drop(churn, exp_world):
    calls, _ = exp_world
    assert churn.exp_design_problems({**GOOD_DESIGN, "replicates": 1}, 40)[0].startswith("replicates must be at least 2")
    assert any("over the $10 left" in p for p in churn.exp_design_problems({**GOOD_DESIGN, "per_run_usd": 5}, 10))
    assert any("base and reference" in p for p in churn.exp_design_problems(
        {**GOOD_DESIGN, "tasks": [{"issue": 1, "brief": "x"}]}, 40))
    assert churn.exp_design_problems({**GOOD_DESIGN, "mode": "live", "tasks": [{"issue": 1, "brief": "x"}]}, 40) == []
    churn.cmd_experiment(_exp_ns("propose", question="q", change="c"))
    green = {"verdict": "GREEN"}
    churn.experiment_lane(green, {})
    d = churn.H / "experiments" / "E1"
    (d / "design.json").write_text(json.dumps({**GOOD_DESIGN, "replicates": 1}))
    assert "back to proposed" in churn.experiment_lane(green, {})[0]
    churn.experiment_lane(green, {})  # redesign
    assert "dropped" in churn.experiment_lane(green, {})[0]  # second bad design: max_attempts 2
    assert churn.active_experiment(churn.load_state()) is None


def test_experiment_design_worth_less_than_its_cost_is_refused(churn):
    # E1 (2026-10-27): ~12 slot-hours of arms for cents per conflict. The owner: cost versus reward first.
    e1 = {**GOOD_DESIGN, "value": {"payoff_usd_per_month": 2, "slot_hours": 12, "basis": "7 conflicts/wk x 28% x $0.2"}}
    assert any("not worth running" in p for p in churn.exp_design_problems(e1, 40))
    assert any("value missing" in p for p in churn.exp_design_problems({**GOOD_DESIGN, "value": None}, 40))
    assert not churn.exp_design_problems(GOOD_DESIGN, 40)


def test_experiment_live_mode_keeps_the_best_arm_and_closes_the_rest(churn, exp_world, monkeypatch):
    _, gh = exp_world
    e = {"id": "E3", "mode": "live", "issue": 5, "result_pr": 9, "arms": [
        {"blind": "aa", "pr": 101, "task": 1, "title": "[exp E3 aa] fix x", "branch": "b1"},
        {"blind": "bb", "pr": 102, "task": 1, "title": "[exp E3 bb] fix x", "branch": "b2"}]}
    results = {"aa": {"blind": "aa", "scores": {"R1": 1, "R2": 0}, "cost_usd": 2},
               "bb": {"blind": "bb", "scores": {"R1": 1, "R2": 1}, "cost_usd": 5}}
    assert churn.exp_winner(e, results) == "bb"
    assert churn.exp_winner({**e, "mode": "replay"}, results) is None
    notes = churn.exp_cleanup(e, "bb")
    assert notes == ["#101 closed", "#102 kept (ready, watched)"]
    assert ["gh", "pr", "ready", "102", "-R", churn.REPO] in gh
    assert any("title=fix x" in c for c in gh if "pulls/102" in " ".join(c))
    assert any(churn.pr_num(p) == 102 for p in churn.load_state().get("prs", []))


def test_experiment_orphan_sweep_closes_stale_arm_prs_of_finished_experiments(churn, monkeypatch):
    put(churn, experiments=[{"id": "E1", "stage": "running", "arms": []}, {"id": "E2", "stage": "closed", "arms": []}])
    old = churn.iso(churn.now() - dt.timedelta(days=2))
    rows = f"11\t[exp E1 aa] live one\t{old}\n12\t[exp E2 bb] done one\t{old}\n13\t[exp E2 cc] fresh\t{churn.iso(churn.now())}\n"
    cmds = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: cmds.append(cmd) or subprocess.CompletedProcess(
        cmd, 0, rows if "labels=experiment" in " ".join(cmd) else "", ""))
    assert churn.experiment_orphans(churn.load_state()) == ["closed orphan experiment PR #12"]


def test_experiment_runs_never_wake_the_tick(churn):
    """The lane reads its own runs: a finished experiment run must not land in reports_pending or be requeued."""
    src = churn.SCRIPT.read_text() if hasattr(churn, "SCRIPT") else Path(churn.__file__).read_text()
    assert 'elif status != "preempted" and r.get("lane") != "experiment":' in src
    assert 'elif status == "offline" and r.get("lane") != "experiment":' in src


def test_experiment_proposals_file_feeds_the_lane_one_at_a_time(churn, exp_world):
    churn.EXP_PROPOSALS.write_text("# proposals\n- [ ] Does X help? | the brief\n- [ ] Does Y help? | a rule\n")
    green = {"verdict": "GREEN"}
    assert churn.experiment_lane(green, {}) == ["experiment E1 proposed (retro)"]
    assert "- [x] Does X help? | the brief -> E1" in churn.EXP_PROPOSALS.read_text()
    assert churn.load_state()["experiments"][0]["source"] == "retro"


def test_ci_occupancy_counts_jobs_not_runs_and_live_waits_reuse_them(churn):
    """2026-10-24: `in_progress` counted ~10 RUNS, which read as half the 20 runners idle; a job sample found 18-22
    running and 41-68 queued. Occupancy reads every run's jobs once (light workflows too) and live waits reuse them."""
    ago = lambda m: churn.iso(churn.now() - dt.timedelta(minutes=m))  # noqa: E731
    jobs = {1: [{"id": 11, "status": "in_progress", "created_at": ago(9), "started_at": ago(5)},
                {"id": 12, "status": "queued", "created_at": ago(8)}],
            2: [{"id": 21, "status": "in_progress", "created_at": ago(3), "started_at": ago(2)},
                {"id": 22, "status": "in_progress", "created_at": ago(3), "started_at": ago(1)},
                {"id": 23, "status": "queued", "created_at": ago(30)}]}
    calls = []

    def gh(path):
        calls.append(path)
        return {"jobs": jobs[int(path.split("/runs/")[1].split("/")[0])]}

    runs = [{"id": 1, "event": "pull_request", "created_at": ago(9), "path": ".github/workflows/smoke-test.yml"},
            {"id": 2, "event": "pull_request", "created_at": ago(3), "path": ".github/workflows/light.yml"}]
    occ = churn.ci_occupancy({}, runs, gh=gh)
    assert (occ["jobs_running"], occ["jobs_queued"], occ["runs_read"]) == (3, 2, 2)
    assert 29.5 <= occ["queued_job_age_max"] <= 31.5 and occ["queued_job_age_p50"] == occ["queued_job_age_max"]
    n = len(calls)
    waits = churn.live_pr_job_waits({}, runs, gh=gh, jobs=occ["jobs"])
    assert len(calls) == n and len(waits) == 5  # no second read of the same runs
    with_cap = churn.ci_occupancy({"ci_admission_cfg": {"occupancy_runs": 1}}, runs, gh=gh)
    assert with_cap["runs_read"] == 1 and with_cap["runs_unread"] == 1


def test_ci_occupancy_counts_jobs_running_inside_queued_runs(churn):
    """2026-10-31: GitHub keeps a run `queued` while some of its jobs run and others wait, so in-progress runs alone
    read 14.75 of 19.25. Queued runs' running jobs count, oldest first; their waiting jobs stay out of jobs_queued."""
    ago = lambda m: churn.iso(churn.now() - dt.timedelta(minutes=m))  # noqa: E731
    jobs = {1: [{"id": 11, "status": "in_progress", "created_at": ago(9)}],
            2: [{"id": 21, "status": "in_progress", "created_at": ago(8)},
                {"id": 22, "status": "queued", "created_at": ago(8)}],
            3: [{"id": 31, "status": "queued", "created_at": ago(1)}]}

    def gh(path):
        return {"jobs": jobs[int(path.split("/runs/")[1].split("/")[0])]}

    runs = [{"id": 1, "created_at": ago(9)}]
    queued = [{"id": 3, "created_at": ago(1)}, {"id": 2, "created_at": ago(8)}]
    occ = churn.ci_occupancy({}, runs, gh=gh, queued=queued)
    assert (occ["jobs_running"], occ["jobs_running_in_queued_runs"], occ["jobs_queued"]) == (2, 1, 0)
    assert list(occ["jobs"]) == [1]  # live PR waits still read in-progress runs only
    capped = churn.ci_occupancy({"ci_admission_cfg": {"occupancy_queued_runs": 1}}, runs, gh=gh, queued=queued)
    assert capped["jobs_running"] == 2  # the cap keeps the oldest run, the one with a job on a runner
    assert churn.ci_occupancy({}, runs, gh=gh)["jobs_running"] == 1


def _queue_reading(churn, runs, jobs, **cfg):
    """(ci_queue's raw reading, the corrected one) for queued `runs` whose jobs are `jobs`."""
    q = churn.ci_queue(gh=lambda path: {"total_count": len(runs), "workflow_runs": runs})
    seen = q.pop("runs")
    occ = churn.ci_occupancy({"ci_admission_cfg": cfg}, [], queued=seen,
                             gh=lambda path: {"jobs": jobs[int(path.split("/runs/")[1].split("/")[0])]})
    return q, churn.real_queue_wait(q, seen, occ), occ


def test_a_queued_run_whose_jobs_are_running_is_not_a_wait(churn):
    """2026-12-22: GitHub labels a run `queued` while its jobs run; one such run held admission on 161 of 462 holds."""
    ago = lambda m: churn.iso(churn.now() - dt.timedelta(minutes=m))  # noqa: E731
    adm = lambda q: churn.ci_admission({}, {"queued_rm": 0, "active_rm": 0}, q)  # noqa: E731
    run = {"id": 1, "created_at": ago(41), "path": "det-sweep.yml"}
    raw, q, occ = _queue_reading(churn, [run], {1: [{"status": "completed", "created_at": ago(41)},
                                                    {"status": "in_progress", "created_at": ago(30)}]})
    assert "held" in adm(raw) and q["median_wait_min"] == 0.0 and q["run_age_min"] >= 40
    assert "held" not in adm(q) and adm(q)["admit"] > 0 and churn.fast_cut({}, [], q["median_wait_min"]) is None
    # a job that only just joined the queue counts from when it joined
    _, q, _ = _queue_reading(churn, [run], {1: [{"status": "in_progress", "created_at": ago(41)},
                                                {"status": "queued", "created_at": ago(3)}]})
    assert 2.9 <= q["median_wait_min"] <= 4.1
    churn.log_ci_snapshot({"ci_occupancy": occ}, q)
    row = json.loads(churn.CI_SNAPSHOTS.read_text().splitlines()[-1])
    assert "queued_run_waits" not in row and row["run_age_min"] == q["run_age_min"]


def test_a_real_queue_still_holds_admission(churn):
    """The 2026-10-23 storm: no job of the queued runs has a runner. Runs past the read cap keep their age."""
    ago = lambda m: churn.iso(churn.now() - dt.timedelta(minutes=m))  # noqa: E731
    runs = [{"id": i, "created_at": ago(20)} for i in range(5)]
    waiting = {i: [{"status": "queued", "created_at": ago(20)}] for i in range(5)}
    running = {i: [{"status": "in_progress", "created_at": ago(20)}] for i in range(5)}
    for jobs, cfg in ((waiting, {}), (running, {"occupancy_queued_runs": 1}), ({i: [] for i in range(5)}, {})):
        _, q, _ = _queue_reading(churn, runs, jobs, **cfg)
        assert q["median_wait_min"] >= 19 and churn.ci_admission({}, {}, q)["admit"] == 0
    # a reused reading: what waited then has waited longer since, and one over 30 min old proves nothing
    q = {"queued": 1, "median_wait_min": 20.0}
    wait = lambda got, m: churn.real_queue_wait(q, runs[:1], {"queued_run_waits": {"0": got}, "t": ago(m)})  # noqa: E731
    assert 11.9 <= wait(4.0, 8)["median_wait_min"] <= 13.1 and wait(0.0, 8)["median_wait_min"] == 0.0
    assert wait(0.0, 45)["median_wait_min"] >= 19 and churn.real_queue_wait(q, runs[:1], {})["median_wait_min"] >= 19
    assert churn.real_queue_wait({"error": "down"}, [], {}) == {"error": "down"}


def test_a_rerun_waits_from_its_own_start_and_dead_runs_are_not_read(churn):
    ago = lambda m: churn.iso(churn.now() - dt.timedelta(minutes=m))  # noqa: E731
    runs = [{"id": 1, "created_at": ago(600), "run_started_at": ago(2)},
            {"id": 2, "created_at": ago(9000), "run_started_at": ago(9000)}]
    raw, q, occ = _queue_reading(churn, runs, {1: [{"status": "queued", "created_at": ago(2)}]})  # reading 2: KeyError
    assert (raw["queued"], raw["stale"]) == (1, 1) and raw["median_wait_min"] <= 3.1 and q["median_wait_min"] <= 3.1
    assert list(occ["queued_run_waits"]) == ["1"]


def test_ci_pool_is_one_setting_and_admission_follows_it(churn, monkeypatch, capsys):
    a = lambda key=None, value=None: churn.argparse.Namespace(key=key, value=value, note=None)  # noqa: E731
    room = lambda: churn.ci_admission(st := churn.load_state(), churn.ci_backlog(st, {}, []))["room_rm"]  # noqa: E731
    churn.cmd_config(a())
    assert "ci.pool = 40 (default)" in capsys.readouterr().out and room() == 0.8 * 40 * 60
    churn.cmd_config(a("ci.pool", "32"))
    assert room() == 0.8 * 32 * 60 and "ci.pool 32," in churn.live_settings(churn.load_state())
    with pytest.raises(SystemExit):
        churn.cmd_config(a("ci.pool", "0"))


def test_admission_sees_how_long_queued_jobs_have_waited(churn):
    """Started-job waits only show the waits that ended: queued jobs' age cuts, blocks a climb, and lifts the hourly p50."""
    st = {"ci_profile": {"target_util": 0.8, "workflows": {}, "waits": []}}
    note = churn.fast_cut(st, [], queued_wait=1.0, queued_job_age=12.0)
    assert note and "queued jobs' median wait so far 12.0" in note and st["ci_profile"]["target_util"] == 0.64
    calm = {"ci_profile": {"target_util": 0.5, "workflows": {}, "waits": [],
                           "live_waits": [[i, churn.iso(churn.now()), 0.5] for i in range(6)]}}
    assert churn.fast_climb(calm, 0.5, queued_job_age=4.0) is None  # queued jobs still waiting: no climb
    assert churn.fast_climb(calm, 0.5, queued_job_age=1.0) is not None
    hourly = {"ci_profile": {"target_util": 0.8, "workflows": {}, "waits": [[churn.iso(churn.now()), 1.0]] * 6},
              "ci_occupancy": {"queued_job_age_p50": 9.0, "t": churn.iso(churn.now())}}
    assert "target_util 0.80 -> 0.64" in churn.adjust_target_util(hourly)  # 9 min queued beats the 1-min started p50


def test_standing_grant_releases_workflow_holds_so_the_pr_is_reviewed_again(churn):
    """2026-10-24: owner-approved workflow PRs stayed on `hold` at their head, which makes no need: stuck for hours."""
    head = "abc123def456"
    put(churn, owner_policy={"workflows": "2026-10-24T13:02Z"},
        prs=[{"number": 6404, "reviewed_head": head, "verdict": "hold", "note": "edits cics-crucible.yml without allow_workflows"},
             {"number": 6500, "reviewed_head": head, "verdict": "hold", "note": "cpp baseline -1.2pt: owner call"},
             {"number": 6501, "reviewed_head": head, "verdict": "hold", "note": "edits shepherd-event.yml workflow"}])
    snap = {str(n): {"state": "open", "head": head} for n in (6404, 6500, 6501)}
    with churn.edit_state() as st:
        lines = churn.release_workflow_holds(st, snap)
    assert len(lines) == 1 and lines[0].startswith("PR #6404: workflow hold released")
    st = churn.load_state()
    assert churn.verdict_at_head(st, "6404", snap["6404"]) is None  # unreviewed again: the next tick reviews it
    assert churn.verdict_at_head(st, "6500", snap["6500"]) == "hold"  # not a workflow hold: stays the owner's
    assert churn.verdict_at_head(st, "6501", snap["6501"]) == "hold"  # the shepherd's own workflow: per-PR OK still
    put(churn, prs=[{"number": 6404, "reviewed_head": head, "verdict": "hold", "note": "workflow edit"}])
    with churn.edit_state() as st:
        assert churn.release_workflow_holds(st, snap) == []  # no standing grant: holds stand


def test_pr_snapshot_reads_watched_prs_in_one_graphql_query_and_falls_back_to_rest(churn, monkeypatch):
    """#64 (2026-10-24): one REST call per watched PR per gate run was ~33 of ~60 calls a gate, 16-24 gates an hour."""
    calls = []
    gql = {"data": {"repository": {
        "p1": {"number": 1, "state": "OPEN", "headRefOid": "a" * 40, "headRefName": "churn/1-x", "mergeStateStatus": "DIRTY",
               "body": "Closes #9\nChecklist: done [c:abc12345]", "labels": {"nodes": [{"name": "shepherd:merge"}]}},
        "p2": {"number": 2, "state": "MERGED", "headRefOid": "b" * 40, "headRefName": "churn/2-y", "mergeStateStatus": "UNKNOWN",
               "body": "", "labels": {"nodes": []}}, "p3": None}}}

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(gql), "")

    monkeypatch.setattr(churn, "run", fake_run)
    monkeypatch.setattr(churn, "gh_json", lambda path: calls.append(path) or {
        "state": "closed", "merged": False, "head": {"sha": "c" * 40, "ref": "x"}, "mergeable_state": "clean", "labels": [], "body": ""})
    snap = churn.pr_snapshot([1, 2, 3], {"2": {"mergeable_state": "clean"}})
    assert len([c for c in calls if isinstance(c, list)]) == 1  # one GraphQL query for all three
    assert calls[-1] == f"repos/{churn.REPO}/pulls/3"  # the one GraphQL could not see: REST
    assert snap["1"]["mergeable_state"] == "dirty" and snap["1"]["labels"] == ["shepherd:merge"] and snap["1"]["closes"]
    assert snap["1"]["head"] == "a" * 12 and snap["1"]["check"] == ["done", "abc12345"]
    assert snap["2"]["merged"] and snap["2"]["state"] == "closed" and snap["2"]["mergeable_state"] == "clean"  # unknown keeps old
    assert snap["3"]["state"] == "closed"


def test_inflight_files_reads_a_prs_files_once_per_head(churn, monkeypatch):
    """#64: one files call per watched PR every tick and plan check was churn's biggest API consumer."""
    put(churn, prs=[7, 8])
    churn.SNAP.write_text(json.dumps({"7": {"state": "open", "head": "aaa"}, "8": {"state": "closed", "head": "bbb"}}))
    calls = []
    monkeypatch.setattr(churn, "gh_json", lambda path: calls.append(path) or [{"filename": "x.py"}])
    assert churn.inflight_files("me") == {"PR #7": {"x.py"}}
    assert churn.inflight_files("me") == {"PR #7": {"x.py"}}
    assert len(calls) == 1  # same head: from the cache; the closed PR: never
    churn.SNAP.write_text(json.dumps({"7": {"state": "open", "head": "ccc"}}))
    churn.inflight_files("me")
    assert len(calls) == 2  # a new head: read again


def test_quota_modes_hold_launches_low_and_skip_optional_reads_when_lean(churn):
    """#64 (owner 2026-10-24): the shared quota ran out and the shepherd (merge bot) could not merge."""
    cfg = churn.QUOTA_DEFAULT
    t = 1_000_000.0
    q = lambda rem, reset_in=1800: {"remaining": rem, "limit": 5000, "used": 5000 - rem, "reset": t + reset_in}  # noqa: E731
    assert churn.quota_mode(q(4000), 1000, cfg, t) == "ok"
    assert churn.quota_mode(q(1900), 0, cfg, t) == "lean"  # under the optional reserve
    assert churn.quota_mode(q(3000), 6000, cfg, t) == "lean"  # 6,000/h for 30 min would cross the reserve
    assert churn.quota_mode(q(900), 0, cfg, t) == "hold"
    assert churn.quota_mode(None, None, cfg, t) == "ok"  # unreadable: never stops the gate


def test_api_day_sums_the_hours_zero_readings_and_churn_callers(churn, tmp_path):
    ql, cl = tmp_path / "q.jsonl", tmp_path / "c.log"
    reset1, reset2 = 1792872683, 1792876283  # two hourly windows
    ql.write_text("\n".join(json.dumps(e) for e in (
        {"t": "2026-10-24T19:20Z", "reset": reset1, "used": 1200, "remaining": 3800},
        {"t": "2026-10-24T20:05Z", "reset": reset1, "used": 5000, "remaining": 0},
        {"t": "2026-10-24T20:15Z", "reset": reset2, "used": 300, "remaining": 4700},
        {"t": "2026-10-23T20:15Z", "reset": 1, "used": 9, "remaining": 1})))
    cl.write_text("2026-10-24T19:22Z\tpr_snapshot>cmd_tick\tgraphql\t\n2026-10-24T19:23Z\tinflight_files>x\tapi\tr\n"
                  "2026-10-24T19:24Z\tinflight_files>x\tapi\tr\n2026-10-23T01:00Z\told\tapi\tr\n")
    wl = tmp_path / "w.log"
    wl.write_text("2026-10-24T19:30Z\tworker:7063-x\tapi\trepos/o/r/pulls/N\tr\n"
                  "2026-10-24T19:31Z\tworker:7063-x\tpr\t\tw\n2026-10-23T01:00Z\tworker:old\tapi\t\tr\n")
    d = churn.api_day(churn.dt.date(2026, 10, 24), ql, cl, wl)
    assert d["readings"] == 3 and d["readings_at_zero"] == 1 and d["peak_hour"] == 5000
    assert len(d["used_by_hour"]) == 2 and d["churn_calls"] == 3
    assert d["churn_by_caller"] == {"inflight_files": 2, "pr_snapshot": 1}
    assert d["worker_calls"] == 2 and d["worker_writes"] == 1 and d["worker_top_runs"] == {"worker:7063-x": 2}


def test_the_worker_gh_hook_logs_each_gh_command_and_never_blocks(tmp_path, monkeypatch):
    """#64: tools/log-gh-calls.py appends one gh-calls.log-shaped line per `gh` a worker runs; a bad input exits 0."""
    import os
    import sys
    hook = Path(__file__).resolve().parents[1] / "tools" / "log-gh-calls.py"
    log = tmp_path / "w.log"
    env = {**os.environ, "CHURN_GH_LOG": str(log), "CHURN_RUN_ID": "7064-r"}
    def run(cmd, env=env):
        return subprocess.run([sys.executable, str(hook)], input=json.dumps({"tool_input": {"command": cmd}}),
                              capture_output=True, text=True, env=env)
    r = run("gh pr view 7 --json state && gh api -X PATCH repos/o/r/issues/12 -f body=x; echo gh is fine")
    assert r.returncode == 0 and r.stdout == ""
    rows = [ln.split("\t") for ln in log.read_text().splitlines()]
    assert [(x[1], x[2], x[3], x[4]) for x in rows] == [("worker:7064-r", "pr", "", "r"),
                                                        ("worker:7064-r", "api", "repos/o/r/issues/N", "w")]
    assert run("ls -la").returncode == 0 and len(log.read_text().splitlines()) == 2  # no gh: nothing logged
    bad = subprocess.run([sys.executable, str(hook)], input="not json", capture_output=True, text=True, env=env)
    assert bad.returncode == 0 and bad.stdout == ""
    assert run("gh pr list", env={k: v for k, v in env.items() if k != "CHURN_GH_LOG"}).returncode == 0


def test_poll_uses_a_conditional_request_and_a_304_costs_nothing(churn, monkeypatch):
    seen = []
    pages = iter([
        subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\r\nEtag: W/"abc"\r\n\r\n[{"number": 1}]', ""),
        subprocess.CompletedProcess([], 1, "HTTP/2.0 304 Not Modified\r\n\r\n", "gh: HTTP 304"),
    ])
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: seen.append(cmd) or next(pages))
    assert churn.gh_json_etag("repos/o/r/pulls") == [{"number": 1}]
    assert churn.gh_json_etag("repos/o/r/pulls") == [{"number": 1}]  # 304: the cached body
    assert seen[1][3:5] == ["-H", 'If-None-Match: W/"abc"']


def test_gh_calls_are_marked_read_or_write_for_the_secondary_limits(churn):
    w = churn.gh_is_write
    assert w(["gh", "api", "-X", "POST", "repos/o/r/issues/1/labels"]) and w(["gh", "api", "repos/o/r/issues/1/comments", "-f", "body=x"])
    assert w(["gh", "pr", "create", "--title", "x"]) and w(["gh", "issue", "comment", "5"]) and w(["gh", "api", "-X", "DELETE", "x"])
    assert not w(["gh", "api", "repos/o/r/pulls/1"]) and not w(["gh", "pr", "view", "1"]) and not w(["gh", "api", "-X", "GET", "x"])
    assert not w(["gh", "api", "graphql", "-f", "query=query { viewer { login } }"])  # a GraphQL read sends fields too
    assert w(["gh", "api", "graphql", "-f", "query=mutation { addLabels }"])


# ---------------------------------------------------------------- ladder refill (owner 2026-10-25)
def _ladder_state(**goal):
    return {"queue": [], "running": [], "prs": [],
            "goal": {"ladder_anchor": 6072,
                     "measure": {"t": "2026-10-25T01:25Z",
                                 "below": {"cics-genapp": [["lgapvs01", "L3"], ["lgtestp1", "L2"]],
                                           "cics-banking-sample-application-cbsa": [["CRECUST", "L3"], ["INQACC", "L2"]],
                                           "zecs": [["ZECS001", "L2"]]}}, **goal}}


def test_the_dead_goal_stage_is_dropped_and_the_measure_kept(churn):
    """Goal stages stopped ranking picks on 2026-10-25 (the focus replaced them); the state drops them (2026-11-21)."""
    m = {"t": "2026-11-20T01:00Z", "below": {}}
    st = {"prs": [], "queue": [], "running": [],
          "goal": {"stage": "doom", "issues": {"doom": [1, 2]}, "order": ["doom"], "measure": m, "measure_due": True,
                   "ask": ["prog"]}}
    churn.normalize_state(st)
    assert st["goal"] == {"measure": m, "measure_due": True, "ask": ["prog"]} and not st.get("quarantine")
    bare = {"prs": [], "queue": [], "running": []}
    churn.normalize_state(bare)
    assert "goal" not in bare  # no goal: nothing to drop, nothing added


def test_status_prints_the_goal_measure_and_no_stage(churn, capsys, monkeypatch):
    monkeypatch.setattr(churn, "stop_info", lambda: None)
    monkeypatch.setattr(churn, "goal_summary", lambda m: "3 programs")
    put(churn, goal={"stage": "doom", "issues": {"doom": [1]}, "order": ["doom"]})
    churn.cmd_status(argparse.Namespace())
    out = capsys.readouterr().out
    assert not [ln for ln in out.splitlines() if ln.startswith("goal")]  # no measure yet: no goal line at all
    put(churn, goal={"measure": {"t": "2026-11-20T01:00Z"}})
    churn.cmd_status(argparse.Namespace())
    assert "goal measure: 3 programs at 2026-11-20T01:00Z" in capsys.readouterr().out


def test_goal_measure_lists_programs_below_l4_by_estate(churn):
    reps = [{"file": "r/cics-genapp/report.json", "programs": [
        {"program": "base/src/lgtestp1.cbl", "level": "L2"}, {"program": "base/src/lgacdb01.cbl", "level": "L4"},
        {"program": "base/src/lgstsq.cbl", "level": "L3*"}, {"program": "x/lgx.cbl", "level": "L0"}]}]
    m = churn.goal_measure(reps, [])
    assert m["below"] == {"cics-genapp": [["lgstsq", "L3"], ["lgtestp1", "L2"]]}


# ---------------------------------------------------------------- red main: no requeue loop (2026-10-25, #6593)
def test_a_red_main_issue_waits_for_a_new_failure_after_a_finished_run(churn):
    red = [{"number": 6593, "title": "main is red: Evidence Refresh"}]
    _run(churn, "6593-a", issue=6593, status="done", started=churn.iso(churn.now() - churn.dt.timedelta(minutes=30)))
    calls = []
    old = churn.iso(churn.now() - churn.dt.timedelta(hours=2))
    runs = lambda path: calls.append(path) or {"workflow_runs": [
        {"name": "Evidence Refresh", "updated_at": old}, {"name": "Full Suite Gate", "updated_at": churn.iso(churn.now())}]}
    st = {"queue": [], "running": [], "prs": []}
    assert churn.queue_main_red(st, red, runs=runs) == []  # only an old failure, or another workflow's
    assert churn.queue_main_red(st, red, runs=runs) == [] and len(calls) == 1  # re-read at most every 10 min
    st["main_red_checked"]["6593"] = churn.iso(churn.now() - churn.dt.timedelta(minutes=11))
    fresh = lambda path: {"workflow_runs": [{"name": "Evidence Refresh", "updated_at": churn.iso(churn.now())}]}
    assert churn.queue_main_red(st, red, runs=fresh) == ["#6593"] and "6593" not in st["main_red_checked"]


def test_a_red_main_issue_retries_after_the_window_or_a_crashed_run(churn):
    red = [{"number": 6593, "title": "main is red: Evidence Refresh"}]
    never = lambda path: 1 / 0
    _run(churn, "6593-a", issue=6593, status="done", started=churn.iso(churn.now() - churn.dt.timedelta(hours=7)))
    _run(churn, "6593-b", issue=6593, status="crashed", started=churn.iso(churn.now()))
    st = {"queue": [], "running": [], "prs": []}
    assert churn.queue_main_red(st, red, runs=never) == ["#6593"]  # last finished run is 7 h old: no GitHub read
    def down(path):
        raise RuntimeError("gh: 502")
    _run(churn, "6593-c", issue=6593, status="done", started=churn.iso(churn.now()))
    st = {"queue": [], "running": [], "prs": []}
    assert churn.queue_main_red(st, red, runs=down) == []  # unreadable: the fresh run's verdict stands


# ---------------------------------------------------------------- focus (owner 2026-10-25)
def _focus(churn, monkeypatch, **f):
    monkeypatch.setattr(churn, "in_focus", churn.real_in_focus)
    return {"name": "L1-L4 ladder", "issues": [6072, 6271], "set": churn.iso(churn.now() - churn.dt.timedelta(days=1)), **f}


def test_only_focus_issues_red_main_and_the_owner_lanes_may_run(churn, monkeypatch):
    f = _focus(churn, monkeypatch)
    st = {"focus": f}
    assert churn.in_focus(st, {"issue": 6072}) and churn.in_focus(st, item(6271, pr=7000))
    assert not churn.in_focus(st, {"issue": 3799}) and not churn.in_focus(st, {"issue": None})
    assert churn.in_focus(st, {"issue": 6593, "auto": "main-red"}) and churn.in_focus(st, {"issue": 5399, "lane": "retro"})
    assert not churn.in_focus({}, {"issue": 6072})  # no focus: nothing roams free
    assert churn.in_focus({}, {"issue": 6593, "task": "Main is red: Evidence Refresh (#6593)."})


def test_pick_skips_off_focus_work_and_says_why(churn, monkeypatch):
    st = {"focus": _focus(churn, monkeypatch), "running": [],
          "queue": [item(3799, pr=6600), item(3798), item(6072, task="[ladder:zecs] slice")]}
    i, x = churn.pick_item(st, {}, "calm")
    assert x["issue"] == 6072  # an off-focus PR fix does not jump the line either
    st["queue"] = st["queue"][:2]
    assert churn.pick_item(st, {}, "calm") == (None, None)
    assert "off-focus 2" in churn.idle_causes(st, {}, "calm")


def test_every_launch_path_refuses_off_focus_work(churn, monkeypatch):
    put(churn, focus=_focus(churn, monkeypatch))
    ns = lambda **kw: argparse.Namespace(**{"resume_run": None, "issue": 3799, "model": "sonnet", "task": "graph ledger",
                                            "brief": "b", "brief_file": None, "force": True, "plan": False,
                                            "worktree": None, "branch": None, "check_of": None, "repo": None,
                                            "lane": None, **kw})
    with pytest.raises(SystemExit, match="off the focus"):
        churn.cmd_worker(ns())  # --force overrides caps, never the focus
    monkeypatch.setenv("CHURN_RUN", "1")
    with pytest.raises(SystemExit, match="owner only"):
        churn.cmd_worker(ns(off_focus=True))  # a tick cannot use the owner's override


def test_an_item_an_open_pr_overlaps_waits_for_its_merge_and_a_covered_one_is_then_dropped(churn, monkeypatch):
    """#30: overlap -> wait for the merge with a note; merged and fully covered -> dropped; generated slices untouched."""
    files = {7000: {"tests/tools/ledger.py", "tests/equivalence/cases/zecs-zecs001/case.json"}}
    monkeypatch.setattr(churn, "gh_json", lambda path: [{"filename": f} for f in files[int(path.split("/")[-2])]])
    snap = {"7000": {"state": "open", "head": "abc"}}
    covered = item(6839, task="add scenarios to zecs-zecs001/case.json")
    partly = item(6839, task="edit tests/tools/ledger.py and tests/tools/other.py")
    ladder = {**item(6839, task="[ladder:zecs] more scenarios in zecs-zecs001/case.json"), "auto": "refill"}
    nopath = item(6839, task="take the next unchecked item")
    other = item(4269, task="edit tests/tools/ledger.py")  # another issue's PR is no cover
    put(churn, prs=[{"pr": 7000, "issue": 6839}], queue=[covered, partly, ladder, nopath, other])
    with churn.edit_state() as st:
        notes = churn.fold_covered(st, snap)
    q = churn.load_state()["queue"]
    assert len(q) == 5 and len(notes) == 2  # nothing dropped on overlap alone
    assert q[0]["after_prs"] == [7000] and q[0]["after_merge"] and q[0]["task"].startswith("(PR #7000 already changes")
    assert q[1]["after_prs"] == [7000] and "tests/tools/other.py" in q[1]["task"].split(")")[0]
    assert "after_prs" not in q[2] and "after_prs" not in q[3] and "after_prs" not in q[4]
    with churn.edit_state() as st:
        assert churn.fold_covered(st, snap) == []  # once per PR
        notes = churn.drop_merged_covered(st, 6839, 7000)
    q = churn.load_state()["queue"]
    assert len(notes) == 1 and "covered by merged PR #7000" in notes[0]
    assert [x["task"][-40:] for x in q] == [x["task"][-40:] for x in (partly, ladder, nopath, other)]
    assert churn.load_state()["queue"][0]["covered_note"] == 7000  # the key survives the queue normaliser


def test_a_next_slice_waits_behind_its_issues_unapproved_open_pr_until_approval(churn, monkeypatch):
    """2026-11-04: ~9 of 35 conflict fix runs were two slices of one issue in flight at once. A new-work item of an issue
    whose open, unapproved PR changes hand-written files waits on it (after_prs, not after_merge): approval releases it."""
    files = {7033: {"gitgalaxy/tools/cobol_to_java/det/gen.py", "tests/golden_master_audit/x.json"},
             7040: {"tests/equivalence/cases/zecs-zecs001/case.json"}, 7050: {"tests/tools/oracle.py"}}
    monkeypatch.setattr(churn, "gh_json", lambda path: [{"filename": f} for f in files[int(path.split("/")[-2])]])
    snap = {"7033": pr(head="h7033"), "7040": pr(head="h7040"), "7050": pr(head="h7050")}
    nxt = {**item(4268, task="slice 4: RECORD VARYING USING/GIVING files"), "auto": "followup-next"}
    data_only = item(6072)  # its open PR changes case data only: nothing hand-written to collide on
    fix = item(4268, pr=7033, task="Fix PR #7033 (b): conflicts with main", auto="pr-fix")
    agy = item(4268, backend="agy")
    held_issue = item(6266)  # its open PR is on hold: never wait behind it
    other = item(5003)
    prs = [{"pr": 7033, "issue": 4268}, {"pr": 7040, "issue": 6072}, {"pr": 7050, "issue": 6266, "verdict": "hold"}]
    put(churn, prs=prs, queue=[nxt, data_only, fix, agy, held_issue, other])
    with churn.edit_state() as st:
        notes = churn.hold_sibling_slices(st, snap)
    q = churn.load_state()["queue"]
    assert len(notes) == 1 and "#4268" in notes[0] and "PR #7033" in notes[0] and "det/gen.py" in notes[0]
    assert q[0]["after_prs"] == [7033] and q[0]["sibling_hold"] == 7033 and not q[0].get("after_merge")
    assert all("after_prs" not in x for x in q[1:] if not x.get("pr")) and q[2]["pr"] == 7033
    assert churn.blocked_by(q[0], snap, churn.load_state()) == [7033]
    with churn.edit_state() as st:
        assert churn.hold_sibling_slices(st, snap) == []  # once per PR
        st["prs"][0].update(verdict="merge", reviewed_head="h7033")
    assert churn.blocked_by(q[0], snap, churn.load_state()) == []  # approved at its head: the slice may start


def test_an_approved_sibling_pr_holds_nothing_and_the_feature_can_be_turned_off(churn, monkeypatch):
    monkeypatch.setattr(churn, "gh_json", lambda path: [{"filename": "gitgalaxy/core/detector.py"}])
    snap = {"7100": pr(head="h1")}
    put(churn, prs=[{"pr": 7100, "issue": 5638, "verdict": "merge", "reviewed_head": "h1"}], queue=[item(5638)])
    with churn.edit_state() as st:
        assert churn.hold_sibling_slices(st, snap) == []
        st["prs"][0].pop("verdict")
    monkeypatch.setattr(churn, "SIBLING_HOLD", False)
    with churn.edit_state() as st:
        assert churn.hold_sibling_slices(st, snap) == []
    assert "after_prs" not in churn.load_state()["queue"][0]


def test_a_conflict_only_in_regenerated_files_gets_the_regenerate_recipe(churn):
    st = {"prs": [{"pr": 7360, "issue": 7207}], "queue": [], "running": []}
    snap = {"7360": pr(ms="dirty", branch="churn/7207-x")}
    gold = ["tests/golden_master_audit/12_scan_output_snapshots/gpu_json.json",
            "tests/golden_master_zero_dep_audit/12_scan_output_snapshots/gpu_json.json",
            "tests/golden_doom_rosetta/dartdoom.json.gz"]
    assert churn.queue_pr_fixes(st, snap, conflicts=lambda n: gold) == ["#7360 (regenerate only)"]
    q = st["queue"][0]
    assert q["regen_only"] and q["model"] == "sonnet" and "ONLY in regenerated files" in q["task"]
    assert "crucible_check.py --update --yes" in q["task"] and "doom_rosetta_check.py" in q["task"]
    assert "never rebase" in q["task"] and "Do not edit any hand-written file" in q["task"]


def test_a_conflict_touching_a_hand_written_file_or_a_red_keeps_the_open_brief(churn):
    for files, ms, labels in ((["tests/golden_master_audit/a.json", "gitgalaxy/core/detector.py"], "dirty", []),
                              (["tests/golden_master_audit/a.json"], "dirty", ["shepherd:needs-fix"]),
                              ([], "dirty", []), (None, "dirty", [])):
        st = {"prs": [{"pr": 7400, "issue": 7207}], "queue": [], "running": []}
        snap = {"7400": pr(ms=ms, labels=labels, branch="churn/7207-y")}
        assert churn.queue_pr_fixes(st, snap, triage=lambda n: ["real"], conflicts=lambda n, f=files: f) == ["#7400"]
        assert not st["queue"][0].get("regen_only") and "read any red check" in st["queue"][0]["task"]


def test_hand_written_docs_now_count_as_plan_overlap(churn):
    assert not churn.OVERLAP_IGNORE.search("docs/ci.md")
    assert not churn.OVERLAP_IGNORE.search(".claude/agents/gitgalaxy-pr-worker.md")
    assert churn.OVERLAP_IGNORE.search("docs/self_scan/tri_comparison_ledger.json")
    assert churn.OVERLAP_IGNORE.search("tests/ruff_audit_baseline.json")


def test_task_paths_reads_paths_not_versions_or_abbreviations(churn):
    got = churn.task_paths("add 2 scenarios to zecs-zecs001/case.json; edit tests/tools/evidence_report.py and "
                           "README.md (v1.2, e.g. 3.5x)")
    assert got == {"zecs-zecs001/case.json", "tests/tools/evidence_report.py", "README.md"}
    assert churn.split_covered({"case.json", "a/b.py"}, {"x/y/case.json"}) == ({"case.json"}, {"a/b.py"})


def test_a_starved_focus_refills_the_next_checklist_line_of_idle_focus_issues(churn, monkeypatch):
    body = "- [x] first part\n- [ ] second part\n"
    issues = {6271: {"number": 6271, "state": "open", "title": "a focus issue", "body": body,
                     "labels": [{"name": "scope:sweep"}]},
              6072: {"number": 6072, "state": "open", "title": "the ladder", "body": body, "labels": []}}
    reads = []
    monkeypatch.setattr(churn, "gh_json", lambda path: reads.append(path) or issues[int(path.rsplit("/", 1)[1])])
    monkeypatch.setattr(churn, "host_skips", lambda i: None)
    monkeypatch.setattr(churn, "foreign_claim", lambda i: None)
    put(churn, focus={**_focus(churn, monkeypatch), "ladder": {"anchor": 6072, "skip": []}})
    out = churn.focus_refill(churn.load_state())
    q = churn.load_state()["queue"]
    assert [x["issue"] for x in q] == [6271] and "second part" in q[0]["task"] and out[0].startswith("focus refill")
    assert all(not p.endswith("/6072") for p in reads)  # the ladder anchor is the ladder refill's
    reads.clear()
    with churn.edit_state() as st:
        st["queue"] = []
    assert churn.focus_refill(churn.load_state()) == [] and reads == []  # read at most once per FOCUS_REFILL_EVERY_H
    with churn.edit_state() as st:
        st["focus"]["refill_checked"] = {}
        st["queue"] = [item(6271)]
    assert churn.focus_refill(churn.load_state()) == [] and reads == []  # an issue with work queued is not read
    with churn.edit_state() as st:
        st["queue"] = []
    monkeypatch.setattr(churn, "foreign_claim", lambda i: "nyx")
    assert churn.focus_refill(churn.load_state()) == [] and churn.load_state()["queue"] == []  # another host's claim


def test_focus_refill_also_queues_a_linked_prerequisites_checklist_line(churn, monkeypatch):
    # 2026-12-20: #11612 was linked as a prerequisite of #11193 and in_focus() let it launch, but focus_refill
    # never read it (it only scanned focus.issues), so no queue item for its checklist ever existed and both
    # live workers kept pulling #11193's own per-program grind instead. Prerequisites must be refilled too, and
    # read before the focus issue itself so a starved sweep doesn't keep losing to it.
    body = "- [x] first part\n- [ ] second part\n"
    issues = {6072: {"number": 6072, "state": "open", "title": "the focus issue", "body": body, "labels": []},
              9001: {"number": 9001, "state": "open", "title": "the class sweep", "body": body,
                     "labels": [{"name": "scope:sweep"}]}}
    reads = []
    monkeypatch.setattr(churn, "gh_json", lambda path: reads.append(path) or issues[int(path.rsplit("/", 1)[1])])
    monkeypatch.setattr(churn, "host_skips", lambda i: None)
    monkeypatch.setattr(churn, "foreign_claim", lambda i: None)
    f = {**_focus(churn, monkeypatch, issues=[6072]),
         "prereqs": [{"issue": 9001, "for": 6072, "reason": "r", "by": "owner", "t": churn.iso(churn.now())}]}
    put(churn, focus=f)
    out = churn.focus_refill(churn.load_state())
    q = churn.load_state()["queue"]
    assert [x["issue"] for x in q] == [9001, 6072]  # the prerequisite is read (and queued) ahead of the focus issue
    assert len(out) == 2 and all(line.startswith("focus refill") for line in out)


def _parked(churn, issue, source="followup #9000", task=None, days=0):
    return {"issue": issue, "task": task or f"#{issue} next slice after #9000", "source": source,
            "t": churn.iso(churn.now() - churn.dt.timedelta(days=days))}


def _filler_issues(churn, monkeypatch, issues):
    reads = []
    monkeypatch.setattr(churn, "gh_json", lambda path: reads.append(path) or issues[int(path.rsplit("/", 1)[1])])
    monkeypatch.setattr(churn, "host_skips", lambda i: None)
    monkeypatch.setattr(churn, "foreign_claim", lambda i: None)
    return reads


def test_an_open_filler_window_with_nothing_queued_fills_itself_from_the_parked_work(churn, monkeypatch):
    # 2026-11-10: 9 asks in two days for the tick to add filler items, none added, the owner paged, slots idle 3.5 h
    lab = [{"name": "scope:sweep"}]
    issues = {8010: {"number": 8010, "state": "open", "title": "rule overlaps", "labels": lab,
                     "body": "- [x] first\n- [ ] second part\n"},
              8097: {"number": 8097, "state": "open", "title": "no checklist", "labels": [{"name": "scope:core"}], "body": "x"},
              8210: {"number": 8210, "state": "closed", "title": "main was red", "labels": lab, "body": ""},
              8300: {"number": 8300, "state": "open", "title": "an epic", "labels": [*lab, {"name": "epic"}], "body": ""},
              8301: {"number": 8301, "state": "open", "title": "frontier", "labels": [{"name": "scope:frontier"}], "body": ""},
              8302: {"number": 8302, "state": "open", "title": "owner add, no checklist", "labels": lab, "body": "x"}}
    reads = _filler_issues(churn, monkeypatch, issues)
    monkeypatch.setattr(churn, "FILLER_REFILL_READS", 10)
    window = {"until": churn.iso(churn.now() + churn.dt.timedelta(hours=2)), "launched": 0, "max": 4, "reason": "ci"}
    parked = [_parked(churn, 7000, days=30), _parked(churn, 8302, source="queue add"), _parked(churn, 8301),
              _parked(churn, 8300), _parked(churn, 8210), _parked(churn, 8097), _parked(churn, 8010)]
    put(churn, focus={**_focus(churn, monkeypatch), "idle_passes": 3, "filler": window, "parked": parked},
        queue=[item(6271, after_prs=[1], after_merge=True)])
    out = churn.filler_refill(churn.load_state(), {})
    st = churn.load_state()
    filler = [x for x in st["queue"] if x.get("filler")]
    assert [x["issue"] for x in filler] == [8010, 8097] and all(not churn.in_focus(st, x) for x in filler)
    assert "[c:" in filler[0]["task"] and "second part" in filler[0]["task"]  # the next unticked checklist line
    assert "next slice after #9000" in filler[1]["task"] and "open no PR" in filler[1]["task"]  # the parked follow-up
    assert len(out) == 2 and all(x.startswith("filler refill: queued") for x in out)
    assert 8210 not in [p["issue"] for p in st["focus"]["parked"]]  # a closed issue leaves the parked list
    assert not any(p.endswith("/7000") for p in reads)  # parked a month ago: not read
    assert churn.focus_pick(st, {}, "calm", False)[1]["issue"] == 8010  # and the window can launch it
    reads.clear()
    assert churn.filler_refill(churn.load_state(), {}) == [] and reads == []  # the window is live now: nothing to add


@pytest.mark.parametrize("change", ["no window", "launchable filler queued", "paused", "queue full"])
def test_the_filler_refill_only_runs_for_an_open_window_that_can_launch_nothing(churn, monkeypatch, change):
    issues = {8010: {"number": 8010, "state": "open", "title": "t", "labels": [{"name": "scope:sweep"}],
                     "body": "- [ ] part\n"}}
    reads = _filler_issues(churn, monkeypatch, issues)
    window = {"until": churn.iso(churn.now() + churn.dt.timedelta(hours=2)), "launched": 0, "max": 4, "reason": "ci"}
    focus = {**_focus(churn, monkeypatch), "idle_passes": 3, "filler": window, "parked": [_parked(churn, 8010)]}
    state = {"focus": focus, "queue": []}
    if change == "no window":
        focus.pop("filler")
    elif change == "launchable filler queued":
        state["queue"] = [item(3799, filler=True)]
    elif change == "paused":
        state["workers_paused"] = "owner"
    else:  # FILLER_QUEUE_MAX filler items already queued, all waiting on a PR
        state["queue"] = [item(3790 + k, filler=True, after_prs=[1], after_merge=True) for k in range(churn.FILLER_QUEUE_MAX)]
    put(churn, **state)
    snap = {"1": {"state": "open", "head": "h", "branch": "b", "labels": [], "mergeable_state": "blocked"}}
    assert churn.filler_refill(churn.load_state(), snap) == [] and reads == []
    assert [x["issue"] for x in churn.load_state()["queue"]] == [x["issue"] for x in state["queue"]]


def test_queue_add_and_followups_park_off_focus_work_instead_of_queueing_it(churn, monkeypatch, capsys):
    monkeypatch.setattr(churn, "CLOSEOUT", False)
    put(churn, focus=_focus(churn, monkeypatch))
    a = argparse.Namespace(action="add", issue=3799, model="sonnet", task="next ledger slice", needs_owner=False,
                           backend=None, pr=None, after_pr=None, after_merge=False, allow_workflows=False, agy_step=None,
                           lane=None, repo=None, before_issue=None, front=True, index=None, note=None)
    churn.cmd_queue(a)
    st = churn.load_state()
    assert st["queue"] == [] and st["focus"]["parked"][0]["issue"] == 3799 and "parked" in capsys.readouterr().out
    note = churn.requeue_next_slice(st, {"pr": 6634, "kind": "merged", "issue": 3799}, "validate more shapes")
    assert note.startswith("off focus") and st["queue"] == [] and len(st["focus"]["parked"]) == 1  # one row per issue


def test_focus_set_warns_about_issues_that_cannot_launch_useful_work(churn, monkeypatch, capsys):
    """2026-11-03: 3 of 4 items of a new focus were census-only (non-burned programs) and stopped with no PR."""
    issues = {
        1: {"state": "open", "title": "det: EXEC SQL ROLLBACK in a CICS program (census: 1 non-burned program)",
            "body": "- [ ] model it", "labels": []},
        2: {"state": "closed", "title": "done already", "body": "", "labels": []},
        3: {"state": "open", "title": "an epic with every box ticked", "body": "- [x] all of it", "labels": []},
        4: {"state": "open", "title": "split the hot file", "body": "- [ ] slice 2 of 4", "labels": []},
        5: {"state": "open", "title": "someone else's", "body": "- [ ] x", "labels": [], "assignees": [{"login": "a"}]},
        6: {"state": "open", "title": "a fully ticked issue with a queued slice", "body": "", "labels": []},
    }
    def gh(path):
        n = int(path.rsplit("/", 1)[1])
        if n == 7:
            raise RuntimeError("HTTP 404")
        return {"number": n, **issues[n]}
    monkeypatch.setattr(churn, "host_skips", lambda i: None)
    warn = churn.real_focus_preflight({"queue": [item(6)]}, [1, 2, 3, 4, 5, 6, 7], gh=gh)
    assert [w.split(":")[0] for w in warn] == ["#1", "#2", "#3", "#5", "#7"]  # #4 has a line, #6 a queued item
    assert "census-only" in warn[0] and "closed" in warn[1] and "nothing to launch" in warn[2]
    assert "assigned to a" in warn[3] and "could not read" in warn[4]
    monkeypatch.setattr(churn, "focus_preflight", lambda st, ns, gh=None: [f"#{n}: closed" for n in ns if n == 2])
    ns = lambda action, *args: argparse.Namespace(action=action, args=list(args), skip=None)
    churn.cmd_focus(ns("set", "breadth", "2", "4"))
    out = capsys.readouterr().out
    assert "WARNING: 1 of 2" in out and "#2: closed" in out and churn.load_state()["focus"]["issues"] == [2, 4]
    churn.cmd_focus(ns("rm", "2"))
    assert "WARNING" not in capsys.readouterr().out  # removing an issue reads nothing
    churn.cmd_focus(ns("add", "4"))
    assert "preflight: all 1" in capsys.readouterr().out


def test_focus_set_keeps_a_numeric_first_argument_as_an_issue(churn, monkeypatch, capsys):
    """2026-11-12: `churn focus set 7993 7994 ..` named the focus "7993" and dropped that issue from it.
    The first argument is the NAME, but a bare number is never a name anyone means, so it is kept as an
    issue and the focus is auto-named instead of silently losing the issue the owner put first."""
    monkeypatch.setattr(churn, "focus_preflight", lambda st, ns, gh=None: [])
    ns = lambda action, *args: argparse.Namespace(action=action, args=list(args), skip=None)

    churn.cmd_focus(ns("set", "7993", "7994", "8002"))
    f = churn.load_state()["focus"]
    assert f["issues"] == [7993, 7994, 8002], "the numeric name must be kept as an issue"
    assert f["name"] == "issues-7993"
    out = capsys.readouterr().out
    assert "NOTE: the first argument" in out and "#7993" in out

    churn.cmd_focus(ns("set", "#7993", "7994"))          # the "#7993" spelling too
    assert churn.load_state()["focus"]["issues"] == [7993, 7994]
    assert "NOTE: the first argument" in capsys.readouterr().out

    churn.cmd_focus(ns("set", "breadth", "7994", "8002"))   # a real name still names the focus
    f = churn.load_state()["focus"]
    assert f["name"] == "breadth" and f["issues"] == [7994, 8002]
    assert "NOTE: the first argument" not in capsys.readouterr().out


def test_only_the_owner_edits_the_focus(churn, monkeypatch, capsys):
    ns = lambda action, *args, skip=None: argparse.Namespace(action=action, args=list(args), skip=skip)
    churn.cmd_focus(ns("set", "L1-L4", "6271", "5252"))
    churn.cmd_focus(ns("ladder", "6072", skip=["CRECUST", "BANKDATA"]))
    churn.cmd_focus(ns("add", "5042"))
    churn.cmd_focus(ns("rm", "5252"))
    f = churn.load_state()["focus"]
    assert f["name"] == "L1-L4" and f["issues"] == [5042, 6072, 6271] and f["ladder"] == {
        "anchor": 6072, "skip": ["BANKDATA", "CRECUST"]}
    monkeypatch.setenv("CHURN_RUN", "1")
    with pytest.raises(SystemExit, match="owner only"):
        churn.cmd_focus(ns("add", "3799"))
    monkeypatch.delenv("CHURN_RUN")
    churn.cmd_focus(ns("off"))
    assert not churn.focus_on(churn.load_state())


def test_a_wait_on_a_worker_ends_with_the_worker_and_focus_timers_are_capped(churn, monkeypatch):
    # 2026-10-27: ticks held ladder items 180 min "until worker X reports"; X ended in 20 and the slots sat empty
    f = _focus(churn, monkeypatch)
    _run(churn, "6072-20261027T1901Z", issue=6072, branch="churn/6072-x", task="[ladder:x] slice")
    put(churn, focus=f, queue=[item(6072, task="[ladder:y] slice"), item(6072, task="[ladder:z] slice")])
    churn.cmd_queue(argparse.Namespace(action="wait", index=0, run=None, minutes=180, worker=None,
                                       note="worker 6072-20261027T1901Z is on this estate; relaunch after its report"))
    q = churn.load_state()["queue"]
    assert q[0]["wait_worker"] == "6072-20261027T1901Z" and "wait_until" not in q[0]
    assert churn.waiting(q[0]) == "worker 6072-20261027T1901Z"
    meta = churn.RUNS / "6072-20261027T1901Z" / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "finished": churn.iso(churn.now())}))
    assert churn.waiting(q[0]) is None  # the run ended: released at once
    churn.cmd_queue(argparse.Namespace(action="wait", index=1, run=None, minutes=120, worker=None,
                                       note="last two workers hit blocks"))
    until = churn.parse_iso(churn.load_state()["queue"][1]["wait_until"])
    assert until - churn.now() <= churn.dt.timedelta(minutes=churn.FOCUS_WAIT_MAX_MIN)


def test_a_skipped_estate_gets_no_ladder_slice(churn, monkeypatch):
    f = _focus(churn, monkeypatch, ladder={"anchor": 6072, "skip": ["cics-crucible"]})
    st = {"queue": [], "running": [], "prs": [], "focus": f, "goal": {"measure": {"t": "2026-10-25T07:33Z", "below": {
        "zecs": [["ZECS001", "L2"]], "cics-crucible": [["CRUC001", "L1"]]}}}}
    assert [x["task"].split("]")[0] for x in churn.ladder_items(st, {})] == ["[ladder:zecs"]


def test_the_ladder_generator_slices_each_estate_of_the_focus_ladder(churn, monkeypatch):
    f = _focus(churn, monkeypatch, ladder={"anchor": 6072, "skip": ["CRECUST"]})
    st = {"queue": [item(5252, task="slice 3 of 3: lgapvs01/lgupvs01 fix")], "running": [], "prs": [], "focus": f,
          "goal": {"measure": {"t": "2026-10-25T07:33Z", "below": {
              "cics-genapp": [["lgapvs01", "L3"], ["lgtestp1", "L2"]],
              "cics-banking-sample-application-cbsa": [["CRECUST", "L3"], ["INQACC", "L2"]],
              "cics-crucible": [["CRUC001", "L1"]]}}}}
    out = churn.ladder_items(st, {})
    tags = sorted(x["task"].split("]")[0] + "]" for x in out)
    assert tags == ["[ladder:cics-banking-sample-application-cbsa]", "[ladder:cics-crucible]", "[ladder:cics-genapp]"]
    text = " ".join(x["task"] for x in out)
    assert "CRECUST" not in text and "lgapvs01" not in text and "INQACC (L2)" in text  # owner skip; #5252 has it
    st["queue"] += out
    assert churn.ladder_items(st, {}) == []  # queued: not again
    st["queue"] = st["queue"][:1]
    assert churn.ladder_items(st, {}) == []  # launched or merged: wait for a newer measure
    st["goal"]["measure"]["t"] = churn.iso(churn.now() + churn.dt.timedelta(minutes=1))
    assert len(churn.ladder_items(st, {})) == 3
    _run(churn, "6072-a", issue=6072, branch="churn/6072-a", task="[ladder:cics-crucible] ladder slice")
    st["queue"], st["goal"]["measure"]["t"] = st["queue"][:1], churn.iso(churn.now() + churn.dt.timedelta(minutes=2))
    assert len(churn.ladder_items(st, {"7000": pr(branch="churn/6072-a")})) == 2  # in an open PR
    st["focus"] = {**f, "issues": [6271]}
    assert churn.ladder_items(st, {}) == []  # the anchor left the focus


def test_starvation_asks_the_tick_first_and_pages_only_if_it_stays_unresolved(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, msg)) or True)
    put(churn, focus=_focus(churn, monkeypatch), max_workers=1, queue=[item(3799)])
    for _ in range(2):
        churn.focus_alerts(churn.load_state(), {}, [])
    st = churn.load_state()
    need = churn.focus_need(st, {})
    assert need and "TRIVIAL blocker" in need and "churn focus filler" in need and not pages  # the model first
    for _ in range(4):
        churn.focus_alerts(churn.load_state(), {}, [])
    assert [k for k, _ in pages] == ["focus-starved"]  # unresolved for STARVE_PAGE passes: now the owner


def test_an_experiment_arm_does_not_hide_starvation(churn, monkeypatch):
    monkeypatch.setattr(churn, "pid_alive", lambda pid: True)
    put(churn, focus=_focus(churn, monkeypatch), max_workers=3,
        running=[{"run_id": "3189-20261027T1837Z", "issue": 3189, "lane": "experiment", "pid": 1}])
    for _ in range(2):
        churn.focus_alerts(churn.load_state(), {}, [])
    assert churn.load_state()["focus"]["idle_passes"] == 2 and churn.focus_need(churn.load_state(), {})


def test_an_empty_filler_window_does_not_mute_starvation(churn, monkeypatch):
    f = _focus(churn, monkeypatch, filler={"until": churn.iso(churn.now() + churn.dt.timedelta(hours=4)), "launched": 0,
                                           "max": 4})
    put(churn, focus=f, max_workers=1, queue=[item(4125, needs_owner=True)])  # 2026-10-28: owner-parked items only
    for _ in range(2):
        churn.focus_alerts(churn.load_state(), {}, [])
    assert churn.load_state()["focus"]["idle_passes"] == 2 and churn.focus_need(churn.load_state(), {})


def test_a_free_slot_beside_live_focus_workers_still_starves(churn, monkeypatch):
    """2026-10-28: nyx ran 2 of 3 workers on focus issues for hours while focus issue #6278 had nothing queued."""
    put(churn, focus=_focus(churn, monkeypatch), max_workers=3, queue=[],
        running=[{"run_id": f"6072-{n}", "pid": n, "issue": 6072} for n in (1, 2)])
    for _ in range(churn.STARVE_PASSES):
        churn.focus_alerts(churn.load_state(), {}, [])
    assert "no queued next step" in churn.focus_need(churn.load_state(), {})
    with churn.edit_state() as st:
        st["focus"]["idle_passes"] = 0
        st["running"].append({"run_id": "6271-3", "pid": 3, "issue": 6271})
    churn.focus_alerts(churn.load_state(), {}, [])
    assert churn.load_state()["focus"]["idle_passes"] == 0  # every slot busy: not starving


def test_focus_work_held_by_ci_or_the_box_is_not_starvation(churn, monkeypatch):
    put(churn, focus=_focus(churn, monkeypatch), max_workers=1, queue=[item(6072, task="[ladder:zecs] slice")])
    for _ in range(3):
        churn.focus_alerts(churn.load_state(), {}, [])
    assert churn.load_state()["focus"]["idle_passes"] == 0 and churn.focus_need(churn.load_state(), {}) is None


def _filler_ns(**kw):
    return argparse.Namespace(**{"action": "filler", "args": [], "skip": None, "hours": 4, "reason": "ladder waits on "
                                 "the owner's X6 ruling", "max": None, **kw})


def test_the_tick_opens_filler_only_while_the_focus_starves(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)
    put(churn, focus=_focus(churn, monkeypatch))
    monkeypatch.setenv("CHURN_RUN", "1")
    with pytest.raises(SystemExit, match="only while the gate reports the focus starved"):
        churn.cmd_focus(_filler_ns())
    with churn.edit_state() as st:
        st["focus"]["idle_passes"] = churn.STARVE_PASSES
    churn.cmd_focus(_filler_ns(hours=99))
    w = churn.load_state()["focus"]["filler"]
    assert w["by"] == "tick" and w["max"] == churn.FILLER_MAX and pages == ["focus-filler"]  # the owner hears why
    assert churn.parse_iso(w["until"]) <= churn.now() + churn.dt.timedelta(hours=churn.FILLER_HOURS_MAX, minutes=1)
    assert churn.filler_open(churn.load_state()) and churn.focus_need(churn.load_state(), {}) is None
    with churn.edit_state() as st:
        st["focus"]["idle_passes"] = churn.STARVE_PASSES  # the window opened, nothing launched: starving again
    assert churn.focus_need(churn.load_state(), {})  # an empty window does not answer it
    with churn.edit_state() as st:
        st["queue"] = [item(3799)]
    assert churn.focus_need(churn.load_state(), {}) is None  # a window with work to launch: starvation answered
    monkeypatch.delenv("CHURN_RUN")
    churn.cmd_focus(_filler_ns(args=["off"]))
    assert not churn.filler_open(churn.load_state())


def _prereq_ns(args, reason="the ZECS002 slice needs #4125's resolver"):
    return argparse.Namespace(action="prereq", args=args, skip=None, hours=None, reason=reason, max=None)


def test_a_focus_issue_may_link_an_already_logged_open_prerequisite_as_focus_work(churn, monkeypatch):
    pages, opened = [], {4125: True, 4254: True, 3799: True, 5859: False}
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)
    monkeypatch.setattr(churn, "issue_open", lambda n: opened.get(n))
    put(churn, focus=_focus(churn, monkeypatch))
    monkeypatch.setenv("CHURN_RUN", "1")  # the tick may link one
    assert not churn.in_focus(churn.load_state(), item(4125))
    churn.cmd_focus(_prereq_ns(["6072", "4125"]))
    st = churn.load_state()
    assert churn.in_focus(st, item(4125)) and churn.focus_prereqs(st)[0]["by"] == "tick"
    assert pages == ["focus-prereq-4125"]  # the owner hears of every link
    with pytest.raises(SystemExit, match="not a focus issue"):
        churn.cmd_focus(_prereq_ns(["4125", "4254"]))  # one level only
    with pytest.raises(SystemExit, match="not an open issue"):
        churn.cmd_focus(_prereq_ns(["6072", "5859"]))  # closed
    with pytest.raises(SystemExit, match="not an open issue"):
        churn.cmd_focus(_prereq_ns(["6072", "9999"]))  # never logged
    with pytest.raises(SystemExit, match="--reason"):
        churn.cmd_focus(_prereq_ns(["6072", "4254"], reason=None))
    churn.cmd_focus(_prereq_ns(["6072", "4254"]))
    churn.cmd_focus(_prereq_ns(["6271", "3799"]))
    opened[5133] = True
    with pytest.raises(SystemExit, match="prerequisites are live"):
        churn.cmd_focus(_prereq_ns(["6072", "5133"]))
    churn.cmd_focus(_prereq_ns(["rm", "4254"]))
    assert not churn.in_focus(churn.load_state(), item(4254))


def test_a_prerequisite_ends_when_it_closes_or_its_focus_issue_leaves(churn, monkeypatch):
    opened = {4125: True, 3799: True}
    monkeypatch.setattr(churn, "issue_open", lambda n: opened.get(n))
    put(churn, focus=_focus(churn, monkeypatch))
    churn.cmd_focus(_prereq_ns(["6072", "4125"]))
    churn.cmd_focus(_prereq_ns(["6271", "3799"]))
    opened[4125] = False
    assert churn.prune_prereqs(churn.load_state()) == ["#4125 (closed)"]
    with churn.edit_state() as st:
        st["focus"]["issues"] = [6072]  # the owner took #6271 out of the focus
    assert not churn.in_focus(churn.load_state(), item(3799))
    assert churn.prune_prereqs(churn.load_state()) == ["#3799 (focus #6271 left the focus)"]
    assert churn.load_state()["focus"]["prereqs"] == []


def test_filler_launches_only_when_no_focus_item_can_and_never_reorders_the_focus(churn, monkeypatch):
    f = _focus(churn, monkeypatch, filler={"until": churn.iso(churn.now() + churn.dt.timedelta(hours=2)), "launched": 0,
                                           "max": 2})
    st = {"focus": f, "running": [], "queue": [item(3799), item(6072, task="[ladder:zecs] slice", wait_until="x")]}
    st["queue"][1]["wait_until"] = churn.iso(churn.now() + churn.dt.timedelta(hours=1))  # the focus item waits
    assert churn.pick_item(st, {}, "calm")[1]["issue"] == 3799  # filler takes the gap
    st["queue"][1].pop("wait_until")
    assert churn.pick_item(st, {}, "calm")[1]["issue"] == 6072  # focus work ready again: focus first
    st["focus"]["filler"]["launched"] = 2
    st["queue"] = st["queue"][:1]
    assert churn.pick_item(st, {}, "calm") == (None, None)  # the window's launches are used up


def test_a_filler_launch_is_a_capped_sonnet_slice_that_says_no_follow_ups(churn, monkeypatch, tmp_path):
    monkeypatch.setattr(churn, "make_worktree", lambda i, s: (tmp_path, "churn/3799-x"))
    monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    f = _focus(churn, monkeypatch, filler={"until": churn.iso(churn.now() + churn.dt.timedelta(hours=2)), "launched": 0,
                                           "max": 2})
    put(churn, focus=f, max_workers=1)
    ns = argparse.Namespace(resume_run=None, issue=3799, model="opus", task="graph ledger", brief="b", brief_file=None,
                            worktree=None, repo=None, force=False, lane=None, plan=False, check_of=None)
    assert churn.cmd_worker(ns) == 0
    rid = next(d.name for d in churn.RUNS.glob("3799-*"))
    meta = json.loads((churn.RUNS / rid / "meta.json").read_text())
    assert meta["filler"] and meta["model"] == "sonnet" and meta["budget_usd"] == churn.FILLER_BUDGET_USD
    assert "churn will not queue a next slice" in (churn.RUNS / rid / "prompt.md").read_text()
    st = churn.load_state()
    assert st["focus"]["filler"]["launched"] == 1 and st["running"][0]["filler"]
    assert churn.filler_branch("churn/3799-x")  # its PR's fixes may run after the window closes
    assert churn.in_focus(st, {"issue": 3799, "filler_pr": True}) and not churn.in_focus(st, {"issue": 3799})


def test_filler_queue_adds_need_an_open_window_and_stay_capped(churn, monkeypatch, capsys):
    f = _focus(churn, monkeypatch)
    put(churn, focus=f)
    a = lambda **kw: argparse.Namespace(**{"action": "add", "issue": 5003, "model": "sonnet", "task": "LE dates slice",
                                           "needs_owner": False, "backend": None, "pr": None, "after_pr": None,
                                           "after_merge": False, "allow_workflows": False, "agy_step": None, "lane": None,
                                           "repo": None, "before_issue": None, "front": False, "index": None,
                                           "note": None, "filler": True, **kw})
    churn.cmd_queue(a())
    assert churn.load_state()["queue"] == [] and "no filler window open" in capsys.readouterr().out
    with churn.edit_state() as st:
        st["focus"]["filler"] = {"until": churn.iso(churn.now() + churn.dt.timedelta(hours=2)), "launched": 0, "max": 4}
    for n in range(churn.FILLER_QUEUE_MAX + 1):
        churn.cmd_queue(a(issue=5003 + n))
    q = churn.load_state()["queue"]
    assert len(q) == churn.FILLER_QUEUE_MAX and all(x["filler"] for x in q)


def test_the_launch_mix_tells_filler_from_leaks(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append((key, msg)) or True)
    put(churn, focus=_focus(churn, monkeypatch), max_workers=1)
    started = churn.iso(churn.now() - churn.dt.timedelta(hours=1))
    for k, (issue, fill) in enumerate([(6072, False), (5003, True), (5004, True), (5005, True), (3799, False)]):
        _run(churn, f"{issue}-{k}", issue=issue, started=started, **({"filler": True} if fill else {}))
    assert churn.focus_share(churn.load_state()) == {"focus": 1, "filler": 3, "leak": 1, "total": 5}
    churn.focus_alerts(churn.load_state(), {}, ["#6072"])
    keys = [k for k, _ in pages]
    assert "focus-drift" in keys and "focus-filler-share" in keys
    assert any("1 of 5 launches" in m for k, m in pages if k == "focus-drift")
    _run(churn, "3798-9", issue=3798, started=started, task="experiment E1 run x", branch="exp/E1-x")
    assert churn.focus_share(churn.load_state()) == {"focus": 2, "filler": 3, "leak": 1, "total": 6}  # exempt lane
    put(churn)  # no focus at all: page that, launch nothing
    churn.focus_alerts(churn.load_state(), {}, [])
    assert pages[-1][0] == "focus-none"


def test_a_red_main_prs_fix_items_run_under_the_focus(churn, monkeypatch):
    st = {"focus": _focus(churn, monkeypatch)}
    _run(churn, "6782-1", issue=6782, task="Main is red: main is red: Det Sweep (#6782). Read", branch="churn/6782-1")
    _run(churn, "3799-1", issue=3799, task="graph ledger", branch="churn/3799-1")
    assert churn.main_red_branch("churn/6782-1") and not churn.main_red_branch("churn/3799-1")
    assert churn.in_focus(st, {"issue": 6782, "pr": 6785, "main_red_pr": True})
    assert not churn.in_focus(st, {"issue": 6782, "pr": 6785})
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(churn, "crucible_repo_of", lambda i: None)
    put(churn, focus=st["focus"], max_workers=1)
    ns = argparse.Namespace(resume_run=None, issue=6782, model="sonnet", task="Fix PR #6785 (churn/6782-1): red",
                            brief="b", brief_file=None, worktree=str(churn.RUNS), branch="churn/6782-1", repo=None,
                            force=False, lane=None, plan=False, check_of=None)
    assert churn.cmd_worker(ns) == 0  # the launch check agrees with the queue: not refused as off the focus


# ---------------------------------------------------------------- PR quality by size and fix causes (2026-10-26)
def test_gzipped_goldens_are_regenerated_not_hand_written(churn):
    """2026-10-27: a DOOM-rosetta re-bless (6 port goldens, .json.gz) was sent back four times over the 5-file rule."""
    files = [f"tests/golden_doom_rosetta/{p}.json.gz" for p in ("doomsday", "gzdoom", "odamex", "eternity", "srb2", "doom3-bfg")]
    assert churn.hand_written(files + ["gitgalaxy/core/calls_out.py", "data/raw.gz"]) == ["gitgalaxy/core/calls_out.py", "data/raw.gz"]


def test_size_buckets_split_5_6_7_8_9_and_10_plus(churn):
    assert [churn.size_bucket(n) for n in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 40)] == [
        "1-2", "1-2", "1-2", "3-4", "3-4", "5", "6", "7", "8", "9", "10+", "10+"]


def test_quality_counts_merged_prs_by_size_first_pass_and_the_days_fix_causes(churn, tmp_path):
    runs = tmp_path / "runs"

    def meta(rid, start, pr, report="## Worker's final report\nmain was red", **kw):
        (runs / rid).mkdir(parents=True)
        (runs / rid / "meta.json").write_text(json.dumps({"run_id": rid, "started": start, "pr": pr, "task": "t", **kw}))
        (runs / rid / "report.md").write_text(report)

    meta("a1", "2026-10-15T01:00Z", 1)                                    # PR 1: first pass
    meta("b1", "2026-10-15T01:00Z", 2)                                    # PR 2: one review send-back
    meta("b2", "2026-10-15T03:00Z", 2, resume_of="b1")
    meta("c1", "2026-10-15T01:00Z", 3)                                    # PR 3: precheck retry only
    meta("c2", "2026-10-15T02:00Z", 3, resume_of="c1", precheck_of="c1")
    meta("d1", "2026-10-14T01:00Z", 4)                                    # PR 4: a PR fix the day before
    meta("d2", "2026-10-14T05:00Z", 4, task="Fix PR #4: conflicts with main")
    (runs / "d2" / "cause.json").write_text(json.dumps({"cause": "conflict"}))
    meta("e1", "2026-10-15T01:00Z", 5)                                    # PRs 5-7: 8, 9 and 12 files, first pass
    meta("f1", "2026-10-15T01:00Z", 6)
    meta("g1", "2026-10-15T01:00Z", 7)
    files = {1: ["a.py", "tests/golden_master_audit/x.json"], 2: ["a.py", "b.py", "c.py", "d.py", "e.py"],
             3: ["a.py"], 4: [f"m{i}.py" for i in range(7)], 5: [f"n{i}.py" for i in range(8)],
             6: [f"o{i}.py" for i in range(9)], 7: [f"p{i}.py" for i in range(12)]}
    asked = []
    out = churn.quality(churn.dt.date(2026, 10, 15), [{"number": n} for n in (1, 2, 3, 4, 5, 6, 7)], runs_dir=runs,
                        files=files.get, classify=lambda items: asked.extend(items) or {"b2": "env"})
    assert out["first_pass"] == {"merged": 7, "first_pass": 5}  # PR 3's precheck retry is not a fix run: first pass
    q = out["quality"]
    assert q["by_size"]["1-2"] == {"merged": 2, "fixed": 0}  # the golden file does not count; a precheck retry is not a fix
    assert q["by_size"]["5"] == {"merged": 1, "fixed": 1} and q["by_size"]["7"] == {"merged": 1, "fixed": 1}  # PR 4: 7 files
    assert q["by_size"]["6"] == {"merged": 0, "fixed": 0} and "6+" not in q["by_size"]  # 6, 7, 8, 9, 10+ apart
    assert q["by_size"]["8"] == q["by_size"]["9"] == q["by_size"]["10+"] == {"merged": 1, "fixed": 0}  # PRs 5, 6, 7
    assert "8+" not in q["by_size"]  # 2026-12-09: the 8+ lump is split
    assert q["causes"] == {"env": 1} and q["fix_runs"] == 1  # d2 started the day before
    assert [i["id"] for i in asked] == ["b2"] and "main was red" in asked[0]["report"]
    assert json.loads((runs / "b2" / "cause.json").read_text())["cause"] == "env"  # cached: never asked twice
    again = churn.quality(churn.dt.date(2026, 10, 15), [], runs_dir=runs, files=files.get,
                          classify=lambda items: pytest.fail("asked again"))
    assert again["quality"]["causes"] == {"env": 1}


def test_quality_of_two_hosts_adds_up(churn):
    a = {"quality": {"by_size": {"5": {"merged": 2, "fixed": 1}}, "causes": {"env": 1}, "fix_runs": 1},
         "first_pass": {"merged": 2, "first_pass": 1}, "churn_merged": 2}
    b = {"quality": {"by_size": {"5": {"merged": 1, "fixed": 1}}, "causes": {"env": 2, "stale": 1}, "fix_runs": 3},
         "first_pass": {"merged": 1, "first_pass": 0}, "churn_merged": 1}
    day = churn.combine_factory_days({"h1": {"d": a}, "h2": {"d": b}})["d"]
    assert day["quality"]["by_size"]["5"] == {"merged": 3, "fixed": 2}
    assert day["quality"]["causes"] == {"env": 3, "stale": 1} and day["first_pass"] == {"merged": 3, "first_pass": 1}


def test_classify_causes_drops_unknown_labels_and_survives_a_bad_reply(churn, monkeypatch):
    replies = iter(['{"result": "here: {\\"a\\": \\"env\\", \\"b\\": \\"cosmic rays\\"}"}', "not json"])
    monkeypatch.setattr(churn, "CAUSE_BATCH", 2)
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, next(replies), ""))
    items = [{"id": x, "sendback": "", "report": ""} for x in ("a", "b", "c")]
    assert churn.classify_causes(items) == {"a": "env"}


def test_factory_backfill_paces_days_and_retries_a_rate_limit_once(churn, monkeypatch, capsys):
    calls, sleeps = [], []
    monkeypatch.setattr(churn, "load_state", lambda: {})
    monkeypatch.setattr(churn.time, "sleep", sleeps.append)
    monkeypatch.setattr(churn, "record_factory", lambda c, push=False: calls.append(("rec", c["day"], push)))
    monkeypatch.setattr(churn, "scorecard_md", lambda c: "")
    seen = []

    def card(day, state):
        seen.append(day)
        if len(seen) == 2:
            raise RuntimeError("gh api search/issues: API rate limit exceeded")
        return {"day": str(day)}

    monkeypatch.setattr(churn, "scorecard", card)
    assert churn.cmd_factory(argparse.Namespace(days=2, today=False, push=True)) == 0
    assert sleeps == [churn.FACTORY_PACE_S, churn.FACTORY_RETRY_S]
    assert [c[2] for c in calls] == [False, True] and len(seen) == 3


def test_a_split_estate_is_measured_and_sliced_by_family(churn, monkeypatch):
    prog = "cases/{}/ca-x/src/{}.cbl"
    reps = [{"file": "r/cics-crucible/report.json", "programs": [
        {"program": prog.format("ghost-tasks", "CAA"), "level": "L1"},
        {"program": prog.format("ghost-tasks", "CAB"), "level": "L1"},
        {"program": prog.format("hex-attributes", "CAC"), "level": "L2"}]},
        {"file": "r/zecs/report.json", "programs": [{"program": "ZECS001.cbl", "level": "L2"}]}]
    m = churn.goal_measure(reps, [])
    assert m["below"] == {"cics-crucible/ghost-tasks": [["CAA", "L1"], ["CAB", "L1"]],
                          "cics-crucible/hex-attributes": [["CAC", "L2"]], "zecs": [["ZECS001", "L2"]]}
    monkeypatch.setattr(churn, "RUNS", churn.Path("/nonexistent"))
    st = {"focus": {"name": "f", "issues": [6072], "ladder": {"anchor": 6072, "skip": []}},
          "goal": {"measure": m}, "queue": [{"task": "[ladder:cics-crucible/ghost-tasks] mine"}], "running": []}
    monkeypatch.setattr(churn, "goal_cfg", lambda s: {"measure": m})
    out = churn.ladder_items(st, {})
    assert sorted(x["task"].split("]")[0] for x in out) == ["[ladder:cics-crucible/hex-attributes", "[ladder:zecs"]
    fam = next(x for x in out if "hex-attributes" in x["task"])
    assert "ONE PR for the family" in fam["task"]
    assert "ONE PR for the estate" in next(x for x in out if "ladder:zecs" in x["task"])["task"]
    st["focus"]["ladder"]["skip"] = ["cics-crucible"]  # a skip names the estate: every family goes
    st["focus"]["ladder_queued"] = {}
    assert [x["task"].split("]")[0] for x in churn.ladder_items(st, {})] == ["[ladder:zecs"]


def test_a_program_outside_a_family_stays_on_its_estate(churn):
    assert churn.ladder_group("cics-crucible", "CAA.cbl") == "cics-crucible"
    assert churn.ladder_group("zecs", "cases/a/b.cbl") == "zecs"


def test_a_named_source_defect_is_settled_not_untracked(churn):
    reps = [{"file": "r/carddemo/report.json", "programs": [
        {"program": "app/cbl/CBEXPORT.cbl", "level": "L0", "translation": {"hole_count": 7},
         "ladder_exclusion": {"kind": "source_defect", "issue": "#5866", "reason": "RECORD KEY"}},
        {"program": "app/cbl/EPS.cbl", "level": "L0", "translation": {"hole_count": 2},
         "ladder_exclusion": {"kind": "owner_held", "issue": "#5106", "reason": "held"}},
        {"program": "app/cbl/OTHER.cbl", "level": "L0", "translation": {"hole_count": 1}}]}]
    m = churn.goal_measure(reps, [])
    assert m["levels"] == {"L0": 3}  # the denominator keeps every program
    assert [u["program"] for u in m["untranslated"]] == ["app/cbl/EPS.cbl", "app/cbl/OTHER.cbl"]
    assert m["untracked"] == ["app/cbl/EPS.cbl", "app/cbl/OTHER.cbl"]  # only a source defect is settled
    assert m["source_defects"][0]["program"] == "app/cbl/CBEXPORT.cbl"
    assert churn.goal_summary(m).endswith("; 1 named source defects")


def test_the_cause_prompt_says_a_cancelled_run_is_no_failure(churn):
    """2026-10-29..31: 22 runs that found only cancelled checks were labelled env, and drew a false rise on the quality chart."""
    assert "cancelled or superseded runs are no failure: other, not env" in churn.CAUSE_PROMPT


# ---------------------------------------------------------------- credit ticks (owner 2026-11-02)
class _FellThrough(Exception):
    pass


def _paused(churn, ticks=True, usd=100, **credit_kw):
    put(churn, paused_until=_later(churn, hours=12),
        credit={"grants": [{"t": "2026-10-01T00:00Z", "usd": usd}], **({"ticks": True} if ticks else {}), **credit_kw})


def _gate_mocks(churn, monkeypatch):
    """The paused branch's own calls, stubbed; the full gate path is detected by its first PR snapshot."""
    monkeypatch.setattr(churn, "refresh_tools", lambda: None)
    monkeypatch.setattr(churn, "box", lambda: {"verdict": "GREEN", "free_slots": 1, "reasons": []})
    lanes = []
    monkeypatch.setattr(churn, "credit_lane", lambda b, s, p, d=False: lanes.append(p) or [])
    monkeypatch.setattr(churn, "pr_snapshot", lambda *a, **k: (_ for _ in ()).throw(_FellThrough()))
    return lanes


TICK_NS = argparse.Namespace(dry_run=False, force=False, reason=[])


def test_a_plan_pause_with_credit_ticks_off_returns_early_as_before(credit, monkeypatch):
    churn, _, _ = credit
    _paused(churn, ticks=False)
    lanes = _gate_mocks(churn, monkeypatch)
    assert churn.cmd_tick(TICK_NS) == 0 and lanes == [True]  # the credit worker lane still runs; no review, no snapshot
    assert "credit ticks: off" in churn.credit_ticks_line(churn.load_state())


def test_a_plan_pause_with_credit_ticks_on_and_funded_runs_the_whole_gate(credit, monkeypatch):
    churn, _, _ = credit
    _paused(churn)
    _gate_mocks(churn, monkeypatch)
    with pytest.raises(_FellThrough):
        churn.cmd_tick(TICK_NS)
    assert "ON CREDIT NOW" in churn.credit_ticks_line(churn.load_state())


@pytest.mark.parametrize("why,kw", [("below one tick cap", {"usd": 4.5}),  # $3.50 above the $1 floor < the $4 opus cap
                                    ("no API key", {"nokey": True}),
                                    ("rate limit", {"paused_until": "2099-01-01T00:00Z"}),
                                    ("credit ticks in the last hour", {"ticks_per_hour": 1}),
                                    ("in 24 h", {"tick_day_usd": 3.0})])
def test_credit_ticks_fall_back_to_the_early_return_when_they_cannot_run(credit, monkeypatch, why, kw):
    churn, key, _ = credit
    if kw.pop("nokey", False):
        key.unlink()
    _paused(churn, usd=kw.pop("usd", 100), log=[{"t": churn.iso(churn.now()), "kind": "tick", "cost_usd": 1.0}], **kw)
    _gate_mocks(churn, monkeypatch)
    assert churn.cmd_tick(TICK_NS) == 0  # no _FellThrough: today's early return
    assert why in churn.credit_ticks_ready(churn.load_state())[1]


def _fake_claude(churn, monkeypatch, out):
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw["env"]))
        kw["stdout"].write(json.dumps(out))
    monkeypatch.setattr(churn.subprocess, "run", fake_run)
    return calls


def test_a_credit_tick_bills_the_key_with_its_cap_and_books_the_credit_ledger(credit, monkeypatch):
    churn, _, _ = credit
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stray")
    _paused(churn)
    calls = _fake_claude(churn, monkeypatch, {"result": "reviewed #7", "total_cost_usd": 0.9})
    box = {"verdict": "GREEN", "free_slots": 1, "reasons": []}
    churn.run_model_tick(["review: run A"], "sonnet", churn.load_state(), box, {}, on_credit=True)
    [(cmd, env)] = calls
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-test" and cmd[cmd.index("--max-budget-usd") + 1] == "1.5"
    st = churn.load_state()
    assert st["usage"]["log"] == []  # never plan spend
    [e] = st["credit"]["log"]
    assert e["kind"] == "tick" and e["cost_usd"] == 0.9 and e["model"] == "orchestrator-sonnet"
    assert churn.credit_balance(st)["balance"] == 99.1
    assert "ON API CREDIT" in churn.TICK_STATUS.read_text() and "$100.00" in churn.TICK_STATUS.read_text()
    churn.run_model_tick(["review: B"], "opus", churn.load_state(), box, {}, on_credit=True)
    assert calls[1][0][calls[1][0].index("--max-budget-usd") + 1] == "4.0"


def test_a_credit_tick_rate_limit_holds_the_credit_lane_not_the_plan(credit, monkeypatch):
    churn, _, _ = credit
    _paused(churn)
    before = churn.load_state()["paused_until"]
    _fake_claude(churn, monkeypatch, {"is_error": True, "api_error_status": 429, "result": "rate_limit_error"})
    churn.run_model_tick(["review"], "sonnet", churn.load_state(), {}, {}, on_credit=True)
    st = churn.load_state()
    assert st["credit"]["paused_until"] and st["paused_until"] == before


def test_a_plan_tick_drops_any_api_key_and_books_plan_usage(credit, monkeypatch):
    churn, _, _ = credit
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stray")
    put(churn, credit={"grants": [{"t": "2026-10-01T00:00Z", "usd": 100}], "ticks": True})  # on, but no pause
    calls = _fake_claude(churn, monkeypatch, {"result": "ok", "total_cost_usd": 2.0})
    churn.run_model_tick(["review"], "sonnet", churn.load_state(), {}, {})
    [(cmd, env)] = calls
    assert "ANTHROPIC_API_KEY" not in env and cmd[cmd.index("--max-budget-usd") + 1] == "6"
    st = churn.load_state()
    assert st["usage"]["log"][0]["cost_usd"] == 2.0 and not st["credit"].get("log")
    assert "ON API CREDIT" not in churn.TICK_STATUS.read_text()


def _worker_ns(tmp_path, **kw):
    return argparse.Namespace(**{"resume_run": None, "issue": 5, "model": "sonnet", "task": "t", "brief": "b",
                                 "brief_file": None, "worktree": str(tmp_path), "branch": "churn/5-x", "repo": None,
                                 "force": False, "lane": None, "plan": False, "check_of": None, **kw})


def test_launches_and_send_backs_in_a_credit_pause_go_on_the_credit_lane(credit, monkeypatch, tmp_path):
    churn, _, _ = credit
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: -1)  # pid_alive(-1) is False: not a live credit run
    _paused(churn)
    assert churn.cmd_worker(_worker_ns(tmp_path)) == 0
    [r] = churn.load_state()["running"]
    meta = churn._run_meta(r["run_id"])
    assert r["lane"] == "credit" and meta["lane"] == "credit" and meta["budget_usd"] == 15.0
    with churn.edit_state() as st:
        st["running"] = []
    prev = churn.RUNS / "5-prev"
    prev.mkdir()
    (prev / "meta.json").write_text(json.dumps({"run_id": "5-prev", "issue": 5, "model": "opus", "task": "t",
                                                "worktree": str(tmp_path), "branch": "churn/5-x", "session_id": "s1",
                                                "status": "done"}))
    with churn.edit_state() as st:
        st["credit"]["grants"][0]["usd"] = 12  # the cap follows the balance: $12 - $1 floor
    for d in churn.RUNS.glob("5-2*"):  # the first launch's run dir: a send-back in the same minute takes the same id
        shutil.rmtree(d)
    assert churn.cmd_worker(argparse.Namespace(resume_run="5-prev", message="fix x", force=False, plan=False)) == 0
    [r] = churn.load_state()["running"]
    meta = churn._run_meta(r["run_id"])
    assert r["lane"] == "credit" and meta["lane"] == "credit" and meta["budget_usd"] == 11.0 and meta["resume_of"] == "5-prev"


def test_a_credit_pause_refuses_a_launch_the_lane_cannot_take_even_forced(credit, monkeypatch, tmp_path):
    churn, _, _ = credit
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    _paused(churn, max_running=0)
    with pytest.raises(SystemExit, match="plan is paused"):
        churn.cmd_worker(_worker_ns(tmp_path, force=True))
    assert churn.load_state()["running"] == []


def test_with_credit_ticks_off_a_paused_launch_is_unchanged(credit, monkeypatch, tmp_path):
    churn, _, _ = credit
    monkeypatch.setattr(churn, "spawn_detached", lambda *a, **k: 4242)
    _paused(churn, ticks=False)
    assert churn.cmd_worker(_worker_ns(tmp_path)) == 0
    [r] = churn.load_state()["running"]
    assert "lane" not in r and "lane" not in churn._run_meta(r["run_id"]) and "budget_usd" not in churn._run_meta(r["run_id"])


def test_credit_cli_ticks_switch_and_knobs(credit, capsys):
    churn, _, _ = credit
    ns = lambda action, value=None, value2=None: argparse.Namespace(action=action, value=value, value2=value2,
                                                                     expires=None, note=None)
    churn.cmd_credit(ns("ticks", "on"))
    churn.cmd_credit(ns("set", "tick_cap_opus", "3"))
    c = churn.credit_cfg(churn.load_state())
    assert c["ticks"] is True and c["tick_cap_opus"] == 3.0
    assert "credit ticks: on" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        churn.cmd_credit(ns("set", "key_file", "/tmp/x"))
    churn.cmd_credit(ns("ticks", "off"))
    assert churn.credit_cfg(churn.load_state())["ticks"] is False


# --- 2026-11-01 nyx idle day: an empty filler window, a stall that never re-armed, a hollow focus, an open-ended stop --

def test_an_open_filler_window_with_only_a_waiting_item_tells_the_tick_to_add_work(churn, monkeypatch):
    later = churn.iso(churn.now() + churn.dt.timedelta(hours=5))
    f = _focus(churn, monkeypatch, filler={"until": churn.iso(churn.now() + churn.dt.timedelta(hours=4)),
                                           "launched": 0, "max": 4}, idle_passes=churn.STARVE_PASSES)
    put(churn, focus=f, max_workers=1, queue=[item(5649, wait_until=later, wait_set=churn.iso(churn.now()))])
    need = churn.focus_need(churn.load_state(), {})
    assert need.startswith("FILLER WINDOW IS OPEN") and "#5649 waits until" in need and "not an answer" in need


def test_a_stalled_need_is_asked_again_after_the_rearm_time(churn, monkeypatch):
    st = {}
    for _ in range(churn.STALL_AFTER):
        churn.bump_attempts(st, churn.count_attempts(st, ["focus starved"])[0])
    assert churn.count_attempts(st, ["focus starved"]) == ([], ["focus starved"])
    assert churn.count_attempts(st, ["focus starved"]) == ([], [])  # still stalled, reported once
    st["stalled_at"]["focus starved"] = churn.iso(churn.now() - churn.dt.timedelta(hours=churn.STALL_REARM_H + 0.1))
    assert churn.count_attempts(st, ["focus starved"]) == (["focus starved"], [])
    assert st["attempts"]["focus starved"] == 0 and st["stalled"] == [] and "focus starved" not in st["stalled_at"]


def test_the_refill_drops_closed_focus_issues_and_pages_when_the_focus_runs_thin(churn, monkeypatch):
    pages = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: pages.append(key) or True)
    issues = {n: {"number": n, "state": "closed", "title": "done", "body": "", "labels": []} for n in (5229, 7179)}
    issues[6271] = {"number": 6271, "state": "open", "title": "open", "body": "- [x] a\n", "labels": []}
    monkeypatch.setattr(churn, "gh_json", lambda path: issues[int(path.rsplit("/", 1)[1])])
    monkeypatch.setattr(churn, "host_skips", lambda i: None)
    monkeypatch.setattr(churn, "foreign_claim", lambda i: None)
    put(churn, focus=_focus(churn, monkeypatch, issues=[5229, 6271, 7179]))
    out = churn.focus_refill(churn.load_state())
    assert churn.load_state()["focus"]["issues"] == [6271] and "dropped closed #5229, #7179" in out[-1]
    assert pages == ["focus-thin"]


def test_a_stop_with_an_expiry_lifts_itself_and_an_open_ended_one_reminds(churn, monkeypatch):
    import os
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: sent.append(key) or True)
    churn.cmd_stop(argparse.Namespace(hours=2, indefinite=False, reason="owner experiment"))
    assert churn.is_stopped() and churn.stop_info()["reason"] == "owner experiment"
    d = json.loads(churn.STOP.read_text())
    d["until"] = churn.iso(churn.now() - churn.dt.timedelta(minutes=1))
    churn.STOP.write_text(json.dumps(d))
    assert not churn.is_stopped() and not churn.STOP.exists() and sent[-1].startswith("stop-expired")
    churn.STOP.write_text("Paused by the owner: keep churn paused during an experiment.\n")  # the 11-01 kind
    assert churn.is_stopped() and churn.stop_reminder() is None  # fresh
    old = churn.time.time() - (churn.STOP_REMIND_H + 1) * 3600
    os.utime(churn.STOP, (old, old))
    assert [k for k, _, _ in churn.watchdog_checks(gh_ok=True, timer_active=True)] == ["stopped-long"]
    churn.cmd_start(argparse.Namespace())
    assert not churn.STOP.exists()
    with pytest.raises(SystemExit):
        churn.cmd_stop(argparse.Namespace(hours=None, indefinite=False, reason=None))


# --- the rescue (owner 2026-11-02): an Opus on-call session when the box sits idle with no legitimate reason ----------

def _rescue_on(churn, monkeypatch, **kw):
    monkeypatch.setitem(churn._CFG, "rescue", {"enabled": True, **kw})


def _idle_for(churn, hours):
    return {"log": [{"t": churn.iso(churn.now() - churn.dt.timedelta(hours=hours)), "issue": 1, "model": "sonnet"}]}


def test_the_rescue_starts_only_after_an_unexplained_idle_spell(churn, monkeypatch):
    monkeypatch.setattr(churn, "notify_cfg", dict)
    green = {"verdict": "GREEN", "free_slots": 1}
    st = {"max_workers": 1, "running": [], "usage": _idle_for(churn, 3)}
    assert churn.rescue_due(st, green) is None  # disabled by default
    _rescue_on(churn, monkeypatch)
    assert "no Claude worker for 3.0 h" in churn.rescue_due(st, green)
    assert churn.rescue_due({**st, "usage": _idle_for(churn, 1)}, green) is None  # not idle long enough
    assert churn.rescue_due({**st, "workers_paused": "battery 14%"}, green) is None
    assert churn.rescue_due({**st, "paused_until": churn.iso(churn.now() + churn.dt.timedelta(hours=1))}, green) is None
    assert churn.rescue_due(st, {"verdict": "RED"}) is None
    churn.STOP.write_text("owner experiment")
    assert churn.rescue_due(st, green) is None  # never over a stop
    churn.STOP.unlink()
    monkeypatch.setattr(churn, "claude_slot_holders", lambda s: [{"run_id": "x"}])
    assert churn.rescue_due(st, green) is None  # a worker is running


def test_the_rescue_keeps_a_cooldown_a_daily_cap_and_one_at_a_time(churn, monkeypatch):
    monkeypatch.setattr(churn, "notify_cfg", dict)
    _rescue_on(churn, monkeypatch, max_per_day=2)
    green = {"verdict": "GREEN", "free_slots": 1}
    ago = lambda h: churn.iso(churn.now() - churn.dt.timedelta(hours=h))
    st = {"max_workers": 1, "running": [], "usage": _idle_for(churn, 9)}
    st["rescue"] = {"pid": 4242, "finished": None, "history": [{"t": ago(1)}]}
    assert churn.rescue_due(st, green) is None  # one is running
    st["rescue"] = {"pid": 4242, "finished": ago(0.5), "history": [{"t": ago(1)}]}
    assert churn.rescue_due(st, green) is None  # cooldown
    st["rescue"] = {"finished": ago(5), "history": [{"t": ago(6)}]}
    assert churn.rescue_due(st, green)  # the last one did not get work going: another after the cooldown
    st["rescue"]["history"].append({"t": ago(12)})
    assert churn.rescue_due(st, green) is None  # 2 in 24 h: the daily cap


def test_the_rescue_brief_carries_the_hosts_priorities_and_the_hard_rules(churn, monkeypatch):
    _rescue_on(churn, monkeypatch, priorities=["Recent owner goals", "CICS breadth beyond the burned estates"],
               rules=["No mutation work on this host."])
    text = churn.rescue_brief("idle 3 h", {"queue": [], "running": []}, None, {}, churn.rescue_cfg())
    assert "1. Recent owner goals" in text and "2. CICS breadth" in text and "No mutation work" in text
    assert "Never remove or change" in text and "churn tick" in text and "CAUSE / WHAT I DID" in text


def test_a_rescue_may_open_filler_without_the_gate_starving_but_never_lift_a_stop(churn, monkeypatch):
    monkeypatch.setattr(churn, "notify", lambda *a, **kw: True)
    put(churn, focus=_focus(churn, monkeypatch))
    monkeypatch.setenv("CHURN_RUN", "1")
    monkeypatch.setenv("CHURN_RESCUE", "1")
    churn.cmd_focus(_filler_ns(hours=6, max=50))
    w = churn.load_state()["focus"]["filler"]
    assert w["by"] == "rescue" and w["max"] == churn.RESCUE_FILLER_MAX
    churn.STOP.write_text("owner")
    with pytest.raises(SystemExit, match="owner only"):
        churn.cmd_start(argparse.Namespace())
    assert churn.STOP.exists()


def test_the_rescue_run_books_its_cost_and_reports_to_the_owner(churn, monkeypatch):
    sent = []
    monkeypatch.setattr(churn, "notify", lambda key, title, msg, **kw: sent.append((title, msg)) or True)
    monkeypatch.setattr(churn, "_claude_timed", lambda *a: (0, {"result": "CAUSE: hollow focus\nRUNNING NOW: #4108",
                                                                 "total_cost_usd": 1.5}))
    put(churn, rescue={"run_id": "rescue-x", "pid": 1})
    (churn.RUNS / "rescue-x").mkdir(parents=True)
    (churn.RUNS / "rescue-x" / "brief.md").write_text("brief")
    churn.cmd_rescue_run(argparse.Namespace(run_id="rescue-x"))
    st = churn.load_state()
    assert st["rescue"]["finished"] and st["usage"]["log"][-1]["model"] == "orchestrator-rescue-opus"
    assert sent == [("churn: rescue report", "CAUSE: hollow focus\nRUNNING NOW: #4108")]
    assert churn.last_worker_activity(st) is None  # the rescue is not a worker


# ---------------------------------------------------------------- solver lane (owner 2026-11-02)
SOLVER_BURNED = 'BURNED_NAMES = {\n    "aws-mainframe-modernization-carddemo",\n    "zecs",\n}\n'


def _solver_git(root, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=root, check=True)


def _solver_repo(tmp_path, solver=True, backend=True):
    """A fake gitgalaxy main checkout: estate4_draw, strengthen, the solver (optional) and five cases."""
    root = tmp_path / "gg"
    tools, eq = root / "tests/tools", root / "tests/equivalence"
    for d in (tools, eq / "det_sweep_coverage", eq / "infeasible_outcomes"):
        d.mkdir(parents=True, exist_ok=True)
    (tools / "estate4_draw.py").write_text(SOLVER_BURNED)
    (tools / "strengthen.py").write_text("# strengthen\n")
    if solver:
        (tools / "branch_solver.py").write_text("def reach(): ...\n" + ("def backend(case, prompt_file, work): ...\n"
                                                                       if backend else ""))

    def case(name, corpus, kind, uncovered, covered, total, infeasible=()):
        (eq / name).mkdir()
        (eq / name / "case.json").write_text(json.dumps({"corpus": corpus, "kind": kind, "program": name.upper()}, indent=1))
        (eq / "det_sweep_coverage" / f"{name}.json").write_text(json.dumps(
            {"branches": {"covered": covered, "total": total}, "uncovered": {"branches": uncovered}}))
        if infeasible:
            (eq / "infeasible_outcomes" / f"{name}.json").write_text(json.dumps(
                {"case": name, "entries": [{"line": int(k.split(":")[0]), "outcome": k.split(":")[1]} for k in infeasible]}))

    case("carddemo-a", "aws-mainframe-modernization-carddemo", "cics", ["10:true", "11:false", "12:true"], 7, 10,
         infeasible=["12:true"])  # 2 net gaps
    case("carddemo-b", "aws-mainframe-modernization-carddemo", "cics", ["20:true"], 9, 10, infeasible=["20:true"])  # 0 net
    case("census-c", "some-census-repo", "cics", ["1:true", "2:true", "3:true", "4:true"], 0, 4)  # not a burned estate
    case("carddemo-d", "aws-mainframe-modernization-carddemo", "batch", ["1:true", "2:true", "3:true"], 0, 3)  # no inputs
    case("zecs-e", "zecs", "call", ["5:true", "6:false", "7:true", "paragraph:X"], 1, 4)  # 3 net (a paragraph row is not one)
    _solver_git(root, "init", "-q")
    _solver_git(root, "add", "-A")
    _solver_git(root, "commit", "-q", "-m", "main")
    return root


def _solver_commit(root, msg="change"):
    _solver_git(root, "add", "-A")
    _solver_git(root, "commit", "-q", "-m", msg)


GREEN_SLOT = {"verdict": "GREEN", "free_slots": 1, "reasons": []}


def _held_lines(churn) -> int:
    return churn.QUIET_LOG.read_text().count("solver lane held") if churn.QUIET_LOG.exists() else 0


def test_solver_gaps_take_burned_call_and_cics_cases_net_of_stated_infeasible_outcomes(churn, tmp_path):
    root = _solver_repo(tmp_path)
    gaps = churn.solver_gaps(root)
    assert [(g["case"], g["gaps"]) for g in gaps] == [("zecs-e", ["5:true", "6:false", "7:true"]),
                                                      ("carddemo-a", ["10:true", "11:false"])]
    assert churn.solver_estates(root) == {"aws-mainframe-modernization-carddemo", "zecs", "cics-crucible"}


def test_solver_pick_skips_a_case_tried_at_the_same_inputs_until_main_changes_them(churn, tmp_path, monkeypatch):
    root = _solver_repo(tmp_path)
    monkeypatch.setattr(churn, "TOOLS", root)
    first = churn.solver_pick(churn.load_state())
    assert first["case"] == "zecs-e"
    with churn.edit_state() as st:
        churn.solver_record(st, "zecs-e", first["key"], "no gain", "solver-zecs-e-1")
    second = churn.solver_pick(churn.load_state())
    assert second["case"] == "carddemo-a"  # tried: the next case
    with churn.edit_state() as st:
        churn.solver_record(st, "carddemo-a", second["key"], "no gain", "solver-carddemo-a-1")
    assert churn.solver_pick(churn.load_state()) is None  # everything tried at today's inputs: nothing to do
    (root / "README").write_text("an unrelated commit on main")
    _solver_commit(root)
    assert churn.solver_pick(churn.load_state()) is None  # main moved, but not under these cases
    (root / "tests/equivalence/infeasible_outcomes/carddemo-a.json").unlink()
    _solver_commit(root, "a reviewer retracted the infeasible entry")
    third = churn.solver_pick(churn.load_state())
    assert third["case"] == "carddemo-a"  # its inputs changed (3 net gaps now): worth another try
    with churn.edit_state() as st:
        churn.solver_record(st, "carddemo-a", third["key"], "no gain", "solver-carddemo-a-2")
    assert churn.solver_pick(churn.load_state()) is None
    (root / "tests/tools/branch_solver.py").write_text("def backend(case, prompt_file, work): return []\n")
    _solver_commit(root, "a better solver")
    again = churn.solver_pick(churn.load_state())
    assert again["case"] == "carddemo-a" and again["key"] != third["key"]  # the solver changed: every case again
    with churn.edit_state() as st:
        churn.solver_record(st, "carddemo-a", again["key"], "no gain", "solver-carddemo-a-3")
    assert churn.solver_pick(churn.load_state())["case"] == "zecs-e"


def test_solver_lane_is_off_by_default_and_reads_nothing(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "TOOLS", _solver_repo(tmp_path))
    monkeypatch.setattr(churn, "run", lambda *a, **kw: pytest.fail("an idle lane must not run anything"))
    monkeypatch.setattr(churn, "solver_gaps", lambda root=None: pytest.fail("an idle lane must not read the cases"))
    assert churn.solver_lane(GREEN_SLOT, {}) == []
    assert "solver" not in churn.load_state()
    assert churn.solver_cfg(churn.load_state())["enabled"] is False


@pytest.mark.parametrize("solver,backend,why", [(False, False, "is not on main"), (True, False, "no strengthen backend")])
def test_solver_lane_stays_quiet_while_main_lacks_the_solver(churn, tmp_path, monkeypatch, solver, backend, why):
    monkeypatch.setattr(churn, "TOOLS", _solver_repo(tmp_path, solver=solver, backend=backend))
    spawned = []
    put(churn, solver={"enabled": True})
    monkeypatch.setattr(churn, "solver_gaps", lambda root=None: pytest.fail("no solver: no case is read"))
    monkeypatch.setattr(churn, "solver_z3", lambda: pytest.fail("no solver: no z3 probe"))
    assert churn.solver_lane(GREEN_SLOT, {}, spawn=lambda *a: spawned.append(a) or 1) == []
    assert spawned == [] and why in churn.load_state()["solver"]["hold"]
    before = _held_lines(churn)
    assert churn.solver_lane(GREEN_SLOT, {}, spawn=lambda *a: spawned.append(a) or 1) == []
    assert spawned == [] and _held_lines(churn) == before  # the same hold is logged once, not every tick


@pytest.mark.parametrize("b", [{"verdict": "GREEN", "free_slots": 0}, {"verdict": "YELLOW", "free_slots": 1},
                               {"verdict": "RED", "free_slots": 0}])
def test_solver_lane_waits_for_a_free_heavy_slot(churn, tmp_path, monkeypatch, b):
    monkeypatch.setattr(churn, "TOOLS", _solver_repo(tmp_path))
    monkeypatch.setattr(churn, "solver_gaps", lambda root=None: pytest.fail("no slot: no case is read"))
    put(churn, solver={"enabled": True})
    spawned = []
    assert churn.solver_lane(b, {}, spawn=lambda *a: spawned.append(a) or 1) == []
    assert spawned == [] and "no free heavy slot" in churn.load_state()["solver"]["hold"]


def test_solver_lane_starts_one_run_and_holds_while_it_lives(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "TOOLS", _solver_repo(tmp_path))
    monkeypatch.setattr(churn, "solver_z3", lambda: True)
    put(churn, solver={"enabled": True})
    assert churn.solver_lane(GREEN_SLOT, {}, dry_run=True) == ["solver run on zecs-e (3 net branch gaps, 1/4)"]
    assert "running" not in churn.load_state()["solver"]
    spawned = []
    did = churn.solver_lane(GREEN_SLOT, {}, spawn=lambda unit, cmd, *a: spawned.append(cmd) or 4242)
    assert did == ["solver run on zecs-e (3 net branch gaps, 1/4)"] and spawned[0][-2] == "_solver"
    s = churn.load_state()["solver"]
    assert s["running"]["case"] == "zecs-e" and s["running"]["pid"] == 4242
    meta = json.loads((churn.RUNS / s["running"]["run_id"] / "meta.json").read_text())
    assert meta["key"] == s["running"]["key"] and meta["gaps"] == ["5:true", "6:false", "7:true"]
    assert churn.solver_lane(GREEN_SLOT, {}, spawn=lambda *a: pytest.fail("one run at a time")) == []
    # the runner died without a record: booked as crashed, so the same case is not started again at once
    monkeypatch.setattr(churn, "pid_alive", lambda pid: False)
    put(churn, solver={**churn.load_state()["solver"], "history": []})  # no cooldown in the way
    churn.solver_lane(GREEN_SLOT, {}, spawn=lambda unit, cmd, *a: spawned.append(cmd) or 7)
    s = churn.load_state()["solver"]
    assert s["attempts"]["zecs-e"]["outcome"] == "crashed"


def test_solver_lane_holds_on_missing_z3_daily_cap_and_cooldown(churn, tmp_path, monkeypatch):
    monkeypatch.setattr(churn, "TOOLS", _solver_repo(tmp_path))
    monkeypatch.setattr(churn, "solver_z3", lambda: False)
    put(churn, solver={"enabled": True})
    assert churn.solver_lane(GREEN_SLOT, {}, spawn=lambda *a: pytest.fail("no z3")) == []
    assert "z3 missing" in churn.solver_hold(churn.load_state(), GREEN_SLOT)
    t = churn.iso(churn.now() - dt.timedelta(minutes=5))
    put(churn, solver={"enabled": True, "history": [{"case": "x", "t": t, "outcome": "no gain"}]})
    assert churn.solver_hold(churn.load_state(), GREEN_SLOT).startswith("cooldown until")
    put(churn, solver={"enabled": True, "max_per_day": 1, "history": [{"case": "x", "t": t, "outcome": "no gain"}]})
    assert "max_per_day 1" in churn.solver_hold(churn.load_state(), GREEN_SLOT)
    put(churn, solver={"enabled": True}, workers_paused="owner")
    assert churn.solver_hold(churn.load_state(), GREEN_SLOT).startswith("workers paused")


@pytest.mark.parametrize("res,want", [
    ({"coverage_before": {"covered": 3, "total": 9}, "coverage_after": {"covered": 5, "total": 9}, "accepted": ["a"],
      "proven_after": True}, ("gain", 3, 5, 9)),
    ({"coverage_before": {"covered": 3, "total": 9}, "coverage_after": {"covered": 5, "total": 9}, "accepted": ["a"],
      "proven_after": False}, ("port differs", 3, 5, 9)),
    ({"coverage_before": {"covered": 3, "total": 9}, "coverage_after": {"covered": 3, "total": 9}, "accepted": [],
      "proven_after": True}, ("no gain", 3, 3, 9)),
])
def test_solver_verdict(churn, res, want):
    assert churn.solver_verdict(res) == want


def test_solver_case_text_keeps_the_committed_indentation(churn):
    assert churn.solver_case_text({"a": [1]}, '{\n "a": []\n}\n') == '{\n "a": [\n  1\n ]\n}\n'
    assert churn.solver_case_text({"a": 1}, '{\n  "a": 0\n}\n') == '{\n  "a": 1\n}\n'


def test_the_solver_runner_books_its_attempt_even_when_it_crashes(churn, monkeypatch):
    rid = "solver-zecs-e-x"
    (churn.RUNS / rid).mkdir(parents=True)
    (churn.RUNS / rid / "meta.json").write_text(json.dumps({"case": "zecs-e", "key": "k1", "run_id": rid,
                                                            "worktree": "/nonexistent/wt"}))
    put(churn, solver={"enabled": True, "running": {"run_id": rid, "pid": 1, "case": "zecs-e"}})
    monkeypatch.setattr(churn, "solver_attempt", lambda meta, rd, cfg: 1 / 0)
    monkeypatch.setattr(churn, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
    churn.cmd_solver_run(argparse.Namespace(run_id=rid))
    s = churn.load_state()["solver"]
    assert s["running"] is None and s["attempts"]["zecs-e"]["outcome"] == "error"
    assert s["attempts"]["zecs-e"]["key"] == "k1" and "ZeroDivisionError" in s["attempts"]["zecs-e"]["detail"]


# ---------------------------------------------------------------- shared red: a PR-only check main broke (2026-11-03)
SNAP_SHARED = {"7": {"state": "open", "head": "h7", "branch": "churn/70-x", "labels": ["shepherd:needs-fix"],
                     "mergeable_state": "blocked"},
               "9": {"state": "open", "head": "h9", "branch": "churn/90-y", "labels": ["shepherd:needs-fix"],
                     "mergeable_state": "blocked"}}
UNLOCK = "det::cruc-hc-file-unlock"


def shared_triage(churn, table):
    def t(n):
        checks, sigs = table[n]
        churn.CI_CHECKS[n], churn.CI_SIGS[n] = checks, sigs
        return ["real"]
    return t


def test_red_sigs_reads_tests_and_det_cases_of_real_failures_only(churn):
    failed = [{"check": "det", "triage": "real", "cases": ["cruc-hc-file-unlock"], "tests": []},
              {"check": "full-suite part 1/4", "triage": "real", "tests": ["tests/a.py::t"]},
              {"check": "shard 1/2", "triage": "infra", "cases": ["cruc-x"]}]
    assert churn.red_sigs(failed) == [UNLOCK, "full-suite part 1/4::tests/a.py::t"]


def test_two_issues_failing_the_same_det_case_get_one_main_fix_and_no_pr_workers(churn):
    # #7587 (#7486) and #7593 (#7589): det red on cruc-hc-file-unlock, left on main by #7585
    st = {"prs": [], "queue": [], "running": []}
    opened = []
    added = churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK])}),
                                 open_issue=lambda sigs, n: opened.append((sorted(sigs), n)) or 500)
    assert [q.get("pr") for q in st["queue"]] == [None]  # PR 7's fix item, queued before PR 9 showed it, is withdrawn
    (q,) = st["queue"]
    assert q["issue"] == 500 and q["auto"] == "shared-red" and q["lane"] == "ci" and "Fixes #500" in q["task"]
    assert opened == [([UNLOCK], "9")]  # one issue for the pair
    assert sorted(x for x in added if x.startswith("shared:")) == ["shared:#7 -> #500 (also on #9)",
                                                                    "shared:#9 -> #500 (also on #7)"]
    assert "#7" not in added
    assert {p["number"]: p["flake_head"] for p in st["prs"]} == {7: "h7", 9: "h9"}
    assert st["shared_red"]["issues"][0]["prs"] == [7, 9]
    assert churn.queue_pr_fixes(st, SNAP_SHARED, triage=lambda n: 1 / 0) == []  # marked: not judged again this head
    assert churn.in_focus is not churn.real_in_focus and churn.real_in_focus(st, q)  # red main's work beats the focus


def test_a_pr_with_its_own_red_besides_the_shared_one_keeps_its_fixer(churn):
    st = {"prs": [], "queue": [], "running": []}
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(
        churn, {7: (["det", "Ruff Audit"], [UNLOCK]), 9: (["det"], [UNLOCK])}), open_issue=lambda sigs, n: 500)
    assert {q.get("pr") for q in st["queue"]} == {7, None}  # 9 waits on #500; 7 still has a lint failure of its own


@pytest.mark.parametrize("table", [{7: (["det"], [UNLOCK]), 9: (["det"], ["det::cruc-other"])},  # different cases
                                   {7: (["det"], [UNLOCK]), 9: (["det"], [])}])  # no case named: unknown, not shared
def test_different_or_unnamed_reds_are_not_shared(churn, table):
    st = {"prs": [], "queue": [], "running": []}
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, table), open_issue=lambda sigs, n: 1 / 0)
    assert {q.get("pr") for q in st["queue"]} == {7, 9}


def test_two_prs_of_one_issue_are_not_a_shared_red(churn):
    snap = {**SNAP_SHARED, "9": {**SNAP_SHARED["9"], "branch": "churn/70-z"}}
    st = {"prs": [{"number": 9, "issue": 70}], "queue": [], "running": []}
    churn.queue_pr_fixes(st, snap, triage=shared_triage(churn, {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK])}),
                         open_issue=lambda sigs, n: 1 / 0)
    assert "shared_red" not in st or not st["shared_red"].get("issues")


def test_the_fix_pr_of_a_shared_red_keeps_its_fixer(churn):
    # 2026-11-10: #8198 (Fixes #8196) went red on the same det case and was told to wait on #8196, its own issue
    st = {"prs": [], "queue": [], "running": []}
    table = {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK]), 600: (["det"], [UNLOCK, "det::cruc-other"])}
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, table), open_issue=lambda sigs, n: 500)
    st["queue"] = []
    st["prs"].append({"number": 600, "issue": 500})
    snap = {**SNAP_SHARED, "600": {"state": "open", "head": "h600", "branch": "churn/500-fix",
                                   "labels": ["shepherd:needs-fix"], "mergeable_state": "blocked"}}
    added = churn.queue_pr_fixes(st, snap, triage=shared_triage(churn, table), open_issue=lambda sigs, n: 1 / 0)
    assert not any(x.startswith("shared:#600") for x in added)
    assert [q.get("pr") for q in st["queue"]] == [600]  # the fix PR is judged as any red PR; 7 and 9 still wait
    assert st["shared_red"]["issues"][0]["prs"] == [7, 9]


def test_a_merged_shared_red_fix_updates_the_waiting_prs_once(churn, monkeypatch):
    st = {"prs": [], "queue": [], "running": []}
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK])}),
                         open_issue=lambda sigs, n: 500)
    st["prs"].append({"number": 600, "issue": 500})
    updated = []
    monkeypatch.setattr(churn, "update_branch", lambda n: updated.append(n) or True)
    snap = {**SNAP_SHARED, "600": pr(state="closed", merged=True, branch="churn/500-fix", closes=True)}
    notes = churn.settle_closed(st, snap)
    assert sorted(updated) == [7, 9] and "shared red #500 fixed: updated with main #7, #9" in notes
    assert not st["shared_red"]["issues"] and not st["shared_red"]["prs"]
    assert all("flake_head" not in p and p["updated_from"] == f"h{p['number']}" for p in st["prs"])


def test_a_shared_red_issue_closed_with_no_merge_sends_the_prs_back_to_their_fixers(churn):
    st = {"prs": [], "queue": [], "running": []}
    tri = shared_triage(churn, {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK])})
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=tri, open_issue=lambda sigs, n: 500)
    st["queue"] = []
    for p in st["prs"]:  # the shared mark expires (FLAKE_HOURS): the PRs are judged again
        p.pop("flake_head")
    st["shared_red"]["issues"][0]["at"] = "2026-01-01T00:00Z"  # an issue past FIX_SETTLE_MIN: its state is read
    added = churn.queue_pr_fixes(st, SNAP_SHARED, triage=tri, read=lambda path: {"state": "closed"},
                                 open_issue=lambda sigs, n: 1 / 0)
    assert any("closed as not main's" in x for x in added) and UNLOCK in st["shared_red"]["not_main"]
    added = churn.queue_pr_fixes(st, SNAP_SHARED, triage=tri, open_issue=lambda sigs, n: 1 / 0)
    assert {q.get("pr") for q in st["queue"]} == {7, 9}  # main was green: each PR's own fixer has it again


ROSETTA = [{"check": "rosetta-audit", "triage": "real", "tests": [], "cases": [], "errors": [
    "unreviewed n/a cells: 20 (19 baselined)", "- clist/short_circuit", "##[error]Process completed with exit code 1."]}]


def test_a_test_less_failure_is_read_by_its_error_lines(churn):
    # 2026-11-23: rosetta-audit failed ~13 PRs for one main-wide reason and named no test, so red_sigs was empty
    assert churn.red_sigs(ROSETTA) == ["rosetta-audit::- clist/short_circuit",
                                       "rosetta-audit::unreviewed n/a cells: n (n baselined)"]
    other = [{**ROSETTA[0], "errors": ["unreviewed n/a cells: 21 (19 baselined)", "- clist/short_circuit"]}]
    assert churn.red_sigs(other) == churn.red_sigs(ROSETTA)  # numbers never split one red in two


def test_error_line_sigs_skip_generic_noise_and_rollups(churn):
    generic = [{"check": "lint", "triage": "real", "errors": ["##[error]Process completed with exit code 2."]},
               {"check": "det", "triage": "real", "tests": [], "cases": [], "errors": ["some long roll-up error line"]},
               {"check": "rosetta-audit", "triage": "infra", "errors": ["unreviewed n/a cells: 20 (19 baselined)"]},
               {"check": "ruff", "triage": "real", "tests": ["tests/a.py::t"], "errors": ["a named test wins over lines"]}]
    assert churn.red_sigs(generic) == ["ruff::tests/a.py::t"]


def test_two_issues_failing_a_test_less_check_the_same_way_get_one_shared_issue(churn):
    st = {"prs": [], "queue": [], "running": []}
    sigs = churn.red_sigs(ROSETTA)
    opened = []
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, {7: (["rosetta-audit"], sigs), 9: (["rosetta-audit"], sigs)}),
                         open_issue=lambda s, n: opened.append(sorted(s)) or 500)
    (q,) = st["queue"]  # one ci-lane fix for the shared red; neither PR gets its own worker
    assert q["auto"] == "shared-red" and opened and "companion repo" in q["task"] and "not planned" in q["task"]
    assert st["shared_red"]["issues"][0]["prs"] == [7, 9]


def test_a_merged_shared_red_fix_releases_prs_its_fix_loop_held(churn, monkeypatch):
    st = {"prs": [], "queue": [], "running": []}
    sigs = churn.red_sigs(ROSETTA)
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=shared_triage(churn, {7: (["rosetta-audit"], sigs), 9: (["rosetta-audit"], sigs)}),
                         open_issue=lambda s, n: 500)
    held = next(p for p in st["prs"] if p["number"] == 7)
    held.update(verdict="hold", reviewed_head="h7", note=f"{churn.FIX_LOOP_NOTE} rosetta-audit: blocked (2 rounds)")
    other = next(p for p in st["prs"] if p["number"] == 9)
    other.update(verdict="hold", reviewed_head="h9", note="owner ruling: needs a human")  # a different hold stays
    monkeypatch.setattr(churn, "update_branch", lambda n: True)
    notes = churn.release_shared_red(st, 500, True)
    assert "verdict" not in held and "reviewed_head" not in held and "released from their fix-loop hold #7" in notes[0]
    assert other["verdict"] == "hold"


@pytest.mark.parametrize("reason, fixed", [("completed", True), ("not_planned", False), (None, False)])
def test_a_closed_shared_red_issue_is_fixed_only_when_closed_as_completed(churn, monkeypatch, reason, fixed):
    st = {"prs": [], "queue": [], "running": []}
    tri = shared_triage(churn, {7: (["det"], [UNLOCK]), 9: (["det"], [UNLOCK])})
    churn.queue_pr_fixes(st, SNAP_SHARED, triage=tri, open_issue=lambda sigs, n: 500)
    st["shared_red"]["issues"][0]["at"] = "2026-01-01T00:00Z"
    monkeypatch.setattr(churn, "update_branch", lambda n: True)
    sh = churn.shared_for(st, "7")
    notes = churn.take_shared(st, "7", "h7", sh, read=lambda path: {"state": "closed", "state_reason": reason})
    assert ("fixed" in notes[0]) is fixed and ("closed as not main's" in notes[0]) is not fixed


SNAPF = "tests/golden_master_audit/12_scan_output_snapshots/gpu_json.json"
SRC = "gitgalaxy/standards/language_standards/languages/swift.py"


def rb_snap(n_prs, ms="dirty", **kw):
    return {str(100 + i): pr(ms=ms, head=f"h{100 + i}", branch=f"churn/{900 + i}-x", **kw) for i in range(n_prs)}


def rb_files(extra=None):
    table = {"snap": {SNAPF, SRC}, "src": {SRC}, **(extra or {})}
    return lambda n, head: table.get(extra and extra.get(n) and "x" or "snap")


def test_a_conflicting_pr_with_snapshot_files_owes_a_rebless_only_snapshot_conflicts_are_batchable(churn):
    st = {"prs": [], "queue": []}
    snap = rb_snap(3)
    conf = {100: [SNAPF], 101: [SNAPF, SRC], 102: None}  # only snapshots / a hand-written conflict too / unreadable
    owed = churn.rebless_owed(st, snap, files=lambda n, h: {SNAPF, SRC}, conflicts=lambda n: conf[n])
    assert [(o["pr"], o["batchable"]) for o in owed] == [(100, True), (101, False), (102, False)]
    assert [o["why"] for o in owed] == ["conflicts only in snapshots", "conflicts beyond snapshots", "conflicts, list unknown"]


def test_a_pr_without_snapshot_files_or_not_red_owes_nothing(churn):
    st = {"prs": [], "queue": []}
    snap = {**rb_snap(1), "200": pr(ms="clean", head="h200"), "201": pr(ms="dirty", head="h201"), "202": pr(state="closed")}
    files = {100: {SNAPF}, 200: {SNAPF}, 201: {SRC}, 202: {SNAPF}}
    owed = churn.rebless_owed(st, snap, files=lambda n, h: files[n], conflicts=lambda n: [SNAPF])
    assert [o["pr"] for o in owed] == [100]  # 200 is clean and green, 201 has no snapshot file, 202 is closed


def test_a_green_snapshot_pr_that_fails_a_golden_check_is_batchable_without_a_conflict_read(churn):
    st = {"prs": [], "queue": []}
    churn.CI_CHECKS[100] = ["Golden Crucible Resilience Test", "ruff-audit"]
    owed = churn.rebless_owed(st, rb_snap(1, ms="blocked"), files=lambda n, h: {SNAPF}, conflicts=lambda n: 1 / 0)
    assert owed[0]["batchable"] and owed[0]["why"].startswith("red: ")


def test_conflicts_are_read_once_per_head_and_capped_per_tick(churn):
    st, reads = {"prs": [], "queue": []}, []
    snap = rb_snap(5)
    f = lambda n, h: {SNAPF}  # noqa: E731
    c = lambda n: reads.append(n) or [SNAPF]  # noqa: E731
    churn.rebless_owed(st, snap, files=f, conflicts=c)
    assert len(reads) == churn.REBLESS_READS_PER_TICK  # the rest wait for the next tick
    churn.rebless_owed(st, snap, files=f, conflicts=c)
    assert len(reads) == 5 and sorted(set(reads)) == [100, 101, 102, 103, 104]  # each read once
    churn.rebless_owed(st, snap, files=f, conflicts=c)
    assert len(reads) == 5  # cached per head
    snap["100"] = {**snap["100"], "head": "new"}
    churn.rebless_owed(st, snap, files=f, conflicts=c)
    assert reads[-1] == 100 and len(reads) == 6  # a new head is read again


def test_owner_holds_are_left_out_but_fix_loop_holds_count(churn):
    snap = rb_snap(3)
    st = {"queue": [{"pr": 100, "owner_hold": True}],
          "prs": [{"number": 101, "verdict": "hold", "note": f"{churn.FIX_LOOP_NOTE} rosetta-audit: blocked"},
                  {"number": 102, "verdict": "hold", "note": "owner ruling: needs a human"}]}
    owed = churn.rebless_owed(st, snap, files=lambda n, h: {SNAPF}, conflicts=lambda n: [SNAPF])
    assert [o["pr"] for o in owed] == [101]


def queue_batch(churn, st, snap, opened=None, owed=None, read=None, foreign=None):
    def open_issue(prs):
        if opened is not None:
            opened.append(prs)
        return 700
    return churn.queue_rebless_batch(st, snap, owed=owed, open_issue=open_issue, read=read, foreign=lambda: foreign)


def owed_n(churn, n, batchable=True):
    return [{"pr": 100 + i, "head": "h", "since": f"2026-11-23T0{i}:00Z", "batchable": batchable, "why": "x"} for i in range(n)]


def test_three_batchable_prs_queue_one_batch_item_in_the_ci_lane(churn):
    st, opened = {"prs": [], "queue": [], "running": []}, []
    notes = queue_batch(churn, st, rb_snap(3), opened, owed=owed_n(churn, 3))
    (q,) = st["queue"]
    assert q["auto"] == "rebless-batch" and q["lane"] == "ci" and q["model"] == "sonnet" and q["issue"] == 700
    assert q["needs_owner"] is False and q["allow_workflows"] is False
    assert "rebless_batch.py --prs 100,101,102 --push" in q["task"] and "Do NOT merge" in q["task"]
    assert opened == [[100, 101, 102]] and st["rebless"]["batch"]["issue"] == 700 and "queued" in notes[0]
    assert churn.in_focus(st, q)  # a ci-lane blocker-remover is not held back by the focus lock


def test_a_batch_another_host_holds_is_not_opened_a_second_time(churn):
    st, opened = {"prs": [], "queue": [], "running": []}, []
    assert queue_batch(churn, st, rb_snap(3), opened, owed=owed_n(churn, 3), foreign="#9 is claimed by nyx") == []
    assert opened == [] and st["queue"] == [] and "batch" not in st["rebless"]


def test_only_another_hosts_open_batch_issue_is_foreign(churn):
    def issue(title, *labels):
        return {"number": 9, "title": title, "assignees": [], "labels": [{"name": x} for x in labels]}
    batch = f"{churn.REBLESS_TITLE}: 3 PRs (#1, #2, #3)"
    assert churn.foreign_batch([issue(batch, "claim:elsewhere")]) == "#9 is claimed by elsewhere"
    assert churn.foreign_batch([issue(batch, churn.claim_label())]) is None  # this host's own
    assert churn.foreign_batch([issue(batch)]) is None  # nobody works on it
    assert churn.foreign_batch([issue("Rebless batches are slow", "claim:elsewhere")]) is None


def test_an_unreadable_issue_list_opens_no_batch(churn, monkeypatch):
    monkeypatch.setattr(churn, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "no network"))
    assert churn.foreign_batch()


def test_a_golden_groups_own_pr_is_never_batched(churn):
    snap = {"100": pr(ms="dirty", head="h100", branch="golden-group/1-2-abc")}
    assert churn.rebless_owed({"prs": [], "queue": []}, snap, files=lambda n, h: {SNAPF}, conflicts=lambda n: [SNAPF]) == []


def test_below_the_threshold_or_unbatchable_queues_nothing(churn):
    st = {"prs": [], "queue": [], "running": []}
    assert queue_batch(churn, st, rb_snap(2), owed=owed_n(churn, 2)) == []
    assert queue_batch(churn, st, rb_snap(5), owed=owed_n(churn, 5, batchable=False)) == []
    assert st["queue"] == []


def test_one_batch_at_a_time_no_double_queue(churn):
    st = {"prs": [], "queue": [], "running": []}
    snap = rb_snap(4)
    assert queue_batch(churn, st, snap, owed=owed_n(churn, 4))
    assert queue_batch(churn, st, snap, owed=owed_n(churn, 4)) == [] and len(st["queue"]) == 1  # book + queue item
    st["queue"] = []  # the item launched: the book's issue is still the lock
    assert queue_batch(churn, st, snap, owed=owed_n(churn, 4)) == []
    st2 = {"prs": [], "queue": [], "running": []}  # no book, but an open PR carries rebless-batch in its branch
    snap2 = {**rb_snap(4), "500": pr(branch="rebless-batch-9")}
    assert queue_batch(churn, st2, snap2, owed=owed_n(churn, 4)) == []


def test_the_batch_lock_releases_when_its_issue_closes_or_its_prs_go(churn):
    st = {"prs": [], "queue": [], "running": []}
    snap = rb_snap(3)
    queue_batch(churn, st, snap, owed=owed_n(churn, 3))
    st["queue"] = []
    st["rebless"]["batch"]["at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=2))  # past the settle window, not stale
    assert queue_batch(churn, st, snap, owed=owed_n(churn, 3), read=lambda path: {"state": "open"}) == []
    notes = queue_batch(churn, st, snap, owed=owed_n(churn, 3), read=lambda path: {"state": "closed"})
    assert notes and len(st["queue"]) == 1  # the closed issue released the lock; three PRs still wait, so a new batch queues
    st3 = {"prs": [], "queue": [], "running": [], "rebless": {"batch": {"issue": 9, "prs": [1, 2], "at": iso_now(churn)}}}
    assert queue_batch(churn, st3, rb_snap(0), owed=[]) == [] and "batch" not in st3["rebless"]  # its PRs are gone


def iso_now(churn):
    return churn.iso(churn.now())


def test_a_stale_batch_with_no_worker_and_no_pr_releases_its_lock(churn):
    st = {"prs": [], "queue": [], "running": [], "rebless": {"batch": {"issue": 9, "prs": [100], "at": "2026-01-01T00:00Z"}}}
    queue_batch(churn, st, rb_snap(1), owed=[], read=lambda path: {"state": "open"})
    assert "batch" not in st["rebless"]


def test_a_batch_is_capped_at_twelve_prs_oldest_first(churn):
    st, opened = {"prs": [], "queue": [], "running": []}, []
    owed = [{"pr": 100 + i, "head": "h", "since": f"2026-11-{10 + i:02d}T00:00Z", "batchable": True, "why": "x"} for i in range(15)]
    queue_batch(churn, st, rb_snap(15), opened, owed=owed)
    assert opened == [list(range(100, 112))] and "#112" not in st["queue"][0]["task"]  # the 12 oldest


def test_the_lane_can_be_switched_off(churn, monkeypatch):
    monkeypatch.setattr(churn, "REBLESS_BATCH_MIN", 0)
    st = {"prs": [], "queue": [], "running": []}
    assert queue_batch(churn, st, rb_snap(5), owed=owed_n(churn, 5)) == [] and st["queue"] == []
    assert churn.rebless_status_line(st).endswith("batch lane off")


def test_the_status_line_counts_owed_prs_and_names_the_batch(churn):
    st = {"prs": [], "queue": [], "running": []}
    assert churn.rebless_status_line(st) == "rebless pipeline: none owed; batch: none queued (queues at 3 batchable)"
    owed = churn.rebless_owed(st, rb_snap(4), files=lambda n, h: {SNAPF}, conflicts=lambda n: [SNAPF] if n != 103 else [SNAPF, SRC])
    line = churn.rebless_status_line(st)
    assert line.startswith("rebless pipeline: 4 PRs owe a rebless (#100 #101 #102 #103), 3 batchable, oldest ")
    assert line.endswith("batch: none queued (queues at 3 batchable)")
    queue_batch(churn, st, rb_snap(4), owed=owed)
    assert churn.rebless_status_line(st).endswith("batch #700 open for #100, #101, #102")


def draft_snap(**kw):
    return {"7": {"state": "open", "head": "h7", "branch": "churn/70-x", "labels": ["shepherd:needs-fix"], "mergeable_state": "blocked",
                  "draft": True, **kw}}


def test_a_worker_draft_with_stale_red_is_marked_ready_once_per_head_and_gets_no_fixer(churn):
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    ready = []
    added = churn.queue_pr_fixes(st, draft_snap(), triage=lambda n: 1 / 0, mark_ready=lambda n: ready.append(n) or True)
    assert ready == [7] and st["queue"] == [] and any(x.startswith("ready:#7") for x in added)
    churn.queue_pr_fixes(st, draft_snap(), triage=lambda n: 1 / 0, mark_ready=lambda n: ready.append(n) or True)
    assert ready == [7] and st["queue"] == []  # same head: not again, still no fixer
    churn.queue_pr_fixes(st, draft_snap(head="h8"), triage=lambda n: 1 / 0, mark_ready=lambda n: ready.append(n) or True)
    assert ready == [7, 7]  # a new head gets its own try


def test_a_failed_ready_still_gives_a_draft_no_fix_worker(churn):
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": []}
    assert churn.queue_pr_fixes(st, draft_snap(), triage=lambda n: 1 / 0, mark_ready=lambda n: False) == [] and st["queue"] == []


def test_a_draft_with_a_live_worker_or_not_from_churn_is_left_to_its_owner(churn, monkeypatch):
    st = {"prs": [{"number": 7, "issue": 70}], "queue": [], "running": [{"issue": 70, "pid": 4242}]}
    ready = []
    churn.queue_pr_fixes(st, draft_snap(), triage=lambda n: ["real"], mark_ready=lambda n: ready.append(n) or True)
    assert ready == []  # the worker that opened it marks it ready itself
    st = {"prs": [], "queue": [], "running": []}
    churn.queue_pr_fixes(st, draft_snap(branch="rebless-batch-x"), triage=lambda n: ["real"], mark_ready=lambda n: ready.append(n) or True)
    assert ready == []  # not a churn/<issue>- branch: not ours to promote


def test_the_snapshot_carries_the_draft_flag(churn, monkeypatch):
    p = {"state": "open", "merged": False, "head": {"sha": "a" * 40, "ref": "x"}, "mergeable_state": "clean", "labels": [], "body": "", "draft": True}
    monkeypatch.setattr(churn, "prs_graphql", lambda nums: {5: p})
    assert churn.pr_snapshot([5], {})["5"]["draft"] is True


class _StuckGH(_BotGH):
    """A bot PR whose failed run GitHub will not rerun; `update` and `rebuild` say whether those steps work."""
    def __init__(self, update=True, rebuild=True, **kw):
        super().__init__(**kw)
        self.update, self.rebuild = update, rebuild

    def sh(self, cmd):
        self.calls.append(cmd[:3])
        if cmd[:3] == ["gh", "run", "rerun"]:
            return subprocess.CompletedProcess(cmd, 1, "", "run 1 cannot be rerun; This workflow run cannot be retried")
        ok = self.update if cmd[1] == "api" else self.rebuild
        return subprocess.CompletedProcess(cmd, 0 if ok else 1, "", "")


def test_a_run_github_will_not_rerun_updates_the_branch_instead_of_paging(bot):
    churn, pages = bot
    g = _StuckGH(state="clean", runs=[{"id": 1, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1}])
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "cannot be retried; updated the branch with main" in line and ["gh", "api", "-X"] in g.calls and pages == []
    assert churn.tend_bot_prs(g.gh, g.sh) == []  # once per head


def test_a_run_that_cannot_be_retried_on_a_branch_that_will_not_update_gets_rebuilt(bot):
    churn, pages = bot
    g = _StuckGH(update=False, state="clean", runs=[{"id": 1, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1}])
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert "dispatched evidence-refresh.yml on main to rebuild it" in line and pages == []


def test_a_normal_rerun_still_reruns(bot):
    churn, _ = bot
    g = _BotGH(state="clean", runs=[{"id": 1, "name": "ground-truth", "conclusion": "failure", "run_attempt": 1}])
    [line] = churn.tend_bot_prs(g.gh, g.sh)
    assert line.startswith("bot PR #5317: reran the failed jobs once")


def hold_state(churn, n=7, age_h=8, head="h7", reviewed="h7", note=None, sigs=("rosetta-audit::- clist/short_circuit",), **extra):
    at = churn.iso(churn.now() - churn.dt.timedelta(hours=age_h))
    ent = {"number": n, "issue": 70, "verdict": "hold", "reviewed_head": reviewed, "reviewed_at": at, "hold_sigs": list(sigs),
           "note": note or f"{churn.FIX_LOOP_NOTE} rosetta-audit: blocked (2 rounds, no hand-written change)", **extra}
    return {"prs": [ent], "queue": [], "running": []}, {str(n): {"state": "open", "head": head, "mergeable_state": "blocked", "labels": []}}


def tri(churn, kinds, sigs=()):
    def t(n):
        churn.CI_SIGS[n] = list(sigs)
        return kinds
    return t


def test_a_hold_whose_red_is_gone_is_lifted(churn):
    st, snap = hold_state(churn)
    notes = churn.recheck_holds(st, snap, triage=tri(churn, []))
    assert notes == ["hold #7 lifted: nothing failing at its head now"]
    assert "verdict" not in st["prs"][0] and "reviewed_head" not in st["prs"][0] and not churn.on_hold(st, "7")


def test_a_hold_whose_red_changed_is_lifted_for_a_fresh_look(churn):
    st, snap = hold_state(churn)
    notes = churn.recheck_holds(st, snap, triage=tri(churn, ["real"], ["ruff::E501"]))
    assert notes == ["hold #7 lifted: its red changed since the hold"]


def test_a_new_head_gets_the_hold_rechecked_before_it_is_old(churn):
    st, snap = hold_state(churn, age_h=1, head="h8", reviewed="h7")
    assert churn.recheck_holds(st, snap, triage=tri(churn, [])) == ["hold #7 lifted: nothing failing at its head now"]
    st, snap = hold_state(churn, age_h=1)  # same head, young: not even read
    assert churn.recheck_holds(st, snap, triage=lambda n: 1 / 0) == []


def test_a_young_hold_at_the_same_head_is_left_alone_and_a_read_is_not_repeated_within_the_gap(churn):
    st, snap = hold_state(churn, age_h=8)
    assert churn.recheck_holds(st, snap, triage=tri(churn, ["real"], ["rosetta-audit::- clist/short_circuit"]))[0].startswith("hold #7 lifted: held")
    st, snap = hold_state(churn, age_h=8, hold_checked_at=churn.iso(churn.now()))
    assert churn.recheck_holds(st, snap, triage=lambda n: 1 / 0) == []


def test_the_same_red_after_the_hold_age_forces_a_retriage_at_most_twice(churn):
    st, snap = hold_state(churn, retriaged=2)
    assert churn.recheck_holds(st, snap, triage=tri(churn, ["real"], ["rosetta-audit::- clist/short_circuit"])) == []
    assert churn.on_hold(st, "7")  # past the cap: it stays held for the owner


def test_a_behind_hold_updates_the_branch_once_per_head(churn):
    st, snap = hold_state(churn)
    snap["7"]["mergeable_state"] = "behind"
    updated = []
    t = tri(churn, ["real"], ["rosetta-audit::- clist/short_circuit"])
    assert churn.recheck_holds(st, snap, triage=t, update=lambda n: updated.append(n) or True) == ["hold #7: updated with main (CI reruns on the new head)"]
    st["prs"][0].pop("hold_checked_at")
    churn.recheck_holds(st, snap, triage=t, update=lambda n: updated.append(n) or True)
    assert updated == [7]  # not twice for one head


def test_an_owners_hold_or_ruling_is_never_lifted(churn):
    st, snap = hold_state(churn)
    st["queue"] = [{"issue": 70, "pr": 7, "owner_hold": True}]
    assert churn.recheck_holds(st, snap, triage=lambda n: 1 / 0) == [] and churn.on_hold(st, "7")
    st["queue"] = [{"issue": 70, "pr": 7, "needs_owner": True, "task": "Owner ruling for PR #7: a question"}]
    assert churn.recheck_holds(st, snap, triage=lambda n: 1 / 0) == [] and churn.on_hold(st, "7")


def test_hold_rechecks_respect_the_read_cap_the_off_switch_and_unreadable_ci(churn, monkeypatch):
    st = {"prs": [], "queue": [], "running": []}
    snap = {}
    for n in (7, 8, 9):
        s1, sn = hold_state(churn, n=n)
        st["prs"] += s1["prs"]
        snap.update(sn)
    reads = []
    churn.recheck_holds(st, snap, triage=lambda n: reads.append(n) or None)
    assert len(reads) == churn.HOLD_READS_PER_TICK and all(churn.on_hold(st, str(n)) for n in (7, 8, 9))  # None = unreadable: kept
    monkeypatch.setattr(churn, "HOLD_RECHECK_H", 0)
    assert churn.recheck_holds(st, snap, triage=lambda n: 1 / 0) == []


def test_the_fix_loop_hold_records_what_to_recheck(churn):
    churn.CI_SIGS[7] = ["rosetta-audit::- clist/short_circuit"]
    entry = {}
    churn.hold_fix_loop(entry, "7", {"head": "h7"}, ["rosetta-audit"], 2)
    assert entry["hold_sigs"] == ["rosetta-audit::- clist/short_circuit"] and entry["hold_checks"] == ["rosetta-audit"]


# keyword-rosetta #171 / #172 (2026-11-22): each PR's only red was what the other one changes
SIG171 = ["verify::- c.ps1 -> probe_cleanup: calls_out_to expected [], got ['dispose']", "verify::fail powershell: n mismatch(es)",
          "verify::fail tcl: n mismatch(es)"]
SIG172 = ["verify::- clist/short_circuit", "verify::unreviewed n/a cells: n (n baselined)"]
T171 = "docs: baseline clist/short_circuit n/a cell (unblocks gitgalaxy rosetta-audit)"
T172 = "rebless(powershell, tcl): companion to gitgalaxy#8921 and #8915"


def companion_state(churn, sigs=None, extra=None, age_h=5):
    created = churn.iso(churn.now() - churn.dt.timedelta(hours=age_h))
    snap = {"171": {"state": "open", "head": "h171", "branch": "docs/na-baseline-clist-short-circuit", "title": T171, "created": created,
                    "labels": [], "mergeable_state": "blocked"},
            "172": {"state": "open", "head": "h172", "branch": "rebless-powershell-tcl-8915-8921", "title": T172, "created": created,
                    "labels": [], "mergeable_state": "blocked"}}
    sigs = sigs or {"171": SIG171, "172": SIG172}
    book = {n: {"issue": int(n), "head": f"h{n}", "checks": ["verify"], "sigs": s, "at": churn.iso(churn.now())} for n, s in sigs.items()}
    st = {"prs": [], "queue": [{"issue": 171, "pr": 171, "auto": "pr-fix", "task": "Fix PR #171"}], "running": [], "shared_red": {"prs": book}}
    if extra:
        st.update(extra)
    return st, snap


def test_companion_tokens_drop_generic_words(churn):
    assert churn.companion_tokens("Process completed with exit code 1: FAIL powershell: 1 mismatch(es)") == {"powershell"}
    assert {"clist", "short_circuit"} <= churn.companion_tokens(T171)


def test_two_prs_that_each_fail_on_what_the_other_fixes_are_companions(churn):
    st, snap = companion_state(churn)
    assert churn.companion_pairs(st, snap) == [(171, 172)]


@pytest.mark.parametrize("why, kw", [
    ("unrelated reds: neither names the other", {"sigs": {"171": ["verify::fail ruby: n mismatch(es)"], "172": ["verify::- clist/short_circuit"]}}),
    ("the same red on both is a shared red, not a deadlock", {"sigs": {"171": SIG172, "172": SIG172}}),
    ("too old", {"age_h": 60}),
    ("a third PR carries the same red", {"sigs": {"171": SIG171, "172": SIG172, "173": SIG172}}),
])
def test_unrelated_shared_old_or_three_way_reds_are_not_companions(churn, why, kw):
    st, snap = companion_state(churn, **kw)
    if "173" in (kw.get("sigs") or {}):
        snap["173"] = {**snap["172"], "title": "something else", "branch": "x"}
    assert churn.companion_pairs(st, snap) == [], why


def test_a_pr_with_a_worker_running_is_left_alone(churn):
    st, snap = companion_state(churn, extra={"running": [{"pr": 172, "issue": 172}]})
    assert churn.companion_pairs(st, snap) == []


def test_the_fold_withdraws_the_per_pr_fixers_queues_one_item_and_locks(churn):
    st, snap = companion_state(churn)
    notes = churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 900)
    assert notes == ["companion fold #900 queued for #171 and #172"]
    (q,) = st["queue"]  # PR 171's own fix item is gone
    assert q["auto"] == "companion-fold" and q["lane"] == "ci" and not q["needs_owner"] and "#171" in q["task"] and "#172" in q["task"]
    assert {p["number"] for p in st["prs"]} == {171, 172} and all("flake_head" in p for p in st["prs"])  # no fixer relaunches
    assert churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 1 / 0) == []  # one at a time: the issue is the lock
    assert churn.real_in_focus(st, q)  # red work stays inside the focus lock, like shared-red


def test_a_closed_fold_issue_releases_the_lock_and_the_pair_is_not_folded_again(churn):
    st, snap = companion_state(churn)
    churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 900)
    st["companion"]["fold"]["at"] = "2026-01-01T00:00Z"
    st["queue"] = []
    assert churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 1 / 0, read=lambda path: {"state": "closed"}) == []
    assert "fold" not in st["companion"] and "171-172" in st["companion"]["done"]
    assert churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 1 / 0) == []


def test_a_fold_with_no_worker_or_item_goes_stale(churn):
    st, snap = companion_state(churn)
    churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 900)
    st["queue"] = []
    st["companion"]["fold"]["at"] = churn.iso(churn.now() - churn.dt.timedelta(hours=churn.COMPANION_STALE_H + 1))
    churn.queue_companion_fold(st, snap, pairs=[], read=lambda path: {"state": "open"})
    assert "fold" not in st["companion"]


def test_the_companion_fold_off_switch(churn, monkeypatch):
    monkeypatch.setattr(churn, "COMPANION_FOLD", 0)
    st, snap = companion_state(churn)
    assert churn.queue_companion_fold(st, snap, open_issue=lambda a, b: 1 / 0) == [] and len(st["queue"]) == 1


def test_the_snapshot_carries_title_and_creation_time(churn, monkeypatch):
    p = {"state": "open", "merged": False, "head": {"sha": "a" * 40, "ref": "x"}, "mergeable_state": "clean", "labels": [], "body": "",
         "title": "t" * 200, "created_at": "2026-11-22T10:00:00Z"}
    monkeypatch.setattr(churn, "prs_graphql", lambda nums: {5: p})
    snap = churn.pr_snapshot([5], {})
    assert snap["5"]["title"] == "t" * 140 and snap["5"]["created"] == "2026-11-22T10:00:00Z"


def test_a_program_refused_by_design_is_settled_and_listed_apart(churn):
    # owner 2026-11-03 (#5106): DBB epscsmrd.cbl stays at L0 as a stated boundary, not untranslated work
    reps = [{"file": "docs/language_status/evidence_report/dbb-mortgage-application/report.json", "programs": [
        {"program": "zBuilder/MortgageApplication/cobol/epscsmrd.cbl", "level": "L0",
         "translation": {"hole_count": 7, "gap_classes": ["CEEHDLR"]},
         "ladder_exclusion": {"kind": "refused_by_design", "issue": "#5106", "reason": "LE / SOAP: no oracle"}},
        {"program": "src/OTHER.cbl", "level": "L0", "translation": {"hole_count": 2}}]}]
    m = churn.goal_measure(reps, [])
    assert [d["program"] for d in m["refused_by_design"]] == ["zBuilder/MortgageApplication/cobol/epscsmrd.cbl"]
    assert [u["program"] for u in m["untranslated"]] == ["src/OTHER.cbl"] and m["untracked"] == ["src/OTHER.cbl"]
    assert m["source_defects"] == [] and "1 not translated whole (2 holes)" in churn.goal_summary(m)
    assert churn.goal_summary(m).endswith("; 1 refused by design")


# ---------------------------------------------------------------- promoter-bot #108 (census #7709 lessons)
def test_one_pr_ticking_several_lines_never_queues_a_line_it_also_ticks(churn, monkeypatch):
    body = "- [ ] web line\n- [ ] copy line\n- [ ] last line\n"
    gh = _Gh(churn, monkeypatch, body)

    def patched(cmd, **kw):  # each PATCH becomes the issue's body, as GitHub would
        if kw.get("input"):
            gh.issue["body"] = json.loads(kw["input"])["body"]
            gh.sent.append(kw["input"])
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(churn, "run", patched)
    a, b = churn.check_key("web line"), churn.check_key("copy line")
    st = {"prs": [{"number": 9, "issue": 4}], "queue": [], "running": []}
    churn.settle_closed(st, {"9": {**pr(state="closed", merged=True), "checks": [["done", a, ""], ["done", b, ""]]}})
    assert "- [x] web line (#9)" in gh.issue["body"] and "- [x] copy line (#9)" in gh.issue["body"]
    keys = [k for q in st["queue"] for k in churn.CHECK_KEY_RE.findall(q["task"])]
    assert len(st["queue"]) == 1 and set(keys) == {churn.check_key("last line")}  # 11-06 #7958 queued a line it ticked


def test_a_line_whose_owner_closed_is_not_queued_but_raised_to_the_tick(churn, monkeypatch):
    body = "- [ ] refusals (**owned by #7847**)\n- [ ] json, 2 programs (#7524, reopened)\n"
    i = {"number": 4, "state": "open", "title": "t", "body": body, "labels": []}
    monkeypatch.setattr(churn, "issue_open", lambda n: {7847: False, 7524: True}.get(n))
    churn._OWNER_OPEN.clear()
    stale = []
    c = churn.next_check(i, {"queue": [], "running": []}, stale=stale)
    assert c["text"].startswith("json") and stale[0]["owner"] == 7847
    assert churn.line_owner("x (#7644; some may be source defects)") == 7644
    assert churn.line_owner("code-page literals, consolidated in #7526. T3: (#7738)") == 7526
    assert churn.line_owner("see (#4) itself", issue=4) is None
    st = {}
    assert "owner #7847 is closed" in churn.note_stale_lines(st, 4, stale)[0]
    assert churn.note_stale_lines(st, 4, stale) == []  # logged once
    tok = f"chk:4:{stale[0]['key']}"
    reasons, _ = churn.gate({**st, "queue": [], "running": [], "prs": []}, {"verdict": "GREEN", "free_slots": 0}, [])
    assert any("owner #7847" in r for r in reasons)
    reasons, _ = churn.gate({**st, "acks": {tok: {}}, "queue": [], "running": [], "prs": []},
                            {"verdict": "GREEN", "free_slots": 0}, [])
    assert not any("owner #7847" in r for r in reasons)


def test_tick_line_takes_a_note_instead_of_a_pr(churn):
    k = churn.check_key("first part")
    assert "- [x] first part (#7847 closed)" in churn.tick_line(BODY, k, None, "#7847 closed")
    assert "- [x] first part (#9)" in churn.tick_line(BODY, k, 9)


GAP_MD = """# Gap prevalence

## All estates (15 estates: burned B, census C)

| gap | scope | estates | programs | e0 | e1 | e2 | e3 | e4 | none | status | owner |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `<name>: undeclared item` | C | 2 | 4 | 0 | 0 | 3 | 0 | 0 | 1 | named source defect | #7647 (source defect) |
| `EXEC CICS: operand is not a data area` | C | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 0 | not modelled | #4270 (cics-command-slice) |
| `missing copybook: z/OS Connect product` | C | 1 | 2 | 0 | 0 | 1 | 0 | 1 | 0 | unknown | #7709 (product copybook frontier) |
| `SET TO ENTRY: pointers` | B | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 0 | not modelled | none |

Coverage if closed ...

| gap | estates | programs | status | owner |
|---|---|---|---|---|
| `later table` | 1 | 1 | not modelled | none |
"""


def test_gap_rows_without_an_open_owner_become_a_tick_need(churn, tmp_path):
    page = tmp_path / "gap.md"
    page.write_text(GAP_MD)
    rows = churn.gap_rows(GAP_MD)
    assert [r["status"] for r in rows] == ["named source defect", "not modelled", "unknown", "not modelled"]
    notes = churn.gap_owner_check(force=True, page=page, is_open=lambda n: {4270: False, 7709: True}.get(n))
    st = churn.load_state()
    gaps = sorted(v["gap"] for v in st["gap_orphans"].values())
    assert gaps == ["EXEC CICS: operand is not a data area"] and len(notes) == 1  # the burned (B) row is left out
    assert churn.gap_owner_check(page=page, is_open=lambda n: False) == []  # within GAP_CHECK_EVERY_H: no reread
    reasons, _ = churn.gate({**st, "queue": [], "running": [], "prs": []}, {"verdict": "GREEN", "free_slots": 0}, [])
    assert any("owner #4270 closed" in r and "churn ack gap:" in r for r in reasons)


def test_census_lane_runs_the_unit_after_a_census_merge(churn, monkeypatch):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        out = "inactive" if "is-active" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    st = {"prs": [], "queue": [], "running": [], "focus": {"prereqs": [{"issue": 7959, "for": 7709}]}}
    assert churn.census_mark_due(st, 1234, 5) is None  # not a census issue
    assert "census run due" in churn.census_mark_due(st, 7959, 7960)  # a prerequisite of #7709 counts
    churn.save_state(st) if hasattr(churn, "save_state") else churn.STATE.write_text(json.dumps(st))
    assert churn.census_lane({"verdict": "YELLOW"}, runner=fake) == []
    assert "box YELLOW" in churn.load_state()["census_lane"]["hold"]
    did = churn.census_lane({"verdict": "GREEN"}, runner=fake)
    assert did and ["systemctl", "--user", "start", "--no-block", "census-nightly.service"] in calls
    s = churn.load_state()["census_lane"]
    assert "due" not in s and s["history"][-1]["pr"] == 7960
    assert churn.census_lane({"verdict": "GREEN"}, runner=fake) == []  # nothing due any more


def test_launches_count_as_focus_by_the_focus_they_launched_under(churn, monkeypatch):
    monkeypatch.setattr(churn, "in_focus", lambda state, x: x.get("issue") == 1)
    t = churn.iso(churn.now())
    for rid, meta in {"7847-a": {"issue": 7847, "focus_at_launch": True},          # launched as focus, closed since
                      "7525-a": {"issue": 7525},                                   # older run: dropped as closed
                      "7845-a": {"issue": 7845},                                   # older run: a dropped prerequisite
                      "9999-a": {"issue": 9999, "focus_at_launch": False}}.items():  # a real leak
        d = churn.RUNS / rid
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({"run_id": rid, "started": t, **meta}))
    st = {"focus": {"issues": [1], "dropped_closed": [{"issue": 7525}],
                    "prereqs_dropped": [{"issue": 7845, "for": 7709}]}}
    mix = churn.focus_share(st)
    assert (mix["focus"], mix["leak"], mix["total"]) == (3, 1, 4)


# ---------------------------------------------------------------- reconcile nudge (2026-11-10, gitgalaxy#8215)
def _nudge(churn, monkeypatch, last_min, status="completed"):
    reads, calls = [], []
    made = (churn.now() - churn.dt.timedelta(minutes=last_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = [] if last_min is None else [{"created_at": made, "status": status}]
    gh = lambda path: reads.append(path) or {"workflow_runs": runs}  # noqa: E731
    sh = lambda argv: calls.append(argv[:3]) or argparse.Namespace(returncode=0)  # noqa: E731
    return reads, calls, gh, sh


NUDGE_SNAP = {"7": {"state": "open", "labels": ["shepherd:merge"]}, "9": {"state": "open", "labels": []},
              "11": {"state": "closed", "labels": ["shepherd:retrying"]}}


def test_a_labelled_pr_with_no_shepherd_pass_for_20_minutes_gets_one_dispatched(churn, monkeypatch):
    put(churn)
    reads, calls, gh, sh = _nudge(churn, monkeypatch, 65)
    out = churn.reconcile_nudge(churn.load_state(), NUDGE_SNAP, gh, sh)
    assert calls == [["gh", "workflow", "run"]] and len(reads) == 1
    assert "65 min ago" in out[0] and "#7 labelled" in out[0] and "#9" not in out[0] and "#11" not in out[0]
    assert churn.reconcile_nudge(churn.load_state(), NUDGE_SNAP, gh, sh) == [] and len(reads) == 1  # one read per 20 min


@pytest.mark.parametrize("last_min, status, snap", [
    (5, "completed", NUDGE_SNAP),  # a pass ran 5 minutes ago
    (40, "in_progress", NUDGE_SNAP),  # one is running (or queued) now
    (65, "completed", {"9": {"state": "open", "labels": []}}),  # nothing the shepherd acts on
])
def test_the_nudge_leaves_a_recent_or_live_pass_and_unlabelled_prs_alone(churn, monkeypatch, last_min, status, snap):
    put(churn)
    reads, calls, gh, sh = _nudge(churn, monkeypatch, last_min, status)
    assert churn.reconcile_nudge(churn.load_state(), snap, gh, sh) == [] and calls == []
    assert len(reads) == (1 if snap is NUDGE_SNAP else 0)  # no labelled PR: no API read either


def test_a_golden_group_run_is_started_only_for_an_approved_owed_pr(churn, monkeypatch):
    put(churn)
    reads, calls, runs_gh, sh = _nudge(churn, monkeypatch, 65)
    found = [{"number": 7, "labels": [{"name": "golden:owed"}, {"name": churn.GROUP_FIX}]}]
    gh = lambda path: (reads.append(path) or found) if "/issues?" in path else runs_gh(path)  # noqa: E731
    assert churn.golden_group_nudge(churn.load_state(), gh, sh) == [] and calls == []
    found = [{"number": 8, "labels": [{"name": "golden:owed"}, {"name": "shepherd:merge"}]}]
    out = churn.golden_group_nudge(churn.load_state(), gh, sh)
    assert calls == [["gh", "workflow", "run"]] and "golden group run 65 min ago" in out[0] and "#8" in out[0]
    assert "labels=golden:owed,shepherd:merge" in reads[0] and "golden-group.yml" in reads[-1]
    n = len(reads)
    assert churn.golden_group_nudge(churn.load_state(), gh, sh) == [] and len(reads) == n  # not again for 20 minutes


def test_the_nudge_is_off_without_a_workflow_or_under_quota_pressure(churn, monkeypatch):
    put(churn)
    reads, calls, gh, sh = _nudge(churn, monkeypatch, 65)
    monkeypatch.setattr(churn, "RECONCILE_WF", "")
    assert churn.reconcile_nudge(churn.load_state(), NUDGE_SNAP, gh, sh) == []
    monkeypatch.setattr(churn, "RECONCILE_WF", "shepherd-reconcile.yml")
    monkeypatch.setattr(churn, "QUOTA_MODE", "hold")
    assert churn.reconcile_nudge(churn.load_state(), NUDGE_SNAP, gh, sh) == [] and reads == [] and calls == []


# ---------------------------------------------------------------- the gate merges JSON-only conflicts by key (2026-11-13)

def test_json_three_way_merge_takes_both_sides_keys_and_refuses_a_real_collision(churn):
    m = churn.json_merge3
    base = {"a": 1, "b": 2, "c": {"x": 1}}
    assert m(base, {"a": 1, "b": 2, "c": {"x": 1}, "d": 4}, {"a": 1, "c": {"x": 1, "y": 2}}) == (
        True, {"a": 1, "c": {"x": 1, "y": 2}, "d": 4})  # ours adds d; main drops b and adds c.y; keys stay sorted
    assert m(base, {**base, "a": 5}, {**base, "a": 6}) == (False, None)  # one key, two values
    assert m(base, {**base, "a": 5}, {**base, "a": 5}) == (True, {**base, "a": 5})
    assert m(base, {"b": 2, "c": {"x": 1}}, {**base, "a": 9}) == (False, None)  # dropped here, changed on main
    assert m({"l": ["a", "c"]}, {"l": ["a", "b", "c"]}, {"l": ["c", "d"]}) == (True, {"l": ["b", "c", "d"]})
    assert m({"l": [1, 1]}, {"l": [1, 1, 2]}, {"l": [1, 1, 3]}) == (False, None)  # repeats: not a set of entries
    assert m({"l": [{"k": 1}]}, {"l": [{"k": 1}, {"k": 2}]}, {"l": [{"k": 1}, {"k": 3}]}) == (False, None)
    ok, got = m({"n": 1}, {"n": 1.0, "o": 1}, {"n": 1, "p": 2})  # 1 and 1.0 are different file text: ours changed n
    assert ok and json.dumps(got) == '{"n": 1.0, "o": 1, "p": 2}'
    assert m(churn._GONE, {"a": 1}, {"b": 2}) == (True, {"a": 1, "b": 2})  # the file is new on both sides


def test_json_merge_text_keeps_mains_formatting_or_refuses(churn):
    def dump(d, **kw):
        return json.dumps(d, **kw) + "\n"
    base = {"about": "caf\u00e9", "det": {"a": 1, "c": 3}}
    ours = {"about": "caf\u00e9", "det": {"a": 1, "b": 2, "c": 3}}
    theirs = {"about": "caf\u00e9", "det": {"a": 1, "c": 3, "d": 4}}
    want = {"about": "caf\u00e9", "det": {"a": 1, "b": 2, "c": 3, "d": 4}}
    for kw in ({"indent": 1}, {"indent": 2, "ensure_ascii": False}, {"indent": 4}, {}, {"separators": (",", ":")}):
        assert churn.json_merge_text(dump(base, **kw), dump(ours, indent=7), dump(theirs, **kw)) == dump(want, **kw)
    assert churn.json_merge_text(dump(base), dump(ours), json.dumps(theirs, indent=2)) == json.dumps(want, indent=2)
    hand = '{"about": "x",\n  "det": {"a": 1}}\n'  # hand-laid-out: json.dumps cannot reproduce it, so no merge
    assert churn.json_merge_text(hand, hand, hand) is None
    assert churn.json_merge_text(dump(base), "not json", dump(theirs)) is None
    assert churn.json_merge_text(dump(base), dump({**base, "about": "x"}), dump({**base, "about": "y"})) is None


def _json_conflict_repos(tmp_path, churn, monkeypatch, ours, theirs, extra=None):
    """origin (bare) with main and a PR branch that both changed d.json; V6 is a clone. Returns (v6, origin)."""
    origin, v6 = tmp_path / "origin.git", tmp_path / "v6"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(v6)], check=True, capture_output=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(v6, "config", k, v)
    _git(v6, "checkout", "-q", "-b", "main")
    (v6 / "d.json").write_text(json.dumps({"a": 1, "m": 5}, indent=1) + "\n")
    (v6 / "code.py").write_text("x = 1\n")
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "base"), _git(v6, "push", "-q", "origin", "main")
    _git(v6, "checkout", "-q", "-b", "churn/7-x")
    (v6 / "d.json").write_text(json.dumps(ours, indent=1) + "\n")
    for name, text in (extra or {}).items():
        (v6 / name).write_text(text)
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "pr"), _git(v6, "push", "-q", "origin", "churn/7-x")
    _git(v6, "update-ref", "refs/churn/regraft/7", "HEAD")
    _git(v6, "checkout", "-q", "main")
    (v6 / "d.json").write_text(json.dumps(theirs, indent=1) + "\n")
    if extra:
        (v6 / "code.py").write_text("x = 3\n")
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "main moves"), _git(v6, "push", "-q", "origin", "main")
    wts = tmp_path / "wts"
    wts.mkdir()
    monkeypatch.setattr(churn, "V6", v6)
    monkeypatch.setattr(churn, "WT", wts)
    return v6, origin, wts


def test_the_gate_merges_a_json_only_conflict_and_pushes_it(churn, tmp_path, monkeypatch):
    v6, origin, wts = _json_conflict_repos(tmp_path, churn, monkeypatch, {"a": 1, "b": 2, "m": 5}, {"a": 1, "c": 3, "m": 5})
    monkeypatch.setattr(churn, "conflict_files", lambda n: ["d.json"])
    before = _git(origin, "rev-parse", "churn/7-x")
    assert churn.json_merge_pr(7, "churn/7-x") is True
    show = lambda ref, f: subprocess.run(["git", "-C", str(origin), "show", f"{ref}:{f}"], capture_output=True, text=True).stdout  # noqa: E731
    assert show("churn/7-x", "d.json") == json.dumps({"a": 1, "b": 2, "c": 3, "m": 5}, indent=1) + "\n"
    parents = _git(origin, "rev-list", "--parents", "-n", "1", "churn/7-x").split()
    assert parents[1] == before and parents[2] == _git(origin, "rev-parse", "main")  # a merge commit
    assert list(wts.iterdir()) == [] and "_jsonmerge" not in _git(v6, "worktree", "list")  # scratch tree removed


def test_the_gate_leaves_a_colliding_or_mixed_conflict_to_a_worker(churn, tmp_path, monkeypatch):
    v6, origin, wts = _json_conflict_repos(tmp_path, churn, monkeypatch, {"a": 1, "m": 6}, {"a": 1, "m": 7})
    monkeypatch.setattr(churn, "conflict_files", lambda n: ["d.json"])
    before = _git(origin, "rev-parse", "churn/7-x")
    assert churn.json_merge_pr(7, "churn/7-x") is False  # both sides changed m
    assert _git(origin, "rev-parse", "churn/7-x") == before and list(wts.iterdir()) == []
    monkeypatch.setattr(churn, "conflict_files", lambda n: ["d.json", "code.py"])
    assert churn.json_merge_pr(7, "churn/7-x") is False  # a hand-written file conflicts too: never touched
    monkeypatch.setattr(churn, "conflict_files", lambda n: None)
    assert churn.json_merge_pr(7, "churn/7-x") is False
    monkeypatch.setattr(churn, "JSON_MERGE", False)
    assert churn.json_merge_pr(7, "churn/7-x") is False


def test_a_conflict_github_refused_is_offered_to_the_json_merge_before_a_worker(churn):
    st = {"prs": [{"pr": 5180, "issue": 5100}], "queue": [], "running": []}
    snap = {"5180": {"state": "open", "head": "h1", "mergeable_state": "dirty", "labels": [], "branch": "churn/5100-x"}}
    asked = []
    out = churn.queue_pr_fixes(st, snap, update=lambda n: False, json_merge=lambda n, b: asked.append((n, b)) or True)
    assert out == ["jsonmerged:#5180"] and asked == [(5180, "churn/5100-x")] and st["queue"] == []
    assert "updated_from" not in st["prs"][0]  # new content: the review is not carried to the merged head
    st["prs"][0].pop("update_tried")
    out = churn.queue_pr_fixes(st, snap, update=lambda n: False, json_merge=lambda n, b: False)
    assert out == ["#5180"] and st["queue"][0]["pr"] == 5180  # not mechanical: a worker fixes it


def test_closeout_queues_no_next_slice_after_a_merged_part_of_followup(churn, monkeypatch):
    put(churn, focus=_focus(churn, monkeypatch))
    st = churn.load_state()
    assert churn.requeue_next_slice(st, {"pr": 1, "kind": "merged", "issue": 3799}, "more") is None
    assert st.get("queue", []) == []


def test_a_burst_is_slots_above_the_cap_and_the_old_ceiling_migrates_to_the_same_limit(churn):
    """Owner 2026-12-05: one setting each. rate.max_workers_burst 3 did nothing at max_workers 3 and had to be moved with it."""
    state = {"max_workers": 3, "max_opus": 1, "usage": {"rate": {"max_workers_burst": 3, "max_opus_burst": 2}}}
    churn.normalize_state(state)
    rate = state["usage"]["rate"]
    assert rate == {"workers_burst_extra": 0, "opus_burst_extra": 1}  # same ceilings as before: 3 workers, 2 Opus
    plan = {"mode": "surplus", "rate": {}, "sustain": 0}
    assert churn.worker_cap(state, plan, ["sonnet"]) == 3
    state["max_workers"], rate["workers_burst_extra"] = 4, 1
    assert churn.worker_cap(state, plan, ["sonnet"]) == 5 and churn.slot_ceiling(state, plan) == 5  # the burst follows the cap


def test_the_tick_period_comes_from_the_timer(churn, monkeypatch):
    churn._TICK_PERIOD.clear()
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: types.SimpleNamespace(stdout="{ OnCalendar=*-*-* *:00/15:00 ; next_elapse=x }"))
    assert churn.tick_period_s() == 900
    churn._TICK_PERIOD.clear()
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: None)  # no systemd, or a stubbed run: the default
    assert churn.tick_period_s() == churn.DEFAULT_TICK_PERIOD_S


def test_the_tick_status_lists_the_live_settings_the_skill_names(churn):
    text = churn.live_settings({"max_workers": 3, "max_opus": 1, "usage": {"pace": "off", "rate": {"workers_burst_extra": 0}}})
    assert "max_workers 3," in text and "rate.workers_burst_extra 0," in text and "pace off," in text
    assert f"stall_after_ticks {churn.STALL_AFTER}," in text and "tick_period_min 30," in text and f"file_cap {churn.FILE_CAP}," in text


# ---------------------------------------------------------------- the gate re-blesses golden-master-only conflicts (2026-12-09)
GM = ["tests/golden_master_audit/12_scan_output_snapshots/gpu_json.json",
      "tests/golden_master_zero_dep_audit/11_scan_db_snapshot/files.json"]


def rb_state(**kw):
    return {"prs": [{"pr": 9360, "issue": 9300}], "queue": [], "running": [], **kw}


def rb_pr(head="h1", ms="dirty", **kw):
    return {"9360": {**pr(ms=ms, head=head, branch="churn/9300-x"), **kw}}


def test_a_golden_master_only_conflict_is_left_to_the_gates_rebless_not_a_worker(churn):
    st = rb_state()
    assert churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: GM) == ["rebless:#9360"]
    assert st["queue"] == []
    due = st["auto_rebless"]["due"]["9360"]
    assert due["head"] == "h1" and due["branch"] == "churn/9300-x" and due["issue"] == 9300 and due["files"] == GM
    assert churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: GM) == [] and st["queue"] == []  # due: still no worker
    st["auto_rebless"]["running"] = {"run_id": "r", "pr": 9360, "head": "h1", "pid": 4242}
    st["auto_rebless"]["due"] = {}
    assert churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: GM) == [] and st["queue"] == []  # running: none either


def test_a_failed_mechanical_try_hands_the_same_head_to_a_worker_with_what_it_hit(churn):
    st = rb_state()
    churn.auto_rebless_record(st, 9360, "h1", "rebless-9360-x", "gates red", "pr_gates --fast rc 1: FAIL ruff")
    assert churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: GM) == ["#9360 (regenerate only)"]
    q = st["queue"][0]
    assert q["regen_only"] and q["model"] == "sonnet" and "crucible_check.py --update --yes" in q["task"]
    assert "rebless-9360-x) already tried this head: gates red (pr_gates --fast rc 1: FAIL ruff)" in q["task"]
    st = rb_state(auto_rebless=st["auto_rebless"])  # a new head is tried again by the gate
    assert churn.queue_pr_fixes(st, rb_pr(head="h2"), conflicts=lambda n: GM) == ["rebless:#9360"]


@pytest.mark.parametrize("files", [
    GM + ["gitgalaxy/core/detector.py"],  # a hand-written file too
    ["tests/golden_doom_rosetta/dartdoom.json.gz"],  # DOOM goldens need their ports named: the recipe, a worker
    None, [],  # unread or empty
])
def test_anything_but_golden_masters_alone_keeps_todays_worker(churn, files):
    st = rb_state()
    out = churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: files)
    assert out and not out[0].startswith("rebless:") and st["queue"] and "due" not in st.get("auto_rebless", {})


@pytest.mark.parametrize("kinds", [[], ["dirty"], ["infra", "main"]])
def test_the_needs_fix_label_a_conflict_brings_itself_does_not_keep_a_pr_out_of_the_lane(churn, kinds):
    st = rb_state()
    snap = rb_pr(labels=["shepherd:merge", "shepherd:needs-fix"])
    assert churn.queue_pr_fixes(st, snap, triage=lambda n: kinds, conflicts=lambda n: GM) == ["rebless:#9360"]
    assert st["queue"] == [] and "9360" in st["auto_rebless"]["due"]


@pytest.mark.parametrize("kinds", [None, ["real"], ["dirty", "real"]])
def test_a_conflict_with_a_real_or_unreadable_red_still_goes_to_a_worker(churn, kinds):
    st = rb_state()
    out = churn.queue_pr_fixes(st, rb_pr(labels=["shepherd:needs-fix"]), triage=lambda n: kinds, conflicts=lambda n: GM)
    assert out == ["#9360"] and "due" not in st.get("auto_rebless", {})
    assert "conflicts with main + shepherd:needs-fix" in st["queue"][0]["task"]


def test_a_sent_back_conflict_still_goes_to_a_worker(churn):
    st = rb_state(prs=[{"pr": 9360, "issue": 9300, "verdict": "send-back", "reviewed_head": "h1"}])
    out = churn.queue_pr_fixes(st, rb_pr(labels=["shepherd:needs-fix"]), triage=lambda n: [], conflicts=lambda n: GM)
    assert out == ["#9360"] and "due" not in st.get("auto_rebless", {})


def test_liveness_leaves_a_conflict_the_gate_will_handle_alone(churn, monkeypatch):
    monkeypatch.setattr(churn, "ci_in_flight", lambda head: False)
    snap = rb_pr(labels=["shepherd:merge", "shepherd:needs-fix"])
    base = {"prs": [{"pr": 9360, "issue": 9300, "verdict": "merge", "reviewed_head": "h1"}]}
    assert "orphan PR #9360" in churn.orphans(rb_state(**base), snap, [])
    due = {"due": {"9360": {"head": "h1"}}}
    assert churn.orphans(rb_state(**base, auto_rebless=due), snap, []) == {}  # the lane has it
    assert "orphan PR #9360" in churn.orphans(rb_state(**base, auto_rebless={"due": {"9360": {"head": "h0"}}}), snap, [])
    st = rb_state(**base, reports_pending=[{"issue": 9300}])  # a run on its issue is settling: the gate looks again
    assert "orphan PR #9360" not in churn.orphans(st, snap, [])


def test_a_red_pr_or_a_switched_off_lane_never_takes_the_mechanical_path(churn, monkeypatch):
    st = rb_state()
    out = churn.queue_pr_fixes(st, rb_pr(labels=["shepherd:needs-fix"]), triage=lambda n: ["real"], conflicts=lambda n: GM)
    assert out == ["#9360"] and "due" not in st.get("auto_rebless", {})
    monkeypatch.setattr(churn, "AUTO_REBLESS", False)
    st = rb_state()
    assert churn.queue_pr_fixes(st, rb_pr(), conflicts=lambda n: GM) == ["#9360 (regenerate only)"]


def test_a_pr_in_a_rebless_batch_or_looping_past_the_daily_cap_goes_to_the_worker(churn):
    st = rb_state(rebless={"batch": {"issue": 700, "prs": [9360], "at": iso_now(churn)}})
    assert not churn.auto_rebless_wanted(st, "9360", rb_pr()["9360"], GM)
    st = rb_state()
    for i in range(churn.AUTO_REBLESS_PER_PR_DAY):
        churn.auto_rebless_record(st, 9360, f"old{i}", f"r{i}", "pushed", new_head=f"new{i}")
    assert not churn.auto_rebless_wanted(st, "9360", rb_pr()["9360"], GM)  # it keeps re-conflicting: a worker judges it
    st["auto_rebless"]["history"][0]["t"] = "2026-01-01T00:00Z"
    assert churn.auto_rebless_wanted(st, "9360", rb_pr()["9360"], GM)


def test_the_record_books_one_try_per_head_and_a_push_holds_the_next_until_it_lands(churn):
    st = rb_state()
    st["auto_rebless"] = {"running": {"run_id": "r1", "pr": 9360, "head": "h1"}}
    churn.auto_rebless_record(st, 9360, "h1", "r1", "pushed", new_head="m1")
    bk = st["auto_rebless"]
    assert bk["running"] is None and bk["tried"]["9360"]["head"] == "h1" and bk["landing"]["pr"] == 9360
    assert bk["landing"]["head"] == "m1" and bk["history"][-1]["outcome"] == "pushed"
    churn.auto_rebless_record(st, 9360, "m1", "r2", "stopped", "churn.stop present")
    assert "9360" not in bk["tried"]  # stopped before it ran: this head is tried again after the stop lifts


def test_prune_drops_moved_closed_and_batched_due_prs_and_times_out_the_rest(churn):
    old = "2026-01-01T00:00Z"
    st = {"rebless": {"batch": {"prs": [3]}}, "auto_rebless": {"due": {
        "1": {"head": "a", "t": iso_now(churn)}, "2": {"head": "b", "t": iso_now(churn)},
        "3": {"head": "c", "t": iso_now(churn)}, "4": {"head": "d", "t": old}, "5": {"head": "e", "t": iso_now(churn)}}}}
    snap = {"1": pr(head="a2"), "2": pr(state="closed", head="b"), "3": pr(head="c"), "4": pr(head="d"), "5": pr(head="e")}
    notes = churn.auto_rebless_prune(st, snap)
    bk = st["auto_rebless"]
    assert list(bk["due"]) == ["5"]  # 1 moved, 2 closed, 3 joined the batch, 4 waited too long
    assert bk["tried"]["4"]["outcome"] == "waited too long" and "#4 waited over" in notes[0]


def test_prune_books_a_dead_runner_and_releases_the_landing_hold_when_its_pr_moves_on(churn):
    st = {"auto_rebless": {"running": {"run_id": "r9", "pr": 7, "head": "h7", "pid": -1},
                           "landing": {"pr": 8, "head": "m8", "t": iso_now(churn)}}}
    notes = churn.auto_rebless_prune(st, {"8": pr(head="m8", ms="blocked")})
    bk = st["auto_rebless"]
    assert bk["running"] is None and bk["tried"]["7"]["outcome"] == "crashed" and "crashed" in notes[0]
    assert bk["landing"]["pr"] == 8  # still open at the pushed head, CI running: the hold stays
    for snap in ({"8": pr(head="m8", state="closed", merged=True)}, {"8": pr(head="x9")}, {"8": pr(head="m8", ms="dirty")}):
        st["auto_rebless"]["landing"] = {"pr": 8, "head": "m8", "t": iso_now(churn)}
        churn.auto_rebless_prune(st, snap)
        assert "landing" not in st["auto_rebless"]  # merged / moved / conflicting again: the next one may go


@pytest.mark.parametrize("extra, b, why", [
    ({"workers_paused": "owner"}, {"verdict": "GREEN", "free_slots": 1}, "workers paused"),
    ({"auto_rebless": {"landing": {"pr": 8, "head": "m", "t": "x"}}}, {"verdict": "GREEN", "free_slots": 1}, "has not landed"),
    ({}, {"verdict": "YELLOW", "free_slots": 0}, "no free heavy slot"),
    ({"auto_rebless": {"running": {"run_id": "r", "pr": 3, "pid": 99}}}, {"verdict": "GREEN", "free_slots": 1}, "running r"),
])
def test_the_lane_holds_for_pause_landing_box_and_a_live_run(churn, extra, b, why):
    assert why in churn.auto_rebless_hold({**extra}, b)
    assert churn.auto_rebless_hold({}, {"verdict": "GREEN", "free_slots": 1}) is None


def test_the_lane_starts_the_oldest_due_pr_detached_and_books_it_before_the_spawn(churn, monkeypatch):
    green = {"verdict": "GREEN", "free_slots": 1}
    put(churn, auto_rebless={"due": {"20": {"head": "h20", "branch": "churn/2-x", "issue": 2, "files": GM, "t": "2026-12-09T02:00Z"},
                                     "10": {"head": "h10", "branch": "churn/1-x", "issue": 1, "files": GM, "t": "2026-12-09T01:00Z"}}})
    snap = {"10": pr(head="h10", branch="churn/1-x"), "20": pr(head="h20", branch="churn/2-x")}
    monkeypatch.setattr(churn, "now", lambda: churn.dt.datetime(2026, 12, 9, 3, tzinfo=churn.dt.timezone.utc))
    assert churn.auto_rebless_lane(green, snap, dry_run=True) == ["mechanical rebless of #10 (2 golden files conflict)"]
    spawned = []
    out = churn.auto_rebless_lane(green, snap, spawn=lambda unit, cmd, cwd, logf, props: spawned.append(cmd) or 4242)
    assert out == ["mechanical rebless of #10 (2 golden files conflict)"] and spawned[0][-2] == "_rebless"
    bk = churn.load_state()["auto_rebless"]
    rid = spawned[0][-1]
    assert bk["running"] == {"run_id": rid, "pr": 10, "head": "h10", "t": bk["running"]["t"], "pid": 4242}
    assert bk["tried"]["10"]["head"] == "h10" and list(bk["due"]) == ["20"]
    meta = json.loads((churn.RUNS / rid / "meta.json").read_text())
    assert meta["rebless_pr"] == 10 and meta["lane"] == "auto-rebless" and "pr" not in meta  # never a model fix run
    assert churn.auto_rebless_lane(green, snap, spawn=lambda *a: pytest.fail("one at a time")) == []


def test_a_pr_the_gate_is_reblessing_is_not_batched(churn):
    st = {"prs": [], "queue": [], "auto_rebless": {"running": {"run_id": "r", "pr": 101}}}
    owed = churn.rebless_owed(st, rb_snap(3), files=lambda n, h: {SNAPF}, conflicts=lambda n: [SNAPF])
    assert [(o["pr"], o["batchable"]) for o in owed] == [(100, True), (101, False), (102, True)]


def test_quality_counts_the_gates_reblesses_apart_from_model_fix_runs(churn, tmp_path):
    runs = tmp_path / "runs"
    for rid, t, outcome in (("rebless-1-a", "2026-10-15T02:00Z", "pushed"), ("rebless-2-a", "2026-10-15T03:00Z", "gates red"),
                            ("rebless-3-a", "2026-10-15T04:00Z", "stopped"), ("rebless-4-a", "2026-10-14T04:00Z", "pushed")):
        (runs / rid).mkdir(parents=True)
        (runs / rid / "meta.json").write_text(json.dumps({"run_id": rid, "lane": "auto-rebless", "rebless_pr": 1, "t": t}))
        (runs / rid / "result.json").write_text(json.dumps({"outcome": outcome}))
    q = churn.quality(churn.dt.date(2026, 10, 15), [], runs_dir=runs, files=lambda n: [], classify=lambda i: {})["quality"]
    assert q["mechanical"] == {"rebless": 1, "rebless_fallback": 1} and q["fix_runs"] == 0


def test_the_status_line_shows_the_lane(churn):
    st = {"auto_rebless": {"due": {"5": {}}, "landing": {"pr": 4}, "history": [{"t": iso_now(churn), "outcome": "pushed"},
                                                                                {"t": iso_now(churn), "outcome": "gates red"}]}}
    assert churn.auto_rebless_status_line(st) == ("mechanical rebless: 1 pushed, 1 left to workers in 24 h; due #5; "
                                                  "waiting for #4 to land")


FAKE_BLESS = '''import pathlib
text = "".join(pathlib.Path(f).read_text() for f in ("code.py", "other.py") if pathlib.Path(f).exists())
for d in ("tests/golden_master_audit", "tests/golden_master_zero_dep_audit"):
    pathlib.Path(d).mkdir(parents=True, exist_ok=True)
    pathlib.Path(d, "snap.json").write_text(text)
'''


def _golden_conflict_repos(tmp_path, churn, monkeypatch, pr_code=None):
    """origin (bare) + V6 clone: main and PR branch churn/7-x both re-blessed snap.json for different code changes."""
    origin, v6 = tmp_path / "origin.git", tmp_path / "v6"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(v6)], check=True, capture_output=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        _git(v6, "config", k, v)
    _git(v6, "checkout", "-q", "-b", "main")
    box = v6 / "tests/tools/box"
    box.mkdir(parents=True)
    for name in ("golden-lock.sh", "heavy-run.sh"):
        (box / name).write_text('#!/bin/sh\nexec "$@"\n')
        (box / name).chmod(0o755)
    (v6 / "tests/tools/crucible_check.py").write_text(FAKE_BLESS)
    (v6 / "tests/tools/pr_gates.py").write_text("import os, sys\nsys.exit(int(os.environ.get('FAKE_GATES_RC', '0')))\n")
    (v6 / "code.py").write_text("x = 1\n")

    def bless():
        subprocess.run([churn.sys.executable, "tests/tools/crucible_check.py"], cwd=v6, check=True)
    bless()
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "base"), _git(v6, "push", "-q", "origin", "main")
    _git(v6, "checkout", "-q", "-b", "churn/7-x")
    (v6 / "other.py").write_text("y = 2\n")
    if pr_code:
        (v6 / "code.py").write_text(pr_code)
    bless()
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "pr"), _git(v6, "push", "-q", "origin", "churn/7-x")
    head = _git(v6, "rev-parse", "HEAD")
    _git(v6, "checkout", "-q", "main")
    (v6 / "code.py").write_text("x = 3\n")
    bless()
    _git(v6, "add", "-A"), _git(v6, "commit", "-q", "-m", "main moves"), _git(v6, "push", "-q", "origin", "main")
    wts = tmp_path / "wts"
    wts.mkdir()
    monkeypatch.setattr(churn, "V6", v6)
    monkeypatch.setattr(churn, "WT", wts)
    monkeypatch.setattr(churn, "SELFSCAN_PY", churn.sys.executable)
    monkeypatch.setattr(churn, "nudge_tick", lambda: None)
    # the run fetches GitHub's pull/<n>/head ref: a plain repo has none, so point one at the branch
    _git(origin, "update-ref", "refs/pull/7/head", "refs/heads/churn/7-x")
    return v6, origin, wts, head


def _rebless_meta(churn, wts, head, rid="rebless-7-t"):
    rd = churn.RUNS / rid
    rd.mkdir(parents=True)
    meta = {"run_id": rid, "lane": "auto-rebless", "rebless_pr": 7, "pr_branch": "churn/7-x", "head": head, "issue": 1,
            "files": [], "t": churn.iso(churn.now()), "worktree": str(wts / f"_{rid}")}
    (rd / "meta.json").write_text(json.dumps(meta))
    return rid


def test_the_rebless_run_merges_main_reblesses_and_pushes_a_merge_commit(churn, tmp_path, monkeypatch):
    _, origin, wts, head = _golden_conflict_repos(tmp_path, churn, monkeypatch)
    rid = _rebless_meta(churn, wts, head)
    put(churn, auto_rebless={"running": {"run_id": rid, "pr": 7, "head": head}})
    churn.cmd_rebless_run(argparse.Namespace(run_id=rid))
    res = json.loads((churn.RUNS / rid / "result.json").read_text())
    assert res["outcome"] == "pushed", res
    for leg in ("golden_master_audit", "golden_master_zero_dep_audit"):  # both sides' code, blessed once
        assert _git(origin, "show", f"churn/7-x:tests/{leg}/snap.json") == "x = 3\ny = 2"
    parents = _git(origin, "rev-list", "--parents", "-n", "1", "churn/7-x").split()
    assert parents[1] == head and parents[2] == _git(origin, "rev-parse", "main")  # an ordinary merge commit, not forced
    bk = churn.load_state()["auto_rebless"]
    assert bk["running"] is None and bk["landing"]["head"] == parents[0] and bk["history"][-1]["outcome"] == "pushed"
    assert list(wts.iterdir()) == []  # scratch tree removed


@pytest.mark.parametrize("why", ["hand", "gates", "moved"])
def test_the_rebless_run_never_pushes_when_anything_is_off(churn, tmp_path, monkeypatch, why):
    _, origin, wts, head = _golden_conflict_repos(tmp_path, churn, monkeypatch,
                                                  pr_code="x = 2\n" if why == "hand" else None)
    if why == "gates":
        monkeypatch.setenv("FAKE_GATES_RC", "1")
    rid = _rebless_meta(churn, wts, "0000000000000000" if why == "moved" else head)
    churn.cmd_rebless_run(argparse.Namespace(run_id=rid))
    res = json.loads((churn.RUNS / rid / "result.json").read_text())
    assert res["outcome"] == {"hand": "not golden-only", "gates": "gates red", "moved": "moved"}[why]
    assert _git(origin, "rev-parse", "churn/7-x") == head and list(wts.iterdir()) == []  # PR branch untouched
    if why == "hand":
        assert "code.py" in res["detail"]


def test_a_partial_slice_another_host_already_noted_is_deleted(churn, monkeypatch):
    mine = {"id": 20, "created_at": "2026-12-25T13:47:00Z", "body": '#9 merged: a partial slice of [c:ab] "x" (promoter-bot)'}
    calls = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    for earlier, dropped in (([], False), ([{"id": 10, "body": mine["body"]}], True),
                             ([{"id": 10, "body": "#8 merged: a partial slice of [c:ab]"}], False),
                             ([{"id": 30, "body": mine["body"]}], False)):  # the later one is the other host's to drop
        calls.clear()
        monkeypatch.setattr(churn, "gh_json", lambda path, e=earlier: [*e, mine])
        assert churn.drop_repeat_comment(4, json.dumps(mine)) is dropped
        assert [c[-1] for c in calls] == ([f"repos/{churn.REPO}/issues/comments/20"] if dropped else [])
    assert churn.drop_repeat_comment(4, "{}") is False


def test_a_pr_a_golden_group_could_not_finish_gets_a_worker_told_not_to_bless(churn):
    for branch, draft in (("churn/70-x", False), ("golden-group/7-ab12", True)):
        st = {"prs": [], "queue": [], "running": []}
        snap = {"7": {"state": "open", "head": "h7", "branch": branch, "labels": ["golden:owed", churn.GROUP_FIX],
                      "mergeable_state": "blocked", "draft": draft}}
        assert churn.queue_pr_fixes(st, snap, triage=lambda n: 1 / 0) == ["#7"]
        assert "golden:needs-fix" in st["queue"][0]["task"] and "Do not bless" in st["queue"][0]["task"]


def test_an_owed_pr_waiting_for_its_group_gets_no_worker(churn):
    st = {"prs": [], "queue": [], "running": []}
    snap = {"7": {"state": "open", "head": "h7", "branch": "churn/70-x", "labels": ["golden:owed", "shepherd:merge"], "mergeable_state": "blocked"}}
    assert churn.queue_pr_fixes(st, snap, triage=lambda n: 1 / 0) == [] and st["queue"] == []
    assert churn.rebless_owed(st, snap, files=lambda n, h: {"gitgalaxy/core/detector.py"}) == []
