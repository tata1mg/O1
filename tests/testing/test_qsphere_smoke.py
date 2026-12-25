"""Level 3 — QSphere's worker, end to end: O1's real command lines as subprocesses, exactly as the worker builds them
(`qsphere_worker.py`), on the replay engine. No model spend, no device, no browser, no network beyond localhost.

The sandbox each run gets:
  * `HOME` is a temp folder, so `~/.config/rfc-agent/memory`, `~/rfc-runs`, `~/.tcms.conf` and `~/.maestro` are never
    the real ones; `RFC_AGENT_CONFIG` is a temp config.json;
  * Langfuse keys are set (QSphere requires them, and O1 now does too under `O1_LAUNCHER=qsphere`) and point at a
    local capture server: the trace export is real, and lands in a list here instead of the network;
  * `PATH` holds only `uv` and `git`: no `adb`, no `maestro`, so an Android run stops before touching any device;
  * `O1_LAUNCHER=qsphere`, `TASK`, and no `QSPHERE*` / `WORKER_*` / `LANGFUSE_*` variable, as the worker leaves it.

The recording the replay engine plays is built here from the suite's fixtures (the format `harness record` writes).
"""

from __future__ import annotations

import http.server
import json
import os
import shlex
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import qsphere_worker as qs
from conftest import PERSONAS
from test_pipeline import eval_json

REPO = Path(__file__).resolve().parents[2]
FEATURE = "LABSCART"
IDS = ["--flow-id", "flow-42", "--attempt-id", "att-7", "--qsphere-job", "job-9"]
TICKET = '{"data": {"key": "CWB-1831", "fields": {"summary": "Cancel a care plan from the plan page"}}}'

pytestmark = pytest.mark.skipif(not shutil.which("uv"), reason="the smoke runs O1 through `uv run`, as QSphere does")


# ---- the sandbox -------------------------------------------------------------------------------------------------


class _Capture(http.server.BaseHTTPRequestHandler):
    """A stand-in Langfuse: every POST body is kept; every request gets 200."""

    bodies: list[bytes] = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        type(self).bodies.append(self.rfile.read(n))
        self._ok()

    def do_GET(self):  # noqa: N802
        self._ok()

    def _ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def langfuse_sink():
    _Capture.bodies = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", _Capture.bodies
    server.shutdown()


@pytest.fixture
def sandbox(tmp_path, langfuse_sink):
    host, bodies = langfuse_sink
    home = tmp_path / "home"
    (home / ".config" / "rfc-agent").mkdir(parents=True)
    config = home / ".config" / "rfc-agent" / "config.json"
    config.write_text(json.dumps({"RUNS_ROOT": str(tmp_path / "runs"), "ATLASSIAN": {"SITE": "example.atlassian.net"},
                                  "LANGFUSE": {"PUBLIC_KEY": "pk-lf-test", "SECRET_KEY": "sk-lf-test",
                                               "HOST": host}}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uv", "git"):
        real = "/usr/bin/git" if tool == "git" and Path("/usr/bin/git").exists() else shutil.which(tool)
        (bin_dir / tool).symlink_to(real)
    real_home = Path(os.environ.get("HOME", "~")).expanduser()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(qs.BLOCKED_ENV) and not k.startswith(("LANGFUSE_", "HARNESS_", "RFC_AGENT_",
                                                                       "ANDROID_", "TESTING_", "TCMS_"))}
    env.update({
        "HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "RFC_AGENT_CONFIG": str(config),
        "O1_LAUNCHER": "qsphere", "TASK": "qsphere test cases",
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(real_home / ".cache" / "uv"),
        "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR") or str(real_home / ".local/share/uv/python"),
        "UV_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
    })
    return {"env": env, "home": home, "config": config, "bodies": bodies, "root": tmp_path}


def o1(sandbox, argv: list[str], timeout: int = 240) -> subprocess.CompletedProcess:
    """Start an O1 command line the way the worker does (`cwd` = the O1 checkout, the worker's environment)."""
    return subprocess.run(argv, cwd=REPO, env=sandbox["env"], capture_output=True, text=True, timeout=timeout)


def recording(root: Path, clean_cases, clean_scenarios) -> Path:
    """A replay recording for the model stages, from the suite's clean fixtures; the reviewer finds nothing."""
    rec = root / "recording"
    outputs = {"generate_cases": {"qa/cases.json": clean_cases, "qa/scenarios.json": clean_scenarios,
                                   "qa/personas.json": PERSONAS},
               "review_cases.review1": {"qa/review/round1.review.json": {"findings": []}},
               "evaluate": {"qa/eval.json": eval_json(clean_cases, clean_scenarios)}}
    for label, files in outputs.items():
        for rel, data in files.items():
            p = rec / label / "outputs" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data))
        # the canonical trace a session leaves: its terminal `result` event carries the cost the stage reports
        events = [{"t": "init", "seq": 1, "ts": 0, "v": 1, "engine": "replay", "model": "fixture"},
                  {"t": "text", "seq": 2, "ts": 0, "v": 1, "text": f"wrote the {label} outputs"},
                  {"t": "result", "seq": 3, "ts": 0, "v": 1, "ok": True, "cost_usd": 0.42, "num_turns": 3,
                   "text": f"{label} done"}]
        (rec / label / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        (rec / label / "result.json").write_text(json.dumps({"status": "ok", "engine_desc": f"replay:{label}",
                                                             "cost_usd": 0.42, "duration_s": 1.5,
                                                             "outputs": list(files)}))
    (rec / "recording.json").write_text(json.dumps({"version": 1, "source_run_dir": "fixtures", "created": "now",
                                                    "labels": sorted(outputs)}))
    return rec


@pytest.fixture
def rec(sandbox, clean_cases, clean_scenarios):
    return recording(sandbox["root"], clean_cases, clean_scenarios)


def generate(sandbox, rec, run: Path, *, rfc: bool = True, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    prd = sandbox["root"] / "prd.md"
    prd.write_text("# Labs cart\nREQ-1 the cart lists every added test. REQ-2 an empty cart says so plainly.\n")
    argv = qs.generate_command(REPO, run, FEATURE, prd, engine="replay")
    if not rfc:
        i = argv.index("--rfc")
        argv = argv[:i] + argv[i + 2:]
    return o1(sandbox, [*argv, "--set", f"replay.recording={rec}", *extra])


def traced(sandbox) -> bytes:
    """Every body the local Langfuse stand-in received, un-gzipped (the OTLP exporter compresses)."""
    import gzip

    return b"".join(gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b for b in sandbox["bodies"])


def ok(done: subprocess.CompletedProcess) -> None:
    assert done.returncode == 0, f"exit {done.returncode}\n--- stdout\n{done.stdout[-3000:]}\n--- stderr\n" \
                                 f"{done.stderr[-3000:]}"


# ---- a. today's generate command ---------------------------------------------------------------------------------


def test_a_qspheres_generate_command_runs_green_on_replay(sandbox, rec):
    run = sandbox["root"] / "run"
    done = generate(sandbox, rec, run)
    ok(done)
    rows = json.loads((run / "qa" / "cases.json").read_text())
    assert isinstance(rows, list) and 0 < len(rows) <= 300
    assert all(set(qs.GENERATE_ROW_KEYS) <= set(r) for r in rows)
    assert qs.run_cost(run) == pytest.approx(0.84)                  # generate_cases and the review, summed
    assert qs.last_activity(run)                                    # QSphere's progress line has something to show
    manifest = json.loads((run / "manifest.json").read_text())
    stages = {k for k, v in manifest.items() if isinstance(v, dict) and "status" in v}
    assert stages == {"sources", "generate_cases", "review_cases", "render_xlsx"}   # no store, no prerequisites
    assert not (run / "store").exists()
    assert traced(sandbox), "the run should have exported its trace to the local Langfuse stand-in"
    assert json.loads((run / "identity.json").read_text())["session_id"] == run.name


def test_a_qsphere_launch_without_langfuse_keys_stops_before_anything_is_spent(sandbox, rec):
    sandbox["config"].write_text(json.dumps({"RUNS_ROOT": str(sandbox["root"] / "runs")}))
    run = sandbox["root"] / "run"
    done = generate(sandbox, rec, run)
    assert done.returncode == 1 and "started by QSphere (O1_LAUNCHER=qsphere)" in done.stderr
    assert not (run / "qa").exists()


# ---- b. the PRD alone, a Jira ticket, the ids ----------------------------------------------------------------------


def test_b_the_prd_alone_with_the_ids_records_the_flow_and_tags_the_trace(sandbox, rec):
    run = sandbox["root"] / "run"
    ok(generate(sandbox, rec, run, rfc=False, extra=tuple(IDS)))
    inv = json.loads((run / "qa" / "sources.json").read_text())
    assert inv["grounding"] == "no-rfc"
    rows = json.loads((run / "qa" / "cases.json").read_text())
    assert all(set(qs.GENERATE_ROW_KEYS) <= set(r) for r in rows)
    ident = json.loads((run / "identity.json").read_text())
    assert (ident["workstream_id"], ident["attempt_id"], ident["qsphere_job_id"]) == ("flow-42", "att-7", "job-9")
    assert ident["session_id"] == run.name
    body = traced(sandbox)
    for tag in (b"flow:flow-42", b"attempt:att-7", b"qsphere_job:job-9"):
        assert tag in body, f"{tag!r} missing from the exported trace"


def test_b_a_jira_ticket_alone_with_the_fetch_faked(sandbox, rec):
    """The fetch is rfc-agent Scope's; in this subprocess its connection is replaced through `sitecustomize`, so
    the real `jira.fetch` writes the real file and nothing reaches Atlassian."""
    fake = sandbox["root"] / "fake_atlassian"
    fake.mkdir()
    (fake / "sitecustomize.py").write_text(f'''
from rfc_agent.scope import atlassian as at
from workflows.testing import jira

class _Session:
    def fetch(self, pages=(), page_descendants=(), jira=()):
        return at.TurnResult(calls=[at.ToolCall(name="getJiraIssue", input={{"issueIdOrKey": k}},
                                                text={TICKET!r}) for k in jira])

jira._connect = lambda stack, run_dir, cfg: _Session()
''')
    sandbox["env"]["PYTHONPATH"] = str(fake)
    run = sandbox["root"] / "run"
    prd = sandbox["root"] / "unused.md"
    prd.write_text("x")
    argv = qs.generate_command(REPO, run, FEATURE, prd, engine="replay")
    i = argv.index("--prd")
    argv = argv[:i] + argv[i + 4:]                                        # drop --prd P --rfc P
    ok(o1(sandbox, [*argv, "--jira", "cwb-1831", "--set", f"replay.recording={rec}", *IDS]))
    ticket = (run / "qa" / "sources" / "jira-CWB-1831.md").read_text()
    assert ticket.startswith("---\nsource_url: jira CWB-1831\n") and ticket.endswith(TICKET)
    inv = json.loads((run / "qa" / "sources.json").read_text())
    assert [r["label"] for r in inv["sources"] if r["status"] == "present"] == ["Jira CWB-1831"]
    assert json.loads((run / "identity.json").read_text())["workstream_id"] == "flow-42"
    assert all(set(qs.GENERATE_ROW_KEYS) <= set(r) for r in json.loads((run / "qa" / "cases.json").read_text()))


# ---- c. execute: as deep as it goes without a device or a browser --------------------------------------------------


def seeded(sandbox) -> Path:
    """The worker's execute folder: qa/sources.json, then its SEED script through `uv run` against O1's store."""
    from test_qsphere_contract import AND1, PROFILE, qsphere_rows

    root = sandbox["root"] / "job"
    run = root / "run"
    (run / "qa").mkdir(parents=True)
    (run / "qa" / "sources.json").write_text(json.dumps(qs.execute_sources(FEATURE)))
    (root / "cases.json").write_text(json.dumps(qsphere_rows()))
    (root / "accounts.json").write_text(json.dumps({AND1: PROFILE}))
    done = o1(sandbox, ["uv", "run", "--project", str(REPO), "python", "-c", qs.SEED, str(root / "cases.json"),
                        str(run / "store"), FEATURE, str(root / "accounts.json")])
    ok(done)
    summary = json.loads(done.stdout.strip().splitlines()[-1])
    data = json.loads(Path(summary["path"]).read_text())
    assert f"account:{PROFILE}" in data[AND1]["tags"] and all(r["status"] == "CONFIRMED" for r in data.values())
    return run


def test_c_android_execute_reads_the_seeded_store_and_stops_at_the_missing_device_tools(sandbox):
    run = seeded(sandbox)
    maestro = sandbox["root"] / "maestro-automation"
    (maestro / ".maestro" / "flows").mkdir(parents=True)
    (maestro / "scripts").mkdir()
    (maestro / "scripts" / "ensure_account.sh").write_text("#!/bin/sh\n")
    done = o1(sandbox, [*qs.run_command(REPO, run, "android", "staging", maestro, "debug"), *IDS])
    assert done.returncode != 0
    log = (run / "logs" / "run.android.out").read_text()
    # it got past argument parsing, the store and case selection (an empty selection would end green with an
    # empty results file), and stopped at the first device check, before any adb or Maestro call
    assert "-> execute_app" in log and "[execute_app] starting" in log
    assert "execute_app: the Maestro CLI is not installed" in log or "execute_app: adb is not installed" in log
    manifest = json.loads((run / "manifest.json").read_text())
    assert manifest["execute_app"]["status"] == "engine_failed"
    assert not (run / qs.RESULT_FILES["android"]).exists()
    assert json.loads((run / "identity.json").read_text())["workstream_id"] == "flow-42"


@pytest.mark.parametrize("mobile", [False, True])
def test_c_qspheres_web_execute_command_reaches_the_browser_stage(sandbox, mobile):
    """QSphere's exact web command (with its `--set testing.ui_device=…`, F1) goes as far as it can without a
    browser: the harness starts, the seeded store is read, the CONFIRMED web cases are selected (an empty selection
    would end green with an empty results file) and the stage stops at its browser precondition — Playwright MCP
    needs Node, which the sandbox PATH does not have — before any browser or agent session starts."""
    run = seeded(sandbox)
    done = o1(sandbox, [*qs.web_command(REPO, run, "staging", "web", "https://staging.example.test", mobile), *IDS])
    assert done.returncode != 0 and "Invalid parameter" not in done.stderr
    log = (run / "logs" / "run.ui-agent.out").read_text()
    launched = done.stdout.splitlines()[0]                         # execute prints the harness line it starts
    assert f"testing.ui_device={'Pixel 7' if mobile else ''}" in shlex.split(launched)
    assert "-> execute_ui_agent" in log and "[execute_ui_agent] starting" in log
    assert "ENGINE FAILURE: execute_ui_agent: node is not installed" in log
    assert not (run / qs.RESULT_FILES["web"]).exists() and not (run / "qa" / "agent").exists()
    assert json.loads((run / "identity.json").read_text())["qsphere_job_id"] == "job-9"


def test_c_on_a_machine_set_up_for_kiwi_a_qsphere_run_still_reads_the_seeded_store(sandbox):
    """F3: config.json says TESTING.storage=kiwi (what `preflight setup-kiwi` writes), with a Kiwi that does not
    exist. The Android job still selects the cases QSphere seeded and stops only at the device check."""
    cfg = json.loads(sandbox["config"].read_text())
    cfg["TESTING"] = {"storage": "kiwi", "kiwi_url": "https://127.0.0.1:9/xml-rpc/", "kiwi_web": "https://127.0.0.1:9"}
    sandbox["config"].write_text(json.dumps(cfg))
    run = seeded(sandbox)
    maestro = sandbox["root"] / "maestro-automation"
    (maestro / ".maestro" / "flows").mkdir(parents=True)
    (maestro / "scripts").mkdir()
    (maestro / "scripts" / "ensure_account.sh").write_text("#!/bin/sh\n")
    done = o1(sandbox, [*qs.run_command(REPO, run, "android", "staging", maestro, "debug"), *IDS])
    assert done.returncode != 0
    log = (run / "logs" / "run.android.out").read_text()
    assert "testing.storage=json" in done.stdout                    # the launched command says so
    assert "[execute_app] starting" in log and "kiwi" not in log.lower().replace("kiwi-direct", "")
    assert "execute_app: the Maestro CLI is not installed" in log or "execute_app: adb is not installed" in log


# ---- d. the review job -----------------------------------------------------------------------------------------------


def test_d_qspheres_review_command_writes_both_eval_files(sandbox, rec, tmp_path):
    from test_qsphere_contract import review_folder

    run = review_folder(sandbox["root"])
    sandbox["env"]["HARNESS_REPLAY_RECORDING"] = str(rec)          # evaluation passes no --set; the flag's env var
    argv = qs.review_command(REPO, run)
    argv[argv.index("axon")] = "replay"
    ok(o1(sandbox, [*argv, *IDS]))
    ev = json.loads((run / "qa" / "eval.json").read_text())
    mech = json.loads((run / "qa" / "eval.mechanical.json").read_text())
    assert "overall_score" in ev and mech["counts"]["cases"] == 4
    assert qs.run_cost(run) == 0.42
    assert json.loads((run / "identity.json").read_text())["attempt_id"] == "att-7"
    assert b"flow:flow-42" in traced(sandbox)


def test_d_flat_langfuse_keys_are_enough_to_start_and_trace_a_qsphere_run(sandbox, rec):
    """F4: QSphere counts `"LANGFUSE.PUBLIC_KEY"` spelled flat as configured; O1 now reads it too, so the run that
    must be traced starts, and its trace reaches the (local) Langfuse."""
    from test_qsphere_contract import review_folder

    cfg = json.loads(sandbox["config"].read_text())
    lf = cfg.pop("LANGFUSE")
    cfg.update({f"LANGFUSE.{k}": v for k, v in lf.items()})
    sandbox["config"].write_text(json.dumps(cfg))
    assert qs.tracing_configured({}, sandbox["config"])
    run = review_folder(sandbox["root"])
    sandbox["env"]["HARNESS_REPLAY_RECORDING"] = str(rec)
    argv = qs.review_command(REPO, run)
    argv[argv.index("axon")] = "replay"
    ok(o1(sandbox, [*argv, *IDS]))
    assert b"flow:flow-42" in traced(sandbox)


# ---- the sandbox held ------------------------------------------------------------------------------------------------


def test_the_run_stays_inside_the_sandbox(sandbox, rec):
    """The child's HOME is the sandbox's: O1's memory folder, runs root and Maestro install are looked up there."""
    ok(generate(sandbox, rec, sandbox["root"] / "run"))
    assert sandbox["env"]["HOME"] == str(sandbox["home"]) and "QSPHERE" not in "".join(sandbox["env"])
    memory = sandbox["home"] / ".config" / "rfc-agent" / "memory"
    assert not memory.exists() or not any(memory.iterdir())          # generation wrote no memory notes
