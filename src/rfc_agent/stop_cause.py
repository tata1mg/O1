"""Why a run stopped: a stop request (SIGTERM, Ctrl-C) or a pipeline failure.

The signal handler only records the request. The run's exit path writes the outcome to
logs/stop-reason.json, and observe._close_root puts the same outcome on the trace, so a
trace no longer says just "exit 143".
"""

from __future__ import annotations

import datetime
import json
import signal
from pathlib import Path

# A child that was stopped by a signal exits with a negative code (Python) or 128 + signal (shell).
SIGNAL_EXITS = frozenset({-signal.SIGTERM, -signal.SIGINT, -signal.SIGKILL} | {128 + s for s in (
    signal.SIGTERM, signal.SIGINT, signal.SIGKILL)})  # fmt: skip

_request: dict | None = None  # set by the signal handler, read by the agents and the exit path
_outcome: dict | None = None  # written by the run's exit path; read by observe._close_root


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


# Who asked, as far as the process can know. Ctrl-C is a keypress in a terminal. A SIGTERM carries no sender: it
# may be `kill`, an app stopping a background task, or a shutdown, so it is never called a user's stop.
STOPPED_BY = {"SIGINT": "user", "SIGTERM": "signal_unknown"}
WORDS = {
    "SIGINT": "Ctrl-C (SIGINT)",
    "SIGTERM": "a SIGTERM (sender not known: kill, a task stop or a shutdown)",
}


def note_request(signal_name: str) -> None:
    """Record a stop request. The first request wins: a SIGTERM followed by Ctrl-C keeps the SIGTERM."""
    global _request
    if _request is None:
        _request = {"kind": "stop_requested", "signal": signal_name, "at": _now(),
                    "stopped_by": STOPPED_BY.get(signal_name, "signal_unknown")}  # fmt: skip


def _words(req: dict) -> str:
    return WORDS.get(req["signal"], f"a {req['signal']}")


def request() -> dict | None:
    return _request


def explain_exit(returncode: int) -> str | None:
    """What a child's exit code means here, or None when it is an ordinary failure: a stop request this run
    recorded, or a signal rfc did not send. The agents' errors put this ahead of their stderr tail."""
    if _request is not None:
        return (f"stopped by {_words(_request)} at {_request['at']} (exit {returncode}); "
                "this is not a model failure")  # fmt: skip
    if returncode in SIGNAL_EXITS:
        return f"killed by a signal (exit {returncode}) that rfc did not send"
    return None


def describe_missing_result(returncode: int, stderr: str) -> str:
    """The error for a claude child that printed no result, naming the cause instead of only the exit code."""
    cause = explain_exit(returncode)
    if cause and _request is not None:
        return cause
    if cause:
        return f"claude was {cause}; stderr: {stderr.strip()[:160]}"
    return f"no result from claude (exit {returncode}): {stderr.strip()[:160]}"


def record_outcome(run_dir: Path, stage: str | None, code: int, detail: str = "") -> dict:
    """Write logs/stop-reason.json: a stop request, or a pipeline failure with the stage and its last output."""
    global _outcome
    if _request is not None:
        outcome = {**_request, "stage": stage, "exit": code}
    elif code:
        outcome = {"kind": "pipeline_failure", "stopped_by": "pipeline", "stage": stage, "exit": code,
                   "detail": detail[-400:]}  # fmt: skip
    else:
        outcome = {"kind": "completed", "exit": code}
    path = run_dir / "logs" / "stop-reason.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if code or _request is not None:
        path.write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)  # a resume that finished: an earlier attempt's stop is not this run's state
    _outcome = outcome
    return outcome


def outcome() -> dict | None:
    return _outcome


def trace_message(outcome_: dict | None) -> str | None:
    """A one-line status for the Langfuse root observation, or None when the run completed."""
    if not outcome_ or outcome_.get("kind") == "completed":
        return None
    if outcome_["kind"] == "stop_requested":
        return f"stopped: {_words(outcome_)} at {outcome_['at']} (stage {outcome_.get('stage')})"
    detail = outcome_.get("detail", "")[-200:]
    return f"pipeline failure at stage {outcome_.get('stage')} (exit {outcome_.get('exit')}): {detail}"
