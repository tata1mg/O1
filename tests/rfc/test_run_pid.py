"""logs/run.pid: how `/rfc status` knows a run is alive, which engines it started on and what launched it."""

from __future__ import annotations

import json
import os

from rfc_agent import run as run_mod


class Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_run_pid_names_the_process_engines_launcher_and_prd(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr("rfc_agent.config.get_config", lambda: Cfg({"AGENT.ENGINE": "axon"}))
    monkeypatch.setenv("O1_LAUNCHER", "axon-ext")
    monkeypatch.delenv("RFC_AGENT_ENGINE", raising=False)
    monkeypatch.delenv("RFC_AGENT_STAGE_ENGINES", raising=False)
    run_mod._write_run_pid(tmp_path, "https://x/wiki/pages/1")
    rec = json.loads((tmp_path / "logs" / "run.pid").read_text())
    assert rec["pid"] == os.getpid()
    assert rec["engines"] == "axon" and rec["launcher"] == "axon-ext" and rec["prd"] == "https://x/wiki/pages/1"


def test_a_stage_override_is_listed_in_the_engines(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr("rfc_agent.config.get_config", lambda: Cfg({"AGENT.ENGINE": "axon"}))
    monkeypatch.setenv("RFC_AGENT_STAGE_ENGINES", json.dumps({"review": "claude-code"}))
    run_mod._write_run_pid(tmp_path, None)
    engines = json.loads((tmp_path / "logs" / "run.pid").read_text())["engines"]
    assert "review=claude-code" in engines and "scope=axon" in engines


def test_a_killed_attempt_keeps_the_engines_it_planned(tmp_path):
    from rfc_agent import run_end

    (tmp_path / "logs").mkdir()
    run_end.open_attempt(tmp_path, kind="new", start_stage="scope", engines={"scope": "claude-code"})
    run_end.open_attempt(tmp_path, kind="resume", start_stage="scope")  # the first never closed: it was killed
    first = run_end.read_attempts(tmp_path)[0]
    assert first["stop_kind"] == "killed" and first["engines"] == {"scope": "claude-code"}


def test_a_killed_attempt_keeps_only_the_engines_of_the_stages_it_reached(tmp_path):
    from rfc_agent import run_end

    (tmp_path / "logs").mkdir()
    planned = {"scope": "axon", "investigate": "axon", "draft": "axon", "review": "claude-code",
               "revise": "axon", "summarize": "axon"}  # fmt: skip
    run_end.open_attempt(tmp_path, kind="new", start_stage="scope", engines=planned)
    run_end.mark_stage(tmp_path, "scope")
    run_end.open_attempt(tmp_path, kind="resume", start_stage="scope")
    assert run_end.read_attempts(tmp_path)[0]["engines"] == {"scope": "axon"}  # review never ran on claude-code
    run_end.mark_stage(tmp_path, "revise")
    run_end.open_attempt(tmp_path, kind="resume", start_stage="scope", engines=planned)
    run_end.mark_stage(tmp_path, "revise")
    run_end.open_attempt(tmp_path, kind="resume", start_stage="scope")
    assert run_end.read_attempts(tmp_path)[2]["engines"] == planned  # revise includes summarize
