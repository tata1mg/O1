"""The PRD against itself: which model items are kept, the operator's decisions, and what reaches prd.md."""

import json
import subprocess
import threading
import time

from rfc_agent import status
from rfc_agent.scope import confirm, prd_check

PRD = ("---\ntitle: T\n---\n## Build\nEach test is **already mapped** to a body\\_system, so it fills.\n"
       "## List\nThe catalogue mapping is “not in” yet\n")
A, B = "Each test is already mapped to a body_system", 'The catalogue mapping is "not in" yet'
ISSUE = {"id": 1, "quote_a": A, "section_a": "Build", "quote_b": B, "section_b": "", "why": "w", "question": "Q?"}


def _claude(reply: str, monkeypatch) -> dict:
    sent = {}

    def run(argv, **k):
        sent["prompt"] = k["input"]
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": reply, "total_cost_usd": 0.03}), "")

    monkeypatch.delenv("RFC_AGENT_NO_REAL_CLAUDE", raising=False)
    monkeypatch.setattr(prd_check.conflicts.subprocess, "run", run)
    monkeypatch.setattr("rfc_agent.scope.context._on_axon", lambda cfg: False)
    return sent


def test_quotes_match_through_markdown_and_curly_quotes_and_invented_ones_are_dropped():
    raw = [{"quote_a": A, "quote_b": B}, {"quote_a": B, "quote_b": A},  # the same pair twice
           {"quote_a": A, "quote_b": "The mapping was deleted last year"}, {"quote_a": A, "quote_b": A},
           {"quote_a": A, "quote_b": "yet"}, {"quote_a": A}, "junk"]
    got = prd_check._clean(raw, PRD)
    assert [(i["id"], i["quote_a"], i["quote_b"]) for i in got] == [(1, A, B)]


def test_detect_reads_the_reply_and_tells_the_model_what_the_operator_settled(monkeypatch):
    sent = _claude(json.dumps({"issues": [{"quote_a": A, "quote_b": B}]}), monkeypatch)
    got = prd_check.detect(PRD, "reuse the old mapping", None)
    assert got["ok"] and got["cost_usd"] == 0.03 and len(got["issues"]) == 1
    assert "reuse the old mapping" in sent["prompt"] and "title: T" not in sent["prompt"]


def test_detect_failure_is_reported_not_raised(monkeypatch):
    _claude("no idea", monkeypatch)
    got = prd_check.detect(PRD, "", None)
    assert not got["ok"] and "no issues JSON" in got["error"]


def test_each_decision_is_written_for_the_later_stages():
    assert f'"{A}" (Build) holds' in prd_check.section([ISSUE], [{"id": 1, "choice": "a"}])
    assert f'"{B}" holds' in prd_check.section([ISSUE], [{"id": 1, "choice": "b"}])
    assert 'ruled by the operator**: "x"' in prd_check.section([ISSUE], [{"id": 1, "choice": "custom", "text": "x"}])
    for undecided in ([], [{"id": 1, "choice": "code"}], [{"id": 1, "choice": "custom", "text": ""}]):
        assert "SETTLE FROM CODE**: Q?" in prd_check.section([ISSUE], undecided)
    assert prd_check.section([], []) == ""


def test_file_mode_asks_and_returns_clean_decisions(tmp_path, capsys):
    def go():
        while not (tmp_path / confirm.PRD_CONFLICTS_PROPOSAL).exists():
            time.sleep(0.02)
        (tmp_path / confirm.PRD_CONFLICTS_ANSWERS).write_text(json.dumps({"decisions": [
            {"id": 1, "choice": "bogus"}, {"id": 9, "choice": "a"}]}))

    t = threading.Thread(target=go, daemon=True)
    t.start()
    got = confirm.ask_prd_conflicts([ISSUE], tmp_path, use_file=True, timeout_s=10)
    t.join()
    assert got == [{"id": 1, "choice": "code", "text": ""}]
    m = status._WAITING.search(capsys.readouterr().err.strip())
    assert m and m.group(1) in status._WAIT_WORDS  # /rfc status can name the wait
