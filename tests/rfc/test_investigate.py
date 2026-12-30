"""Investigate: plan checks, rendering, post-agent checks, hook, UI assignment, pauses, and an end-to-end run with a
fake `claude` that plays the lead, tracers and 1c by writing the files they would write (no tokens spent)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from rfc_agent.investigate import checks, pauses, plan, ui
from rfc_agent.investigate.config import resolve

# ---- fixtures -------------------------------------------------------------------------------------


def _reqs():
    return {"granularity": "grouped", "requirements": [
        {"id": "REQ-1", "priority": "must", "text": "nudge on similar name", "quote": "If similar…", "flows": ["F1"]},
        {"id": "REQ-2", "priority": "nice", "text": "copy", "quote": "Copy…", "flows": []}]}


def _flows():
    return {"flows": [{"id": "F1", "name": "Create patient",
                       "trigger": {"surface": "mweb", "screens": ["Add patient"], "action": "Save"},
                       "reqs": ["REQ-1"],
                       "hops": [{"n": 1, "repo": "svc", "what": "POST /v4/users/{id}/patients", "anchor": "x",
                                 "confidence": "map"},
                                {"n": 2, "repo": "bff", "what": "BFF", "anchor": "y", "confidence": "inferred"}],
                       "verify": ["same-name behaviour"], "ignore": []}],
            "tracers": [{"id": "T1", "flows": ["F1"], "repos": ["svc"], "why": "create path"}],
            "no_flow_reqs": ["REQ-2"]}


def _scope(run_dir: Path, figma=None):
    return {"repos_root": str(run_dir / "root"),
            "repos": [{"repo": "svc", "path": str(run_dir / "_snap" / "svc"), "source": "snapshot", "sha": "abc"}],
            "figma": figma or []}


def _snapshot(run_dir: Path):
    d = run_dir / "_snap" / "svc" / "app"
    d.mkdir(parents=True)
    (d / "patient.py").write_text("def create_new_patient(p):\n    exclude_patient_id = 1\n    return {'patient': p}\n")


# ---- config & plan --------------------------------------------------------------------------------


def test_presets_and_precedence():
    class C:
        def get(self, k, d=None):
            return {"INVESTIGATE": {"MAX_TRACERS": 9}}.get(k, d)

    s = resolve(C(), {"PRESET": "fast"})
    assert s["TRACER_SPLIT"] == "hop" and s["MAX_TRACERS"] == 9 and s["REQ_GRANULARITY"] == "grouped"
    assert resolve(None)["PRESET"] == "balanced" and resolve(None)["MAX_TRACERS"] == 6
    with pytest.raises(SystemExit):
        resolve(None, {"REQ_GRANULARITY": "huge"})


def test_each_preset_sets_its_own_tracer_knobs():
    fast, balanced = resolve(None, {"PRESET": "fast"}), resolve(None)
    assert (fast["ENTRY_PREPASS"], fast["SCREENS_PER_READER"], fast["TRACER_EFFORT"], fast["TRACER_CALL_BUDGET"]) == (
        True, 15, "low", 40)
    assert (balanced["ENTRY_PREPASS"], balanced["SCREENS_PER_READER"], balanced["TRACER_EFFORT"],
            balanced["TRACER_CALL_BUDGET"]) == (True, 50, "medium", 80)


def test_config_overrides_models_efforts_and_timeouts():
    class C:
        def get(self, k, d=None):
            return {"INVESTIGATE": {"LEAD_MODEL": "m-lead", "UI_EFFORT": "low", "TRACER_TIMEOUT_S": 5,
                                    "_note": "ignored"}}.get(k, d)

    s = resolve(C())
    assert (s["LEAD_MODEL"], s["UI_EFFORT"], s["TRACER_TIMEOUT_S"]) == ("m-lead", "low", 5)
    assert s["LEAD_TIMEOUT_S"] == 1200 and "_note" not in s  # untouched keys keep the base value


def test_plan_check_catches_each_rule(tmp_path):
    assert plan.check(_reqs(), _flows(), _scope(tmp_path), 6) == []
    f = _flows()
    f["flows"][0]["verify"] = []
    f["flows"][0]["reqs"] = ["REQ-9"]
    f["no_flow_reqs"] = []
    f["tracers"] = [{"id": "T1", "flows": ["F1"], "repos": ["nope"], "why": ""}] * 2
    errs = "\n".join(plan.check(_reqs(), f, _scope(tmp_path), 1))
    for needle in ("verify", "unknown REQ id REQ-9", "REQ-1, REQ-2", "limit 1", "duplicate tracer", "nope"):
        assert needle in errs


def test_plan_check_tracers_read_only_scope_repos(tmp_path):
    f = _flows()
    f["tracers"][0]["repos"] = ["svc", "bff"]  # bff is a hop of F1 but not in scope
    assert plan.check(_reqs(), f, _scope(tmp_path), 6) == [
        "T1: repos bff are not in scope — a tracer reads only scope repos"]
    f = _flows()
    f["flows"].append({"id": "F2", "name": "App only", "reqs": [], "verify": ["x"],
                       "hops": [{"n": 1, "repo": "android app", "what": "UI", "anchor": "", "confidence": "prd"}]})
    assert plan.check(_reqs(), f, _scope(tmp_path), 6) == []  # nothing in scope to trace → no tracer needed


def test_repos_needing_attention_and_render(tmp_path):
    scope = _scope(tmp_path)
    missing, no_snap = plan.repos_needing_attention(_flows(), scope)
    assert missing == {"bff": ["F1"]} and no_snap == {}
    scope["repos"].append({"repo": "bff", "path": None, "source": "context-index-only"})
    assert plan.repos_needing_attention(_flows(), scope) == ({}, {"bff": ["F1"]})
    md = plan.render_flows(_flows(), scope, "balanced", 6)
    assert "⚠ no snapshot" in md and "T1" in md
    assert "not in scope — not traced" in plan.render_flows(_flows(), _scope(tmp_path), "balanced", 6)
    brief = plan.render_brief(_flows()["tracers"][0], _flows(), _reqs(), scope,
                              {"svc": {"code_index": False, "age_note": "contracts from commit 6db00de"}})
    assert "code index: no" in brief and "V1 same-name behaviour" in brief and "REQ-1: nudge" in brief


def test_load_json_tolerates_fence(tmp_path):
    p = tmp_path / "x.json"
    p.write_text('```json\n{"a": 1}\n```')
    assert plan.load_json(p) == ({"a": 1}, "")
    p.write_text("not json")
    assert plan.load_json(p)[0] is None


# ---- checks ---------------------------------------------------------------------------------------

FACTS = """## F1 Create patient
### Hop chain
- svc/app/patient.py:1 create_new_patient
### Shapes
- returns {"patient": ...} (svc/app/patient.py:3)
### Callers
### Existing behaviour
- none found — searched: merge
### Data model
### Out-of-scope calls
- calls bff_service
### Verify answers
### Unknowns
"""


def test_tracer_checks_split_must_fix_and_flags(tmp_path):
    _snapshot(tmp_path)
    t = _flows()["tracers"][0]
    facts = tmp_path / "facts"
    facts.mkdir()
    (facts / "T1.md").write_text(FACTS + "\n- svc/app/patient.py:99 bad line\n- svc/app/gone.py:1 x\n"
                                 "- `exclude_patient_id` not found in svc\n")
    res = checks.check_tracer(t, _flows(), plan.scope_repos(_scope(tmp_path)), tmp_path)
    mf = "\n".join(res["must_fix"])
    assert "line out of range" in mf and "file not found" in mf and "exclude_patient_id" in mf
    flags = "\n".join(res["flags"])
    assert "Callers has no citation" in flags and "verify items unanswered" in flags
    assert "Shapes" not in flags  # Shapes has a citation
    (facts / "T1.md").unlink()
    assert checks.check_tracer(t, _flows(), {}, tmp_path)["must_fix"] == ["facts/T1.md was not written"]


def test_ui_checks(tmp_path):
    (tmp_path / "facts").mkdir()
    (tmp_path / "facts" / "UI1.md").write_text('## F1 Create\n- "Save patient" (1:2) (9:9) REQ-1 REQ-7\n')
    r = {"id": "UI1", "flows": ["F1", "F2"], "node_ids": {"1:2"}, "texts": {"Save"}}
    res = checks.check_ui(r, _flows(), _reqs(), tmp_path)
    assert res["must_fix"] == ["node ids not in the export: 9:9"]
    flags = "\n".join(res["flags"])
    assert "F2" in flags and "REQ-7" in flags and "quoted string" in flags


# ---- hook -----------------------------------------------------------------------------------------


def _hook(mode, event, env):
    return subprocess.run([sys.executable, "-m", "rfc_agent.investigate.hook", mode], input=json.dumps(event),
                          capture_output=True, text=True, env={**os.environ, **env})


def test_hook_confines_writes_and_nudges_once(tmp_path):
    env = {"INVESTIGATE_RUN_DIR": str(tmp_path), "INVESTIGATE_WRITE_ALLOW": "facts/T1.md,work/ui/*",
           "INVESTIGATE_COUNTER": str(tmp_path / "n"), "INVESTIGATE_CALL_BUDGET": "2"}
    ok = _hook("pre", {"tool_input": {"file_path": str(tmp_path / "facts" / "T1.md")}}, env)
    assert ok.returncode == 0
    assert _hook("pre", {"tool_input": {"file_path": str(tmp_path / "work/ui/a.md")}}, env).returncode == 0
    bad = _hook("pre", {"tool_input": {"file_path": str(tmp_path / "_snap" / "svc" / "x.py")}}, env)
    assert bad.returncode == 2 and "read-only" in bad.stderr
    assert _hook("pre", {"tool_input": {"file_path": "/etc/hosts"}}, env).returncode == 2
    outs = [_hook("post", {}, env).stdout for _ in range(3)]
    assert outs[0] == "" and "Wrap up now" in outs[1] and outs[2] == ""


# ---- UI assignment --------------------------------------------------------------------------------


def _export(run_dir: Path):
    snap = run_dir / "_inputs" / "figma" / "K-1-2"
    snap.mkdir(parents=True)
    frames = []
    for i, (name, sec) in enumerate([("Add patient", "Patient"), ("Add patient error", "Patient"),
                                     ("Cart", "Cart")], 1):
        doc = {"document": {"type": "FRAME", "absoluteBoundingBox": {"x": 0, "y": 0, "width": 360, "height": 800},
                            "children": [{"type": "TEXT", "characters": f"text {i}",
                                          "absoluteBoundingBox": {"x": 10, "y": 10 * i, "width": 50, "height": 10}}]}}
        (snap / f"1-{i}.json").write_text(json.dumps(doc))
        frames.append({"id": f"1:{i}", "name": name, "section": sec, "json": f"1-{i}.json", "png": f"1-{i}.png"})
    (snap / "index.json").write_text(json.dumps({"frames": frames}))
    return [{"run_dir_rel": "_inputs/figma/K-1-2", "sections": [{"name": "Patient", "include": True},
                                                                  {"name": "Cart", "include": True}]}]


def test_ui_readers_keep_a_flows_section_together(tmp_path):
    scope = _scope(tmp_path, _export(tmp_path))
    readers = ui.plan_readers(tmp_path, scope, _flows(), per_reader=2)
    owner = next(r for r in readers if "Patient" in r["sections"])
    assert owner["flows"] == ["F1"] and len(owner["frames"]) == 2  # the section was not split
    path, ids, texts = ui.write_reader_inputs(tmp_path, owner)
    assert ids == {"1:1", "1:2"} and "text 1" in texts and "render: _inputs/figma/K-1-2/1-1.png" in path.read_text()


# ---- pauses (file mode) ---------------------------------------------------------------------------


def test_pause_file_mode_returns_picks_feedback_and_answers(tmp_path):
    from rfc_agent.scope import confirm

    items = [confirm.Item("retry", "bff", "bff"), confirm.Item("question", "Q1", "who owns the BFF?")]

    def answer():
        prop = tmp_path / "confirm" / "investigate-pause2.proposal.json"
        while not prop.exists():
            time.sleep(0.01)
        (tmp_path / "confirm" / "investigate-pause2.answers.json").write_text(json.dumps(
            {"selected": [1], "add_repos": ["labs_agg"], "feedback": "merge F2", "answers": {"Q1": "cart team"}}))

    threading.Thread(target=answer, daemon=True).start()
    out = pauses.ask(2, tmp_path, "hdr", items, file_mode=True, accept_defaults=False,
                     questions={"Q1": {"question": "who owns the BFF?"}}, timeout_s=10)
    # add_repos is ignored: Scope's repos are final
    assert [(i.key, i.include) for i in out["items"]] == [("bff", True), ("Q1", False)]
    assert out["feedback"] == "merge F2" and out["answers"] == {"Q1": "cart team"}


# ---- end to end with a fake claude ----------------------------------------------------------------

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, re, sys, uuid
prompt = sys.stdin.read()
args = sys.argv[1:]
cwd = os.getcwd()
sid = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
def w(rel, text):
    p = os.path.join(cwd, rel); os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "w").write(text)
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid, "mcp_servers": []}))
log = os.environ.get("FAKE_LOG")
if log: open(log, "a").write(prompt.split("\n", 1)[0][:60] + " | resume=" + str("--resume" in args) + "\n")
if os.environ.get("FAKE_PROMPTS"): open(os.environ["FAKE_PROMPTS"], "a").write(prompt + "\n=====\n")
if "you only PLAN" in prompt:
    w("work/reqs.json", json.dumps(%REQS%))
    w("work/flows.json", json.dumps(%FLOWS%))
    w("work/approaches.json", json.dumps(%APPROACHES%))
elif "You trace how one part" in prompt:
    out = re.search(r"write (facts/\S+\.md)", prompt).group(1)
    owned = sorted(set(re.findall(r"^- (TP\d+) ", prompt, re.M)))
    checks = "".join("- %s holds — fits (svc/app/patient.py:1)\n" % k for k in owned)
    w(out, %FACTS% + ("\n## Approach checks\n" + checks if "## Approach checks" in prompt else ""))
elif "You read product designs" in prompt:
    out = re.search(r"write (facts/\S+\.md)", prompt).group(1)
    w(out, "## F1 Create patient\n- screens (1:1)\n")
elif "These problems were found" in prompt:
    out = re.search(r"in (facts/\S+\.md)", prompt).group(1)
    p = os.path.join(cwd, out); t = open(p).read().replace("svc/app/patient.py:99", "svc/app/patient.py:2")
    open(p, "w").write(t)
elif "The tracers are done" in prompt:
    w("work/understanding.md", "## Cross-flow constraints\n- svc returns {patient} (svc/app/patient.py:3)\n")
    w("work/open_questions.json", json.dumps({"questions": [{"id": "Q1", "question": "who owns the BFF?",
                                                            "blocks": ["REQ-1"], "suggested_answer": None}]}))
    if "work/comparison.json" in prompt:
        row = lambda aid, v: {"id": aid, "verdict": v, "merit": {"ownership": "svc"},
                              "cost": {"repos": ["svc"], "changes": 2}}
        a1 = row("A1", os.environ.get("FAKE_A1", "viable"))
        w("work/comparison.json", json.dumps({"approaches": [a1, row("A2", "viable")],
                                              "recommendation": {"id": "A2", "reasons": ["svc owns the rule"]}}))
elif "The human approved approach" in prompt:
    w("work/understanding.md", "## Approved approach\n- A2 (svc/app/patient.py:1)\n")
    extra = [{"repo": "svc", "path": "app/patient.py", "symbol": "create_new_patient", "change": "log it"}]
    w("work/extra_touchpoints.json", json.dumps({"touch_points": extra if os.environ.get("FAKE_EXTRA") else []}))
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write", "input": {}}]}}))
print(json.dumps({"type": "result", "subtype": "success", "session_id": sid, "total_cost_usd": 0.01,
                  "num_turns": 2, "result": "done"}))
'''


def _approaches():
    tp = lambda tid, change: {"id": tid, "repo": "svc", "path": "app/patient.py", "symbol": "create_new_patient",  # noqa: E731
                              "change": change}
    return {"approaches": [
        {"id": "A1", "name": "Flag in the client", "shape": "direct", "idea": "client decides",
         "touch_points": [tp("A1-TP1", "add a flag")]},
        {"id": "A2", "name": "Service owns the nudge", "shape": "restructure", "idea": "svc decides",
         "touch_points": [tp("A2-TP1", "return a nudge"),
                          {"id": "A2-TP2", "repo": "bff", "path": "x.js", "change": "forward it"}],
         "relies_on": [{"repo": "svc", "package": "flagsdk", "call": "client.is_enabled",
                        "as_used": "client.is_enabled(k, user=u)"}]}]}


def test_investigate_end_to_end_with_fake_claude(tmp_path, monkeypatch):
    run = tmp_path / "run"
    (run / "raw").mkdir(parents=True)
    (run / "raw" / "prd.md").write_text("# PRD\nIf similar…")
    _snapshot(run)
    flows = _flows()
    # F1 keeps its bff hop (not in scope): reported, never asked about → no pause
    scope = _scope(run, _export(run))
    (run / "scope.json").write_text(json.dumps(scope))
    facts = FACTS + "- svc/app/patient.py:99 off by a lot\n"
    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE.replace("%REQS%", repr(_reqs())).replace("%FLOWS%", repr(flows))
                    .replace("%FACTS%", repr(facts)).replace("%APPROACHES%", repr(_approaches())))
    fake.chmod(0o755)
    log = tmp_path / "calls.log"

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setattr("rfc_agent.investigate.cli.get_config", lambda: Cfg())
    monkeypatch.setattr("rfc_agent.investigate.repo_info.index_info", lambda *a, **k: {})
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(run), "--yes"]) == 0
    calls = log.read_text().splitlines()
    assert any("ROLE" in c and "resume=False" in c for c in calls)
    chk = json.loads((run / "facts" / "T1.check.json").read_text())
    assert chk["status"] == "flagged" and chk["before_fix"]["must_fix"]  # broken citation fixed by the tracer
    assert (run / "facts" / "UI1.md").exists() and (run / "work" / "briefs" / "T1.md").exists()
    assert (run / "work" / "understanding.md").exists() and (run / "logs" / "lead.session").exists()
    status = json.loads((run / "logs" / "status.json").read_text())
    assert status["step"] == "done" and {a["id"] for a in status["agents"]} >= {"lead", "T1", "UI1"}
    kinds = [json.loads(x)["kind"] for x in (run / "logs" / "progress.jsonl").read_text().splitlines()]
    assert kinds[0] == "config" and "1a_done" in kinds and "1c_done" in kinds and kinds[-1] == "done"
    assert "outside" in kinds and "pause1" not in kinds and "pause2" not in kinds
    assert not (run / "confirm").exists()
    # approaches: the shared touch point is one entry, owned by T1, looked up and checked once
    reg = json.loads((run / "work" / "touchpoints.json").read_text())["touch_points"]
    svc_tp = next(r for r in reg if r["repo"] == "svc")
    assert svc_tp["used_by"] == ["A1-TP1", "A2-TP1"] and svc_tp["owner"] == "T1"
    assert svc_tp["lookup"]["defined_at"] == "svc/app/patient.py:1"
    assert next(r for r in reg if r["repo"] == "bff")["unchecked"] == "not in scope"
    assert "## Approach touch points you own" in (run / "work" / "briefs" / "T1.md").read_text()
    assert "## Approach checks" in (run / "facts" / "T1.md").read_text()
    assert "TP1 holds" in (run / "work" / "approaches.md").read_text()
    decision = json.loads((run / "work" / "decision.json").read_text())
    assert decision["approach"] == "A2" and decision["chosen_by"] == "default"  # --yes takes the recommendation
    assert {"touchpoints", "comparison", "approach_done", "1d_done"} <= set(kinds)
    assert "## Approved approach" in (run / "work" / "understanding.md").read_text()
    # 1c resumed the lead's session from 1a
    assert any("The tracers are done" in c or "resume=True" in c for c in calls)
    # rerun resumes: nothing runs again
    n = len(calls)
    assert cli.main(["--run-dir", str(run), "--yes"]) == 0
    assert len(log.read_text().splitlines()) == n


def test_investigate_needs_stage0_output(tmp_path):
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(tmp_path)]) == 1


_ = textwrap  # (kept for readability of fixtures above)


def test_hook_checks_citations_at_write_time(tmp_path):
    _snapshot(tmp_path)
    src = tmp_path / "_snap" / "svc" / "app" / "patient.py"
    src.write_text(src.read_text() + "".join(f"# filler {i}\n" for i in range(20)))
    (tmp_path / "scope.json").write_text(json.dumps(_scope(tmp_path)))
    facts = tmp_path / "facts" / "T1.md"
    facts.parent.mkdir()
    facts.write_text("- svc/app/gone.py:1 x\n- `create_new_patient` returns (svc/app/patient.py:15)\n"
                     "- `exclude_patient_id` not found in svc\n- svc/app/patient.py:1 ok `create_new_patient`\n"
                     "- `create_new_patient` (_snap/svc/app/patient.py:16)\n")
    env = {"INVESTIGATE_RUN_DIR": str(tmp_path), "INVESTIGATE_CHECK_FILES": "facts/T1.md"}
    ev = {"tool_name": "Write", "tool_input": {"file_path": str(facts)}}
    out = _hook("post", ev, env).stdout
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "gone.py:1 — file not found" in ctx
    assert "patient.py:15 doesn't mention `create_new_patient`" in ctx  # off-by-some line number
    assert "claimed not found: `exclude_patient_id`" in ctx
    assert "patient.py:1 doesn't mention" not in ctx  # the correct line is not reported
    assert "start with '_snap/'" in ctx and "patient.py:16 doesn't mention" in ctx  # prefixed form still checked
    assert _hook("post", {"tool_name": "Read", "tool_input": {"file_path": str(facts)}}, env).stdout == ""
    other = {"tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "work" / "x.md")}}
    assert _hook("post", other, env).stdout == ""  # not a checked file


# ---- stopping a run: the agents go down with it ----------------------------------------------------------------------

SLEEPING_CLAUDE = """#!/usr/bin/env python3
import json, sys, time
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}), flush=True)
time.sleep(60)
"""


def test_kill_live_agents_stops_a_running_agent_and_the_run_can_go_on(tmp_path):
    import threading
    import time

    from rfc_agent.investigate import agent

    fake = tmp_path / "claude"
    fake.write_text(SLEEPING_CLAUDE)
    fake.chmod(0o755)

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    run = tmp_path / "run"
    run.mkdir()
    spec = agent.AgentSpec(
        label="lead", model="m", effort=None, builtin_tools=("Read",), write_allow=(), use_context=False
    )
    got = {}
    t = threading.Thread(target=lambda: got.setdefault("res", agent.run(spec, "hi", run, Cfg())))
    t.start()
    for _ in range(100):  # wait for the agent to be up
        with agent._LIVE_LOCK:
            if agent._LIVE:
                break
        time.sleep(0.05)
    started = time.monotonic()
    assert agent.kill_live_agents() == 1
    t.join(timeout=15)
    assert not t.is_alive() and time.monotonic() - started < 10  # not the 60 seconds the agent would have slept
    assert got["res"].ok is False and not agent._LIVE  # recorded as failed, and nothing is left registered
    assert agent.kill_live_agents() == 0


def test_an_interrupt_while_handing_the_agent_its_prompt_still_ends_and_forgets_it(tmp_path, monkeypatch):
    import pytest

    from rfc_agent.investigate import agent

    killed = []

    class Pipe:
        def write(self, text):
            raise KeyboardInterrupt

        def close(self):
            pass

    class Proc:
        pid = 4242
        stdin, stdout = Pipe(), Pipe()

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(agent, "_kill_group", lambda proc: killed.append(proc.pid))
    spec = agent.AgentSpec(
        label="lead", model="m", effort=None, builtin_tools=("Read",), write_allow=(), use_context=False
    )
    res = agent.AgentResult(label="lead", ok=False)
    stream = tmp_path / "lead.stream.jsonl"
    with pytest.raises(KeyboardInterrupt):
        agent._run_proc(["claude"], "hi", tmp_path, {}, spec, stream, res, None, None)
    assert killed == [4242] and not agent._LIVE


# ---- approaches ----------------------------------------------------------------------------------


def test_approaches_check_catches_each_rule(tmp_path):
    from rfc_agent.investigate import approaches as ap

    assert ap.check(_approaches(), _flows(), _scope(tmp_path)) == []
    assert "was not written" in ap.check(None, _flows(), _scope(tmp_path))[0]
    bad = _approaches()
    bad["approaches"] *= 2  # four approaches, duplicate ids
    bad["approaches"][0] = {**bad["approaches"][0], "shape": "huge", "touch_points": [{"id": "X", "repo": "svc"}]}
    errs = "\n".join(ap.check(bad, _flows(), _scope(tmp_path)))
    for needle in ("limit 3", "duplicate approach ids", "shape must be", "must look like A1-TP1", "repo and a path"):
        assert needle in errs
    lonely = _approaches()
    flows = _flows()
    flows["tracers"][0]["repos"] = ["svc"]
    scope = _scope(tmp_path)
    scope["repos"].append({"repo": "web", "path": str(tmp_path / "_snap" / "web")})
    lonely["approaches"][0]["touch_points"].append({"id": "A1-TP2", "repo": "web", "path": "a.js", "change": "x"})
    assert "repo web is read by no tracer and is in no flow's hops" in "\n".join(ap.check(lonely, flows, scope))


def test_registry_gives_each_unique_touch_point_one_owner(tmp_path):
    from rfc_agent.investigate import approaches as ap

    flows = _flows()
    flows["flows"].append({"id": "F2", "name": "Edit", "reqs": [], "verify": ["x"],
                           "hops": [{"n": 1, "repo": "svc", "what": "PUT patient via create_new_patient",
                                     "anchor": "interface:svc:put", "confidence": "map"}]})
    flows["tracers"].append({"id": "T2", "flows": ["F2"], "repos": ["svc"], "why": "edit"})
    reg = ap.registry(_approaches(), flows, _scope(tmp_path))
    svc = [r for r in reg if r["repo"] == "svc"]
    assert len(svc) == 1 and svc[0]["used_by"] == ["A1-TP1", "A2-TP1"]
    assert svc[0]["owner"] == "T2"  # its flow's hops mention the symbol


def test_hop_owners_trace_a_shared_hop_once(tmp_path):
    from rfc_agent.investigate import approaches as ap

    flows = _flows()
    hop = {"n": 1, "repo": "svc", "what": "POST", "anchor": "interface:svc:create", "confidence": "map"}
    flows["flows"][0]["hops"][0] = dict(hop)
    flows["flows"].append({"id": "F2", "name": "Other", "reqs": [], "verify": ["x"], "hops": [dict(hop)]})
    flows["tracers"].append({"id": "T2", "flows": ["F2"], "repos": ["svc"], "why": "other"})
    shared = ap.hop_owners(flows)
    assert shared == {("svc", "interface:svc:create"): "T1"}
    lines = "\n".join(ap.brief_section(flows["tracers"][1], [], shared, flows))
    assert "traced by T1" in lines and "F2 hop 1" in lines
    assert ap.brief_section(flows["tracers"][0], [], shared, flows) == []


def test_lookup_finds_definition_signature_callers_and_library_usage(tmp_path):
    from rfc_agent.investigate import approaches as ap

    snap = tmp_path / "_snap" / "svc"
    (snap / "app").mkdir(parents=True)
    (snap / "tests").mkdir()
    (snap / "app" / "patient.py").write_text(
        "def create_new_patient(p,\n                       nudge=False):\n    return {'patient': p}\n")
    (snap / "app" / "views.py").write_text("x = create_new_patient(body)\nok = client.is_enabled('k', user=u)\n")
    (snap / "tests" / "test_p.py").write_text("create_new_patient({})\n")
    (snap / "uv.lock").write_text('[[package]]\nname = "flagsdk"\nversion = "2.4.1"\n')
    rec = {"repo": "svc", "path": "app/patient.py", "symbol": "create_new_patient"}
    lk = ap.lookup(rec, snap)
    assert lk["defined_at"] == "svc/app/patient.py:1" and "nudge=False" in lk["signature"]
    assert [c["at"] for c in lk["callers"]] == ["svc/app/views.py:1"]
    assert [c["at"] for c in lk["test_callers"]] == ["svc/tests/test_p.py:1"]
    lib = ap.library_lookup({"repo": "svc", "package": "flagsdk", "call": "client.is_enabled"}, snap)
    assert lib["pinned"][0] == "uv.lock: flagsdk == 2.4.1"
    assert lib["usages"][0]["at"] == "svc/app/views.py:2"


def test_tracer_must_report_every_owned_touch_point():
    from rfc_agent.investigate import approaches as ap

    reg = [{"key": "TP1", "owner": "T1"}, {"key": "TP2", "owner": "T1"}, {"key": "TP3", "owner": "T2"}]
    text = "## F1 x\n### Shapes\n## Approach checks\n- TP1 holds — fine (svc/a.py:1)\n"
    assert "TP2" in ap.check_tracer("T1", text, reg)[0]
    assert ap.check_tracer("T1", text + "- TP2 breaks — callers (svc/b.py:3)\n", reg) == []
    assert ap.check_tracer("T3", text, reg) == []


def test_comparison_check_and_render(tmp_path):
    from rfc_agent.investigate import approaches as ap

    good = {"approaches": [{"id": "A1", "verdict": "not_viable", "merit": {"a": 1}, "cost": {"b": 2}},
                           {"id": "A2", "verdict": "viable", "merit": {"a": 1}, "cost": {"repos": ["svc"]}}],
            "recommendation": {"id": "A2", "reasons": ["owns it"]}}
    assert ap.check_comparison(good, _approaches()) == []
    bad = json.loads(json.dumps(good))
    bad["recommendation"]["id"] = "A1"
    bad["approaches"][1]["verdict"] = "viable_with_fixes"
    errs = "\n".join(ap.check_comparison(bad, _approaches()))
    assert "is not_viable" in errs and "needs the fixes listed" in errs
    md = ap.render_comparison(_approaches(), good, ap.registry(_approaches(), _flows(), _scope(tmp_path)), {})
    assert "Recommended: **A2**" in md and "| A2 [Recommended] |" in md and "A2-TP2 bff/x.js" in md


def test_options_are_generated_into_section_3():
    from rfc_agent.investigate import approaches as ap

    comparison = {"approaches": [{"id": "A2", "verdict": "viable", "merit": {"ownership": "svc"}, "cost": {}}],
                  "recommendation": {"id": "A2", "reasons": ["svc owns it"]}}
    decision = {"approach": "A1", "chosen_by": "human", "feedback": "keep it small"}
    body = ap.render_options(decision, _approaches(), comparison)
    assert "## Recommendation: A1 Flag in the client" in body and "over the agent's recommended A2" in body
    assert "*Chosen by you, with notes: keep it small.*" in body
    rfc = "# RFC\n## 3. Options\nlead text\n## Recommendation: old\nx\n## 4. Design\nd\n"
    out = ap.insert_options(rfc, body)
    assert "lead text" not in out and "old" not in out and out.count("## 3. Options") == 1
    assert ap.insert_options(out, body) == out  # idempotent
    assert ap.approved_paths(_approaches(), "A2") == {"svc/app/patient.py", "bff/x.js"}


def test_approach_pause_file_mode(tmp_path):
    options = [{"id": "A1", "label": "direct"}, {"id": "A2", "label": "restructure"}]

    def answer():
        prop = tmp_path / "confirm" / "investigate-approach.proposal.json"
        while not prop.exists():
            time.sleep(0.01)
        data = json.loads(prop.read_text())
        assert data["recommended"] == "A2" and [i["include"] for i in data["items"]] == [False, True]
        (tmp_path / "confirm" / "investigate-approach.answers.json").write_text(
            json.dumps({"selected": [1], "feedback": "keep the endpoint"}))

    threading.Thread(target=answer, daemon=True).start()
    out = pauses.ask_approach(tmp_path, "hdr", options, "A2", file_mode=True, accept_defaults=False, timeout_s=10)
    assert out == {"approach": "A1", "feedback": "keep the endpoint", "chosen_by": "human"}
    assert pauses.ask_approach(tmp_path, "hdr", options, "A2", file_mode=True, accept_defaults=True)["approach"] == "A2"


def test_investigate_approach_pause_in_file_mode_and_a_gained_touch_point(tmp_path, monkeypatch):
    run = tmp_path / "run"
    (run / "raw").mkdir(parents=True)
    (run / "raw" / "prd.md").write_text("# PRD\nIf similar…")
    _snapshot(run)
    (run / "scope.json").write_text(json.dumps(_scope(run)))
    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE.replace("%REQS%", repr(_reqs())).replace("%FLOWS%", repr(_flows()))
                    .replace("%FACTS%", repr(FACTS)).replace("%APPROACHES%", repr(_approaches())))
    fake.chmod(0o755)

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setenv("FAKE_EXTRA", "1")
    monkeypatch.setattr("rfc_agent.investigate.cli.get_config", lambda: Cfg())
    monkeypatch.setattr("rfc_agent.investigate.repo_info.index_info", lambda *a, **k: {})
    seen = {}

    def answer():
        prop = run / "confirm" / "investigate-approach.proposal.json"
        t0 = time.time()
        while not prop.exists() and time.time() - t0 < 60:
            time.sleep(0.05)
        seen.update(json.loads(prop.read_text()))
        (run / "confirm" / "investigate-approach.answers.json").write_text(
            json.dumps({"selected": [1], "feedback": "keep it small"}))
        prop2 = run / "confirm" / "investigate-pause2.proposal.json"  # Pause 2 is on by default
        t0 = time.time()
        while not prop2.exists() and time.time() - t0 < 60:
            time.sleep(0.05)
        seen["pause2"] = json.loads(prop2.read_text())
        (run / "confirm" / "investigate-pause2.answers.json").write_text(
            json.dumps({"selected": [1], "answers": {"Q1": "the svc team"}}))

    threading.Thread(target=answer, daemon=True).start()
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(run), "--confirm-file"]) == 0
    assert seen["recommended"] == "A2" and [i["key"] for i in seen["items"]] == ["A1", "A2"]
    decision = json.loads((run / "work" / "decision.json").read_text())
    assert decision == {"approach": "A1", "name": "Flag in the client", "shape": "direct", "recommended": "A2",
                        "prd": None, "prd_failed": False, "chosen_by": "human", "feedback": "keep it small"}
    # the gained touch point was looked up and checked by one targeted tracer
    reg = json.loads((run / "work" / "touchpoints.json").read_text())["touch_points"]
    assert reg[-1]["owner"] == "TX1" and reg[-1]["used_by"] == ["A1-X1"]
    assert "## Approach checks" in (run / "facts" / "TX1.md").read_text()
    kinds = [json.loads(x)["kind"] for x in (run / "logs" / "progress.jsonl").read_text().splitlines()]
    assert {"approach_pause", "approach_done", "extra", "1d_done"} <= set(kinds)
    assert json.loads((run / "logs" / "investigate.json").read_text())["approach"] == "A1"
    # Pause 2 asked the open question after 1d, and the answer reached the lead as fact
    assert [i["key"] for i in seen["pause2"]["items"]] == ["Q1"]
    assert "the svc team" in (run / "work" / "answers.md").read_text()
    assert {"1d_done", "pause2"} <= set(kinds) and kinds.index("1d_done") < kinds.index("pause2")


# ---- the PRD's own approach -----------------------------------------------------------------------


def _prd_approaches():
    a = _approaches()
    a["approaches"][0].update(source="prd", prd_quote="If similar")
    return a


def test_prd_approach_must_quote_the_prd(tmp_path):
    from rfc_agent.investigate import approaches as ap

    flows, scope = _flows(), _scope(tmp_path)
    assert ap.check(_prd_approaches(), flows, scope, "# PRD\nIf  similar…") == []  # whitespace doesn't matter
    errs = "\n".join(ap.check(_prd_approaches(), flows, scope, "# PRD\nsomething else"))
    assert "prd_quote is not in raw/prd.md" in errs
    two = _prd_approaches()
    two["approaches"][1].update(source="prd", prd_quote="If similar")
    assert "more than one approach" in "\n".join(ap.check(two, flows, scope, "If similar"))
    none = _prd_approaches()
    none["approaches"][0].pop("prd_quote")
    assert "needs prd_quote" in "\n".join(ap.check(none, flows, scope, "If similar"))
    assert ap.prd_approach(_prd_approaches()) == "A1" and ap.prd_approach(_approaches()) is None


def test_tags_show_prd_and_recommended_on_each_or_both():
    from rfc_agent.investigate import approaches as ap

    assert ap.tags("A1", "A1", "A2") == ["PRD"] and ap.tags("A2", "A1", "A2") == ["Recommended"]
    assert ap.tags("A1", "A1", "A1") == ["PRD", "Recommended"]
    assert ap.tags("A1", "A1", "A2", {"verdict": "not_viable"}) == ["PRD", "Failed checks"]
    comparison = {"approaches": [{"id": "A1", "verdict": "not_viable", "why": "no flag client (app/x.js:1)",
                                  "merit": {"a": 1}, "cost": {"b": 1}},
                                 {"id": "A2", "verdict": "viable", "merit": {"a": 1}, "cost": {"b": 1}}],
                  "recommendation": {"id": "A2", "reasons": ["svc owns it"]}}
    body = ap.render_options({"approach": "A1", "chosen_by": "human", "feedback": "the flag client exists in v2"},
                             _prd_approaches(), comparison)
    assert "## Recommendation: A1 Flag in the client [PRD] [Failed checks]" in body
    assert "> PRD: If similar" in body and "does not hold as written: no flag client" in body
    assert "| A2 Service owns the nudge (restructure) [Recommended] |" in body
    body = ap.render_options({"approach": "A2", "chosen_by": "default"}, _prd_approaches(), comparison)
    assert "The PRD's own approach was A1 — it failed the checks: no flag client" in body
    md = ap.render_comparison(_prd_approaches(), comparison, [], {})
    assert "From the PRD: **A1** — **failed the checks**" in md and "| A1 [PRD] [Failed checks] |" in md


def test_approach_pause_failed_prd_preselects_nothing_and_a_prd_default_survives_a_timeout(tmp_path):
    from rfc_agent.investigate import pauses

    options = [{"id": "A1", "label": "Flag", "tags": ["PRD", "Failed checks"]},
               {"id": "A2", "label": "Svc", "tags": ["Recommended"]}]

    def answer(sel):
        prop = tmp_path / "confirm" / "investigate-approach.proposal.json"
        while not prop.exists():
            time.sleep(0.01)
        seen.update(json.loads(prop.read_text()))
        (tmp_path / "confirm" / "investigate-approach.answers.json").write_text(json.dumps(sel))

    seen: dict = {}
    th = threading.Thread(target=answer, args=({"selected": [1], "feedback": "v2 has it"},), daemon=True)
    th.start()
    out = pauses.ask_approach(tmp_path, "hdr", options, "A2", file_mode=True, accept_defaults=False, timeout_s=10,
                              prd="A1", agent_recommended="A2", must_choose=True)
    assert out == {"approach": "A1", "feedback": "v2 has it", "chosen_by": "human"}
    assert seen["must_choose"] and seen["prd"] == "A1" and not any(i["include"] for i in seen["items"])
    assert seen["items"][0]["tags"] == ["PRD", "Failed checks"]
    (tmp_path / "confirm" / "investigate-approach.proposal.json").unlink()
    # nobody answers: the PRD's approach (it passed) is taken; a failed one would stop the run instead
    out = pauses.ask_approach(tmp_path, "hdr", options, "A1", file_mode=True, accept_defaults=False, timeout_s=0,
                              prd="A1", agent_recommended="A2")
    assert out["approach"] == "A1" and out["chosen_by"] == "default"
    with pytest.raises(SystemExit):
        pauses.ask_approach(tmp_path, "hdr", options, "A2", file_mode=True, accept_defaults=False, timeout_s=0,
                            prd="A1", agent_recommended="A2", must_choose=True)


def _prd_run(tmp_path, monkeypatch):
    run = tmp_path / "run"
    (run / "raw").mkdir(parents=True)
    (run / "raw" / "prd.md").write_text("# PRD\nIf similar…")
    _snapshot(run)
    (run / "scope.json").write_text(json.dumps(_scope(run)))
    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE.replace("%REQS%", repr(_reqs())).replace("%FLOWS%", repr(_flows()))
                    .replace("%FACTS%", repr(FACTS)).replace("%APPROACHES%", repr(_prd_approaches())))
    fake.chmod(0o755)

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_PROMPTS", str(tmp_path / "prompts.log"))
    monkeypatch.setattr("rfc_agent.investigate.cli.get_config", lambda: Cfg())
    monkeypatch.setattr("rfc_agent.investigate.repo_info.index_info", lambda *a, **k: {})
    return run


def test_unattended_run_goes_ahead_with_the_prd_approach(tmp_path, monkeypatch):
    run = _prd_run(tmp_path, monkeypatch)
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(run), "--yes"]) == 0
    d = json.loads((run / "work" / "decision.json").read_text())
    assert (d["approach"], d["recommended"], d["prd"], d["chosen_by"]) == ("A1", "A2", "A1", "prd-default")
    assert "[PRD] [Recommended]" not in (run / "work" / "approaches.md").read_text()
    assert "| A1 [PRD] |" in (run / "work" / "approaches.md").read_text()


def test_failed_prd_approach_is_offered_and_its_notes_reach_1d(tmp_path, monkeypatch):
    run = _prd_run(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_A1", "not_viable")
    seen = {}

    def answer():
        prop = run / "confirm" / "investigate-approach.proposal.json"
        t0 = time.time()
        while not prop.exists() and time.time() - t0 < 60:
            time.sleep(0.05)
        seen.update(json.loads(prop.read_text()))
        (run / "confirm" / "investigate-approach.answers.json").write_text(
            json.dumps({"selected": [1], "feedback": "the flag client exists in v2"}))
        prop2 = run / "confirm" / "investigate-pause2.proposal.json"
        while not prop2.exists() and time.time() - t0 < 60:
            time.sleep(0.05)
        (run / "confirm" / "investigate-pause2.answers.json").write_text(json.dumps({"selected": []}))

    threading.Thread(target=answer, daemon=True).start()
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(run), "--confirm-file"]) == 0
    assert seen["must_choose"] and [i["key"] for i in seen["items"]] == ["A1", "A2"]  # offered although not viable
    assert "FAILED the checks" in seen["header"]
    d = json.loads((run / "work" / "decision.json").read_text())
    assert (d["approach"], d["prd_failed"], d["chosen_by"]) == ("A1", True, "human")
    prompts = (tmp_path / "prompts.log").read_text()
    assert "chosen although it failed the checks" in prompts and "the flag client exists in v2" in prompts


def test_unattended_run_with_a_failed_prd_approach_takes_the_agents_pick(tmp_path, monkeypatch):
    run = _prd_run(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_A1", "not_viable")
    from rfc_agent.investigate import cli

    assert cli.main(["--run-dir", str(run), "--yes"]) == 0
    d = json.loads((run / "work" / "decision.json").read_text())
    assert (d["approach"], d["prd_failed"], d["chosen_by"]) == ("A2", True, "default")


# ---- precedents: how the codebase already does what the feature adds ---------------------------------


def test_precedents_are_checked_owned_and_briefed(tmp_path):
    from rfc_agent.investigate import approaches as ap

    a = _approaches()
    a["precedents"] = [{"id": "P1", "capability": "share a file", "repo": "svc", "path": "app/share.py"},
                       {"id": "P2", "capability": "", "repo": ""}]
    errs = "\n".join(ap.check(a, _flows(), _scope(tmp_path)))
    assert "precedent P2: needs 'capability'" in errs and "P1" not in errs
    a["precedents"] = a["precedents"][:1]
    reg = ap.registry(a, _flows(), _scope(tmp_path))
    prec = [r for r in reg if r.get("kind") == "precedent"]
    assert len(prec) == 1 and prec[0]["used_by"] == ["P1"] and prec[0]["owner"] == "T1"
    brief = "\n".join(ap.brief_section({"id": "T1", "flows": ["F1"]}, reg, {}, _flows()))
    assert "## Precedents you own" in brief and "share a file" in brief
    tps = [r for r in reg if r.get("owner") == "T1" and r.get("kind") != "precedent"]
    text = "## F1 x\n## Approach checks\n" + "".join(f"- {r['key']} holds — ok (svc/a.py:1)\n" for r in tps)
    missing = ap.check_tracer("T1", text, reg)
    assert missing and prec[0]["key"] in missing[0]  # the precedent needs its line too
    done = text + f"- {prec[0]['key']} pattern — capture first, share on tap (svc/app/share.py:3)\n"
    assert ap.check_tracer("T1", done, reg) == []


def test_data_precedents_need_values_and_a_tracer_that_reads_the_repo(tmp_path):
    from rfc_agent.investigate import approaches as ap

    a, scope = _approaches(), _scope(tmp_path)
    scope["repos"].append({"repo": "unread", "path": "_snap/unread", "source": "clone"})
    a["precedents"] = [{"id": "P1", "kind": "data", "capability": "cancel reasons", "repo": "svc"},
                       {"id": "P2", "kind": "data", "capability": "cancel reasons", "repo": "unread", "values": ["x"]},
                       {"id": "P3", "kind": "table", "capability": "c", "repo": "svc"}]
    errs = "\n".join(ap.check(a, _flows(), scope))
    assert "precedent P1: a data precedent needs 'values'" in errs
    assert "precedent P2: unread could hold this data but no tracer reads it" in errs
    assert "precedent P3: kind is" in errs


def test_precedents_without_a_path_in_one_repo_each_get_their_own_check(tmp_path):
    from rfc_agent.investigate import approaches as ap

    a = _approaches()
    a["precedents"] = [
        {"id": "P1", "kind": "data", "capability": "cancel reasons", "repo": "svc", "values": ["Changed my mind"]},
        {"id": "P2", "kind": "data", "capability": "reason icons", "repo": "svc", "values": ["icon"]},
        {"id": "P3", "capability": "share a file", "repo": "svc"},
        {"id": "P4", "capability": "share a sheet", "repo": "svc", "path": "app/share.py"},
        {"id": "P5", "capability": "share a card", "repo": "svc", "path": "app/share.py"}]
    prec = [r for r in ap.registry(a, _flows(), _scope(tmp_path)) if r.get("kind") == "precedent"]
    assert [r["used_by"] for r in prec] == [["P1"], ["P2"], ["P3"], ["P4", "P5"]]  # one known place: one check
    assert "DATA" in prec[0]["changes"]["P1"] and "Changed my mind" in prec[0]["changes"]["P1"]
    assert [r["data"] for r in prec] == [True, True, False, False]
