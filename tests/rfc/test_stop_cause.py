"""Why a run stopped: a stop request versus a pipeline failure (rfc_agent.stop_cause)."""

from __future__ import annotations

import json
import os

import pytest

from rfc_agent import stop_cause


@pytest.fixture(autouse=True)
def _fresh_state():
    stop_cause._request = None
    stop_cause._outcome = None
    yield
    stop_cause._request = None
    stop_cause._outcome = None


def test_first_request_wins():
    stop_cause.note_request("SIGTERM")
    stop_cause.note_request("SIGINT")
    assert stop_cause.request()["signal"] == "SIGTERM"


def test_missing_result_after_a_stop_request_names_the_stop():
    stop_cause.note_request("SIGTERM")
    msg = stop_cause.describe_missing_result(143, "")
    assert "stopped by a SIGTERM (sender not known" in msg
    assert "not a model failure" in msg


def test_missing_result_killed_by_a_signal_rfc_did_not_send_is_named_as_such():
    msg = stop_cause.describe_missing_result(-15, "boom")
    assert "killed by a signal (exit -15) that rfc did not send" in msg
    assert "boom" in msg


def test_missing_result_with_a_plain_exit_keeps_the_stderr_tail():
    assert stop_cause.describe_missing_result(1, " auth failed ") == "no result from claude (exit 1): auth failed"


def test_stop_request_is_written_to_the_run_folder(tmp_path):
    stop_cause.note_request("SIGTERM")
    outcome = stop_cause.record_outcome(tmp_path, "scope", 130)
    written = json.loads((tmp_path / "logs" / "stop-reason.json").read_text())
    assert written["kind"] == "stop_requested"
    assert written["signal"] == "SIGTERM"
    assert written["stage"] == "scope"
    assert outcome == written


def test_pipeline_failure_is_written_with_the_last_output(tmp_path):
    outcome = stop_cause.record_outcome(tmp_path, "draft", 1, "x" * 500 + " gate failed")
    written = json.loads((tmp_path / "logs" / "stop-reason.json").read_text())
    assert written["kind"] == "pipeline_failure"
    assert written["stage"] == "draft"
    assert written["exit"] == 1
    assert written["detail"].endswith("gate failed")
    assert len(written["detail"]) <= 400
    assert outcome == written


def test_completed_run_writes_nothing(tmp_path):
    outcome = stop_cause.record_outcome(tmp_path, "summarize", 0)
    assert outcome == {"kind": "completed", "exit": 0}
    assert not (tmp_path / "logs" / "stop-reason.json").exists()


def test_trace_message_names_the_stop_or_the_failure():
    assert stop_cause.trace_message(None) is None
    assert stop_cause.trace_message({"kind": "completed", "exit": 0}) is None
    stop = {"kind": "stop_requested", "signal": "SIGTERM", "at": "2026-11-30T12:55:00+00:00", "stage": "scope"}
    assert stop_cause.trace_message(stop).startswith(
        "stopped: a SIGTERM (sender not known: kill, a task stop or a shutdown) at 2026-11-30T12:55:00+00:00"
    )
    failure = {"kind": "pipeline_failure", "stage": "draft", "exit": 1, "detail": "gate failed"}
    assert stop_cause.trace_message(failure) == "pipeline failure at stage draft (exit 1): gate failed"


def test_explain_exit_names_a_request_a_foreign_signal_or_nothing():
    assert stop_cause.explain_exit(1) is None
    assert "that rfc did not send" in stop_cause.explain_exit(143)
    stop_cause.note_request("SIGINT")
    assert "stopped by Ctrl-C (SIGINT)" in stop_cause.explain_exit(1)


def test_a_finished_resume_removes_an_earlier_attempts_stop_reason(tmp_path):
    stop_cause.record_outcome(tmp_path, "draft", 1, "gate failed")
    assert (tmp_path / "logs" / "stop-reason.json").exists()
    stop_cause.record_outcome(tmp_path, "summarize", 0)
    assert not (tmp_path / "logs" / "stop-reason.json").exists()


def _agent_error(tmp_path, code):
    from types import SimpleNamespace

    from rfc_agent.investigate import agent

    res = agent.AgentResult(label="t", ok=False)
    spec = SimpleNamespace(timeout_s=30)
    cmd = ["sh", "-c", f"cat >/dev/null; echo Terminated >&2; exit {code}"]
    agent._run_proc(cmd, "", tmp_path, dict(os.environ), spec, tmp_path / "a.stream.jsonl", res, lambda *_: None, None)
    return res.error


def test_the_investigate_agent_error_names_the_stop_request(tmp_path):
    stop_cause.note_request("SIGTERM")
    err = _agent_error(tmp_path, 143)
    assert "stopped by a SIGTERM (sender not known" in err and "not a model failure" in err and "Terminated" in err


def test_the_investigate_agent_error_keeps_its_old_form_for_an_ordinary_failure(tmp_path):
    assert _agent_error(tmp_path, 2) == "exit 2: Terminated"


def test_ctrl_c_is_a_user_stop_and_a_sigterm_never_is(tmp_path):
    stop_cause.note_request("SIGINT")
    assert stop_cause.request()["stopped_by"] == "user"
    stop_cause._request = None
    stop_cause.note_request("SIGTERM")
    assert stop_cause.request()["stopped_by"] == "signal_unknown"
    assert stop_cause.record_outcome(tmp_path, "scope", 130)["stopped_by"] == "signal_unknown"


def test_a_pipeline_failure_says_the_pipeline_stopped_it(tmp_path):
    assert stop_cause.record_outcome(tmp_path, "draft", 1, "gate failed")["stopped_by"] == "pipeline"
