"""Checklist boxes stay ticked (owner 2026-12-31): the precheck asks for the report, two sweeps tick what settle_check
does not see."""

from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest
from test_churn import churn, put  # noqa: F401  (the fixture)

BODY = "- [ ] first part\n- [x] old part (#3)\n- [ ] second part\n"


class Hub:
    """GitHub stand-in: issue bodies by number, one list of closed PRs; a PATCH changes the body."""

    def __init__(self, mod, monkeypatch, issues, prs=()):
        self.issues, self.prs, self.fail, self.patched = dict(issues), list(prs), set(), []
        monkeypatch.setattr(mod, "gh_json", self.get)
        monkeypatch.setattr(mod, "run", self.run)

    def get(self, path):
        if "/pulls?" in path:
            return self.prs
        n = int(path.rsplit("/", 1)[1])
        if n not in self.issues:
            raise RuntimeError("404")
        return {"number": n, "body": self.issues[n]}

    def run(self, cmd, **kw):
        n = int(cmd[4].rsplit("/", 1)[1])
        if n in self.fail:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        self.issues[n] = json.loads(kw["input"])["body"]
        self.patched.append(n)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")


def landed(mod, n, body, ref="feat/x", merged=True, hours=3, title="t"):
    at = mod.iso(mod.now() - dt.timedelta(hours=hours))
    return {"number": n, "title": title, "body": body, "head": {"ref": ref}, "closed_at": at, "merged_at": at if merged else None}


def test_a_pr_that_says_nothing_about_its_checklist_is_sent_back(churn, monkeypatch):
    Hub(churn, monkeypatch, {4: BODY, 5: "no list", 6: "- [x] all\n"})
    k = churn.check_key("first part")
    probs = churn.checklist_problems({"issue": 4}, "Part of #4.")
    assert len(probs) == 1 and f"[c:{k}] first part" in probs[0] and "old part" not in probs[0]
    for said in (f"Checklist: done [c:{k}]", f"Checklist: partial [c:{k}] -- x", "Checklist: none -- docs only"):
        assert churn.checklist_problems({"issue": 4}, f"Part of #4. {said}") == []
    assert churn.checklist_problems({"issue": 4}, "Part of #4. Checklist: partial [c:none] -- x")  # no such key
    assert churn.checklist_problems({"issue": 4}, "Part of #4. Checklist: done [c:deadbeef]")  # nor this one
    assert churn.checklist_problems({"issue": 4}, "Part of #4. Checklist: none")  # none needs its why
    ticked_since = f"Checklist: done [c:{churn.check_key('old part')}]"  # a sibling's merge ticked it meanwhile
    assert churn.checklist_problems({"issue": 4}, ticked_since) == []
    for n in (5, 6, 99):  # no list, all ticked, unreadable
        assert churn.checklist_problems({"issue": n}, "x") == []
    assert churn.checklist_problems({}, "x") == [] and churn.checklist_problems({"issue": 4}, "") == []


def test_a_pr_that_closes_an_issue_accounts_for_every_line(churn, monkeypatch):
    Hub(churn, monkeypatch, {4: BODY, 8: "- [ ] other\n"})
    a, b = churn.check_key("first part"), churn.check_key("second part")
    one = churn.checklist_problems({"issue": 4}, f"Closes #4.\nChecklist: done [c:{a}]")
    assert len(one) == 1 and f"[c:{b}]" in one[0] and f"[c:{a}]" not in one[0]
    assert churn.checklist_problems({"issue": 4}, f"Closes #4.\nChecklist: partial [c:{a}] -- x\nChecklist: done [c:{b}]")
    assert churn.checklist_problems({"issue": 4}, f"Closes #4.\nChecklist: done [c:{a}]\nChecklist: done [c:{b}]") == []
    assert "#8" in churn.checklist_problems({"issue": 4}, "Fixes #8. Checklist: none -- other issue")[0]


def test_the_precheck_and_selfcheck_carry_it(churn, monkeypatch):
    monkeypatch.setattr(churn, "checklist_problems", lambda meta, body: ["CHECKLIST"])
    monkeypatch.setattr(churn, "engine_check_problem", lambda meta: "")
    ok = subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: ok)
    assert "CHECKLIST" in churn.precheck_problems({"worktree": "/x", "issue": 4}, "b", gates=lambda: ok)
    assert "checklist lines" in churn.SELFCHECK_NOTE


def test_the_sweep_ticks_for_every_landed_pr(churn, monkeypatch):
    a, b = churn.check_key("first part"), churn.check_key("second part")
    hub = Hub(churn, monkeypatch, {4: BODY, 5: BODY, 6: BODY, 7: BODY}, [
        landed(churn, 20, f"Closes #4.\nChecklist: done [c:{a}]"),  # a headed session's PR, and it closed its issue
        landed(churn, 21, f"Part of #5, #6 and #99.\nChecklist: done [c:{b}]"),  # #99 is unreadable: retried, #5 and #6 ticked
        landed(churn, 22, f"Part of #7.\nChecklist: done [c:{a}]", merged=False),  # a golden group's member
        landed(churn, 23, "<!-- golden-group:member pr=22 sha=ab -->", ref="golden-group/1"),
        landed(churn, 24, f"Part of #7.\nChecklist: done [c:{b}]", merged=False),  # closed without landing
    ])
    put(churn)
    notes = churn.tick_landed_prs(churn.load_state())
    assert "- [x] first part (#20)" in hub.issues[4] and "- [ ] second part" in hub.issues[4]
    assert "- [x] second part (#21)" in hub.issues[5] and "- [x] second part (#21)" in hub.issues[6]
    assert "- [x] first part (#22)" in hub.issues[7] and "- [ ] second part" in hub.issues[7]
    assert any("PR #21 failed" in x for x in notes)
    st = churn.load_state()
    assert set(st["tick_sweep"]["seen"]) == {20, 22, 23}
    assert churn.tick_landed_prs(st) == []  # not again within TICK_SWEEP_MIN
    st["tick_sweep"]["t"] = None
    hub.patched.clear()
    churn.tick_landed_prs(st)
    assert hub.patched == []  # and a second pass changes nothing


def test_the_sweep_leaves_fresh_and_watched_prs_to_settle_check(churn, monkeypatch):
    a = churn.check_key("first part")
    done = f"Part of #4.\nChecklist: done [c:{a}]"
    hub = Hub(churn, monkeypatch, {4: BODY}, [landed(churn, 30, done, hours=0), landed(churn, 31, done)])
    put(churn, prs=[{"number": 31, "issue": 4}])
    assert churn.tick_landed_prs(churn.load_state()) == [] and not hub.patched
    assert churn.load_state()["tick_sweep"]["seen"] == []  # both are looked at again


def test_a_failed_write_is_retried(churn, monkeypatch):
    hub = Hub(churn, monkeypatch, {4: BODY}, [landed(churn, 20, f"Part of #4.\nChecklist: done [c:{churn.check_key('first part')}]")])
    hub.fail.add(4)
    put(churn)
    assert "failed" in churn.tick_landed_prs(churn.load_state())[0]
    assert churn.load_state()["tick_sweep"]["seen"] == []


@pytest.mark.parametrize(("text", "want"), [
    ("`CALL-C-001` c: a call (`call:name`)", "supported on main"),
    ("`CALL-C-002` c: a pointer **false edge today**", "ruled out of contract on main"),
    ("**c calls** (2%): #7: CALL-C-001, CALL-C-002 (`x`) <!--gp:7/c/calls@ab-->", "supported / ruled out of contract on main"),
    ("**c calls** (2%): #7: CALL-C-001, CALL-C-003 (`x`) <!--gp:7/c/calls-->", None),  # one is still a gap
    ("**c calls** (2%): #7: CALL-C-001 and 1 more (`x`) <!--gp:7/c/calls-->", None),  # not every case is named
    ("**c calls** (2%): probe: write cases like CALL-C-001 <!--gp:probe/c/calls-->", None),
    ("`CALL-C-009` c: not in the catalog", None),
    ("write the docs for CALL-C-001", None),  # cites a case, is not one
])
def test_which_lines_the_case_sweep_ticks(churn, text, want):
    assert churn.case_note(text, {"CALL-C-001": "supported", "CALL-C-002": "out-of-contract", "CALL-C-003": "gap"}) == want


def test_the_case_sweep_skips_held_lines_and_runs_once_a_day(churn, monkeypatch):
    one, two = "`CALL-C-001` c: a", "`CALL-C-002` c: b"
    hub = Hub(churn, monkeypatch, {4: f"- [ ] {one}\n- [ ] {two}\n"})
    monkeypatch.setattr(churn, "open_issues", lambda: [{"number": 4, "body": hub.issues[4]}])
    monkeypatch.setattr(churn, "case_statuses", lambda: {"CALL-C-001": "supported", "CALL-C-002": "supported"})
    put(churn, queue=[{"issue": 4, "model": "sonnet", "needs_owner": False, "task": f"do [c:{churn.check_key(two)}]"}])
    assert len(churn.tick_settled_cases(churn.load_state())) == 1
    assert f"- [x] {one} (supported on main)" in hub.issues[4] and f"- [ ] {two}" in hub.issues[4]
    assert churn.tick_settled_cases(churn.load_state()) == [] and hub.patched == [4]


def test_case_statuses_reads_both_toml_quotes(churn, monkeypatch):
    text = "id = \"CALL-C-001\"\nstatus = \"supported\"\nid = 'CALL-ASM-003'\nstatus = 'gap'\nstatus = \"stray\"\n"
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, text, ""))
    assert churn.case_statuses() == {"CALL-C-001": "supported", "CALL-ASM-003": "gap"}
