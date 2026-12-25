"""O1-16 — the QSphere contract: every flag, file, field and environment variable QSphere's worker relies on.

QSphere (origin/master d2f790f) drives O1 through files and existing command lines, pinned at O1 `ca93036`
(`tests/testing/qsphere_worker.py` holds its builders and readers verbatim). These tests hold O1 to that consumer,
so no O1 change can silently break the worker. They test what O1 PROVIDES — its parsers, store, stages and files —
with QSphere-shaped inputs; no model, no device, no browser, no network.

A contract item O1 does not meet today is a FINDING, not a test to bend: it is written as the assertion QSphere
needs and marked `xfail(strict=True)` with the finding id, so the suite stays green, the gap stays visible, and the
day O1 meets it the xfail turns into a failure telling whoever fixed it to drop the marker. Findings (see the
README's "QSphere contract"):

  F1  (fixed) `execute` takes `--set NAME=VALUE` and passes it to the harness, so QSphere's web command parses.
  F2  (by design, stays open) The testing stages do not read `~/.config/rfc-agent/memory/<stage>.md`; memory notes
      are an rfc-agent feature only, so QSphere's reviewer notes do nothing in O1.
  F3  (fixed) a run QSphere started (`O1_LAUNCHER=qsphere`) always gets the JSON store (`store.get_store`), and
      `execute` pins `testing.storage=json`, so a machine whose config says kiwi still uses QSphere's seeded store.
  F4  (fixed) `Config.get` also reads a flat `"LANGFUSE.PUBLIC_KEY"` key; the nested form wins when both exist.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import qsphere_worker as qs
from test_pipeline import recipes  # noqa: F401,F811 — the suite's fake-engine recipes, as a fixture here too

from harness import cli as harness_cli
from harness import flags as flagmod
from workflows.testing import app_agent, compose_pipeline, evaluation, execute, schema, ui_agent
from workflows.testing.stages import evaluate as eval_mod
from workflows.testing.stages import generate_cases as gen_mod
from workflows.testing.store.json_store import JsonCaseStore

REPO = Path(__file__).resolve().parents[2]
HOME = REPO                                   # the O1 checkout QSphere names with `--project`
FEATURE = "LABSCART"                          # QSphere's feature key: alnum, upper, at most 12
WEB1, WEB2 = "TC-LABSCART-M1-FUNC-01", "TC-LABSCART-M1-NEG-02"
AND1, AND2 = "TC-LABSCART-M2-FUNC-01", "TC-LABSCART-M2-EDGE-02"
PROFILE = "pool_1"


def qsphere_rows() -> list[dict]:
    """Four approved cases as QSphere's backend rebuilds them (`case_row`): two web, two Android."""
    return [
        qs.case_row(WEB1, "Cart opens from the header", surface="web", steps=("Open the home page.", "Tap the cart."),
                    expected="The cart page opens.", qsphere_id="11"),
        qs.case_row(WEB2, "Empty cart shows a message", surface="web", code="NEG", steps=("Open the empty cart.",),
                    expected="A 'Your cart is empty' message is shown.", qsphere_id="12"),
        qs.case_row(AND1, "Cart lists the added test", surface="android", steps=("Open the app.", "Open the cart."),
                    test_data=(f"users.yaml profile {PROFILE}",), expected="The cart opens.", qsphere_id="13"),
        qs.case_row(AND2, "Cart with one test", surface="android", code="EDGE", steps=("Open the cart.",),
                    expected="The cart opens.", qsphere_id="14"),
    ]


def seed(run: Path, rows: list[dict], accounts: dict | None = None) -> dict:
    """Exactly what the worker does: write qa/sources.json, then run its SEED script against O1's store."""
    (run / "qa").mkdir(parents=True, exist_ok=True)
    (run / "qa" / "sources.json").write_text(json.dumps(qs.execute_sources(FEATURE)))
    rows_file = run.parent / "cases.json"
    rows_file.write_text(json.dumps(rows))
    argv = [sys.executable, "-c", qs.SEED, str(rows_file), str(run / "store"), FEATURE]
    if accounts is not None:
        acc = run.parent / "accounts.json"
        acc.write_text(json.dumps(accounts))
        argv.append(str(acc))
    env = {**os.environ, "PYTHONPATH": str(REPO / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    done = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def harness_args(argv: list[str]):
    """Parse a `harness …` command line with the real parser (no run)."""
    return harness_cli.build_parser().parse_args(argv)


def printed_harness_command(module_main, argv: list[str], capsys) -> list[str]:
    """Run an O1 launcher (`execute` / `evaluation`) with `--print`: the harness line it would start, parsed back."""
    code = module_main([*argv, "--print"])
    assert code == 0
    line = capsys.readouterr().out.strip().splitlines()[0]
    import shlex

    program, rest = qs.strip_uv(shlex.split(line))
    assert program == "harness"
    return rest


@pytest.fixture
def no_config(monkeypatch):
    """The launchers read config.json; a contract test must not depend on this machine's."""
    monkeypatch.setattr(execute, "load_config", lambda: None)
    monkeypatch.setattr(evaluation, "load_config", lambda: None)


# ---- 1. the command lines parse ---------------------------------------------------------------------------------


def test_the_generate_command_parses_and_composes_generation_only(tmp_path):
    prd = tmp_path / "prd.md"
    prd.write_text("# PRD\n")
    program, argv = qs.strip_uv(qs.generate_command(HOME, tmp_path / "run", FEATURE, prd))
    assert program == "harness"
    args = harness_args(argv)
    assert (args.command, args.workflow, args.feature) == ("run", "testing", FEATURE)
    assert args.prd == args.rfc == str(prd) and args.run_dir == str(tmp_path / "run")
    assert args.no_interactive and args.engine == "axon"
    flags = flagmod.resolve(cli_sets=harness_cli.cli_sets(args), env={})
    assert flags.get("testing.storage") == "json"
    assert flags.get("testing.store") is False and flags.get("testing.prerequisites") is False
    # QSphere reads qa/cases.json after the run: generation, its review and the workbook, nothing that writes elsewhere
    assert compose_pipeline(flags) == ("sources", "generate_cases", "review_cases", "render_xlsx")


def test_the_generate_command_with_the_prd_alone_parses(tmp_path):
    """After a pin bump QSphere can drop `--rfc P`; the command line itself is already accepted."""
    prd = tmp_path / "prd.md"
    prd.write_text("# PRD\n")
    argv = qs.strip_uv(qs.generate_command(HOME, tmp_path / "run", FEATURE, prd))[1]
    i = argv.index("--rfc")
    args = harness_args(argv[:i] + argv[i + 2:])
    assert args.prd == str(prd) and args.rfc is None


@pytest.mark.parametrize("production", [False, True])
def test_the_android_execute_command_parses_and_launches_the_android_stage(tmp_path, capsys, no_config, production):
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    module, argv = qs.strip_uv(qs.run_command(HOME, run, "android", "staging", tmp_path / "maestro", "debug",
                                              production))
    assert module == "workflows.testing.execute"
    rest = printed_harness_command(execute.main, argv, capsys)
    args = harness_args(rest)
    assert args.feature == FEATURE and args.run_dir == str(run) and args.env == "staging"
    assert args.stages == "execute_app" and "testing.execute_app" in args.enable and args.engine == "axon"
    sets = dict(s.split("=", 1) for s in args.set)
    assert sets["testing.android_mode"] == "agent"
    assert sets["testing.app_variant"] == ("prod" if production else "debug")
    assert sets["testing.maestro_repo"] == str(tmp_path / "maestro")
    assert ("testing.agent_production" in args.enable) == production
    assert ("testing.agent_test_account" in args.enable) == production


def test_the_convert_command_parses_and_launches_convert_flows(tmp_path, capsys, no_config):
    """QSphere's convert command names no --env: O1 takes it from the execute run before it in the same folder
    (`qa/android/results.json` `environment`). The worker always converts right after an Android run there."""
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    module, argv = qs.strip_uv(qs.convert_command(HOME, run, "debug", tmp_path / "maestro"))
    with pytest.raises(SystemExit, match="missing --env"):        # alone, before any execute run, it cannot start
        execute.main([*argv, "--print"])
    (run / "qa" / "android").mkdir(parents=True)
    (run / qs.RESULT_FILES["android"]).write_text(json.dumps({"environment": "staging", "results": []}))
    args = harness_args(printed_harness_command(execute.main, argv, capsys))
    assert args.stages == "convert_flows" and "testing.convert_flows" in args.enable
    assert args.run_dir == str(run) and args.engine == "axon" and args.env == "staging"


def test_the_web_execute_command_without_set_launches_the_browser_agent(tmp_path, capsys, no_config):
    """Everything in QSphere's web command except `--set` (F1) is accepted and reaches the harness."""
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    argv = qs.strip_uv(qs.web_command(HOME, run, "staging", "web", "https://staging.example.test", False))[1]
    i = argv.index("--set")
    args = harness_args(printed_harness_command(execute.main, argv[:i] + argv[i + 2:], capsys))
    assert args.stages == "execute_ui_agent" and "testing.execute_ui_agent" in args.enable
    assert args.base_url == "https://staging.example.test" and args.build == "web" and args.env == "staging"
    assert "testing.agent_hosts=staging.example.test" in args.set


@pytest.mark.parametrize("mobile", [False, True])
def test_the_web_execute_command_parses_as_qsphere_builds_it(tmp_path, capsys, no_config, mobile):
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    argv = qs.strip_uv(qs.web_command(HOME, run, "staging", "web", "https://staging.example.test", mobile))[1]
    args = harness_args(printed_harness_command(execute.main, argv, capsys))
    assert f"testing.ui_device={'Pixel 7' if mobile else ''}" in args.set


def test_the_review_command_parses_and_launches_evaluate(tmp_path, capsys, no_config):
    run = review_folder(tmp_path)
    module, argv = qs.strip_uv(qs.review_command(HOME, run))
    assert module == "workflows.testing.evaluation"
    args = harness_args(printed_harness_command(evaluation.main, argv, capsys))
    assert args.feature == FEATURE and args.stages == "evaluate" and "testing.evaluate" in args.enable
    assert args.engine == "axon" and args.rfc_run_dir is None      # rfc_run_dir "" adds no --rfc-run-dir


# ---- 2. seeding ----------------------------------------------------------------------------------------------------


def test_seeding_writes_confirmed_cases_with_tags_at_the_path_the_summary_names(tmp_path):
    run = tmp_path / "run"
    summary = seed(run, qsphere_rows(), {AND1: PROFILE})
    path = Path(summary["path"])
    assert path == JsonCaseStore(run / "store")._cases_path(FEATURE) and path.is_file()
    assert summary["created"] == 4 and summary["status"] == "CONFIRMED"
    data = json.loads(path.read_text())
    assert set(data) == {WEB1, WEB2, AND1, AND2}
    assert all(isinstance(row["tags"], list) and row["status"] == "CONFIRMED" for row in data.values())
    assert f"account:{PROFILE}" in data[AND1]["tags"] and not any(t.startswith("account:") for t in data[AND2]["tags"])


def test_the_executor_reads_the_seeded_store_from_the_run_folder(tmp_path, ctx_factory):
    """`execute` launches the harness with `--run-dir R`; the JSON store it opens is `R/store`, where QSphere seeded."""
    from workflows.testing.store import get_store

    run = tmp_path / "run"
    seed(run, qsphere_rows(), {AND1: PROFILE})
    store = get_store(ctx_factory(run, inputs={"feature": FEATURE}))
    assert Path(store.root) == run / "store"
    cases = {c.extid: c for c in store.list_cases(FEATURE, status="CONFIRMED")}
    assert set(cases) == {WEB1, WEB2, AND1, AND2}
    assert f"account:{PROFILE}" in cases[AND1].tags        # the added tag survives the store's read


def test_the_account_tag_is_the_profile_the_android_executor_signs_in_with(tmp_path, ctx_factory):
    from workflows.testing.store import get_store

    run = tmp_path / "run"
    seed(run, qsphere_rows(), {AND1: PROFILE})
    store = get_store(ctx_factory(run, inputs={"feature": FEATURE}))
    picked = {c.extid: c for c in app_agent.select_cases(store, FEATURE)}
    assert set(picked) == {AND1, AND2}                     # exec:ui + surface:android, CONFIRMED
    assert app_agent.profile_of(picked[AND1]) == PROFILE and app_agent.profile_of(picked[AND2]) == ""
    assert {c.extid for c in ui_agent.select_cases(store, FEATURE)} == {WEB1, WEB2}


def test_the_executor_uses_the_seeded_json_store_whatever_the_machine_config_says(tmp_path, capsys, monkeypatch):
    """F3, fixed on O1's side: a run QSphere started pins testing.storage=json even when config.json says kiwi."""
    from workflows.testing.preflight import resolved_flags

    monkeypatch.setenv("O1_LAUNCHER", "qsphere")  # the worker sets it on every O1 process

    class Cfg:
        def get(self, key, default=None):
            return {"TESTING": {"storage": "kiwi"}}.get(key, default)

    run = tmp_path / "run"
    seed(run, qsphere_rows())
    monkeypatch.setattr(execute, "load_config", lambda: Cfg())
    argv = qs.strip_uv(qs.run_command(HOME, run, "android", "staging", tmp_path / "maestro", "debug"))[1]
    args = harness_args(printed_harness_command(execute.main, argv, capsys))
    pinned = "testing.storage=json" in (args.set or [])
    assert pinned or resolved_flags(Cfg()).get("testing.storage") == "json"


def test_a_person_s_execute_still_follows_the_machine_config(tmp_path, capsys, monkeypatch):
    """The F3 pin applies only to QSphere's runs: `/test` on a Kiwi machine keeps using Kiwi."""
    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    argv = qs.strip_uv(qs.run_command(HOME, run, "android", "staging", tmp_path / "maestro", "debug"))[1]
    args = harness_args(printed_harness_command(execute.main, argv, capsys))
    assert "testing.storage=json" not in (args.set or [])


# ---- 3. generate output ----------------------------------------------------------------------------------------


def test_every_row_key_qsphere_reads_is_a_mandatory_case_field():
    """`qa/cases.json` is written by the generator persona and held to `schema.CASE_FIELDS` by the gate."""
    assert set(qs.GENERATE_ROW_KEYS) <= set(schema.CASE_FIELDS)


@pytest.mark.parametrize("key", qs.GENERATE_ROW_KEYS)
def test_a_suite_missing_a_key_qsphere_reads_fails_the_generate_gate(clean_cases, clean_scenarios, personas, key):
    assert gen_mod.suite_failures(clean_cases, clean_scenarios, users=personas) == []
    broken = [{k: v for k, v in c.items() if k != key} for c in clean_cases]
    assert any(repr(key) in f or "missing field" in f for f in gen_mod.suite_failures(
        broken, clean_scenarios, users=personas))


def test_the_generate_gate_requires_cases_json_to_be_a_list(ctx, clean_scenarios):
    from workflows.testing.stages import write_json

    write_json(ctx.path("qa/cases.json"), {"cases": []})
    write_json(ctx.path("qa/scenarios.json"), clean_scenarios)
    assert gen_mod.STAGE.gate(ctx)                      # QSphere refuses anything but a list


# ---- 4. execute outputs ----------------------------------------------------------------------------------------


def test_the_web_executor_writes_the_rows_and_verdicts_qsphere_reads(tmp_path, ctx_factory, monkeypatch):
    from test_ui_agent_stage import AgentEngine, failing, passing

    from workflows.testing.stages import execute_ui_agent as web_mod

    run = tmp_path / "run"
    seed(run, qsphere_rows())
    monkeypatch.setattr(ui_agent, "browser_problem", lambda browser="": "")
    ctx = ctx_factory(run, flags={"testing.agent_hosts": "staging.example.test"},
                      inputs={"feature": FEATURE, "env": "staging", "build": "web",
                              "base_url": "https://staging.example.test"})
    ctx.engine = AgentEngine({WEB1: passing(WEB1), WEB2: [failing(WEB2), failing(WEB2)]})
    web_mod.STAGE.engine(web_mod.STAGE, ctx)

    data = json.loads((run / qs.RESULT_FILES["web"]).read_text())
    rows = {r["extid"]: r for r in data["results"]}
    assert set(rows) == {WEB1, WEB2}
    for row in rows.values():
        assert set(qs.RESULT_ROW_KEYS) <= set(row)
        assert row["status"] in ("PASS", "FAIL", "BLOCKED", "ERROR")
    assert (rows[WEB1]["status"], rows[WEB2]["status"], rows[WEB2]["cause"]) == ("PASS", "FAIL", "product")
    assert data["tally"] == {"PASS": 1, "FAIL": 1}
    for extid, word in ((WEB1, "passed"), (WEB2, "failed")):    # live progress: one folder per case + its verdict
        assert qs.verdict_word(run / "qa" / "agent" / extid / ui_agent.VERDICT) == word


def test_the_android_executor_writes_the_rows_verdicts_and_drafts_qsphere_reads(tmp_path, ctx_factory):
    from test_android import SERIAL

    android_ok, run, maestro = android_run(tmp_path, ctx_factory)
    data = json.loads((run / qs.RESULT_FILES["android"]).read_text())
    rows = {r["extid"]: r for r in data["results"]}
    assert set(rows) == {AND1, AND2}
    for extid, row in rows.items():
        assert set(qs.RESULT_ROW_KEYS) <= set(row) and row["status"] == "PASS"
        assert row["engine"] == "agent"                        # --android-mode agent: no flow is used
        assert qs.verdict_word(run / "qa" / "android" / extid / ui_agent.VERDICT) == "passed"
        # a PASS leaves the draft flow QSphere sends back (testagent.run_cases reads <extid>/draft.yaml)
        assert (run / "qa" / "android" / extid / app_agent.DRAFT).is_file()
    assert rows[AND1]["profile"] == PROFILE and (SERIAL, PROFILE) in android_ok.signed


def android_run(tmp_path, ctx_factory):
    """Seed as QSphere does, then run `execute_app` in agent mode with the suite's fake device and agent."""
    from test_android import APP, DRAFT, AppAgent, FakeAndroid, agent_pass, write_flow

    from workflows.testing import devices
    from workflows.testing.stages import execute_app as app_mod

    maestro = tmp_path / "maestro-automation"
    write_flow(maestro / ".maestro" / "flows", "cart/ct001.yaml", "# Covers: TC-OTHER-01\n# STATUS: VALIDATED")
    (maestro / "scripts").mkdir()
    run = tmp_path / "run"
    seed(run, qsphere_rows(), {AND1: PROFILE})
    ctx = ctx_factory(run, flags={"testing.maestro_repo": str(maestro), "testing.android_mode": "agent",
                                  "testing.app_variant": "debug"},
                      inputs={"feature": FEATURE, "env": "staging"})
    android = FakeAndroid(maestro, variant="debug")
    # the agent's draft names the app of the variant QSphere asks for (debug)
    ctx.engine = AppAgent({AND1: agent_pass(AND1), AND2: agent_pass(AND2)},
                          draft=DRAFT.replace(APP, devices.APP_IDS["debug"]))
    app_mod.Android = lambda repo, variant: android
    try:
        app_mod.STAGE.engine(app_mod.STAGE, ctx)
    finally:
        app_mod.Android = devices.Android
    return android, run, ctx


# ---- 5. convert output -----------------------------------------------------------------------------------------


def test_convert_writes_the_conversions_qsphere_reads(tmp_path, ctx_factory):
    from test_android import Fixer

    from workflows.testing import devices
    from workflows.testing.stages import convert_flows as conv_mod

    android, run, ctx = android_run(tmp_path, ctx_factory)
    ctx.engine = Fixer()
    conv_mod.Android = lambda repo, variant: android
    try:
        conv_mod.STAGE.engine(conv_mod.STAGE, ctx)
    finally:
        conv_mod.Android = devices.Android
    raw = json.loads((run / "qa" / "android" / "conversions.json").read_text())
    assert isinstance(raw["results"], list)
    got = qs.conversions(run)
    assert set(got) == {AND1, AND2}
    for item in raw["results"]:
        assert item["state"] in ("green", "stuck", "rejected") and "flow" in item
        if item["state"] != "green":
            assert item.get("why")
    assert all(Path(v["flow"]).is_file() for v in got.values() if v["state"] == "green")


# ---- 6. evaluate -----------------------------------------------------------------------------------------------


def review_folder(tmp_path: Path) -> Path:
    """The run folder QSphere's review job builds: the PRD, one-source sources.json, cases and scenarios."""
    run = tmp_path / "review" / "run"
    (run / "qa" / "sources").mkdir(parents=True)
    prd = run / "qa" / "sources" / "prd.md"
    prd.write_text("# Labs cart\nThe cart lists every added test, and an empty cart says so plainly.\n")
    (run / "qa" / "sources.json").write_text(json.dumps(qs.review_sources(FEATURE, prd)))
    rows = qsphere_rows()
    scenarios = [{"id": r["scenario_id"], "module": r["module"], "feature": FEATURE, "description": r["title"],
                  "type": "Functional", "priority": r["priority"], "precondition": r["precondition"],
                  "expected": r["expected"], "qa_comment": "n/a"} for r in rows]
    (run / "qa" / "cases.json").write_text(json.dumps(rows))
    (run / "qa" / "scenarios.json").write_text(json.dumps(scenarios))
    return run


def test_the_review_folder_is_accepted_and_both_eval_files_are_written(tmp_path, ctx_factory):
    from test_pipeline import FakeEngine, eval_json

    run = review_folder(tmp_path)
    cases = json.loads((run / "qa" / "cases.json").read_text())
    scenarios = json.loads((run / "qa" / "scenarios.json").read_text())
    engine = FakeEngine({"evaluate": lambda d: (d / "qa" / "eval.json").write_text(json.dumps(
        eval_json(cases, scenarios)))})
    ctx = ctx_factory(run, inputs={"feature": FEATURE}, engine=engine)
    eval_mod.STAGE.engine(eval_mod.STAGE, ctx)
    assert (run / "qa" / "eval.json").is_file() and (run / "qa" / "eval.mechanical.json").is_file()
    mech = json.loads((run / "qa" / "eval.mechanical.json").read_text())
    assert mech["counts"]["cases"] == 4
    assert str(run / "qa" / "sources" / "prd.md") in engine.requests[0].prompt   # the evaluator reads the PRD
    assert eval_mod.STAGE.gate(ctx) == []


# ---- 7. run metadata -------------------------------------------------------------------------------------------


def test_the_manifest_cost_sums_as_qsphere_sums_it(tmp_path):
    from harness.contracts import Stage, StageResult
    from rfc_agent.runner import _record, run_totals

    manifest: dict = {}
    stage = Stage(name="generate_cases", requires=(), outputs=(), build_prompt=lambda c: "", gate=lambda c: [])
    _record(manifest, stage, "now", StageResult(cost_usd=1.25, duration_s=1.0), ["retry"])
    _record(manifest, stage, "now", StageResult(cost_usd=0.5, duration_s=1.0), [])
    other = Stage(name="sources", requires=(), outputs=(), build_prompt=lambda c: "", gate=lambda c: [])
    _record(manifest, other, "now", StageResult(cost_usd=None, duration_s=0.1), [])
    manifest["operator_wait"] = {"seconds": 3}                      # run-level entries carry no status
    for entry in (manifest["generate_cases"], manifest["sources"]):
        assert "status" in entry and "cost_usd_total" in entry and "cost_usd" in entry
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert qs.run_cost(tmp_path) == 1.75 == run_totals(manifest)[0]


def test_activity_log_lines_keep_the_bracketed_prefix_shape(tmp_path):
    from rfc_agent.engine import log_activity

    log_activity(tmp_path, "generate_cases", "agent started")
    line = (tmp_path / "logs" / "activity.log").read_text().splitlines()[-1]
    assert re.fullmatch(r"\[\d\d:\d\d:\d\d\] \[generate_cases\] agent started", line)
    assert qs.last_activity(tmp_path) == "agent started"


# ---- 8. environment --------------------------------------------------------------------------------------------


def test_harness_axon_models_is_the_axon_model_map():
    from harness.engines import axon

    models = {"opus": "gw-sonnet-x", "sonnet": "gw-sonnet-x"}
    flags = flagmod.resolve(env={"HARNESS_AXON_MODELS": json.dumps(models)})
    assert flags.get("axon.models") == models
    assert axon.map_model("claude-opus-4-1", flags.get("axon.models")) == "gw-sonnet-x"


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    """O1's memory root pointed at a temp folder: the real ~/.config/rfc-agent/memory is never touched."""
    from rfc_agent import memory

    root = tmp_path / "memory"
    monkeypatch.setattr(memory, "MEMORY_ROOT", root)
    qs.write_memory_block(root, ["Always check the empty-cart message text exactly."])
    return root


def test_qsphere_memory_notes_reach_o1s_memory_reader(memory_dir):
    from rfc_agent.memory import load_notes

    for stage in qs.MEMORY_STAGES:
        assert "empty-cart message" in load_notes(stage)


@pytest.mark.xfail(strict=True, reason="F2, by design: memory notes are an rfc-agent feature only. The testing "
                                       "stages build their prompt with stage.build_prompt (stages.run_engine_stage) "
                                       "and never add notes, so QSphere's reviewer notes have no effect in O1")
@pytest.mark.parametrize("stage_name", qs.MEMORY_STAGES)
def test_qsphere_memory_notes_reach_the_testing_stage_prompt(memory_dir, sourced_ctx, stage_name):
    from test_pipeline import FakeEngine, eval_json

    from workflows.testing.stages import sources

    cases = json.loads(sourced_ctx.path("qa/cases.json").read_text())
    scen = json.loads(sourced_ctx.path("qa/scenarios.json").read_text())
    sources.STAGE.engine(sources.STAGE, sourced_ctx)
    engine = FakeEngine({
        "generate_cases": lambda d: None,
        "evaluate": lambda d: (d / "qa" / "eval.json").write_text(json.dumps(eval_json(cases, scen)))})
    sourced_ctx.engine = engine
    mod = gen_mod if stage_name == "generate_cases" else eval_mod
    mod.STAGE.engine(mod.STAGE, sourced_ctx)
    assert "empty-cart message" in engine.requests[0].prompt


def test_langfuse_keys_are_found_in_the_config_file_or_the_environment(tmp_path, monkeypatch):
    from rfc_agent.config import Config

    local = tmp_path / "config.json"
    local.write_text(json.dumps({"LANGFUSE": {"PUBLIC_KEY": "pk-file", "SECRET_KEY": "sk-file"}}))
    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg = Config(local=local)
    assert (cfg.get("LANGFUSE.PUBLIC_KEY"), cfg.get("LANGFUSE.SECRET_KEY")) == ("pk-file", "sk-file")
    assert qs.tracing_configured({}, local)
    local.write_text(json.dumps({}))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-env")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-env")
    cfg = Config(local=local)
    assert (cfg.get("LANGFUSE.PUBLIC_KEY"), cfg.get("LANGFUSE.SECRET_KEY")) == ("pk-env", "sk-env")


def test_a_flat_langfuse_key_counts_for_o1_as_it_does_for_qsphere(tmp_path, monkeypatch):
    from rfc_agent.config import Config

    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    local = tmp_path / "config.json"
    local.write_text(json.dumps({"LANGFUSE.PUBLIC_KEY": "pk", "LANGFUSE.SECRET_KEY": "sk"}))
    assert qs.tracing_configured({}, local)
    assert Config(local=local).get("LANGFUSE.PUBLIC_KEY") == "pk"


def test_nothing_o1_reads_is_named_like_what_qsphere_strips():
    """The worker removes every QSPHERE* / WORKER_* variable; O1 must need none of them (flags or code)."""
    harness_cli.load_registries()
    stripped = [f.name for f in flagmod.registry().values() if f.env_var.startswith(qs.BLOCKED_ENV)]
    assert stripped == []
    pattern = re.compile(r"""(?:environ(?:\.get)?\(|getenv\(|environ\[)\s*["'](?:QSPHERE|WORKER_)""")
    hits = [str(p) for p in (REPO / "src").rglob("*.py") if pattern.search(p.read_text(errors="replace"))]
    assert hits == []


# ---- after O1-8: the generate job with the PRD alone -------------------------------------------------------------


@pytest.mark.parametrize("with_rfc", [True, False])
def test_the_generate_pipeline_runs_green_with_and_without_rfc_and_keeps_the_row_keys(tmp_path, ctx_factory,
                                                                                    recipes, with_rfc):  # noqa: F811
    """QSphere's generate pipeline (sources -> generate_cases -> render_xlsx) through the real runner, with the
    PRD passed as the RFC (today's command) and with the PRD alone (after a pin bump)."""
    from test_pipeline import FakeEngine

    from rfc_agent.runner import run_pipeline
    from workflows.testing import WORKFLOW

    prd = tmp_path / "prd.md"
    prd.write_text("# Labs cart\nREQ-1 the cart lists every added test.\n")
    inputs = {"feature": FEATURE, "prd": str(prd), **({"rfc": str(prd)} if with_rfc else {})}
    engine = FakeEngine(recipes)
    ctx = ctx_factory(tmp_path / "run", inputs=inputs, engine=engine)
    run_pipeline([WORKFLOW.stage(n) for n in ("sources", "generate_cases", "render_xlsx")], ctx)
    rows = json.loads((ctx.run_dir / "qa" / "cases.json").read_text())
    assert isinstance(rows, list) and rows
    assert all(set(qs.GENERATE_ROW_KEYS) <= set(r) for r in rows)
    assert ("There is NO RFC in this run" in engine.requests[0].prompt) is (not with_rfc)
    manifest = json.loads((ctx.run_dir / "manifest.json").read_text())
    assert {k: v["status"] for k, v in manifest.items() if isinstance(v, dict) and "status" in v} == \
        dict.fromkeys(("sources", "generate_cases", "render_xlsx"), "ok")
    assert qs.run_cost(ctx.run_dir) == 0.25                 # the fake engine's one call


# ---- O1-side fixes: F1 (--set), F3 (JSON store under QSphere), F4 (flat config keys) -----------------------------


def test_execute_passes_every_set_on_last_so_the_caller_wins(tmp_path, capsys, no_config, monkeypatch):
    """F1: `--set` is passed on unchanged and after execute's own flags; the harness keeps the last value."""
    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    argv = ["ui-agent", "--platform", "web", "--run-dir", str(run), "--env", "staging", "--build", "b1",
            "--hosts", "staging.example.test", "--set", "testing.agent_hosts=other.example.test",
            "--set", "testing.ui_device="]
    line = printed_harness_command(execute.main, argv, capsys)
    args = harness_args(line)
    assert args.set[-2:] == ["testing.agent_hosts=other.example.test", "testing.ui_device="]
    assert harness_cli.cli_sets(args)["testing.agent_hosts"] == "other.example.test"


def test_execute_leaves_checking_a_set_name_to_the_harness(tmp_path, capsys, no_config, monkeypatch):
    """F1: execute does not keep its own list of flag names; an unknown one reaches the harness, which refuses it."""
    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    run = tmp_path / "run"
    seed(run, qsphere_rows())
    argv = qs.strip_uv(qs.run_command(HOME, run, "android", "staging", tmp_path / "maestro", "debug"))[1]
    args = harness_args(printed_harness_command(execute.main, [*argv, "--set", "testing.no_such_flag=1"], capsys))
    assert "testing.no_such_flag=1" in args.set
    harness_cli.load_registries()
    with pytest.raises(ValueError):
        flagmod.resolve(cli_sets=harness_cli.cli_sets(args), env={})


@pytest.mark.parametrize("asked", ["kiwi", None])
def test_a_qsphere_process_always_gets_the_json_store(tmp_path, ctx_factory, monkeypatch, asked):
    """F3: under O1_LAUNCHER=qsphere the store is JSON even when the flags (config.json or --set) say kiwi."""
    from workflows.testing.store import get_store
    from workflows.testing.store.json_store import JsonCaseStore

    monkeypatch.setenv("O1_LAUNCHER", "qsphere")
    flags = {"testing.storage": asked} if asked else {}
    store = get_store(ctx_factory(tmp_path / "run", inputs={"feature": FEATURE}, flags=flags))
    assert isinstance(store, JsonCaseStore) and Path(store.root) == tmp_path / "run" / "store"


def test_outside_qsphere_the_storage_flag_still_decides(tmp_path, ctx_factory, monkeypatch):
    from workflows.testing.store import get_store

    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    with pytest.raises(ValueError, match="unknown testing.storage"):
        get_store(ctx_factory(tmp_path / "run", flags={"testing.storage": "nope"}))


def test_the_nested_langfuse_key_wins_over_the_flat_one(tmp_path, monkeypatch):
    """F4: the flat spelling is a fallback only."""
    from rfc_agent.config import Config

    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    local = tmp_path / "config.json"
    local.write_text(json.dumps({"LANGFUSE": {"PUBLIC_KEY": "nested"}, "LANGFUSE.PUBLIC_KEY": "flat",
                                 "LANGFUSE.SECRET_KEY": "flat-sk"}))
    cfg = Config(local=local)
    assert cfg.get("LANGFUSE.PUBLIC_KEY") == "nested" and cfg.get("LANGFUSE.SECRET_KEY") == "flat-sk"
    assert cfg.get("LANGFUSE.HOST", "dflt") == "dflt"
