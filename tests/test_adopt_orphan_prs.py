"""Tests for adopt_orphan_prs (2026-12-20): a PR on a churn/<issue>- branch that this host never launched -- so
reap() never watches it -- is invisible to review-then-merge forever otherwise. In its own file so that branches
adding tests do not all append to test_churn.py and conflict with each other.
"""

from __future__ import annotations

import datetime as dt

import pytest
from test_churn import churn  # noqa: F401  (the fixture)


class _OrphanGH:
    """A fake GitHub: a list of open PRs, each on a plain or churn/<issue>- branch."""

    def __init__(self, prs):
        self.prs = prs

    def gh(self, path):
        assert path.startswith("repos/o/r/pulls?state=open")
        return self.prs


def _pr(number, ref, age_h=1.0):
    created = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"number": number, "head": {"ref": ref}, "created_at": created}


@pytest.fixture(autouse=True)
def _repo(churn, monkeypatch):
    monkeypatch.setattr(churn, "REPO", "o/r")


def test_an_old_enough_orphan_churn_branch_pr_is_adopted(churn):
    g = _OrphanGH([_pr(11544, "churn/11321-20261219T1842Z")])
    [line] = churn.adopt_orphan_prs({"running": []}, g.gh)
    assert "#11544" in line and "#11321" in line
    assert churn.load_state()["prs"] == [{"number": 11544, "issue": 11321,
                                           "note": "adopted: open churn/ branch PR this host never launched"}]


def test_a_non_churn_branch_is_never_adopted(churn):
    g = _OrphanGH([_pr(9, "feature/not-a-worker-branch")])
    assert churn.adopt_orphan_prs({"running": []}, g.gh) == []
    assert churn.load_state().get("prs", []) == []


def test_a_pr_already_known_is_not_readopted(churn):
    with churn.edit_state() as st:
        st["prs"] = [{"number": 11544, "issue": 11321, "reviewed_head": "abc", "verdict": "merge"}]
    g = _OrphanGH([_pr(11544, "churn/11321-20261219T1842Z")])
    assert churn.adopt_orphan_prs({"running": []}, g.gh) == []
    assert churn.load_state()["prs"] == [{"number": 11544, "issue": 11321, "reviewed_head": "abc", "verdict": "merge"}]


def test_a_live_run_on_the_same_issue_holds_off_adoption(churn):
    """A worker still running on #11321 may be about to open or claim this PR itself: wait for it to finish."""
    g = _OrphanGH([_pr(11544, "churn/11321-20261219T1842Z")])
    state = {"running": [{"run_id": "11321-20261219T1842Z", "issue": 11321, "pid": 1}]}
    assert churn.adopt_orphan_prs(state, g.gh) == []
    assert churn.load_state().get("prs", []) == []


def test_a_pr_opened_too_recently_waits_a_tick(churn):
    g = _OrphanGH([_pr(11544, "churn/11321-20261219T1842Z", age_h=0.01)])
    assert churn.adopt_orphan_prs({"running": []}, g.gh) == []
    assert churn.load_state().get("prs", []) == []


def test_two_orphans_are_both_adopted_and_the_rest_are_ignored(churn):
    g = _OrphanGH([
        _pr(11544, "churn/11321-20261219T1842Z"),
        _pr(11557, "churn/11323-20261219T2315Z-c1"),  # a continuation branch still matches churn/<issue>-
        _pr(11438, "dependabot/github_actions/x"),
    ])
    lines = churn.adopt_orphan_prs({"running": []}, g.gh)
    assert len(lines) == 2
    nums = {p["number"] for p in churn.load_state()["prs"]}
    assert nums == {11544, 11557}


def test_a_golden_groups_pr_is_adopted_only_when_it_needs_a_fix(churn):
    pr = _pr(50, "golden-group/7-ab12cd34")
    assert churn.adopt_orphan_prs({"running": []}, _OrphanGH([pr]).gh) == []
    pr["labels"] = [{"name": churn.GROUP_FIX}]
    [line] = churn.adopt_orphan_prs({"running": []}, _OrphanGH([pr]).gh)
    assert "#50" in line and churn.load_state()["prs"][0]["issue"] == 50
