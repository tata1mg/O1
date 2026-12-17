"""Way 1, flow 1 — `testing.storage=qsphere`: generated cases uploaded to QSphere as drafts for review.

A local stand-in plays QSphere's two routes the store uses, with QSphere's own rules (origin/master 3747ad3):
`POST /worker/import/cases` (agent token with write access; the service must exist; the requirement is created
when missing; a case is the same case when service + source + external_id match; an unedited draft is updated,
a reviewed one is kept) and `POST /mcp` `tools/call list_services` (read-only, for the preflight probe). No real
QSphere is called. The last test runs `harness run testing` on the replay engine against the stand-in.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import threading
from pathlib import Path

import pytest

from workflows.testing import preflight, status
from workflows.testing.stages import store_cases, write_json
from workflows.testing.store import get_store
from workflows.testing.store import qsphere as qmod
from workflows.testing.store.json_store import JsonCaseStore
from workflows.testing.store.qsphere import QSphereCaseStore, QSphereError

TOKEN = "qsp_test_token_for_the_stand_in"
SERVICE = "Labs Cart"
#: QSphere's ImportedCase fields (backend/app/api/workers.py)
IMPORTED_CASE_FIELDS = {"external_id", "title", "priority", "category", "platform", "preconditions", "steps",
                        "test_data", "expected_result", "tags", "kiwi_id", "kiwi_category", "reference"}


class FakeQSphere(http.server.BaseHTTPRequestHandler):
    """QSphere's import and list_services, with its rules. State is on the class, reset per test."""

    services = [{"id": "11111111-2222-3333-4444-555555555555", "name": SERVICE}]
    cases: dict = {}          # (service, source, external_id) -> {"case", "requirement", "review_status"}
    requirements: set = set()
    requests: list = []

    def log_message(self, *a):  # quiet
        pass

    def _reply(self, code: int, body) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    routes = ("/worker/import/cases", "/mcp")

    def do_OPTIONS(self):  # noqa: N802  FastAPI: 405 for a route that exists, 404 for one that does not
        known = any(self.path.split("?")[0].endswith(r) for r in self.routes)
        self._reply(405 if known else 404, {"detail": "Method Not Allowed" if known else "Not Found"})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        type(self).requests.append((self.path, dict(self.headers), body))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._reply(401, {"detail": "Send 'Authorization: Bearer <token>' with an agent token that has "
                                               "write access."})
        if self.path.endswith("/mcp"):
            if body.get("method") == "tools/call" and body["params"]["name"] == "list_services":
                text = json.dumps([{**s, "requirements": 0, "test_cases": 0} for s in self.services])
                return self._reply(200, {"jsonrpc": "2.0", "id": body.get("id"),
                                         "result": {"content": [{"type": "text", "text": text}], "isError": False}})
            return self._reply(200, {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601}})
        if not self.path.endswith("/worker/import/cases"):
            return self._reply(404, {"detail": "Not Found"})
        # pydantic's limits (CasesImport / ImportedCase)
        problems = [f"{c.get('external_id')}: {k}" for c in body.get("cases") or [] for k in c
                    if k not in IMPORTED_CASE_FIELDS]
        problems += [f"{c.get('external_id')}: tags" for c in body.get("cases") or [] if len(c.get("tags", [])) > 30]
        problems += [f"{c.get('external_id')}: title" for c in body.get("cases") or [] if len(c.get("title", "")) < 3]
        if problems or not body.get("cases") or not 2 <= len(body.get("requirement", "")) <= 160:
            return self._reply(422, {"detail": problems or ["cases or requirement"]})
        service = next((s for s in self.services if s["name"].lower() == body["service"].strip().lower()
                        or s["id"] == body["service"]), None)
        if service is None:
            return self._reply(404, {"detail": f"No service called '{body['service']}'."})
        type(self).requirements.add((service["name"], body["requirement"]))
        created = updated = kept = 0
        for c in body["cases"]:
            key = (service["name"], body["source"], c["external_id"])
            current = self.cases.get(key)
            if current is None:
                self.cases[key] = {"case": {**c, "tags": c.get("tags", [])[:8]}, "requirement": body["requirement"],
                                   "review_status": "draft"}
                created += 1
            elif current["review_status"] == "draft":
                current["case"] = {**c, "tags": c.get("tags", [])[:8]}
                updated += 1
            else:
                kept += 1
        return self._reply(200, {"service": service["name"], "requirement": body["requirement"], "created": created,
                                 "updated": updated, "kept_reviewed": kept})


@pytest.fixture
def qsphere():
    FakeQSphere.cases, FakeQSphere.requirements, FakeQSphere.requests = {}, set(), []
    FakeQSphere.routes = ("/worker/import/cases", "/mcp")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeQSphere)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/api/v1", FakeQSphere
    server.shutdown()


@pytest.fixture(autouse=True)
def _not_launched_by_qsphere(monkeypatch):
    monkeypatch.delenv("O1_LAUNCHER", raising=False)
    monkeypatch.delenv(qmod.TOKEN_ENV, raising=False)


def store(url: str, **kw) -> QSphereCaseStore:
    return QSphereCaseStore(url=url, token=kw.pop("token", TOKEN), service=kw.pop("service", SERVICE), **kw)


def qflags(url: str, token_file: Path, **extra) -> dict:
    return {"testing.storage": "qsphere", "testing.qsphere_url": url, "testing.qsphere_service": SERVICE,
            "testing.qsphere_source": "test-agent", "testing.qsphere_auth_file": str(token_file), **extra}


# ---- the mapping -------------------------------------------------------------------------------------------------


def test_a_case_maps_the_way_qspheres_own_import_maps_it():
    case = {"id": "TC-LABSCART-CART-NEG-02", "scenario_id": "TS-LABSCART-CART-NEG-02", "module": "Cart",
            "title": "An empty cart says so", "priority": "High", "execution": "ui", "surface": "web",
            "precondition": "Signed in; cart empty", "steps": "1. Open the cart.\n2. Read the message.\n\n- Done",
            "test_data": "N/A", "expected": "The cart says it is empty.", "qa_comment": "ASSUMED: the wording",
            "type": "Negative", "requirement": "REQ-2"}
    row = qmod.imported_case(case, "test-agent", ("source:prd", "jira:CWB-1"))
    assert set(row) <= IMPORTED_CASE_FIELDS
    assert row == {"external_id": "TC-LABSCART-CART-NEG-02", "title": "An empty cart says so", "priority": "high",
                   "category": "negative", "platform": "web", "preconditions": ["Signed in; cart empty"],
                   "steps": ["Open the cart.", "Read the message.", "Done"], "test_data": [],
                   "expected_result": "The cart says it is empty.",
                   "tags": ["test-agent", "exec:ui", "surface:web", "scenario:TS-LABSCART-CART-NEG-02", "neg",
                            "source:prd", "jira:CWB-1"],
                   "kiwi_category": "Cart", "reference": "ASSUMED: the wording"}


def test_only_eight_tags_go_most_useful_first():
    case = {"id": "TC-F-M-FUNC-01", "scenario_id": "TS-F-M-FUNC-01", "execution": "http", "surface": "backend"}
    tags = qmod.case_tags(case, "test-agent", ("source:prd", "source:jira", "jira:A-1", "jira:A-2", "jira:A-3"))
    assert len(tags) == 8
    assert tags[:5] == ["test-agent", "exec:http", "surface:backend", "scenario:TS-F-M-FUNC-01", "func"]


def test_backend_is_api_and_an_unknown_surface_is_cross_platform():
    case = {"id": "TC-F-M-API-01", "title": "abc", "surface": "backend"}
    assert qmod.imported_case(case, "test-agent")["platform"] == "api"
    assert qmod.imported_case({"id": "TC-F-M-X-01", "title": "abc", "surface": "tv"}, "test-agent")["platform"] == \
        "cross_platform"


def test_fields_are_cut_to_qspheres_limits():
    row = qmod.imported_case({"id": "TC-F-M-FUNC-01", "title": "t" * 500, "steps": "\n".join(["s"] * 300),
                              "module": "m" * 400, "qa_comment": "q" * 900}, "test-agent")
    assert len(row["title"]) == 240 and len(row["steps"]) == 200
    assert len(row["kiwi_category"]) == 300 and len(row["reference"]) == 400


# ---- the upload --------------------------------------------------------------------------------------------------


def test_the_first_upload_creates_drafts_under_a_requirement_named_after_the_feature(qsphere, clean_cases):
    url, fake = qsphere
    summary = store(url).upsert_cases("LABSCART", clean_cases)
    assert summary["created"] == len(clean_cases) and summary["total"] == len(clean_cases)
    assert (summary["backend"], summary["service"], summary["requirement"]) == ("qsphere", SERVICE, "LABSCART")
    assert fake.requirements == {(SERVICE, "LABSCART")}
    path, headers, body = fake.requests[-1]
    assert path == "/api/v1/worker/import/cases" and body["source"] == "test-agent"
    assert {c["external_id"] for c in body["cases"]} == {c["id"] for c in clean_cases}


def test_a_second_upload_updates_drafts_and_keeps_reviewed_cases(qsphere, clean_cases):
    url, fake = qsphere
    s = store(url)
    s.upsert_cases("LABSCART", clean_cases)
    reviewed = clean_cases[0]["id"]
    fake.cases[(SERVICE, "test-agent", reviewed)]["review_status"] = "approved"
    summary = s.upsert_cases("LABSCART", clean_cases)
    assert (summary["created"], summary["updated"], summary["protected"]) == (0, len(clean_cases) - 1, 1)
    assert sum(summary[k] for k in ("created", "updated", "unchanged", "protected")) == summary["total"]


def test_store_cases_writes_a_summary_its_gate_accepts(qsphere, ctx_factory, tmp_path, clean_cases, monkeypatch):
    url, _ = qsphere
    monkeypatch.setenv(qmod.TOKEN_ENV, TOKEN)
    ctx = ctx_factory(tmp_path / "run", inputs={"feature": "LABSCART"},
                      flags=qflags(url, tmp_path / "no-file"))
    write_json(ctx.path("qa/cases.json"), clean_cases)
    write_json(ctx.path("qa/sources.json"), {"feature": "LABSCART", "sources": []})
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    assert store_cases.STAGE.gate(ctx) == []
    written = ctx.path("qa/store.json").read_text()
    assert TOKEN not in written and json.loads(written)["backend"] == "qsphere"


@pytest.mark.parametrize("kw, words", [({"token": "qsp_wrong"}, "HTTP 401: the token was refused"),
                                      ({"service": "No Such"}, "HTTP 404"),
                                      ({"upload_status": "CONFIRMED"}, "CONFIRMED is refused")])
def test_a_refusal_is_said_plainly(qsphere, clean_cases, kw, words):
    url, _ = qsphere
    with pytest.raises(QSphereError, match=words):
        store(url, **kw).upsert_cases("LABSCART", clean_cases)


def test_repeated_case_ids_are_refused_before_anything_is_sent(qsphere, clean_cases):
    url, fake = qsphere
    with pytest.raises(QSphereError, match="repeats case ids"):
        store(url).upsert_cases("LABSCART", [clean_cases[0], clean_cases[0]])
    assert fake.requests == []


def test_qsphere_unreachable_says_so(clean_cases):
    with pytest.raises(QSphereError, match="cannot be reached"):
        store("http://127.0.0.1:9/api/v1").upsert_cases("LABSCART", clean_cases)


def test_execution_and_reading_back_are_not_supported(qsphere):
    s = store(qsphere[0])
    for call in (lambda: s.list_cases("F"), lambda: s.create_run("F", "b", "e"),
                 lambda: s.record_execution("r", "x", "PASS"), lambda: s.attach("run", "r", "n", b""),
                 lambda: s.attachment_url("run", "r", "n"), lambda: s.comment_execution("e", "t")):
        with pytest.raises(NotImplementedError, match="testing.storage=qsphere"):
            call()


# ---- choosing the store ------------------------------------------------------------------------------------------


def test_storage_qsphere_gets_the_qsphere_store_with_the_token_from_its_file(ctx_factory, tmp_path):
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN + "\n")
    s = get_store(ctx_factory(tmp_path / "run", flags=qflags("https://q.example.test/api/v1", token_file)))
    assert isinstance(s, QSphereCaseStore) and s._token == TOKEN and s.service == SERVICE


def test_the_env_token_wins_over_the_file(ctx_factory, tmp_path, monkeypatch):
    token_file = tmp_path / "qsphere.token"
    token_file.write_text("qsp_from_file")
    monkeypatch.setenv(qmod.TOKEN_ENV, "qsp_from_env")
    assert get_store(ctx_factory(tmp_path / "run", flags=qflags("u", token_file)))._token == "qsp_from_env"


def test_a_run_qspheres_worker_started_never_uploads(ctx_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("O1_LAUNCHER", "qsphere")
    assert isinstance(get_store(ctx_factory(tmp_path / "run", flags=qflags("u", tmp_path / "t"))), JsonCaseStore)


# ---- preflight and setup -----------------------------------------------------------------------------------------


def rows(checks: list[dict]) -> dict:
    return {c["id"]: c for c in checks}


def test_preflight_without_settings_says_to_run_setup_qsphere(tmp_path):
    got = rows(preflight.check_store({"testing.storage": "qsphere"}))
    assert got["qsphere_conf"]["level"] == "fail" and got["qsphere_conf"]["kind"] == "setup"
    assert "setup-qsphere" in got["qsphere_conf"]["fix"]


def test_preflight_without_a_token_never_asks_for_it_in_chat(tmp_path):
    got = rows(preflight.check_store(qflags("https://q.example.test/api/v1", tmp_path / "missing.token")))
    assert got["qsphere_token"]["level"] == "fail" and "chmod 600" in got["qsphere_token"]["fix"]


def test_preflight_probes_qsphere_and_the_service(qsphere, tmp_path):
    url, fake = qsphere
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o600)
    got = rows(preflight.check_store(qflags(url, token_file)))
    assert got["qsphere_token"]["level"] == "ok" and got["qsphere"]["level"] == "ok"
    assert fake.requests[-1][2]["params"]["name"] == "list_services"       # read-only: nothing was written
    bad = rows(preflight.check_store(qflags(url, token_file, **{"testing.qsphere_service": "Nope"})))
    assert bad["qsphere"]["level"] == "fail" and SERVICE in bad["qsphere"]["fix"]


def test_preflight_names_a_refused_token(qsphere, tmp_path):
    token_file = tmp_path / "qsphere.token"
    token_file.write_text("qsp_wrong")
    os.chmod(token_file, 0o600)
    got = rows(preflight.check_store(qflags(qsphere[0], token_file)))
    assert got["qsphere"]["level"] == "fail" and "HTTP 401" in got["qsphere"]["msg"]
    assert "Agent access" in got["qsphere"]["fix"]


def test_a_token_file_others_can_read_is_a_warning(qsphere, tmp_path):
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o644)
    assert rows(preflight.check_store(qflags(qsphere[0], token_file)))["qsphere_token"]["level"] == "warn"


def test_setup_qsphere_writes_the_settings_and_never_a_token(tmp_path, monkeypatch):
    from rfc_agent import config as config_mod

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"TESTING": {"storage": "kiwi", "kiwi_web": "https://k"}}))
    monkeypatch.setattr(config_mod, "_LOCAL", cfg)
    assert preflight.main(["setup-qsphere", "--url", "https://q.example.test/api/v1/", "--service", SERVICE]) == 0
    section = json.loads(cfg.read_text())["TESTING"]
    assert section["storage"] == "qsphere" and section["qsphere_url"] == "https://q.example.test/api/v1"
    assert section["qsphere_service"] == SERVICE and section["kiwi_web"] == "https://k"
    assert not any("token" in k for k in section)


# ---- status ------------------------------------------------------------------------------------------------------


def test_status_says_where_the_drafts_are(tmp_path):
    run = tmp_path / "run"
    write_json(run / "qa" / "store.json", {"backend": "qsphere", "total": 3, "created": 3, "updated": 0,
                                           "unchanged": 0, "protected": 0, "status": "PROPOSED",
                                           "service": SERVICE, "requirement": "LABSCART", "source": "test-agent",
                                           "url": "https://q.example.test/api/v1"})
    got = status.store_summary(run)
    assert (got["service"], got["requirement"]) == (SERVICE, "LABSCART")


# ---- end to end on replay ----------------------------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("uv"), reason="runs O1 through `uv run`")
def test_generate_on_replay_uploads_the_suite_to_qsphere(qsphere, tmp_path, clean_cases, clean_scenarios):
    """`harness run testing` as `/test-agent:test` launches it, with testing.storage=qsphere: generate_cases
    replays, store_cases uploads to the stand-in, and the drafts are there."""
    from test_qsphere_smoke import REPO, ok, recording

    url, fake = qsphere
    home = tmp_path / "home"
    (home / ".config" / "rfc-agent").mkdir(parents=True)
    config = home / ".config" / "rfc-agent" / "config.json"
    token_file = home / ".config" / "rfc-agent" / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o600)
    config.write_text(json.dumps({"RUNS_ROOT": str(tmp_path / "runs"), "TESTING": {
        "storage": "qsphere", "qsphere_url": url, "qsphere_service": SERVICE, "qsphere_auth_file": str(token_file)}}))
    rec = recording(tmp_path, clean_cases, clean_scenarios)
    prd = tmp_path / "prd.md"
    prd.write_text("# Labs cart\nREQ-1 the cart lists every added test. REQ-2 an empty cart says so plainly.\n")
    real_home = Path(os.environ.get("HOME", "~")).expanduser()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("LANGFUSE_", "HARNESS_", "RFC_AGENT_", "TESTING_", "TCMS_", "QSPHERE", "WORKER_",
                                "O1_"))}
    env.update({"HOME": str(home), "RFC_AGENT_CONFIG": str(config), "UV_OFFLINE": "1",
                "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(real_home / ".cache" / "uv"),
                "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR") or
                str(real_home / ".local/share/uv/python")})
    run = tmp_path / "run"
    done = __import__("subprocess").run(
        ["uv", "run", "--project", str(REPO), "harness", "run", "testing", "--feature", "LABSCART", "--prd", str(prd),
         "--rfc", str(prd), "--run-dir", str(run), "--no-interactive", "--engine", "replay",
         "--set", f"replay.recording={rec}", "--disable", "testing.prerequisites"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=240)
    ok(done)
    summary = json.loads((run / "qa" / "store.json").read_text())
    assert summary["backend"] == "qsphere" and summary["created"] == len(clean_cases)
    assert {k[2] for k in fake.cases} == {c["id"] for c in clean_cases}
    assert all(v["review_status"] == "draft" and v["requirement"] == "LABSCART" for v in fake.cases.values())
    assert not (run / "store").exists()                                  # nothing went to the local JSON store


# ---- flow 2 building blocks that do not wait on QSphere's routes -----------------------------------------------


def test_an_approved_qsphere_case_reads_back_as_a_confirmed_o1_case():
    row = {"id": "u-1", "external_id": "TC-LABSCART-CART-NEG-02", "review_status": "approved", "title": "Empty cart",
           "priority": "high", "platform": "web", "group_name": "Cart",
           "tags": ["test-agent", "exec:ui", "surface:web", "scenario:TS-LABSCART-CART-NEG-02", "neg"],
           "preconditions": ["None."], "steps": ["Open the cart", "Read the message"], "test_data": ["None."],
           "expected_result": "The cart says it is empty."}
    case = qmod.case_from_qsphere(row)
    assert (case.extid, case.status, case.store_id, case.priority) == ("TC-LABSCART-CART-NEG-02", "CONFIRMED", "",
                                                                      "High")
    assert case.case["steps"] == "1. Open the cart\n2. Read the message"
    assert case.case["precondition"] == "n/a" and case.case["type"] == "Negative" and case.case["module"] == "Cart"
    assert "**Expected Result**\n\nThe cart says it is empty." in case.text


@pytest.mark.parametrize("review, status", [("draft", "PROPOSED"), ("rejected", "DISABLED"), ("odd", "PROPOSED")])
def test_review_status_maps_to_the_store_status(review, status):
    assert qmod.case_from_qsphere({"external_id": "TC-F-M-FUNC-01", "review_status": review}).status == status


def test_a_case_whose_tags_a_person_removed_still_has_a_surface_and_runs_as_manual():
    case = qmod.case_from_qsphere({"external_id": "TC-F-M-API-01", "platform": "api", "tags": ["smoke"]})
    assert "surface:backend" in case.tags and "exec:manual" in case.tags
    assert (case.case["surface"], case.case["execution"]) == ("backend", "manual")


def test_an_uploaded_case_reads_back_the_same(clean_cases):
    """What O1 uploads and QSphere stores comes back with the same execution, surface, steps and expected result."""
    for original in clean_cases:
        sent = qmod.imported_case(original, "test-agent")
        stored = {**sent, "review_status": "approved", "group_name": sent.get("kiwi_category"),
                  "preconditions": sent["preconditions"] or ["None."], "test_data": sent["test_data"] or ["None."]}
        back = qmod.case_from_qsphere(stored).case
        assert (back["execution"], back["surface"]) == (original["execution"], original["surface"])
        assert back["expected"] == original["expected"].strip()
        assert [line.split(". ", 1)[1] for line in back["steps"].splitlines()] == sent["steps"]


def test_upload_limit_is_the_stores_own_when_it_declares_one():
    from workflows.testing.store import upload_limit

    class Small:
        max_attachment = 1024

    assert upload_limit(Small(), 700 * 1024) == 1024
    assert upload_limit(object(), 700 * 1024) == 700 * 1024


def test_finish_run_closes_only_stores_that_keep_runs_open_and_never_raises():
    from workflows.testing.store import finish_run

    closed = []

    class Open:
        def finish_run(self, run_id):
            closed.append(run_id)

    class Broken:
        def finish_run(self, run_id):
            raise QSphereError("HTTP 404")

    assert finish_run(Open(), "r1") == "" and closed == ["r1"]
    assert finish_run(object(), "r1") == "" and finish_run(None, "r1") == ""
    assert "HTTP 404" in finish_run(Broken(), "r1")


def test_preflight_says_whether_this_qsphere_can_take_executions(qsphere, tmp_path):
    url, fake = qsphere
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o600)
    assert rows(preflight.check_store(qflags(url, token_file)))["qsphere_execute"]["level"] == "info"
    fake.routes = (*fake.routes, "/worker/cases", "/worker/executions")
    assert rows(preflight.check_store(qflags(url, token_file)))["qsphere_execute"]["level"] == "ok"


def test_a_pretty_printed_request_body_stays_inside_its_step_and_parses_after_a_round_trip():
    from workflows.testing import be_spec

    steps = ('1. POST /v1/cart with body:\n{\n  "sku": "LAB-1",\n  "qty": 2\n}\n'
             "2. Check the response status is 200.")
    sent = qmod.imported_case({"id": "TC-F-M-FUNC-01", "title": "Add to cart", "steps": steps}, "test-agent")
    assert len(sent["steps"]) == 2 and sent["steps"][0].endswith("}")
    back = qmod.case_from_qsphere({**sent, "review_status": "approved"}).case["steps"]
    assert be_spec._numbered_steps(back)[0].replace(" ", "") == be_spec._numbered_steps(steps)[0].replace(" ", "")


def test_the_json_store_adds_cases_to_a_run_it_reuses(tmp_path, clean_cases):
    """A stage attaches its exec:ui cases, then its exec:manual ones, and records both under the first run id."""
    s = JsonCaseStore(tmp_path / "store", upload_status="CONFIRMED")
    s.upsert_cases("F", clean_cases)
    ui = s.create_run("F", "b", "e", require_tag="exec:ui")
    manual = s.create_run("F", "b", "e", require_tag="exec:manual")
    for extid in [*ui.attached, *manual.attached]:
        s.record_execution(ui.run_id, extid, "PASS")
