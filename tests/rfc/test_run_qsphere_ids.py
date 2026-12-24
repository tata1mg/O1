"""O1-9 (identity part): `rfc --flow-id F --attempt-id A` puts both into rfc-agent's identity.json, with
`workstream_id = flow_id`, and onto the root trace as tags. Without the flags nothing changes."""

from __future__ import annotations

import contextlib
import json
import uuid

import pytest
from test_run import _stubs

from rfc_agent import identity, observe, run


@pytest.fixture(autouse=True)
def fresh_identity():
    identity._cache.clear()
    yield
    identity._cache.clear()


def test_rfc_with_the_flags_records_the_flow_as_the_workstream(tmp_path, monkeypatch):
    calls = _stubs(monkeypatch)
    rd = tmp_path / "r"
    code = run.main(["--prd", "5541855972", "--run-dir", str(rd), "--jira", "PROJ-1",
                     "--flow-id", "flow-42", "--attempt-id", "att-7"])
    assert code == 0 and [c[0] for c in calls] == list(run.STAGES)
    ident = json.loads((rd / "identity.json").read_text())
    assert (ident["workstream_id"], ident["workstream_source"]) == ("flow-42", identity.FLOW_SOURCE)
    assert ident["workstream_uuid"] == str(uuid.uuid5(identity._NS, "flow-42"))
    assert (ident["flow_id"], ident["attempt_id"]) == ("flow-42", "att-7")
    assert ident["session_id"] == rd.resolve().name                       # the session stays the run folder
    assert not any("--flow-id" in argv for _, argv in calls)             # the stages are not given anything new


def test_rfc_without_the_flags_is_unchanged(tmp_path, monkeypatch):
    calls = _stubs(monkeypatch)
    rd = tmp_path / "r"
    assert run.main(["--prd", "5541855972", "--run-dir", str(rd), "--jira", "PROJ-1"]) == 0
    assert [c[0] for c in calls] == list(run.STAGES)
    assert not (rd / "identity.json").exists()        # as before: identity is written by tracing, not by run.main
    saved = json.loads((rd / "logs" / "run_args.json").read_text())
    assert "flow_id" not in saved and "attempt_id" not in saved
    identity._cache.clear()
    ident = identity.load(observe._IdCtx(rd, "PROJ-1"))
    assert (ident["workstream_id"], ident["workstream_source"]) == ("PROJ-1", "jira")
    assert "flow_id" not in ident and "attempt_id" not in ident


def test_the_rfc_root_trace_carries_the_flow_and_attempt(tmp_path, monkeypatch):
    seen = {}

    class Handle:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def update(self, **kw):
            pass

    class Client:
        def start_as_current_observation(self, **kw):
            return Handle()

        def get_current_trace_id(self):
            return "t"

    def propagate(**kw):
        seen.update(kw)
        return contextlib.nullcontext()

    for name in ("_client", "_root", "_root_otel_ctx", "_facts_src", "_entry_name"):
        monkeypatch.setattr(observe, name, None)              # module state _open_root sets: restored afterwards
    monkeypatch.setattr(observe, "_make_client", lambda cfg: Client())
    monkeypatch.setattr(observe, "_watch_exports", lambda run_dir: None)
    monkeypatch.setattr("langfuse.propagate_attributes", propagate)
    rd = tmp_path / "r"
    rd.mkdir()
    observe._open_root(None, rd, "rfc", ["--run-dir", str(rd), "--flow-id", "flow-42", "--attempt-id", "att-7"])
    assert {"flow:flow-42", "attempt:att-7"} <= set(seen["tags"])
    assert seen["metadata"]["flow_id"] == "flow-42" and seen["metadata"]["attempt_id"] == "att-7"
    assert seen["metadata"]["workstream_id"] == "flow-42" and seen["session_id"] == rd.name
