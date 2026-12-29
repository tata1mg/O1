"""Way 1, flow 1 — `testing.storage=qsphere`: generated cases uploaded to QSphere as drafts for review.

Flow 2 — the approved cases read back, run, recorded and their evidence kept, over QSphere's MCP execution tools.

A local stand-in plays the QSphere routes the store uses, with QSphere's own rules (origin/master 0c46c03):
`POST /worker/import/cases` (agent token with write access; the service must exist; the requirement is created
when missing; a case is the same case when service + source + external_id match; an unedited draft is updated,
a reviewed one is kept; 15 tags kept), `POST /mcp` (`list_services`, `list_requirements`,
`get_requirement_cases`, `create_execution`, `post_case_result`, `upload_evidence`, `finish_execution`, as
mcp_execution.py has them) and `POST /mcp/evidence/{execution_id}` (the raw body). No real QSphere is called.
Two tests run `harness run testing` and `execute_be` on the replay engine against the stand-in.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import shutil
import threading
import urllib.parse
import uuid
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
    """QSphere's import, its MCP tools O1 calls and the raw evidence route, with QSphere's rules. State is on the
    class, reset per test."""

    services = [{"id": "11111111-2222-3333-4444-555555555555", "name": SERVICE}]
    cases: dict = {}          # (service, source, external_id) -> {"id", "case", "requirement", "review_status", ...}
    requirements: set = set()
    requests: list = []
    executions: dict = {}     # execution id -> {"service", "args", "results": {case id: args}, "evidence": [], "done"}
    tools = ("list_services", "list_requirements", "get_requirement_cases", "create_execution", "post_case_result",
             "upload_evidence", "finish_execution")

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

    # ---- the MCP tools (mcp_tools.py / mcp_execution.py) --------------------------------------------------------

    def _case(self, service: str, ref: str) -> dict:
        """mcp_execution._case: id, external_id or exact title, across the whole service."""
        for c in self.cases.values():
            if c["service"] == service and ref.lower() in (c["id"], c["case"]["external_id"].lower(),
                                                           c["case"]["title"].lower()):
                return c
        raise ValueError(f"No test case '{ref}' in this service.")

    def _tool(self, name: str, args: dict):
        if name not in self.tools:
            raise ValueError(f"Unknown tool '{name}'.")
        if name == "list_services":
            return [{**s, "requirements": 0, "test_cases": 0} for s in self.services]
        service = None
        if "service" in args:
            service = next((s["name"] for s in self.services if s["name"].lower() == str(args["service"]).lower()
                            or s["id"] == args["service"]), None)
            if service is None:
                raise ValueError(f"No service '{args['service']}'.")
        if name == "list_requirements":
            return [{"id": f"req-{r}", "title": r} for s, r in sorted(self.requirements) if s == service]
        if name == "get_requirement_cases":
            if (service, args.get("requirement")) not in self.requirements:
                raise ValueError("Say which requirement (its title or id). list_requirements shows them.")
            rows = [c for c in self.cases.values() if c["service"] == service and
                    c["requirement"] == args["requirement"] and (args.get("include_rejected") or
                                                                 c["review_status"] != "rejected")]
            return {"service": service, "requirement": {"title": args["requirement"]}, "total": len(rows),
                    "test_cases": [{**c["case"], "id": c["id"], "review_status": c["review_status"],
                                    "group_name": c["case"].get("kiwi_category"), "flow_refs": c["flow_refs"],
                                    "preconditions": c["case"].get("preconditions") or ["None."],
                                    "test_data": c["case"].get("test_data") or ["None."]} for c in rows]}
        if name == "create_execution":
            eid = str(uuid.uuid4())
            self.executions[eid] = {"service": service, "args": args, "results": {}, "evidence": [], "done": False}
            return {"execution_id": eid, "service": service, "status": "running"}
        execution = self.executions.get(str(args.get("execution_id")))
        if execution is None:
            raise ValueError("No execution with that id. Call create_execution first.")
        if name == "post_case_result":
            if execution["done"]:
                raise ValueError("This execution is finished. Create a new one to post more results.")
            case = self._case(execution["service"], str(args.get("case") or ""))
            if args.get("status") not in ("passed", "failed", "blocked", "skipped"):
                raise ValueError("status must be one of: passed, failed, blocked, skipped.")
            if args["status"] in ("failed", "blocked") and not str(args.get("reason") or "").strip():
                raise ValueError("Say why the case " + args["status"] + " (reason).")
            assert len(str(args.get("reason") or "")) <= 4000 and len(str(args.get("output") or "")) <= 20000
            execution["results"][case["id"]] = args   # posting again replaces the result in place
            return {"result_id": case["id"], "case": case["case"]["title"], "status": args["status"]}
        if name == "upload_evidence":
            data = base64.b64decode(args["content_base64"], validate=True)
            return self._evidence(execution, args.get("case"), args["kind"], args.get("filename"), data)
        if name == "finish_execution":
            execution["done"] = True
            tally: dict = {}
            for r in execution["results"].values():
                tally[r["status"]] = tally.get(r["status"], 0) + 1
            return {"status": "completed_with_failures" if {"failed", "blocked"} & set(tally) else "completed",
                    "results": len(execution["results"]), "tally": tally}
        raise ValueError(name)

    def _evidence(self, execution: dict, case_ref, kind: str, filename, data: bytes) -> dict:
        """mcp_execution.store_evidence: the kind's limit and content are checked; a named case needs its result."""
        limits = {"screenshot": 10_000_000, "json": 10_000_000, "log": 10_000_000, "video": 100_000_000,
                  "trace": 100_000_000}
        if kind not in limits or not data or len(data) > limits[kind]:
            raise ValueError("kind, empty file or too big")
        if kind == "json":
            try:
                json.loads(data.decode())
            except ValueError:
                raise ValueError("That is not valid JSON.") from None
        if kind == "screenshot" and not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
            raise ValueError("A screenshot must be a PNG or JPEG picture.")
        case_id = None
        if case_ref:
            case_id = self._case(execution["service"], str(case_ref))["id"]
            if case_id not in execution["results"]:
                raise ValueError("Post that case's result first (post_case_result), then upload its evidence.")
        execution["evidence"].append({"case": case_id, "kind": kind, "filename": filename, "size": len(data)})
        return {"evidence_id": str(uuid.uuid4()), "kind": kind, "filename": filename, "size_bytes": len(data),
                "url": f"/services/x/execution-evidence/{len(execution['evidence'])}"}

    def do_POST(self):  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        raw_evidence = "/mcp/evidence/" in path
        body = {} if raw_evidence else json.loads(raw or b"{}")
        type(self).requests.append((self.path, dict(self.headers), body if not raw_evidence else len(raw)))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._reply(401, {"detail": "Send 'Authorization: Bearer <token>' with an agent token that has "
                                               "write access."})
        if raw_evidence:
            query = dict(urllib.parse.parse_qsl(self.path.split("?", 1)[1]))
            execution = self.executions.get(path.rsplit("/", 1)[1])
            try:
                if execution is None:
                    raise ValueError("No execution with that id.")
                return self._reply(201, self._evidence(execution, query.get("case"), query["kind"],
                                                       query.get("filename"), raw))
            except ValueError as exc:
                return self._reply(422, {"detail": str(exc)})
        if path.endswith("/mcp"):
            ident = body.get("id")
            if body.get("method") == "tools/list":
                return self._reply(200, {"jsonrpc": "2.0", "id": ident,
                                         "result": {"tools": [{"name": t} for t in self.tools]}})
            if body.get("method") != "tools/call":
                return self._reply(200, {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601}})
            try:
                answer = self._tool(body["params"]["name"], body["params"].get("arguments") or {})
                text, error = json.dumps(answer), False
            except ValueError as exc:
                text, error = str(exc), True
            return self._reply(200, {"jsonrpc": "2.0", "id": ident,
                                     "result": {"content": [{"type": "text", "text": text}], "isError": error}})
        if not path.endswith("/worker/import/cases"):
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
                self.cases[key] = {"id": str(uuid.uuid4()), "service": service["name"], "flow_refs": [],
                                   "case": {**c, "tags": c.get("tags", [])[:15]}, "requirement": body["requirement"],
                                   "review_status": "draft"}
                created += 1
            elif current["review_status"] == "draft":
                current["case"] = {**c, "tags": c.get("tags", [])[:15]}
                updated += 1
            else:
                kept += 1
        return self._reply(200, {"service": service["name"], "requirement": body["requirement"], "created": created,
                                 "updated": updated, "kept_reviewed": kept})


@pytest.fixture
def qsphere():
    FakeQSphere.cases, FakeQSphere.requirements, FakeQSphere.requests = {}, set(), []
    FakeQSphere.executions = {}
    FakeQSphere.services = [{"id": "11111111-2222-3333-4444-555555555555", "name": SERVICE}]
    FakeQSphere.routes = ("/worker/import/cases", "/mcp")
    FakeQSphere.tools = ("list_services", "list_requirements", "get_requirement_cases", "create_execution",
                         "post_case_result", "upload_evidence", "finish_execution")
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
    assert row == {"external_id": "TC-LABSCART-CART-NEG-02", "title": "[TC-LABSCART-CART-NEG-02] An empty cart says so",
                   "priority": "high",
                   "category": "negative", "platform": "web", "preconditions": ["Signed in; cart empty"],
                   "steps": ["Open the cart.", "Read the message.", "Done"], "test_data": [],
                   "expected_result": "The cart says it is empty.",
                   "tags": ["test-agent", "exec:ui", "surface:web", "scenario:TS-LABSCART-CART-NEG-02", "neg",
                            "source:prd", "jira:CWB-1"],
                   "kiwi_category": "Cart", "reference": "ASSUMED: the wording"}


def test_up_to_fifteen_tags_go_most_useful_first():
    case = {"id": "TC-F-M-FUNC-01", "scenario_id": "TS-F-M-FUNC-01", "execution": "http", "surface": "backend"}
    tags = qmod.case_tags(case, "test-agent", tuple(f"jira:A-{n}" for n in range(1, 13)))
    assert len(tags) == 15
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


def test_the_id_is_in_the_title_in_qsphere_only():
    case = {"id": "TC-F-M-FUNC-01", "title": "Add to cart", "steps": "1. Open the cart"}
    row = qmod.imported_case(case, "test-agent")
    assert row["title"] == "[TC-F-M-FUNC-01] Add to cart"
    assert qmod.case_from_qsphere(row).summary == "Add to cart"
    assert qmod.imported_case({**case, "title": row["title"]}, "test-agent")["title"] == row["title"]   # once
    assert qmod.case_from_qsphere({**row, "title": "Add to cart"}).summary == "Add to cart"     # uploaded before


def _stored_run(url, ctx_factory, run, cases, feature="LABSCART"):
    ctx = ctx_factory(run, inputs={"feature": feature}, flags=qflags(url, run / "no-file"))
    write_json(ctx.path("qa/cases.json"), cases)
    write_json(ctx.path("qa/scenarios.json"), [{"id": c["scenario_id"]} for c in cases])
    write_json(ctx.path("qa/sources.json"), {"feature": feature, "sources": []})
    return ctx


def test_a_case_with_the_id_of_another_case_gets_a_free_one(qsphere, ctx_factory, tmp_path, clean_cases, monkeypatch):
    """The profile suite shared 26 ids with approved cases that test something else (2026-12-25)."""
    from workflows.testing.stages import review_cases
    from workflows.testing.suite_review import snapshot

    url, fake = qsphere
    monkeypatch.setenv(qmod.TOKEN_ENV, TOKEN)
    uploaded(url, fake, clean_cases, approve=[c["id"] for c in clean_cases])
    taken, kept = clean_cases[0]["id"], clean_cases[1]["id"]
    new = [{**c} for c in clean_cases]
    new[0].update(title="Something else", steps="1. Send GET /other\n2. Assert status == 200")
    new[1].update(depends_on=[taken], qa_comment=f"after {taken}")
    ctx = _stored_run(url, ctx_factory, tmp_path / "run", new, feature="LABSCART-V2")
    write_json(ctx.path(review_cases.DONE), {"suite": review_cases.digest(snapshot(ctx.path("qa"))),
                                             "review": {"changed_cases": [taken]}})
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    assert store_cases.STAGE.gate(ctx) == []
    summary = json.loads(ctx.path("qa/store.json").read_text())
    assert list(summary["renumbered"]) == [taken] and summary["created"] == 1
    free = summary["renumbered"][taken]
    cases = json.loads(ctx.path("qa/cases.json").read_text())
    assert (cases[0]["id"], cases[0]["scenario_id"]) == (free, "TS" + free[2:]) and cases[1]["id"] == kept
    assert cases[1]["depends_on"] == [free] and cases[1]["qa_comment"] == f"after {free}"
    assert json.loads(ctx.path("qa/scenarios.json").read_text())[0]["id"] == "TS" + free[2:]
    assert fake.cases[(SERVICE, "test-agent", taken)]["case"]["title"].endswith(clean_cases[0]["title"])
    done = json.loads(ctx.path(review_cases.DONE).read_text())
    assert done["suite"] == review_cases.digest(snapshot(ctx.path("qa")))      # no second paid review on resume
    assert done["review"]["changed_cases"] == [free]
    store_cases.STAGE.engine(store_cases.STAGE, ctx)                            # uploading again changes no id
    assert "renumbered" not in json.loads(ctx.path("qa/store.json").read_text())
    assert json.loads(ctx.path("qa/cases.json").read_text()) == cases


def test_a_draft_of_the_same_feature_is_updated_in_place(qsphere, clean_cases):
    url, fake = qsphere
    uploaded(url, fake, clean_cases)
    assert store(url).used_ids("LABSCART") == {}
    assert set(store(url).used_ids("OTHER")) == {c["id"] for c in clean_cases}
    fake.cases[(SERVICE, "test-agent", clean_cases[0]["id"])]["review_status"] = "rejected"
    assert set(store(url).used_ids("LABSCART")) == {clean_cases[0]["id"]}


def test_new_ids_do_not_collide_or_change_twice():
    from workflows.testing import case_ids

    cases = [{"id": f"TC-F-M-FUNC-0{n}", "title": f"new {n}", "steps": f"s{n}"} for n in (1, 2)]
    other = [{"title": "old", "steps": "x"}]
    ids = case_ids.clashes(cases, {"TC-F-M-FUNC-01": other, "TC-F-M-FUNC-02": other, "TC-F-M-FUNC-07": other})
    assert ids == {"TC-F-M-FUNC-01": "TC-F-M-FUNC-08", "TC-F-M-FUNC-02": "TC-F-M-FUNC-09"}
    chain = {"TC-F-M-FUNC-01": "TC-F-M-FUNC-02", "TC-F-M-FUNC-02": "TC-F-M-FUNC-03"}
    assert case_ids.rename("TC-F-M-FUNC-01, TS-F-M-FUNC-02. TC-F-M-FUNC-011 TC-F-M-FUNC-01-X", chain) == \
        "TC-F-M-FUNC-02, TS-F-M-FUNC-03. TC-F-M-FUNC-011 TC-F-M-FUNC-01-X"
    reworded = [{"title": "[TC-F-M-FUNC-01] a person's words", "steps": "s1"}]
    assert case_ids.clashes(cases[:1], {"TC-F-M-FUNC-01": reworded}) == {}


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
    called = [b.get("params", {}).get("name") or b.get("method") for p, _, b in fake.requests if p.endswith("/mcp")]
    assert called == ["list_services", "tools/list"]                     # read-only: nothing was written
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
    token_file.chmod(0o644)  # a fake token, readable by others on purpose: preflight must notice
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


# ---- flow 2 over MCP: reading back, runs, results, evidence, comments -------------------------------------------


def uploaded(url: str, fake, cases: list[dict], *, approve=(), reject=(), feature="LABSCART") -> QSphereCaseStore:
    """The suite uploaded as drafts, then a person approves and rejects some in QSphere."""
    s = store(url)
    s.upsert_cases(feature, cases)
    for (_, _, extid), row in fake.cases.items():
        row["review_status"] = "approved" if extid in approve else "rejected" if extid in reject else "draft"
    return s


def by_tag(cases: list[dict], execution: str) -> list[str]:
    return [c["id"] for c in cases if c["execution"] == execution]


def results(fake) -> dict:
    """{extid: posted args} of the only execution."""
    (execution,) = fake.executions.values()
    ext = {row["id"]: extid for (_, _, extid), row in fake.cases.items()}
    return {ext[case]: args for case, args in execution["results"].items()}


def test_preflight_says_whether_this_qsphere_can_take_executions(qsphere, tmp_path):
    url, fake = qsphere
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o600)
    assert rows(preflight.check_store(qflags(url, token_file)))["qsphere_execute"]["level"] == "ok"
    fake.tools = tuple(t for t in fake.tools if t != "finish_execution")   # a QSphere before c3ddded
    got = rows(preflight.check_store(qflags(url, token_file)))["qsphere_execute"]
    assert got["level"] == "info" and "finish_execution" in got["msg"]


def test_only_approved_cases_with_an_o1_id_read_back_confirmed(qsphere, clean_cases):
    url, fake = qsphere
    first, second, third = (c["id"] for c in clean_cases[:3])
    s = uploaded(url, fake, clean_cases, approve=(first, second), reject=(third,))
    fake.cases[(SERVICE, "ui", "")] = {"id": "written-in-qsphere", "service": SERVICE, "flow_refs": [],
                                       "requirement": "LABSCART", "review_status": "approved",
                                       "case": {"external_id": "", "title": "A person's own case"}}
    every = s.list_cases("LABSCART")
    assert {c.extid for c in every} == {c["id"] for c in clean_cases} - {third}   # rejected and O1-less left out
    assert {c.extid for c in s.list_cases("LABSCART", status="CONFIRMED")} == {first, second}
    tag = f"exec:{clean_cases[0]['execution']}"
    assert all(tag in c.tags for c in s.list_cases("LABSCART", tags=(tag,)))


def test_a_feature_qsphere_has_no_requirement_for_has_no_cases(qsphere):
    assert store(qsphere[0]).list_cases("NEVER-UPLOADED") == []


def test_a_run_records_every_result_the_way_qsphere_takes_it_and_closes(qsphere, clean_cases):
    url, fake = qsphere
    ids = [c["id"] for c in clean_cases]
    s = uploaded(url, fake, clean_cases, approve=ids[:4])
    run = s.create_run("LABSCART", "b42", "staging")
    assert sorted(run.attached) == sorted(ids[:4]) and set(run.skipped_unconfirmed) == set(ids[4:])
    assert run.run_id in fake.executions and fake.executions[run.run_id]["args"]["environment"] == "staging"
    a, b, c, d = run.attached
    s.record_execution(run.run_id, a, "PASS", actual="200 OK", duration_s=1.25, props={"http_status": 200})
    s.record_execution(run.run_id, b, "FAIL", actual="expected 200, got 500")
    s.record_execution(run.run_id, c, "ERROR", actual="Traceback: KeyError")
    s.record_execution(run.run_id, d, "BLOCKED")
    got = results(fake)
    assert {e: r["status"] for e, r in got.items()} == {a: "passed", b: "failed", c: "blocked", d: "blocked"}
    assert got[a]["duration_ms"] == 1250 and "http_status: 200" in got[a]["output"] and "reason" not in got[a]
    assert got[b]["reason"] == "expected 200, got 500"
    assert got[c]["reason"].startswith("harness error: Traceback") and "O1 status: ERROR" in got[c]["output"]
    assert got[d]["reason"] == "no detail was given"
    assert all(r["case"] == fake.cases[(SERVICE, "test-agent", e)]["id"] for e, r in got.items())  # QSphere's id
    assert s.finish_run(run.run_id)["status"] == "completed_with_failures"
    with pytest.raises(QSphereError, match="finished"):
        s.record_execution(run.run_id, a, "PASS")


def test_a_case_that_was_not_attached_is_refused(qsphere, clean_cases):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:1])
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    with pytest.raises(RuntimeError, match="was the case attached"):
        s.record_execution(run.run_id, http_ids[1], "PASS")


def test_ui_then_manual_cases_share_one_execution_and_a_finished_one_is_never_reused(qsphere, clean_cases):
    url, fake = qsphere
    s = uploaded(url, fake, clean_cases, approve=[c["id"] for c in clean_cases])
    ui = s.create_run("LABSCART", "b", "e", require_tag="exec:ui")
    manual = s.create_run("LABSCART", "b", "e", require_tag="exec:manual")
    assert ui.run_id == manual.run_id and len(fake.executions) == 1
    for extid in [*ui.attached, *manual.attached]:
        s.record_execution(ui.run_id, extid, "PASS")
    s.finish_run(ui.run_id)
    again = s.create_run("LABSCART", "b", "e", require_tag="exec:ui")
    assert again.run_id != ui.run_id and len(fake.executions) == 2


def test_nothing_approved_opens_no_execution_and_closes_nothing(qsphere, clean_cases):
    url, fake = qsphere
    s = uploaded(url, fake, clean_cases)
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    assert run.attached == () and fake.executions == {}
    assert s.finish_run(run.run_id) == {} and fake.executions == {}


def test_a_case_with_steps_in_a_reusable_step_is_not_run_and_is_reported(qsphere, clean_cases):
    """QSphere returns only a reference to steps it moved into a reusable step (ask A1): running the rest of the
    case would test something else, so it is never attached, and every run of its kind lists it among the skipped
    even though the stage selected only CONFIRMED cases (otherwise it would vanish from the report)."""
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:2])
    fake.cases[(SERVICE, "test-agent", http_ids[1])]["flow_refs"] = [{"flow_id": "f-1", "position": 0}]
    assert {c.extid: c.status for c in s.list_cases("LABSCART") if c.extid in http_ids[:2]} == \
        {http_ids[0]: "CONFIRMED", http_ids[1]: qmod.INCOMPLETE}
    run = s.create_run("LABSCART", "b", "e", [http_ids[0]], require_tag="exec:http")  # as a stage selects them
    assert run.attached == (http_ids[0],)
    assert [x for x in run.skipped_wrong_execution if x.startswith(http_ids[1])] == \
        [f"{http_ids[1]} (not run: {qmod.INCOMPLETE_WHY})"]
    assert set(results(fake)) == set()                                    # nothing posted for it


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def test_evidence_goes_on_the_cases_result_once_per_name(qsphere, clean_cases, monkeypatch):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:1])
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    execution = s.record_execution(run.run_id, http_ids[0], "FAIL", actual="500")
    body = json.dumps({"error": "boom"}).encode()
    assert s.attach("execution", execution, "response-1.json", body, replace=True)
    assert s.attach("execution", execution, "fail.png", PNG)
    assert s.attach("execution", execution, "fail.png", PNG)                 # already there: not sent again
    assert s.attach("execution", execution, "maestro.log", b"line 1\n")
    evidence = fake.executions[run.run_id]["evidence"]
    assert [(e["kind"], e["filename"]) for e in evidence] == [("json", "response-1.json"),
                                                              ("screenshot", "fail.png"), ("log", "maestro.log")]
    assert all(e["case"] == fake.cases[(SERVICE, "test-agent", http_ids[0])]["id"] for e in evidence)
    assert not s.attach("execution", execution, "notes.bin", b"x")           # a kind QSphere does not take
    assert not s.attach("execution", execution, "bad.json", b"{not json")     # QSphere's refusal: False, not raised
    assert "not valid JSON" in s.last_error
    assert not s.attach("case", "TC-1", "a.png", PNG) and not s.attach("plan", "1", "a.png", PNG)
    assert s.attachment_url("execution", execution, "fail.png") == ""         # no link the UI opens yet (ask A3)
    monkeypatch.setattr(qmod, "RAW_ABOVE", 10)
    assert s.attach("execution", execution, "big.png", PNG)
    assert any("/mcp/evidence/" in path and "kind=screenshot" in path for path, _, _ in fake.requests)
    assert len(evidence) == 4


def test_evidence_before_the_result_is_refused_by_qsphere_and_returns_false(qsphere, clean_cases):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:1])
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    case_id = fake.cases[(SERVICE, "test-agent", http_ids[0])]["id"]
    assert not s.attach("execution", f"{run.run_id}:{case_id}", "a.png", PNG)
    assert "result first" in s.last_error


def test_a_comment_joins_the_results_output_while_the_execution_is_open(qsphere, clean_cases):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:1])
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    execution = s.record_execution(run.run_id, http_ids[0], "FAIL", actual="500")
    s.attach("execution", execution, "fail.png", PNG)
    assert s.comment_execution(execution, "## Why\n\nThe cart API answered 500.")
    assert s.comment_execution(execution, "## Why\n\nThe cart API answered 500.")   # idempotent
    got = results(fake)[http_ids[0]]
    assert got["status"] == "failed" and got["reason"] == "500"
    assert got["output"].count("The cart API answered 500.") == 1 and got["output"].startswith("O1 status: FAIL")
    assert len(fake.executions[run.run_id]["evidence"]) == 1                      # re-posting kept the evidence
    s.finish_run(run.run_id)
    assert s.comment_execution(execution, "later, from convert_flows") is False
    assert store(url).comment_execution(execution, "another process") is False
    assert store("http://127.0.0.1:9/api/v1").comment_execution(execution, "unreachable") is False


def test_a_long_comment_never_pushes_the_results_own_output_out(qsphere, clean_cases):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:1])
    run = s.create_run("LABSCART", "b", "e", require_tag="exec:http")
    execution = s.record_execution(run.run_id, http_ids[0], "ERROR", actual="Traceback", props={"http_status": 0})
    huge = "x" * 30000
    assert s.comment_execution(execution, huge) and s.comment_execution(execution, huge)
    posts = [b for p, _, b in fake.requests if p.endswith("/mcp") and b["params"]["name"] == "post_case_result"]
    assert len(posts) == 2                                                # the second comment was not sent again
    output = results(fake)[http_ids[0]]["output"]
    assert output.startswith("O1 status: ERROR") and "http_status: 0" in output and len(output) <= 20000


def test_the_ui_stages_keep_the_run_that_opened_the_execution(qsphere, clean_cases):
    """No exec:ui case approved, some exec:manual: the second create_run opens the execution, and its id (not a
    pending handle) is the one the stage keeps."""
    url, fake = qsphere
    manual = [c["id"] for c in clean_cases if c["execution"] == "manual"]
    s = uploaded(url, fake, clean_cases, approve=manual)
    ui = s.create_run("LABSCART", "b", "e", require_tag="exec:ui")
    second = s.create_run("LABSCART", "b", "e", require_tag="exec:manual")
    assert ui.attached == () and second.run_id in fake.executions and ui.run_id.startswith("pending:")
    s.record_execution(ui.run_id, second.attached[0], "PASS")             # the handle still resolves
    assert s.finish_run(second.run_id)["results"] == 1


# ---- status and the execute entry points with QSphere ---------------------------------------------------------


def test_status_counts_qspheres_review_the_way_it_counts_kiwis(qsphere, clean_cases, tmp_path, monkeypatch):
    url, fake = qsphere
    http_ids = by_tag(clean_cases, "http")
    s = uploaded(url, fake, clean_cases, approve=http_ids[:2])
    fake.cases[(SERVICE, "test-agent", http_ids[1])]["flow_refs"] = [{"flow_id": "f-1"}]
    write_json(tmp_path / "qa" / "cases.json", clean_cases)
    monkeypatch.setattr(preflight, "load_config", lambda: None)
    monkeypatch.setattr(preflight, "resolved_flags", lambda cfg: {"testing.storage": "qsphere"})
    monkeypatch.setattr(preflight, "store_for", lambda *a: s)
    counts = status.kiwi_counts("LABSCART", tmp_path)
    assert counts["confirmed_http"] == 1 and counts["incomplete"] == 1 and counts["backend"] == "qsphere"
    assert counts["not_in_kiwi"] == 0


def test_lookup_lists_the_services_requirements_and_a_requirements_cases(qsphere, clean_cases, tmp_path):
    from workflows.testing import execute

    url, fake = qsphere
    s = uploaded(url, fake, clean_cases, approve=[clean_cases[0]["id"]])
    found = execute.lookup({"testing.storage": "qsphere"}, tmp_path, "LABSCART", store=s)
    assert found["error"] == "" and [p["id"] for p in found["plans"]] == ["LABSCART"]
    assert {c["id"]: c["status"] for c in found["cases"]}[clean_cases[0]["id"]] == "CONFIRMED"


def test_execute_feature_with_qsphere_bootstraps_a_run_named_after_the_requirement(tmp_path):
    from workflows.testing import execute

    run = execute.bootstrap_run(tmp_path, "TEST-DEMO1-O1", origin=execute.QSPHERE_DIRECT)
    sources = json.loads((run / "qa" / "sources.json").read_text())
    assert sources["origin"] == "qsphere-direct" and sources["qsphere_requirement"] == "TEST-DEMO1-O1"
    cmd = execute.command("backend", run, env="staging", build="b1", curl=str(tmp_path / "curl.txt"))
    assert "testing.kiwi_direct" not in cmd and cmd[cmd.index("--feature") + 1] == "TEST-DEMO1-O1"


# ---- end to end: the backend stages against the stand-in --------------------------------------------------------


def test_backend_stages_read_approved_cases_from_qsphere_and_record_results_with_evidence(
        qsphere, ctx_factory, tmp_path, clean_cases, monkeypatch):
    """store_cases uploads, a person approves in QSphere, then derive_spec and execute_be run as `execute backend`
    runs them: the spec read back from QSphere is the spec the JSON store gives for the same approved cases, every
    result lands in one QSphere execution with the response JSON on it, and the execution is closed."""
    import unittest.mock as mock

    from workflows.testing import be_execute
    from workflows.testing.stages import derive_spec, execute_be

    url, fake = qsphere
    monkeypatch.setenv(qmod.TOKEN_ENV, TOKEN)
    curl = tmp_path / "curl.txt"
    curl.write_text("curl 'https://svc.test/anything' -H 'x-client: web'")
    users = tmp_path / "personas.json"
    users.write_text(json.dumps({"P1": {"curl": str(curl)}}))
    ctx = ctx_factory(tmp_path / "run", inputs={"feature": "LABSCART", "personas": str(users), "env": "staging",
                                                "build": "b1"},
                      flags=qflags(url, tmp_path / "no-file"))   # evidence is on by default here
    write_json(ctx.path("qa/cases.json"), clean_cases)
    write_json(ctx.path("qa/sources.json"), {"feature": "LABSCART", "sources": []})
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    for row in fake.cases.values():
        row["review_status"] = "approved"

    derive_spec.STAGE.engine(derive_spec.STAGE, ctx)
    assert derive_spec.STAGE.gate(ctx) == []
    spec = json.loads(ctx.path("qa/spec.json").read_text())
    local = JsonCaseStore(tmp_path / "json", upload_status="CONFIRMED")
    local.upsert_cases("LABSCART", clean_cases)
    from workflows.testing import be_spec

    by_id = {e["extid"]: e for e in be_spec.derive(local, "LABSCART")[0]}
    assert spec and {e["extid"]: e for e in spec} == by_id               # nothing lost on the round trip

    def fake_run(cmd, **kw):
        class R:
            stdout = json.dumps({"ok": True}) + "\n__STATUS__200"
        return R()

    with mock.patch.object(be_execute.subprocess, "run", fake_run):
        execute_be.STAGE.engine(execute_be.STAGE, ctx)
    assert execute_be.STAGE.gate(ctx) == []
    data = json.loads(ctx.path("qa/results.json").read_text())
    assert "finish_run_error" not in data and data["run_id"] in fake.executions
    execution = fake.executions[data["run_id"]]
    assert data["store_receipt"]["results"] == len(data["results"]) and "evidence_not_uploaded" not in data
    assert execution["done"] and execution["args"]["environment"] == "staging"
    posted = results(fake)
    assert set(posted) == {r["extid"] for r in data["results"]}
    assert all(posted[r["extid"]]["status"] == {"PASS": "passed", "FAIL": "failed", "BLOCKED": "blocked",
                                                "ERROR": "blocked"}[r["status"]] for r in data["results"])
    assert sorted(e["filename"] for e in execution["evidence"]) == sorted(
        f"response-{r['extid']}.json" for r in data["results"])


def test_a_run_started_from_a_qsphere_requirement_runs_its_approved_backend_cases(
        qsphere, ctx_factory, tmp_path, clean_cases, monkeypatch):
    """Through the pipeline runner, which is what checks a stage's required files: this run uploaded nothing, so it has
    no qa/store.json, and until 2026-12-25 it stopped there."""
    import unittest.mock as mock

    from rfc_agent.runner import run_pipeline
    from workflows.testing import WORKFLOW, be_execute, execute

    url, fake = qsphere
    monkeypatch.setenv(qmod.TOKEN_ENV, TOKEN)
    uploaded(url, fake, clean_cases, approve=by_tag(clean_cases, "http"))
    curl = tmp_path / "curl.txt"
    curl.write_text("curl 'https://svc.test/anything' -H 'x-client: web'")
    users = tmp_path / "personas.json"
    users.write_text(json.dumps({"P1": {"curl": str(curl)}}))
    run = execute.bootstrap_run(tmp_path, "LABSCART", origin=execute.QSPHERE_DIRECT)
    ctx = ctx_factory(run, inputs={"feature": "LABSCART", "personas": str(users), "env": "staging", "build": "b1"},
                      flags=qflags(url, tmp_path / "no-file"))
    assert not ctx.path("qa/store.json").exists()

    def fake_run(cmd, **kw):
        class R:
            stdout = json.dumps({"ok": True}) + "\n__STATUS__200"
        return R()

    names = ["derive_spec", "execute_be"]
    with mock.patch.object(be_execute.subprocess, "run", fake_run):
        run_pipeline([WORKFLOW.stage(n) for n in names], ctx, selected=names)
    ran = {r["extid"] for r in json.loads(ctx.path("qa/results.json").read_text())["results"]}
    assert ran and ran == set(results(fake)) <= set(by_tag(clean_cases, "http"))


def _png(path: Path) -> Path:
    """A real 2x2 PNG, so the screenshot compaction (Pillow, sips, or none) has a picture to work on."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\0" + b"\xff\0\0" * 2 for _ in range(2))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) +
                     chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return path


def test_a_failed_web_case_is_recorded_with_its_screenshot_and_why(qsphere, ctx_factory, tmp_path, clean_cases):
    """ui_record (execute_web and the ui-agent): the result, the failure screenshot on it, and the comment that
    explains it, which on QSphere joins the result's output (there is no link to the screenshot to give yet)."""
    from workflows.testing import ui_record

    url, fake = qsphere
    ui_ids = [c["id"] for c in clean_cases if c["execution"] == "ui" and c["surface"] == "web"]
    s = uploaded(url, fake, clean_cases, approve=ui_ids)
    run = s.create_run("LABSCART", "b1", "staging", require_tag="exec:ui")
    shot = _png(tmp_path / "test-failed-1.png")
    row = {"extid": run.attached[0], "status": "FAIL", "playwright_status": "failed", "duration_s": 3.5,
           "detail": "expected the cart to say it is empty", "finished_at": None,
           "attachments": [{"name": "screenshot", "path": str(shot)}]}
    header = {"environment": "staging", "build": "b1", "base_url": "https://web.test", "device": "chromium",
              "login": "guest"}
    ui_record.record_row(ctx_factory(tmp_path / "r"), "execute_web", s, run.run_id, row, header)
    s.finish_run(run.run_id)
    posted = results(fake)[run.attached[0]]
    assert posted["status"] == "failed" and posted["reason"] == "expected the cart to say it is empty"
    assert f"## {run.attached[0]} — FAIL" in posted["output"] and "(attached)" in posted["output"]
    (evidence,) = fake.executions[run.run_id]["evidence"]
    assert evidence["kind"] == "screenshot" and evidence["filename"].startswith(f"screenshot-{run.attached[0]}")
    assert fake.executions[run.run_id]["done"]


# ---- which service: asked per run, the configured one as the default -------------------------------------------


class _Ctx:
    """A context whose flags say where each value came from, as the harness's do."""

    def __init__(self, run_dir: Path, values: dict, cli: set = frozenset()):
        from types import SimpleNamespace

        self.run_dir, self._values = run_dir, values
        self.flags = SimpleNamespace(explain=lambda name: SimpleNamespace(source="cli" if name in cli else "config"))

    def flag(self, name, default=None):
        return self._values.get(name, default)


def test_a_run_keeps_the_service_its_cases_went_to_unless_one_is_given(tmp_path):
    from workflows.testing.store import qsphere_service

    values = {"testing.qsphere_service": "Configured"}
    assert qsphere_service(_Ctx(tmp_path, values)) == "Configured"                    # nothing uploaded yet
    write_json(tmp_path / "qa" / "store.json", {"backend": "qsphere", "service": "Chosen"})
    assert qsphere_service(_Ctx(tmp_path, values)) == "Chosen"                        # later stages, status
    assert qsphere_service(_Ctx(tmp_path, values, cli={"testing.qsphere_service"})) == "Configured"
    write_json(tmp_path / "qa" / "store.json", {"backend": "kiwi", "service": "Chosen"})
    assert qsphere_service(_Ctx(tmp_path, values)) == "Configured"


def test_the_service_question_lists_qspheres_services_default_first(qsphere, tmp_path):
    url, fake = qsphere
    fake.services = [{"id": "s-1", "name": "Pharmacy"}, {"id": "s-2", "name": SERVICE},
                     {"id": "s-3", "name": "Hospital"}]
    token_file = tmp_path / "qsphere.token"
    token_file.write_text(TOKEN)
    os.chmod(token_file, 0o600)
    found = preflight.qsphere_services(qflags(url, token_file))
    assert found["error"] == "" and found["default"] == SERVICE and found["default_from"] == "config"
    assert found["services"] == [SERVICE, "Hospital", "Pharmacy"]
    run = tmp_path / "run"
    write_json(run / "qa" / "store.json", {"backend": "qsphere", "service": "Pharmacy"})
    again = preflight.qsphere_services(qflags(url, token_file), run)
    assert again["default"] == "Pharmacy" and again["default_from"] == "this run" and again["services"][0] == "Pharmacy"
    assert preflight.qsphere_services({"testing.storage": "kiwi"})["error"]
