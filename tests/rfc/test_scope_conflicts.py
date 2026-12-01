"""Instructions vs the PRD: detection (model output parsing), the operator's decisions, and what reaches prd.md."""

import json
import subprocess
import threading
import time

from rfc_agent.scope import cli as scope_cli
from rfc_agent.scope import confirm, conflicts

CONFLICTS = [
    {"id": 1, "instruction": "include the native apps", "prd_quote": "This phase is mWeb only.",
     "prd_section": "Summary", "why": "scope differs", "in_instructions": True},
    {"id": 2, "instruction": "one card per booking", "prd_quote": "Reports are shown per patient.",
     "prd_section": "", "why": "count differs", "in_instructions": False},
]
INSTRUCTIONS = "Use the existing CTAs array and include the native apps. Keep it small."


def test_the_reply_is_read_from_prose_and_code_fences():
    reply = 'Here you go:\n```json\n{"conflicts": [{"instruction": "a b", "prd_quote": "c d", "why": "w"}]}\n```'
    got = conflicts._clean(conflicts._json_object(reply)["conflicts"], "do a b now")
    assert got == [{"id": 1, "instruction": "a b", "prd_quote": "c d", "prd_section": "", "why": "w",
                    "in_instructions": True}]
    assert conflicts._json_object("no json here") is None


def test_items_without_words_from_both_sides_are_dropped_and_the_list_is_capped():
    many = [{"instruction": f"i{n}", "prd_quote": "q"} for n in range(9)]
    raw = [{"instruction": "x"}, {"prd_quote": "y"}, "junk"] + many
    got = conflicts._clean(raw, "")
    assert len(got) == conflicts.MAX_CONFLICTS and [c["id"] for c in got] == list(range(1, 7))


def test_instruction_wins_keeps_the_instructions_and_notes_the_override():
    eff, section = conflicts.apply(INSTRUCTIONS, CONFLICTS[:1], [])
    assert eff == INSTRUCTIONS
    assert "overridden" in section and "This phase is mWeb only." in section


def test_prd_wins_cuts_the_contradicting_words_from_the_instructions():
    eff, section = conflicts.apply(INSTRUCTIONS, CONFLICTS, [{"id": 1, "choice": "prd"}])
    assert "native apps" not in eff and "existing CTAs array" in eff
    assert "stands" in section and "not to be followed" in section
    assert "overridden" in section  # conflict 2 had no decision: the instruction wins


def test_an_own_ruling_replaces_the_instruction_and_is_recorded():
    eff, section = conflicts.apply(INSTRUCTIONS, CONFLICTS[:1], [{"id": 1, "choice": "custom", "text": "apps later"}])
    assert "native apps" not in eff and 'ruled by the operator**: "apps later"' in section


def test_prd_text_carries_instructions_then_the_decisions():
    prd = "---\ntitle: T\n---\n\n## Summary\nbody\n"
    out = scope_cli._with_instructions(prd, "keep it small", "## Conflicts resolved by the operator\n\n- x\n")
    assert out.index("keep it small") < out.index("Conflicts resolved") < out.index("## Summary")
    only = scope_cli._with_instructions(prd, "", "## Conflicts resolved by the operator\n\n- x\n")
    assert "Run instructions from the operator" not in only and "Conflicts resolved" in only


def test_file_mode_returns_one_clean_decision_per_conflict(tmp_path):
    def go():
        prop = tmp_path / confirm.CONFLICTS_PROPOSAL
        while not prop.exists():
            time.sleep(0.02)
        assert [c["id"] for c in json.loads(prop.read_text())["conflicts"]] == [1, 2]
        (tmp_path / confirm.CONFLICTS_ANSWERS).write_text(json.dumps({"decisions": [
            {"id": 1, "choice": "prd"}, {"id": 2, "choice": "bogus", "text": "x"}, {"id": 9, "choice": "prd"}]}))

    t = threading.Thread(target=go, daemon=True)
    t.start()
    got = confirm.ask_conflicts(CONFLICTS, tmp_path, use_file=True, timeout_s=10)
    t.join()
    assert got == [{"id": 1, "choice": "prd", "text": ""}, {"id": 2, "choice": "instruction", "text": "x"}]


def test_without_a_terminal_there_are_no_decisions_so_the_instruction_wins(monkeypatch):
    monkeypatch.setattr(confirm.sys, "stdin", type("S", (), {"isatty": lambda self: False})())
    assert confirm.ask_conflicts(CONFLICTS) == []


def _claude(reply: str, monkeypatch):
    monkeypatch.delenv("RFC_AGENT_NO_REAL_CLAUDE", raising=False)
    monkeypatch.setattr(conflicts.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, json.dumps({"result": reply, "total_cost_usd": 0.03}), ""))
    monkeypatch.setattr("rfc_agent.scope.context._on_axon", lambda cfg: False)


def test_detect_returns_the_conflicts_the_model_found(monkeypatch):
    reply = {"conflicts": [{"instruction": "include the native apps", "prd_quote": "mWeb only"}]}
    _claude(json.dumps(reply), monkeypatch)
    got = conflicts.detect("# PRD\nmWeb only", INSTRUCTIONS, None)
    assert got["ok"] and got["cost_usd"] == 0.03 and got["conflicts"][0]["in_instructions"] is True


def test_detect_failure_is_reported_not_raised(monkeypatch):
    _claude("I could not decide", monkeypatch)
    got = conflicts.detect("# PRD", INSTRUCTIONS, None)
    assert not got["ok"] and "no conflicts JSON" in got["error"]
