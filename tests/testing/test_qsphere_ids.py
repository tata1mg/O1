"""O1-7 — QSphere's flow, attempt and job ids: command-line flags, identity.json, the trace, Langfuse required.

QSphere's worker strips every `QSPHERE*` / `WORKER_*` variable, so the ids are FLAGS on `harness run testing`,
`python -m workflows.testing.execute` and `python -m workflows.testing.evaluation`. `workstream_id = flow_id`; the
session stays the run folder. A run QSphere started (`O1_LAUNCHER=qsphere`, or any of the flags) must be traced.
Langfuse is never called: the root trace is asserted through the suite's usual doubles.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import uuid

import pytest

from harness import cli as harness_cli
from harness.contracts import RunContext
from rfc_agent import identity, obs
from workflows.testing import evaluation, execute, resolve_inputs

IDS = ["--flow-id", "flow-42", "--attempt-id", "att-7", "--qsphere-job", "job-9"]


@pytest.fixture(autouse=True)
def fresh_identity(monkeypatch):
    identity._cache.clear()
    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    yield
    identity._cache.clear()


def ctx_with(run_dir, **inputs) -> RunContext:
    run_dir.mkdir(parents=True, exist_ok=True)
    return RunContext(run_dir=run_dir, inputs=inputs, config=None, workflow="testing")


# ---- identity ------------------------------------------------------------------------------------------------------


def test_the_flow_is_the_workstream_and_the_run_folder_stays_the_session(tmp_path):
    run = tmp_path / "2026-12-17-testing-LABSCART"
    ident = identity.load(ctx_with(run, flow_id="flow-42", attempt_id="att-7", qsphere_job="job-9"))
    assert ident["workstream_id"] == ident["flow_id"] == "flow-42"
    assert ident["workstream_source"] == identity.FLOW_SOURCE
    assert ident["workstream_uuid"] == str(uuid.uuid5(identity._NS, "flow-42"))      # derived as today
    assert ident["session_id"] == run.name                                           # the run folder
    assert (ident["attempt_id"], ident["qsphere_job_id"]) == ("att-7", "job-9")
    stored = json.loads((run / "identity.json").read_text())
    assert {k: stored[k] for k in ("workstream_id", "attempt_id", "qsphere_job_id", "flow_id")} == {
        "workstream_id": "flow-42", "attempt_id": "att-7", "qsphere_job_id": "job-9", "flow_id": "flow-42"}
    identity._cache.clear()                                       # a resume without the flags keeps them
    again = identity.load(ctx_with(run))
    assert (again["workstream_id"], again["attempt_id"], again["run_id"]) == ("flow-42", "att-7", ident["run_id"])


def test_without_the_flags_identity_is_what_it_always_was(tmp_path):
    run = tmp_path / "PROJ-7-v1"
    ident = identity.load(ctx_with(run, jira="PROJ-7"))
    assert (ident["workstream_id"], ident["workstream_source"], ident["session_id"]) == ("PROJ-7", "jira", run.name)
    assert not set(identity.QSPHERE_IDS) & set(ident)
    assert identity.qsphere_tags(ident) == []
    assert not set(identity.QSPHERE_IDS) & set(identity.trace_metadata(ident))


# ---- the root trace ------------------------------------------------------------------------------------------------


class _Handle:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def update(self, **kw):
        pass

    def end(self):
        pass


class _FakeClient:
    def start_as_current_observation(self, **kw):
        return _Handle()

    def flush(self):
        pass


def _root_attributes(monkeypatch, ctx) -> dict:
    captured: dict = {}

    def propagate(**kw):
        captured.update(kw)
        return contextlib.nullcontext()

    monkeypatch.setattr(obs, "_get_client", lambda c: _FakeClient())
    monkeypatch.setattr("langfuse.propagate_attributes", propagate)
    with obs.run_trace(ctx):
        pass
    return captured


def test_the_root_trace_carries_the_ids_as_tags_and_metadata_and_the_session_is_the_run(tmp_path, monkeypatch):
    run = tmp_path / "2026-12-17-testing-LABSCART"
    seen = _root_attributes(monkeypatch, ctx_with(run, flow_id="flow-42", attempt_id="att-7", qsphere_job="job-9"))
    assert {"flow:flow-42", "attempt:att-7", "qsphere_job:job-9", "workflow:testing"} <= set(seen["tags"])
    assert not any(t.startswith("ticket:") for t in seen["tags"])
    md = seen["metadata"]
    assert (md["flow_id"], md["attempt_id"], md["qsphere_job_id"], md["workstream_id"]) == (
        "flow-42", "att-7", "job-9", "flow-42")
    assert seen["session_id"] == run.name
    assert all(len(str(v)) <= 200 for v in md.values())          # propagate_attributes drops longer values


def test_a_run_without_ids_has_no_qsphere_tags(tmp_path, monkeypatch):
    seen = _root_attributes(monkeypatch, ctx_with(tmp_path / "r"))
    assert not any(t.split(":")[0] in ("flow", "attempt", "qsphere_job") for t in seen["tags"] or [])


# ---- the flags -----------------------------------------------------------------------------------------------------


def test_harness_run_testing_takes_the_id_flags():
    args = harness_cli.build_parser().parse_args(["run", "testing", "--feature", "F", *IDS])
    inputs = resolve_inputs(args)
    assert (inputs["flow_id"], inputs["attempt_id"], inputs["qsphere_job"]) == ("flow-42", "att-7", "job-9")
    plain = resolve_inputs(harness_cli.build_parser().parse_args(["run", "testing", "--feature", "F"]))
    assert plain["flow_id"] is plain["attempt_id"] is plain["qsphere_job"] is None


def _printed(module_main, argv, capsys):
    assert module_main([*argv, "--print"]) == 0
    line = capsys.readouterr().out.strip().splitlines()[0]
    parts = shlex.split(line)
    return harness_cli.build_parser().parse_args(parts[parts.index("harness") + 1:])


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(execute, "load_config", lambda: None)
    monkeypatch.setattr(evaluation, "load_config", lambda: None)
    run = tmp_path / "run"
    (run / "qa").mkdir(parents=True)
    (run / "qa" / "sources.json").write_text(json.dumps({"feature": "LABSCART", "rfc_run_dir": "", "sources": [],
                                                         "origin": "qsphere"}))
    (run / "qa" / "cases.json").write_text("[]")
    return run


@pytest.mark.parametrize("kind", ["android", "ui-agent", "convert"])
def test_execute_passes_the_ids_to_the_harness(run_dir, capsys, kind):
    extra = ["--build", "web", "--base-url", "https://s.example.test", "--platform", "web"] if kind == "ui-agent" \
        else []
    args = _printed(execute.main, [kind, "--run-dir", str(run_dir), "--env", "staging", *extra, *IDS], capsys)
    assert (args.flow_id, args.attempt_id, args.qsphere_job) == ("flow-42", "att-7", "job-9")
    plain = _printed(execute.main, [kind, "--run-dir", str(run_dir), "--env", "staging", *extra], capsys)
    assert plain.flow_id is None and "--flow-id" not in " ".join(execute.command(
        "android", run_dir, env="staging"))                     # without the flags the line is as before


def test_evaluation_passes_the_ids_to_the_harness(run_dir, capsys):
    args = _printed(evaluation.main, ["--run-dir", str(run_dir), "--engine", "axon", *IDS], capsys)
    assert (args.flow_id, args.attempt_id, args.qsphere_job) == ("flow-42", "att-7", "job-9")
    assert evaluation.command(run_dir, "axon")[-2:] == ["--engine", "axon"]      # unchanged without them


# ---- Langfuse required for a QSphere run -------------------------------------------------------------------------


class _Cfg:
    def __init__(self, **values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


KEYS = {"LANGFUSE.PUBLIC_KEY": "pk", "LANGFUSE.SECRET_KEY": "sk"}


def _run(tmp_path, argv, cfg, capsys) -> tuple[int, str, bool]:
    ran = []
    args = harness_cli.build_parser().parse_args(["run", "testing", "--feature", "F", "--run-dir",
                                                  str(tmp_path / "run"), "--no-interactive", *argv])
    hooks = harness_cli.RunHooks(load_config=lambda: cfg, run=lambda *a, **k: ran.append(1))
    code = harness_cli.run_workflow("testing", args, hooks)
    return code, capsys.readouterr().err, bool(ran)


def test_a_qsphere_launch_without_langfuse_fails_loudly_before_anything_runs(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("O1_LAUNCHER", "qsphere")
    code, err, ran = _run(tmp_path, [], _Cfg(), capsys)
    assert code == 1 and not ran and not (tmp_path / "run").exists()
    assert "started by QSphere (O1_LAUNCHER=qsphere)" in err and "LANGFUSE.PUBLIC_KEY" in err


def test_an_id_flag_alone_also_requires_langfuse(tmp_path, capsys):
    code, err, ran = _run(tmp_path, ["--attempt-id", "att-7"], _Cfg(), capsys)
    assert code == 1 and not ran and "--attempt-id" in err


def test_a_normal_run_without_langfuse_still_runs(tmp_path, capsys):
    code, err, ran = _run(tmp_path, [], _Cfg(), capsys)
    assert code == 0 and ran and "observability credentials missing" not in err


def test_a_qsphere_run_with_keys_or_an_explicit_opt_out_runs(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("O1_LAUNCHER", "qsphere")
    assert _run(tmp_path, IDS, _Cfg(**KEYS), capsys)[0] == 0
    assert _run(tmp_path, ["--disable", "obs_required"], _Cfg(), capsys)[0] == 0


# ---- per-case agent sessions nest under the stage --------------------------------------------------------------------


@pytest.fixture
def handles(monkeypatch):
    """`obs.subagent_span` doubled: one handle per case observation, and which were finished."""
    made, finished = {}, []

    def span(ctx, name, detail="", thinking_path=None):
        made[name] = object()
        return made[name]

    monkeypatch.setattr(obs, "subagent_span", span)
    monkeypatch.setattr(obs, "subagent_finished", lambda h, output=None, stream=None: finished.append(h))
    return made, finished


def test_each_web_case_session_gets_its_own_obs_parent(tmp_path, ctx_factory, monkeypatch, handles):
    from test_ui_agent_stage import WEB, WEB2, AgentEngine, case, failing, passing

    from workflows.testing import ui_agent
    from workflows.testing.stages import execute_ui_agent as web_mod

    made, finished = handles
    monkeypatch.setattr(ui_agent, "browser_problem", lambda browser="": "")
    monkeypatch.setattr(ui_agent, "select_cases", lambda store, feature, **kw: [case(WEB), case(WEB2)])
    ctx = ctx_factory(tmp_path / "run", flags={"testing.agent_hosts": "web.test"},
                      inputs={"feature": "RSE-1", "env": "prestag", "build": "b1", "base_url": "https://web.test"})
    ctx.engine = engine = AgentEngine({WEB: passing(WEB), WEB2: [failing(WEB2), failing(WEB2)]})
    web_mod.STAGE.engine(web_mod.STAGE, ctx)
    parents = {r.label: r.obs_parent for r in engine.requests}
    assert parents[f"{web_mod.STAGE.name}.{WEB}"] is made[f"case:{WEB}"]
    # the FAIL's confirmation is the same case: same parent
    assert parents[f"{web_mod.STAGE.name}.{WEB2}"] is parents[f"{web_mod.STAGE.name}.{WEB2}.confirm"] \
        is made[f"case:{WEB2}"]
    assert sorted(map(id, finished)) == sorted(map(id, made.values()))


def test_each_android_case_session_gets_its_own_obs_parent(tmp_path, ctx_factory, handles):
    from test_qsphere_contract import AND1, AND2, android_run

    made, finished = handles
    _, run, ctx = android_run(tmp_path, ctx_factory)
    parents = {r.label: r.obs_parent for r in ctx.engine.requests}
    for extid in (AND1, AND2):
        assert parents[f"execute_app.{extid}"] is made[f"case:{extid}"]
    assert len(finished) == 2


def test_case_observation_nests_under_the_stage_context_and_never_raises(ctx, monkeypatch):
    from workflows.testing.stages import case_observation, stage_context

    def broken(*a, **k):
        raise RuntimeError("sdk down")

    monkeypatch.setattr(obs, "subagent_span", broken)
    with case_observation(ctx, "case:X", stage_context()) as handle:
        assert handle is None                                    # tracing trouble never fails a case
