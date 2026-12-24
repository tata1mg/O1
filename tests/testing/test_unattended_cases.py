"""Cases that run with nobody watching: who sends them, with which headers, in what order, and what the gate
refuses. Each test is a defect the QA reviews of the PROFILE-PAGE-REVAMP-DMG suite found, or one the fix for it
could have introduced."""

from __future__ import annotations

import json
import unittest.mock as mock

import pytest

from harness.contracts import EngineFailure
from workflows.testing import be_execute, be_spec, personas, schema, suite_rules
from workflows.testing.stages import derive_spec, execute_be, store_cases, write_json
from workflows.testing.stages.generate_cases import suite_failures
from workflows.testing.store.kiwi import MANAGED_TAG_PREFIXES

ENV = {"origin": "https://svc.test", "headers": {"x-client": "mobileweb", "authorization": "tok-default"},
       "cookie": "sid=1", "method": "GET", "body": None}


class Server:
    """Answers curl by (method, path) and keeps every command it was sent."""

    def __init__(self, answers):
        self.answers, self.sent = answers, []

    def __call__(self, cmd, **kw):
        method = cmd[cmd.index("-X") + 1]
        url = next(p for p in cmd if p.startswith("http")).split("svc.test", 1)[1]
        self.sent.append((method, url, cmd))
        payload, code = self.answers.get((method, url), ({}, 200))
        return mock.Mock(stdout=f"{json.dumps(payload)}\n__STATUS__{code}")

    def patch(self):
        return mock.patch.object(be_execute.subprocess, "run", self)


def parse(steps, strict=True):
    return be_spec.parse_case("T", steps, strict=strict)


def headers(cmd):
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == "-H"]


# ---- grammar -----------------------------------------------------------------------------------------------------
def test_a_full_case_parses():
    entry, why = parse('1. Setup: Send GET /p\n2. Setup: Require body.id == "7"\n'
                       '3. Send PUT /p with headers {"X-CLIENT": "android"} with body {"g": "f"}\n'
                       '4. Assert status == 200\n5. Assert body.w[type=banner].data.0.image is present\n'
                       '6. Assert body.rows is empty\n7. Cleanup: Send PUT /p with body {"g": "m"}')
    assert why == ""
    assert entry["headers"] == {"X-CLIENT": "android"} and json.loads(entry["body"]) == {"g": "f"}
    assert entry["setup"] == {"method": "GET", "path": "/p", "require": [{"path": "id", "equals": "7"}]}
    assert entry["cleanup"]["method"] == "PUT" and entry["require"] == []
    assert entry["assert"] == [{"path": "w[type=banner].data.0.image", "present": True},
                               {"path": "rows", "empty": True}]


@pytest.mark.parametrize("steps, why", [
    ("1. Send GET /x\n2. Assert status == 200\n3. Assert the rows are in order", "cannot read the step"),
    ("1. Send GET /x\n2. Assert status == 200\n3. Send GET /y", "second request"),
    ("1. Send GET /x with headers X-CLIENT: android\n2. Assert status == 200", "not valid JSON"),
    ("1. Setup: Send POST /x\n2. Send GET /x\n3. Assert status == 200", "must be a GET"),
    ("1. Setup: Send GET /x\n2. Send GET /x\n3. Assert status == 200", "would check nothing"),
    ("1. Send PUT /x with body {}\n2. Assert status == 200\n3. Cleanup: Send DELETE /x", "must be a PUT"),
])
def test_a_step_nobody_would_run_is_refused(steps, why):
    entry, got = parse(steps)
    assert entry is None and why in got


def test_a_stored_case_with_a_prose_step_still_runs():
    entry, _ = parse("1. Send GET /x\n2. Assert status == 200\n3. Assert the rows are in order", strict=False)
    assert entry["expect_status"] == 200


# ---- dig ---------------------------------------------------------------------------------------------------------
PAGE = {"widgets": [{"type": "list", "data": {"header": "Orders & bookings", "rows": [1, 2]}},
                    {"type": "banner", "on": True, "data": []}]}


@pytest.mark.parametrize("path, want", [
    ("widgets[type=banner].data", []), ("widgets[data.header=\"Orders & bookings\"].data.rows.1", 2),
    ("widgets[on=true].type", "banner"), ("widgets.0.type", "list")])
def test_selectors(path, want):
    assert be_execute.dig(PAGE, path) == want


# ---- one request ------------------------------------------------------------------------------------------------
def run(steps, answers, **extra):
    entry, why = parse(steps)
    assert entry, why
    server = Server(answers)
    with server.patch():
        return be_execute.run_case({**entry, **extra}, ENV), server


def test_the_cases_header_replaces_the_captured_one():
    _, server = run('1. Send GET /p with headers {"X-CLIENT": "android"}\n2. Assert status == 200', {})
    sent = [h.lower() for h in headers(server.sent[0][2])]
    assert "x-client: android" in sent and "x-client: mobileweb" not in sent


def test_without_auth_sends_no_identity_and_its_401_is_a_result():
    r, server = run("1. Send GET /p without auth\n2. Assert status == 401", {("GET", "/p"): ({}, 401)})
    assert r["status"] == "PASS"
    assert "-b" not in server.sent[0][2] and not any("tok-default" in h for h in headers(server.sent[0][2]))


@pytest.mark.parametrize("checked, want", [(False, "BLOCKED"), (True, "PASS")])
def test_an_expected_403_counts_only_for_a_checked_session(checked, want):
    r, _ = run("1. Send GET /p\n2. Assert status == 403", {("GET", "/p"): ({}, 403)}, identity_checked=checked)
    assert r["status"] == want


@pytest.mark.parametrize("body, want", [({"error": "none"}, "PASS"), ({"message": "no route"}, "BLOCKED")])
def test_an_expected_404_must_come_from_the_service(body, want):
    r, _ = run('1. Send GET /p\n2. Assert status == 404\n3. Assert body.error == "none"', {("GET", "/p"): (body, 404)})
    assert r["status"] == want


@pytest.mark.parametrize("check, payload, want", [
    ("body.w is non-empty", {"w": []}, "FAIL"), ("body.w is empty", {"w": []}, "PASS"),
    ("body.w is empty", {"w": [1]}, "FAIL"), ("body.w is empty", {}, "FAIL"),
    ("body.w[type=x] == null", {"w": [{"type": "y"}]}, "PASS"), ("body.w[type=x] == null", {}, "FAIL")])
def test_empty_and_absent(check, payload, want):
    r, _ = run(f"1. Send GET /p\n2. Assert status == 200\n3. Assert {check}", {("GET", "/p"): (payload, 200)})
    assert r["status"] == want, r["detail"]


WRITE = ('1. Setup: Send GET /p\n2. Setup: Require body.id == 1\n3. Send PUT /p with body {"g": "f"}\n'
         '4. Assert status == 200\n5. Assert body.g == "f"\n6. Cleanup: Send PUT /p with body {"g": "m"}')


def test_an_unmet_setup_sends_nothing_else():
    r, server = run(WRITE, {("GET", "/p"): ({"id": 2}, 200)})
    assert r["status"] == "BLOCKED" and "setup not met" in r["detail"] and len(server.sent) == 1


def test_cleanup_runs_after_a_failure_and_never_changes_the_verdict():
    r, server = run(WRITE, {("GET", "/p"): ({"id": 1}, 200), ("PUT", "/p"): ({"g": "x"}, 200)})
    assert r["status"] == "FAIL" and [m for m, *_ in server.sent] == ["GET", "PUT", "PUT"]
    r, _ = run(WRITE, {("GET", "/p"): ({"id": 1}, 200), ("PUT", "/p"): ({"g": "f"}, 500)})
    assert r["cleanup_error"] == "HTTP 500"


# ---- order and dependencies --------------------------------------------------------------------------------------
def test_reads_run_first_and_a_dependency_before_its_case():
    spec = [{"extid": "w", "method": "PUT"}, {"extid": "r2", "method": "GET", "depends_on": ["w2"]},
            {"extid": "w2", "method": "PUT"}, {"extid": "r", "method": "GET"}]
    assert [c["extid"] for c in be_execute.in_order(spec)] == ["w2", "r2", "r", "w"]


def test_a_dependency_cycle_does_not_hang():
    assert len(be_execute.in_order([{"extid": "a", "depends_on": ["b"]}, {"extid": "b", "depends_on": ["a"]}])) == 2


def test_a_partial_run_brings_its_dependencies():
    tags = {"c": ("depends:b",), "b": ("depends:a",), "a": (), "z": ()}
    assert be_spec.with_dependencies({"c"}, tags) == {"a", "b", "c"}


# ---- personas ----------------------------------------------------------------------------------------------------
def test_values_are_filled_and_missing_ones_named():
    users = personas.merge({"P1": {"ids": {"a": "", "b": ""}}}, {"P1": {"ids": {"a": "7"}, "curl": "x"}})
    assert personas.fill("{{P1.a}} {{P1.b}}", users) == ("7 {{P1.b}}", ["P1.b"])


def test_a_credential_in_the_personas_file_is_refused():
    bad = {"P1": {"label": "x", "states": ["y"], "otp": "1", "curl": "curl https://x"}}
    out = " ".join(personas.validate(bad, [{"id": "C", "persona": "P1"}]))
    assert "no credential" in out and "never the curl itself" in out


# ---- tags --------------------------------------------------------------------------------------------------------
def test_how_a_case_runs_travels_as_tags():
    case = {"id": "TC-X", "persona": "P1", "depends_on": ["TC-Y"], "basis": "rfc", "page_setup": "S1",
            "needs": "route-confirmation", "steps": "1. Send GET /x?id={{P1.a}}"}
    tags = schema.run_tags(case)
    assert tags == ["persona:P1", "depends:TC-Y", "basis:rfc", "setup:S1", "needs-route-confirmation",
                    "needs-test-data"]
    assert all(t.startswith(MANAGED_TAG_PREFIXES) for t in tags)
    assert not "needs-device".startswith(MANAGED_TAG_PREFIXES)


# ---- the stages --------------------------------------------------------------------------------------------------
def http(cid, steps, **kw):
    return {"id": cid, "scenario_id": "TS" + cid[2:], "module": "M", "title": cid, "priority": "High",
            "execution": "http", "surface": "backend", "precondition": "n/a", "steps": steps, "test_data": "n/a",
            "expected": "x", "type": "Functional", "status": "Not Tested", "qa_comment": "n/a", "basis": "contract",
            "persona": "P1", **kw}


@pytest.fixture
def staged(tmp_path, ctx_factory, approve):
    def build(cases, filled, flags=None):
        (tmp_path / "p1.curl").write_text("curl 'https://svc.test/' -H 'authorization: tok-p1'")
        write_json(tmp_path / "users.json", filled)
        c = ctx_factory(tmp_path / "run", inputs={"feature": "RSE-1", "env": "staging", "build": "b1",
                                                  "personas": str(tmp_path / "users.json")}, flags=flags)
        write_json(c.path("qa/cases.json"), cases)
        store_cases.STAGE.engine(store_cases.STAGE, c)
        approve(c.run_dir / "store")
        return c
    return build


def go(c, answers):
    server = Server(answers)
    derive_spec.STAGE.engine(derive_spec.STAGE, c)
    with server.patch():
        execute_be.STAGE.engine(execute_be.STAGE, c)
    rows = json.loads(c.path("qa/results.json").read_text())["results"]
    return {r["extid"]: r for r in rows}, server


CHECK = "1. Send GET /me\n2. Require body.id == \"{{P1.a}}\""


def test_a_persona_runs_as_itself_with_its_own_ids(staged, tmp_path):
    c = staged([http("TC-X-M-FUNC-01", "1. Send GET /x?id={{P1.a}}\n2. Assert status == 200")],
               {"P1": {"curl": str(tmp_path / "p1.curl"), "ids": {"a": "7"}, "check": CHECK}})
    rows, server = go(c, {("GET", "/me"): ({"id": "7"}, 200)})
    assert rows["TC-X-M-FUNC-01"]["status"] == "PASS"
    assert ("GET", "/x?id=7") in [(m, u) for m, u, _ in server.sent]
    assert all("authorization: tok-p1" in headers(cmd) for *_, cmd in server.sent)


def test_the_wrong_user_blocks_every_case_of_the_persona(staged, tmp_path):
    c = staged([http("TC-X-M-FUNC-01", "1. Send GET /x\n2. Assert status == 200")],
               {"P1": {"curl": str(tmp_path / "p1.curl"), "ids": {"a": "7"}, "check": CHECK}})
    rows, _ = go(c, {("GET", "/me"): ({"id": "8"}, 200)})
    assert rows["TC-X-M-FUNC-01"]["status"] == "BLOCKED" and "not the expected user" in rows["TC-X-M-FUNC-01"]["detail"]


def test_a_case_whose_dependency_failed_is_blocked_and_a_partial_run_includes_it(staged, tmp_path):
    c = staged([http("TC-X-M-FUNC-01", "1. Send GET /a\n2. Assert status == 200\n3. Assert body.ok == true"),
                http("TC-X-M-FUNC-02", "1. Send GET /b\n2. Assert status == 200", depends_on=["TC-X-M-FUNC-01"]),
                http("TC-X-M-FUNC-03", "1. Send GET /c\n2. Assert status == 200")],
               {"P1": {"curl": str(tmp_path / "p1.curl")}}, flags={"testing.cases": "TC-X-M-FUNC-02"})
    rows, _ = go(c, {("GET", "/a"): ({"ok": False}, 200)})
    assert set(rows) == {"TC-X-M-FUNC-01", "TC-X-M-FUNC-02"}
    assert rows["TC-X-M-FUNC-02"]["status"] == "BLOCKED" and "TC-X-M-FUNC-01 (FAIL)" in rows["TC-X-M-FUNC-02"]["detail"]


def test_a_case_missing_test_data_or_a_confirmed_route_is_not_run(staged, tmp_path):
    ok = http("TC-X-M-FUNC-01", "1. Send GET /a\n2. Assert status == 200")
    c = staged([ok, http("TC-X-M-FUNC-02", "1. Send GET /b?id={{P1.gone}}\n2. Assert status == 200"),
                http("TC-X-M-FUNC-03", "1. Send GET /c\n2. Assert status == 200", needs="route-confirmation")],
               {"P1": {"curl": str(tmp_path / "p1.curl")}})
    rows, _ = go(c, {})
    assert set(rows) == {ok["id"]}
    report = c.path("qa/spec.report.json").read_text()
    assert "needs test data (P1.gone)" in report and "confirm the route" in report


def test_a_personas_path_that_is_not_there_is_an_error(ctx_factory, tmp_path):
    c = ctx_factory(tmp_path / "run", inputs={"feature": "RSE-1", "personas": str(tmp_path / "nope.json")})
    with pytest.raises(EngineFailure, match="no such file"):
        derive_spec.suite_personas(c)


# ---- the generate gate ------------------------------------------------------------------------------------------
USERS = {"P1": {"label": "x", "states": ["y"], "ids": {"a": ""}}}
GOOD = "1. Send GET /x\n2. Assert status == 200\n3. Assert body.a.b == 1"


def rules(case, users=USERS, setups=None):
    entry, why = be_spec.parse_case(case["id"], schema.render_text(case), strict=True)
    entries = {case["id"]: entry} if case["execution"] == "http" else {}
    assert entry or case["execution"] != "http", why
    return suite_rules.failures([case], entries, users, setups)


def test_a_good_case_passes_every_rule():
    assert rules(http("TC-X-M-FUNC-01", GOOD)) == []


@pytest.mark.parametrize("change, says", [
    ({"test_data": "X-CLIENT: android"}, "does not send it"),
    ({"expected": "Order is confirmed manually"}, "check by hand"),
    ({"steps": "1. Send GET /x\n2. Assert status == 200\n3. Assert body.widgets is present"}, "any healthy"),
    ({"steps": "1. Send GET /x\n2. Assert status == 200\n3. Assert body.a.b == null"}, "only checks that something"),
    ({"steps": "1. Send PUT /x with body {}\n2. Assert status == 200\n3. Assert body.a.b == 1"}, "leaves it changed"),
    ({"persona": ""}, "no `persona`"), ({"persona": "P9"}, "not in qa/personas.json"),
    ({"steps": GOOD.replace("/x", "/x?i={{P1.zz}}")}, "not declared"),
    ({"basis": ""}, "name the document"), ({"title": "Document the actual order"}, "a note, not a test"),
    ({"depends_on": ["TC-NOPE"]}, "not a case in the suite"), ({"page_setup": "S9"}, "not in qa/setups.json"),
    ({"execution": "ui", "surface": "admin", "expected": "The save returns 422"}, "cannot see HTTP"),
    ({"execution": "ui", "surface": "web", "steps": "1. Open DMG"}, "surface is `admin`"),
])
def test_the_gate_names_each_defect(change, says):
    out = rules({**http("TC-X-M-FUNC-01", GOOD), **change})
    assert any(says in f for f in out), out


def test_two_cases_cannot_expect_different_widgets_in_one_place():
    a = {"path": "widgets.0.type", "equals": "banner"}
    cases = [{"id": i, "page_setup": "S1", "persona": "P1"} for i in ("A", "B")]
    entries = {"A": {"assert": [a]}, "B": {"assert": [{**a, "equals": "list"}]}}
    row = {k: "x" for k in ("page", "cohort", "client", "components", "confirmed_by")}
    assert any("its own setup" in f for f in suite_rules.page_setups(cases, entries, {"S1": row}))


def test_a_loaded_suite_is_held_to_its_shape_only(clean_cases, clean_scenarios):
    old = [{k: v for k, v in c.items() if k not in ("basis", "persona")} for c in clean_cases]
    assert suite_failures(old, clean_scenarios, rules=False) == []
    assert suite_failures(old, clean_scenarios)


def test_the_prerequisites_list_the_users_and_page_setups():
    from workflows.testing import prereqs

    md = prereqs.render_md("X", {}, {}, {"P1": {"label": "Guest", "states": ["no patients"], "single_use": True}},
                           {"S1": {"page": "profile", "components": ["banner"]}},
                           [{"id": "TC-A", "persona": "P1", "page_setup": "S1"}])
    assert "| P1 | Guest | no patients |" in md and "| yes | TC-A |" in md
    assert "| S1 | profile |" in md and "| banner |" in md


# ---- a suite written one module at a time ------------------------------------------------------------------------
def part(run, name, *ids):
    rows = [{"id": i, "module": name.split(".")[0]} for i in ids]
    write_json(run / "qa" / "parts" / f"{name}.json", {"cases": rows, "scenarios": rows})


def ids(rows):
    return [r["id"] for r in rows]


def test_parts_join_and_a_split_module_keeps_both_halves(tmp_path):
    from workflows.testing.stages.generate_cases import load_suite

    part(tmp_path, "A.1", "a1")
    part(tmp_path, "A.2", "a2")
    part(tmp_path, "B", "b1")
    cases, scenarios, bad = load_suite(tmp_path)
    assert bad == [] and ids(cases) == ids(scenarios) == ["a1", "a2", "b1"]


def test_a_revision_of_one_module_keeps_the_others(tmp_path):
    from workflows.testing.stages.generate_cases import load_suite

    old = [{"id": "a0", "module": "A"}, {"id": "b0", "module": "B"}]
    write_json(tmp_path / "qa/cases.json", old)
    write_json(tmp_path / "qa/scenarios.json", old)
    part(tmp_path, "A", "a1")
    assert ids(load_suite(tmp_path)[0]) == ["b0", "a1"]


def test_a_cut_off_part_is_named_and_kept(ctx):
    from workflows.testing.stages import generate_cases as gen

    part(ctx.run_dir, "A", "a1")
    broken = ctx.run_dir / "qa/parts/B.json"
    broken.write_text('{"cases": [')
    gen._join_parts(ctx)
    assert broken.exists() and any("qa/parts/B.json" in f for f in gen._gate(ctx))


def test_joined_parts_are_written_once_and_removed(ctx):
    from workflows.testing.stages import generate_cases as gen

    part(ctx.run_dir, "A", "a1")
    gen._join_parts(ctx)
    assert ids(json.loads(ctx.path("qa/cases.json").read_text())) == ["a1"] and gen.part_files(ctx.run_dir) == []


def test_execute_backend_without_an_identity_says_what_is_missing(tmp_path):
    """`testing.personas` was read before it was registered, so this ended in a KeyError (2026-12-24)."""
    from harness.flags import registry
    from workflows.testing import execute

    assert "testing.personas" in registry()
    write_json(tmp_path / "qa/sources.json", {"feature": "RSE-1", "sources": []})
    with pytest.raises(SystemExit, match="--curl or --personas"):
        execute.command("backend", tmp_path, env="stag", build="b1")
    cmd = execute.command("backend", tmp_path, env="stag", build="b1", personas="/x/users.json")
    assert cmd[cmd.index("--personas") + 1] == "/x/users.json" and "--curl" not in cmd
