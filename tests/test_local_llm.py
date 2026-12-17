"""Tests for the local (Ollama) model backend and its shadow log (owner 2026-12-17).

In its own file so that branches adding tests do not all append to test_churn.py and conflict with each other.
No test talks to a real Ollama or GitHub: local_llm, run and gh_json are stubbed.
"""

from __future__ import annotations

import argparse
import json
import subprocess

from test_churn import churn  # noqa: F401  (the fixture)


def test_is_local_names(churn):
    assert churn.is_local("local") and churn.is_local("local:qwen3.5:9b")
    assert not churn.is_local("haiku") and not churn.is_local(None) and not churn.is_local("")


def test_local_llm_posts_json_mode_and_reads_the_reply(churn, monkeypatch):
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"message": {"content": '{"ok": true}'}}).encode()

    def fake_open(req, timeout):
        seen["url"], seen["body"], seen["timeout"] = req.full_url, json.loads(req.data), timeout
        return Reply()

    monkeypatch.setattr(churn.urllib.request, "urlopen", fake_open)
    assert churn.local_llm("hi", "local:qwen3.5:9b") == '{"ok": true}'
    assert seen["url"].endswith("/api/chat") and seen["body"]["model"] == "qwen3.5:9b"
    assert seen["body"]["format"] == "json" and seen["body"]["think"] is False and seen["body"]["stream"] is False
    churn.local_llm("hi")
    assert seen["body"]["model"] == "gemma4:12b"


def test_local_llm_down_is_none(churn, monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(churn.urllib.request, "urlopen", boom)
    assert churn.local_llm("hi") is None


def test_ask_model_uses_local_then_falls_back_to_claude(churn, monkeypatch):
    calls = []
    monkeypatch.setattr(churn, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(
        cmd, 0, json.dumps({"result": "from claude"}), ""))
    monkeypatch.setattr(churn, "local_llm", lambda p, m=None, timeout=None: "from gemma")
    assert churn.ask_model("local", "x") == "from gemma" and not calls
    monkeypatch.setattr(churn, "local_llm", lambda p, m=None, timeout=None: None)
    assert churn.ask_model("local", "x") == "from claude"
    assert calls[-1][calls[-1].index("--model") + 1] == "haiku"  # the configured fallback
    assert churn.ask_model("sonnet", "x") == "from claude" and calls[-1][calls[-1].index("--model") + 1] == "sonnet"


def test_classify_causes_runs_on_the_local_model(churn, monkeypatch):
    monkeypatch.setattr(churn, "local_llm", lambda p, m=None, timeout=None: '{"a": "env", "b": "nonsense"}')
    monkeypatch.setattr(churn, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no claude call")))
    assert churn.classify_causes([{"id": "a"}, {"id": "b"}], model="local") == {"a": "env"}


def test_lesson_grades_run_on_the_local_model(churn, monkeypatch):
    monkeypatch.setattr(churn, "local_llm", lambda p, m=None, timeout=None: '{"1": {"grade": "keep", "why": "w"}}')
    assert churn.ask_lesson_grades([{"id": "1"}], model="local") == {"1": {"grade": "keep", "why": "w"}}


def _shadow_setup(churn, monkeypatch, reply, issue_state="open"):
    monkeypatch.setitem(churn.LOCAL_CFG, "shadow", ["followup"])
    monkeypatch.setattr(churn, "gh_json", lambda path: {"state": issue_state, "title": "T", "body": "- [ ] a"}
                        if "/issues/" in path else {"title": "P", "body": "Part of #7. Checklist: partial"})
    monkeypatch.setattr(churn, "local_llm", lambda p, m=None, timeout=None: reply)
    churn.save_state({"followups": [{"pr": 11, "kind": "merged", "issue": 7, "since": "2026-12-17T00:00Z"},
                                    {"pr": 12, "kind": "closed", "issue": 8, "since": "2026-12-17T00:00Z"}]})


def test_shadow_is_off_by_default(churn, monkeypatch):
    monkeypatch.setattr(churn, "local_llm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no local call")))
    churn.save_state({"followups": [{"pr": 11, "kind": "merged", "issue": 7}]})
    assert churn.shadow_followups(churn.load_state()) == []
    assert not churn.LOCAL_SHADOW.exists()


def test_shadow_judges_merged_followups_once_and_pairs_with_claude(churn, monkeypatch):
    _shadow_setup(churn, monkeypatch, '{"decision": "open", "next": "do b", "why": "a left"}')
    notes = churn.shadow_followups(churn.load_state())
    assert notes == ["local shadow followup #11: open"]  # the closed-unmerged followup is not judged
    assert churn.shadow_followups(churn.load_state()) == []  # marked: never judged twice
    assert [f.get("shadowed") for f in churn.load_state()["followups"]] == [True, None]
    churn.cmd_followup(argparse.Namespace(number=11, note="checklist line b left", next="do b", closed=False))
    rep = churn.shadow_report()["followup"]
    assert rep["paired"] == 1 and rep["agreement"] == 1.0 and rep["chance"] == 1.0 and rep["disagreements"] == []


def test_shadow_report_counts_a_disagreement(churn, monkeypatch):
    _shadow_setup(churn, monkeypatch, '{"decision": "close", "next": "", "why": "all done"}')
    churn.shadow_followups(churn.load_state())
    churn.cmd_followup(argparse.Namespace(number=11, note="b is left", next="do b", closed=False))
    rep = churn.shadow_report()["followup"]
    assert rep["agreement"] == 0.0 and rep["confusion"] == {"local close / claude open": 1}
    assert rep["disagreements"][0]["local_why"] == "all done"


def test_shadow_skips_bad_answers_and_closed_issues(churn, monkeypatch):
    _shadow_setup(churn, monkeypatch, "not json")
    assert churn.shadow_followups(churn.load_state()) == ["local shadow followup #11: skipped (no usable answer)"]
    _shadow_setup(churn, monkeypatch, '{"decision": "open"}', issue_state="closed")
    assert churn.shadow_followups(churn.load_state()) == ["local shadow followup #11: skipped (issue already closed)"]
    assert churn.shadow_report()["followup"]["paired"] == 0
