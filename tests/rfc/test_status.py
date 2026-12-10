"""`python -m rfc_agent.status`: a table of the rfc runs and what each is doing (Claude Code and Axon `/rfc status`)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from rfc_agent import status

PRD = "https://x.atlassian.net/wiki/spaces/S/pages/1234567890/PRD+Share+Action+for+Reports"
NOW = datetime.datetime.fromisoformat("2026-11-30T10:12:00+00:00")
ROOT = Path(__file__).resolve().parents[2]


def _run(root, name, pid=None, **extra):
    logs = root / name / "logs"
    logs.mkdir(parents=True)
    (logs / "run_args.json").write_text(json.dumps({"prd": PRD}))
    if pid:
        rec = {"pid": pid, "started_at": "2026-11-30T10:00:00+00:00", "launcher": "claude-code",
               "engines": "claude-code", "prd": PRD, **extra}  # fmt: skip
        (logs / "run.pid").write_text(json.dumps(rec))
    return root / name


def test_prd_label_gives_title_and_id_for_a_confluence_url_else_the_file_name():
    assert status.prd_label(PRD) == "PRD Share Action for Reports (1234567890)"
    assert status.prd_label("/x/y/prd.md") == "prd.md"
    assert status.prd_label(None) == "(PRD not recorded)"


def test_only_runs_whose_process_is_alive_are_listed(tmp_path):
    _run(tmp_path, "a", 111)
    _run(tmp_path, "b", 222, engines="axon", launcher="axon-ext")
    _run(tmp_path, "dead", 333)
    _run(tmp_path, "nopid")
    live = status.live_runs(tmp_path, alive=lambda pid: pid != 333)
    assert sorted(d.name for d in live) == ["a", "b"]


def test_an_older_axon_run_with_only_axon_rfc_pid_counts_as_axon(tmp_path):
    d = _run(tmp_path, "old")
    (d / "logs" / "axon-rfc.pid").write_text("555")
    assert status.read_run_pid(d)["engines"] == "axon"
    assert status.live_runs(tmp_path, alive=lambda pid: True) == [d]


def test_a_pid_that_is_not_an_rfc_process_is_not_alive():
    import os

    assert status.pid_is_rfc(os.getpid()) is False  # the pytest process has no rfc command line


def test_a_running_run_row_has_every_column(tmp_path):
    d = _run(tmp_path, "run", 111)
    (d / "logs" / "status.json").write_text(json.dumps(
        {"stage": "scope", "agents": [{"id": "discovery", "tool_calls": 49, "last": "get_source"}]}))
    (d / "logs" / "run.out").write_text("  [rfc] ── Investigate — trace the code ──\n")
    row = status.run_row(d, now=NOW, alive=lambda pid: True)
    assert row["engine"] == "claude-code" and row["status"] == "in progress" and row["stage"] == "Investigate"
    assert row["doing"] == "discovery (49 calls): get_source"
    assert row["elapsed"] == "12m 00s" and row["prd"] == "PRD Share Action for Reports (1234567890)"
    assert row["started"] != "—"


def test_a_run_waiting_on_a_question_is_paused_for_user_input(tmp_path):
    d = _run(tmp_path, "run", 111)
    answers = tmp_path / "no-answers-yet.json"
    (d / "logs" / "run.out").write_text(
        "  [rfc] ── Scope — inputs + selection ──\n"
        f"  [scope] WAITING FOR SELECTION: proposal at /r/p.json — answers expected at {answers}\n")  # fmt: skip
    row = status.run_row(d, now=NOW, alive=lambda pid: True)
    assert row["status"] == "paused for user input" and row["doing"] == "waiting for you: the Scope selection"
    answers.write_text("{}")  # answered: no longer paused
    assert status.run_row(d, now=NOW, alive=lambda pid: True)["status"] == "in progress"


def test_the_approach_pause_is_named(tmp_path):
    d = _run(tmp_path, "run", 111)
    (d / "logs" / "run.out").write_text(
        "  [rfc] ── Investigate ──\n"
        f"  [investigate] WAITING FOR APPROACH: proposal at /r/p.json — answers expected at {tmp_path / 'a.json'}\n")
    row = status.run_row(d, now=NOW, alive=lambda pid: True)
    assert row["status"] == "paused for user input" and row["doing"] == "waiting for you: the approach choice"


@pytest.mark.parametrize(
    ("attempt", "expected"),
    [({"exit": 0}, "done"), ({"exit": 1, "stop_kind": "failure", "failure_cause": "connection_error"}, "failed"),
     ({"exit": 130, "stop_kind": "user_stop"}, "stopped"), ({"exit": None, "stop_kind": "killed"}, "killed")],
)  # fmt: skip
def test_a_run_that_is_not_running_says_how_it_ended(tmp_path, attempt, expected):
    d = _run(tmp_path, "run", 111)
    (d / "logs" / "attempts.jsonl").write_text(json.dumps(attempt) + "\n")
    assert status.run_row(d, alive=lambda pid: False)["status"] == expected


def test_a_failed_run_names_its_cause_and_an_attempt_that_never_closed_is_killed(tmp_path):
    d = _run(tmp_path, "run", 111)
    (d / "logs" / "attempts.jsonl").write_text(json.dumps(
        {"exit": 1, "stop_kind": "failure", "failure_cause": "connection_error"}) + "\n")
    assert status.run_row(d, alive=lambda pid: False)["doing"] == "connection_error"
    e = _run(tmp_path, "open", 222)
    (e / "logs" / "attempt_open.json").write_text("{}")
    row = status.run_row(e, alive=lambda pid: False)
    assert row["status"] == "killed" and row["doing"] == "no stop recorded"


def test_the_start_time_falls_back_to_the_folder_name(tmp_path):
    d = _run(tmp_path, "prd-1-20261130-204033")
    assert status.run_row(d, alive=lambda pid: False)["started"].endswith("20:40")


def test_the_table_has_the_requested_columns_and_escapes_pipes(tmp_path):
    d = _run(tmp_path, "run", 111)
    agents = [{"id": "lead", "tool_calls": 3, "last": "Grep 'a|b'"}]
    (d / "logs" / "status.json").write_text(json.dumps({"agents": agents}))
    out = status.table([status.run_row(d, now=NOW, alive=lambda pid: True)])
    header = out.splitlines()[0]
    for col in ("Run (folder · PRD)", "Engine", "Status", "Stage", "Doing now", "Elapsed", "Started"):
        assert col in header
    assert "a\\|b" in out


def test_a_folder_that_is_not_a_run_is_refused(tmp_path):
    with pytest.raises(ValueError, match="not an rfc-agent run folder"):
        status.run_row(tmp_path)


def test_no_argument_prints_one_table_with_a_row_per_live_run_and_asks_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(status, "runs_root", lambda: tmp_path)
    monkeypatch.setattr(status, "pid_is_rfc", lambda pid: True)
    _run(tmp_path, "a", 111)
    _run(tmp_path, "b", 222, engines="axon")
    assert status.main([]) == 0
    out = capsys.readouterr().out
    rows = [ln for ln in out.splitlines() if ln.startswith("| ")]
    assert len(rows) == 3 and "| axon |" in out and "| claude-code |" in out  # header + two runs
    assert "?" not in out and "stop" not in out.lower()


def test_no_live_run_shows_the_latest_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(status, "runs_root", lambda: tmp_path)
    monkeypatch.setattr(status, "pid_is_rfc", lambda pid: False)
    _run(tmp_path, "only", 111)
    assert status.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("No rfc run is running. The latest run:") and "only" in out


def test_both_harnesses_print_this_output_and_never_ask():
    md = (ROOT / "commands" / "rfc.md").read_text(encoding="utf-8")
    section = md.split("## Status")[1].split("## 0.")[0]
    assert "rfc_agent.status" in section and "Do not ask the user anything" in section
    js = (ROOT / "src" / "rfc_agent" / "axon_ext" / "rfc-command.js").read_text(encoding="utf-8")
    assert "rfc_agent.status" in js and "Which rfc run?" not in js


def test_a_hard_killed_resume_is_killed_not_the_previous_attempts_state(tmp_path):
    d = _run(tmp_path, "run")
    (d / "logs" / "attempts.jsonl").write_text(json.dumps({"kind": "new", "exit": 0, "status": "done"}) + "\n")
    (d / "logs" / "attempt_open.json").write_text(json.dumps({"kind": "resume", "from": "draft", "stage": "draft"}))
    assert status.run_row(d, now=NOW)["status"] == "killed"


def test_status_on_a_machine_with_no_runs_folder_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(status, "runs_root", lambda: tmp_path / "missing")
    assert status.main([]) == 0
    assert "no run folder was found" in capsys.readouterr().out
