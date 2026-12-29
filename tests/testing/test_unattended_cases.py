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
    assert rows[ok["id"]]["status"] != "BLOCKED"
    assert {i for i, r in rows.items() if r["status"] == "BLOCKED"} == {"TC-X-M-FUNC-02", "TC-X-M-FUNC-03"}
    assert "P1.gone" in rows["TC-X-M-FUNC-02"]["detail"]                # in the results, never sent
    report = c.path("qa/spec.report.json").read_text()
    assert "needs test data (P1.gone)" in report and "confirm the route" in report


def test_a_personas_path_that_is_not_there_is_an_error(ctx_factory, tmp_path):
    c = ctx_factory(tmp_path / "run", inputs={"feature": "RSE-1", "personas": str(tmp_path / "nope.json")})
    with pytest.raises(EngineFailure, match="no such file"):
        derive_spec.suite_personas(c)


# ---- the generate gate ------------------------------------------------------------------------------------------
USER_CHECK = "1. Send GET /me\n2. Require body.id is present"
USERS = {"P1": {"label": "x", "states": ["y"], "ids": {"a": ""}, "check": USER_CHECK}}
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


def setup(marker, **kw):
    return {"page": "profile", "cohort": "default", "client": "android", "components": ["x"], "confirmed_by": "x",
            "marker": marker, "round": 1, **kw}


def test_two_cases_cannot_expect_different_widgets_in_one_place():
    a = {"path": "widgets.0.type", "equals": "banner"}
    cases = [{"id": i, "page_setup": "S1", "persona": "P1"} for i in ("A", "B")]
    entries = {"A": {"path": "/p", "assert": [a]}, "B": {"path": "/p", "assert": [{**a, "equals": "list"}]}}
    row = setup("S1")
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
    assert "| 1 | S1 | profile |" in md and "| banner |" in md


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


# ---- what the V2 suite still got past the gate (2026-12-24) ------------------------------------------------------
def suite(*cases, users=USERS, setups=None, questions=None, facts=None):
    entries = {c["id"]: be_spec.parse_case(c["id"], schema.render_text(c), strict=True)[0]
               for c in cases if c["execution"] == "http"}
    assert all(entries.values())
    return suite_rules.failures(list(cases), entries, users, setups, questions, facts)


def test_one_request_cannot_have_two_answers():
    a = http("TC-A", "1. Send GET /me without auth\n2. Assert status == 400", persona="")
    b = http("TC-B", "1. Send GET /me without auth\n2. Assert status == 401", persona="")
    assert any("same request as TC-A" in f for f in suite(a, b, users={}))
    guest = {**b, "steps": "1. Send GET /me\n2. Assert status == 401", "persona": "P1"}
    assert suite(a, guest) == []


def test_a_single_use_user_serves_one_case_whoever_runs_it():
    users = {"P1": {**USERS["P1"], "single_use": True}}
    ui = {**http("TC-B", "1. Open the form"), "execution": "ui", "surface": "web"}
    assert suite(http("TC-A", GOOD), users=users) == []
    assert any("single_use, but 2 cases" in f for f in suite(http("TC-A", GOOD), ui, users=users))
    assert any("no `persona`" in f for f in suite(http("TC-A", GOOD), {**ui, "persona": ""}))


PAGE_CASE = '1. Send GET /p with headers {"X-CLIENT": "android"}\n2. Assert status == 200\n' \
            '3. Require body.w[h="QA S1"] is present\n4. Assert body.w[h="Hidden"] == null'


def test_a_setup_is_a_whole_page_with_one_state_per_round():
    a = http("TC-A", PAGE_CASE, page_setup="S1")
    b = http("TC-B", PAGE_CASE.replace("S1", "S2"), page_setup="S2")
    assert any("one state at a time" in f for f in suite(a, b, setups={"S1": setup("QA S1"), "S2": setup("QA S2")}))
    assert suite(a, b, setups={"S1": setup("QA S1"), "S2": setup("QA S2", cohort="guest")}) == []
    later = suite(a, b, setups={"S1": setup("QA S1"), "S2": setup("QA S2", round=2)})
    assert len(later) == 1 and "only to show" in later[0]           # a named absence needs no page of its own
    ios = suite(a, b, setups={"S1": setup("QA S1"), "S2": setup("QA S2", client="ios")})
    assert ios == ["TC-B: sends X-CLIENT android, but setup S2 is configured for 'ios'"]


def test_an_absence_needs_the_setups_marker():
    bare = PAGE_CASE.replace('3. Require body.w[h="QA S1"] is present\n4.', "3. Assert body.ok.x == 1\n4.")
    out = suite(http("TC-A", bare, page_setup="S1"), setups={"S1": setup("QA S1")})
    assert any("nothing shows setup S1 is live" in f for f in out)
    absent = PAGE_CASE.replace("is present", "== null")            # requiring the marker's absence proves nothing
    assert any("is live" in f for f in suite(http("TC-A", absent, page_setup="S1"), setups={"S1": setup("QA S1")}))


def test_an_empty_page_needs_no_marker_but_a_require():
    row = {"S1": setup("", components=[])}
    base = '1. Send GET /p with headers {"X-CLIENT": "android"}\n2. Assert status == 200\n'
    assert suite(http("TC-A", base + "3. Require body.w.1 == null\n4. Assert body.w.0.t == 1", page_setup="S1"),
                 setups=row) == []
    assert any("empty page" in f for f in suite(http("TC-A", base + "3. Assert body.w.0.t == 1", page_setup="S1"),
                                                setups=row))


def test_the_ordinary_page_is_a_setup_too():
    out = suite(http("TC-A", PAGE_CASE, page_setup="S1"), http("TC-B", GOOD.replace("/x", "/p?a=1")),
                http("TC-C", GOOD), setups={"S1": setup("QA S1")})
    assert [f.split(":")[0] for f in out] == ["TC-B"]


@pytest.mark.parametrize("title, checks, ok", [
    ("Banners come in rank order", "body.b.0.image is present\n4. Assert body.b.1.image is present", False),
    ("Banners come in rank order", 'body.b.0.t == "A"\n4. Assert body.b.1.t == "B"', True),
    ("Pharmacy orders row opens order history", "body.b.0.image is present", True)])
def test_an_order_is_checked_by_content(title, checks, ok):
    out = suite({**http("TC-A", f"1. Send GET /x\n2. Assert status == 200\n3. Assert {checks}"), "title": title})
    assert (out == []) is ok, out


RFC = "| ID | Requirement |\n|---|---|\n| REQ-1 | a |\n| **REQ-2** | b |\nREQ-9 is mentioned in prose\n"


def test_a_requirement_or_client_is_not_dropped_silently():
    facts = suite_rules.source_facts(RFC, "Headers: X-CLIENT. `android_target`, `ios_target`. Prior versions.")
    assert (facts["requirements"], facts["clients"]) == (["REQ-1", "REQ-2"], ["android", "ios"])
    case = http("TC-A", GOOD.replace("/x", '/x with headers {"X-CLIENT": "android"}'), requirement="REQ-1")
    out = suite(case, facts=facts, questions=[])
    assert len(out) == 2 and out[0].startswith("REQ-2") and out[1].startswith("client ios")
    why = [{"question": "q", "sources": ["REQ-2"], "tested_as": "deferred"}, {"client": "ios", "tested_as": "no app"}]
    assert suite(case, facts=facts, questions=why) == []


def test_sources_that_say_nothing_oblige_nothing():
    facts = suite_rules.source_facts("# RFC\nno table", "GET /x on ios")
    assert facts.pop("routes") == ["/x"]                # what the contract describes, which asks for no case
    assert not any(facts.values())


# ---- what the V3 suite still got past the gate (2026-12-24) ------------------------------------------------------
@pytest.mark.parametrize("check", ["", "Log into the admin tool", "1. Send GET /me\n2. Require status == 401"])
def test_a_user_the_runner_cannot_check_is_refused(check):
    out = suite(http("TC-A", GOOD), users={"P1": {**USERS["P1"], "check": check}})
    assert len(out) == 1 and "cannot read its `check`" in out[0]


def test_a_check_only_a_person_reads_may_be_prose():
    ui = {**http("TC-B", "1. Open the page"), "execution": "ui", "surface": "web"}
    assert suite(ui, users={"P1": {**USERS["P1"], "check": "Log in and look"}}) == []


def test_an_operator_login_is_not_spent():
    users = {"P1": {**USERS["P1"], "label": "DMG operator session", "single_use": True}}
    assert any("not single_use" in f for f in suite(http("TC-A", GOOD), users=users))


CONTRACT = """### 5.1 GET /page (gateway) - new
{"type": "banner", "data": [{"on_click_link": "/a"}]} {"type": "menu_list", "data": {"cta": {}}} a guest gets less
### 5.2 GET /v2/part (internal namespace) - new
{"type": "banner", "data": []}
"""


def test_an_internal_route_is_refused_in_a_case_and_in_a_check():
    facts = suite_rules.source_facts("", CONTRACT)
    assert facts["internal"] == ["/v2/part"] and facts["components"] == ["banner", "menu_list"] and facts["guest"]
    only = {"internal": facts["internal"]}
    users = {"P1": {**USERS["P1"], "check": USER_CHECK.replace("/me", "/v2/part")}}
    out = suite(http("TC-A", GOOD.replace("/x", "/v2/part?a=1")), users=users, facts=only)
    assert [f.split(":")[0] for f in out] == ["TC-A", "personas.json P1"]
    assert suite(http("TC-A", GOOD), facts=only) == []


def test_every_component_is_tapped_and_a_guest_sees_the_page():
    facts = suite_rules.source_facts("", CONTRACT)
    ui = {**http("TC-B", "1. Open the page\n2. See the banner and menu_list\n3. Tap the offer (banner)"),
          "execution": "ui", "surface": "web"}
    out = suite(ui, facts=facts)
    assert [f.split(":")[0] for f in out] == ["component menu_list", "guest"]
    tap = {**ui, "id": "TC-C", "title": "A guest opens a row", "steps": "1. Open it\n2. Tap the first row (menu_list)"}
    assert suite(ui, tap, facts=facts) == []
    why = [{"component": "menu_list", "tested_as": "x"}, {"guest": "no login page yet"}]
    assert suite(ui, facts=facts, questions=why) == []


def test_an_order_in_the_requirements_is_checked_in_a_response():
    rfc = "| REQ-1 | Banners rotate in DMG rank order |\n| REQ-2 | Pharmacy orders and re-order link |\n"
    facts = {"ordered": suite_rules.source_facts(rfc, "")["ordered"]}
    assert facts == {"ordered": ["REQ-1"]}
    assert suite(http("TC-A", GOOD), facts=facts)[0].startswith("order: REQ-1")
    two = GOOD + '\n4. Assert body.w.0.t == "A"\n5. Assert body.w.1.t == "B"'
    assert suite(http("TC-A", two), facts=facts) == []


def test_hidden_for_a_version_needs_the_version_that_shows_it():
    def at(cid, version, check):
        return http(cid, f'1. Send GET /x with headers {{"X-CLIENT-VERSION": "{version}"}}\n2. Assert status == 200\n'
                         f'3. Assert body.a.b == 1\n4. Assert body.rows[t="pill"]{check}')
    hidden = at("TC-A", "17.10.1", " == null")
    assert any("never existed" in f for f in suite(hidden))
    assert suite(hidden, at("TC-B", "17.11.0", ".title is present")) == []


def test_a_broken_dependency_is_not_an_http_case():
    case = {**http("TC-A", GOOD), "precondition": "The lock lookup is forced to error."}
    assert any("broken on purpose" in f for f in suite(case))


def test_an_admin_case_removes_what_it_creates():
    case = {**http("TC-A", "1. Create a section and save it", persona=""), "execution": "ui", "surface": "admin",
            "expected": "The section is listed"}
    assert any("leaves it there" in f for f in suite(case, users={}))
    assert suite({**case, "steps": case["steps"] + "\n2. Delete the section"}, users={}) == []
    assert suite({**case, "expected": "The save is rejected with a message"}, users={}) == []


def test_ordered_widgets_in_a_title_is_an_order():
    case = {**http("TC-A", GOOD), "title": "Page returns ordered widgets"}
    assert any("promises an order" in f for f in suite(case))


# ---- what the V4 suite still got past the gate (2026-12-25) ------------------------------------------------------
ERRORS = """### 5.1 GET /page - new
| 200 | — | fine |
| 502 | UPSTREAM_ERROR | the other service fails |
| 400 | INVALID_FIELD | name outside 2–4 characters |
{"type": "banner", "data": []}
### 5.2 GET /v2/part (internal namespace) - new
{"type": "banner", "data": []}
#### Errors
| 409 | HIDDEN | never seen by a caller |
### 5.3 PUT /me - new
| 401 | — | guest |
"""


def test_every_public_error_has_a_case():
    facts = {"errors": suite_rules.source_facts("", ERRORS)["errors"]}
    assert facts["errors"] == [(502, "UPSTREAM_ERROR"), (400, "INVALID_FIELD"), (401, "")]
    bad = http("TC-A", '1. Send GET /x\n2. Assert status == 400\n3. Assert body.code == "INVALID_FIELD"')
    guest = http("TC-B", "1. Send GET /y without auth\n2. Assert status == 401", persona="")
    out = suite(bad, guest, facts=facts)
    assert len(out) == 1 and out[0].startswith("error 502 UPSTREAM_ERROR")
    by_hand = {**bad, "id": "TC-C", "execution": "manual", "title": "UPSTREAM_ERROR when the service is down"}
    assert suite(bad, guest, by_hand, facts=facts) == []
    assert suite(bad, guest, facts=facts, questions=[{"error": "UPSTREAM_ERROR", "tested_as": "x"}]) == []


def test_a_length_limit_is_sent_at_both_sides():
    facts = {"lengths": suite_rules.source_facts("", ERRORS)["lengths"]}
    assert facts["lengths"] == [("name", 2, 4)]

    def put(name):
        return http(f"TC-{len(name)}", f'1. Send PUT /me with body {{"name": "{name}", "gender": "m"}}\n'
                                       f'2. Assert status == 400\n3. Assert body.code == "INVALID_FIELD"')
    out = suite(put("abc"), facts=facts)                      # the 1-character gender is not a 1-character name
    assert [f.split(":")[0] for f in out] == ["length 1", "length 2", "length 4", "length 5"]
    assert out[-1].endswith(" Qaaaa")
    assert suite(*(put("a" * n) for n in (1, 2, 4, 5)), facts=facts) == []


def test_expired_content_is_not_the_care_plan_that_ended():
    facts = {"window": suite_rules.source_facts("- **Expired and scheduled components** are dropped at read time", "")
             ["window"]}
    ended = {**http("TC-A", GOOD), "title": 'Expired member sees the card widget with "Your plan has ended"'}
    assert [f.split(":")[0] for f in suite(ended, facts=facts)] == ["expired content", "scheduled content"]
    both = ({**http("TC-A", GOOD), "title": "An expired banner item is not returned"},
            {**http("TC-B", GOOD), "title": "A scheduled row is not returned before its start"})
    assert suite(*both, facts=facts) == []
    assert not suite_rules.source_facts("expired members see a card", "")["window"]


def test_each_requirement_with_an_order_checks_its_own():
    facts = {"ordered": ["REQ-1", "REQ-2"]}
    two = GOOD + '\n4. Assert body.w.0.t == "A"\n5. Assert body.w.1.t == "B"'
    rows, banners = http("TC-A", two, requirement="REQ-1"), http("TC-B", GOOD, requirement="REQ-2")
    assert [f.split(":")[0] for f in suite(rows, banners, facts=facts)] == ["REQ-2"]
    turn = {**banners, "id": "TC-C", "execution": "ui", "surface": "web", "title": "Banners rotate in rank order"}
    assert suite(rows, banners, turn, facts=facts) == []
    assert suite(rows, banners, facts=facts, questions=[{"order": "REQ-2", "tested_as": "x"}]) == []


@pytest.mark.parametrize("expected, ok", [
    ("4 items saves successfully; 5 items is rejected.", False),
    ("Save is rejected with an error. No section is created.", True)])
def test_a_case_that_saves_and_refuses_still_cleans_up(expected, ok):
    case = {**http("TC-A", "1. Add 4 items and save\n2. Add a 5th", persona=""), "execution": "ui",
            "surface": "admin", "expected": expected}
    assert (suite(case, users={}) == []) is ok


def test_a_marker_sits_where_a_source_shows_it():
    facts = {"titles": suite_rules.source_facts("", '{"header": "Orders"} {"title": "Pharmacy"}')["titles"]}

    def at(selector, marker):
        steps = PAGE_CASE.replace('h="QA S1"', selector)
        return suite(http("TC-A", steps, page_setup="S1"), setups={"S1": setup(marker)}, facts=facts)
    assert at('data.header="Orders"', "Orders") == at('data.header="QA S1"', "QA S1") == []
    assert any("in another field" in f for f in at('data.header="Pharmacy"', "Pharmacy"))
    assert any("is a guess" in f for f in at('data.header="Stores"', "Stores"))


# ---- rules that only fitted the profile page, found on two other features (2026-12-25) ---------------------------
def test_an_internal_route_that_is_the_feature_is_tested():
    """Labs and Digi Rail add internal routes no public response shows; refusing them would drop their main cases."""
    text = ("### 5.1 PUT /internal/v1/tests/{id} (service) - new\n| 400 | validation error | bad key |\n"
            "| 409 | IN_FLIGHT \u00b7 JOB_CLOSED | b |\n### 5.2 GET /page - new\n{\"type\": \"banner\", \"data\": []}")
    facts = suite_rules.source_facts("", text)
    assert facts["internal"] == []
    assert facts["errors"] == [(400, ""), (409, "IN_FLIGHT"), (409, "JOB_CLOSED")]


def test_markup_in_a_body_is_not_a_placeholder():
    case = GOOD.replace("GET /x", 'POST /x with body {"html": "%s"}')
    kept = {"P1": {**USERS["P1"], "single_use": True}}
    assert suite(http("TC-A", case % "<ul><li>a</li></ul>"), users=kept) == []
    assert any("can never run" in f for f in suite(http("TC-A", case % "<patient id>"), users=kept))


def test_a_component_with_no_target_is_looked_at_not_tapped():
    facts = suite_rules.source_facts("", '{"type": "summary", "data": {}} {"type": "row", "data": {"cta": 1}}')
    assert facts["tappable"] == ["row"]
    ui = {**http("TC-B", "1. Open the page\n2. See the text (summary)\n3. Tap the first (row)"),
          "execution": "ui", "surface": "web"}
    assert suite(ui, facts=facts) == []
    assert [f.split(":")[0] for f in suite({**ui, "steps": "1. Open the page"}, facts=facts)] == \
        ["component summary", "component row"]


# ---- what V5 of the profile suite and two other features showed (2026-12-25) -------------------------------------
def test_there_and_not_there_is_two_answers_to_one_request():
    base = "1. Send GET /x\n2. Assert status == 200\n3. Assert body.a.b == 1\n4. Assert "
    a, b = http("TC-A", base + 'body.w[t="s"].id is present'), http("TC-B", base + 'body.w[t="s"] == null')
    for pair in ((a, b), (b, a), (a, {**b, "depends_on": ["TC-A"]})):       # an order does not change a page
        assert any("one always fails" in f for f in suite(*pair))
    assert suite(a, {**b, "steps": b["steps"].replace("/x", "/x?id=2")}) == []


def test_the_same_write_twice_is_a_test_when_the_order_is_named():
    users = {"P1": {**USERS["P1"], "single_use": True}}
    first = http("TC-A", "1. Send POST /x with body {}\n2. Assert status == 200\n3. Assert body.a.again == false")
    second = {**http("TC-B", first["steps"].replace("false", "true")), "depends_on": ["TC-A"]}
    assert suite(first, second, users=users) == []
    out = suite(first, {**second, "depends_on": []}, users=users)
    assert any("one always fails" in f for f in out) and any("single_use, but 2 cases" in f for f in out)


def test_a_call_no_user_makes_needs_no_user():
    call = "1. Send POST /jobs without auth with body {}\n2. Assert status == 200\n3. Assert body.job.id is present"
    assert suite(http("TC-A", call, persona=""), users={}) == []
    assert any("leave `persona` out" in f for f in suite(http("TC-A", call)))


def test_a_check_anyone_passes_does_not_show_who_calls():
    users = {"P1": {**USERS["P1"], "check": USER_CHECK.replace("/me", "/pin/110055/geo")}}
    geo = http("TC-B", "1. Send GET /pin/560099/geo without auth\n2. Assert status == 200\n3. Assert body.a.b == 1",
               persona="")
    assert any("answers anyone" in f for f in suite(http("TC-A", GOOD), geo, users=users))
    assert suite(http("TC-A", GOOD), geo) == []


def test_a_client_that_never_gets_something_needs_no_twin():
    steps = '1. Send GET /x with headers {"X-Platform": "app"}\n2. Assert status == 200\n3. Assert body.a.b == 1\n' \
            '4. Assert body.w[t="s"] == null'
    assert suite(http("TC-A", steps)) == []


def test_a_case_does_not_live_on_what_another_one_deletes():
    ui = {**http("TC-DMG-FUNC-01", "1. Create a section\n2. Delete the section", persona=""), "execution": "ui",
          "surface": "admin"}
    user = {**ui, "id": "TC-DMG-FUNC-02", "precondition": "The section from TC-DMG-FUNC-01.",
            "steps": "1. Rank the section"}
    assert any("removes it at the end" in f for f in suite(ui, user, users={}))
    kept = {**ui, "steps": "1. Open the section"}
    assert any("name it in `depends_on`" in f for f in suite(kept, user, users={}))
    assert suite(kept, {**user, "depends_on": ["TC-DMG-FUNC-01"]}, users={}) == []


@pytest.mark.parametrize("title, steps, ok", [
    ("A user with no plan sees no card", "1. Send GET /p as that user\n2. Confirm no card", False),
    ("The page survives a failed lookup", "1. Send GET /p\n2. Confirm 200", True),
    ("A row is dropped", "1. Read the queue\n2. Confirm the event", True)])
def test_one_request_is_not_manual(title, steps, ok):
    case = {**http("TC-A", steps, persona=""), "title": title, "execution": "manual"}
    assert (suite(case, users={}) == []) is ok


def test_a_ui_step_names_a_path_not_an_environment():
    ui = {**http("TC-A", "1. Open https://mars.example.com/profile\n2. Look"), "execution": "ui", "surface": "web"}
    facts = {"hosts": suite_rules.source_facts("", "", "1. The page is https://mars.example.com/profile.")["hosts"]}
    assert any("ties the case to one environment" in f for f in suite(ui, facts=facts))
    assert suite(ui) == []                                          # no brief says the host can change
    fine = "1. Open /profile\n2. Tap the link\n3. Assert https://help.example.com opens"
    assert suite({**ui, "steps": fine}, facts=facts) == []


def test_every_answer_in_the_brief_is_tested_or_explained():
    facts = {"answers": suite_rules.source_facts("", "", "Answers\n\n1. Presets only.\n2. Set in the admin tool.\n")
             ["answers"]}
    assert facts == {"answers": [1, 2]}
    case = http("TC-A", GOOD, qa_comment="basis: brief item 1")
    assert [f.split(":")[0] for f in suite(case, facts=facts)] == ["brief 2"]
    assert suite(case, facts=facts, questions=[{"brief": 2, "tested_as": "x"}]) == []


def test_a_new_item_lands_last():
    facts = {"lands_last": suite_rules.source_facts("| REQ-1 | rows are appended at the bottom |", "")["lands_last"]}
    assert facts == {"lands_last": ["REQ-1"]}
    case = http("TC-A", GOOD, requirement="REQ-1")
    assert any(f.startswith("REQ-1") for f in suite(case, facts=facts))
    assert suite({**case, "title": "A new row is last in its section"}, facts=facts) == []


def test_a_failure_answered_with_200_needs_a_case_too():
    table = "### 5.1 POST /jobs - new\n| 200 | — | fine |\n| 200 | ORDER_EXISTS | one is open |\n"
    assert suite_rules.source_facts("", table)["errors"] == [(200, "ORDER_EXISTS")]


# ---- the same rules on features that word things differently ------------------------------------------------------
def test_any_client_header_says_which_client_calls():
    facts = {"clients": suite_rules.source_facts("", "Headers `X-1mgLabs-Platform`: mWeb, dWeb. Apps: Android.")
             ["clients"]}
    assert facts == {"clients": ["android", "mobileweb", "desktopweb"]}
    cases = [http(f"TC-{i}", f'1. Send GET /x/{i} with headers {{"{h}": "{v}"}}\n2. Assert status == 200\n'
                             f"3. Assert body.a.b == 1") for i, (h, v) in enumerate(
        [("X-1mgLabs-Platform", "mWeb"), ("x-platform", "android-18.1.1"), ("X-CLIENT", "dweb")])]
    assert suite(*cases, facts=facts) == []
    assert any(f.startswith("client desktopweb") for f in suite(*cases[:2], facts=facts))
    assert not suite_rules.source_facts("", "x-webview-source-platform, x-client-version: android, ios")["clients"]


def test_a_widget_may_carry_a_version_before_its_data():
    text = '{"type": "price_box", "version": "v2", "data": {"cta": {}}} {"type": "string", "name": "x"}'
    facts = suite_rules.source_facts("", text)
    assert (facts["components"], facts["tappable"]) == (["price_box"], ["price_box"])


@pytest.mark.parametrize("text", ["`simple_name` > 120 chars.", "simple_name at most 120 characters",
                                  "`simple_name` max-length-120 characters", "simple_name longer than 120 characters"])
def test_an_upper_limit_alone_is_a_limit(text):
    facts = {"lengths": suite_rules.source_facts("", text)["lengths"]}
    assert facts == {"lengths": [("simple_name", 0, 120)]}
    case = http("TC-A", '1. Send PUT /x with body {"simple_name": "' + "Q" * 120 + '"}\n2. Assert status == 200\n'
                        "3. Assert body.a.b == 1\n4. Cleanup: Send PUT /x with body {}")
    assert [f.split(":")[0] for f in suite(case, facts=facts)] == ["length 121"]


@pytest.mark.parametrize("row, ordered", [("sorted by margin", True), ("shown in rank order", True),
                                          ("in table order", True),
                                          ("blocks items in the order", False), ("in order to pay", False),
                                          ("listed by order id", False), ("CoD is off for this order", False)])
def test_an_order_can_be_a_purchase(row, ordered):
    assert bool(suite_rules.source_facts(f"| REQ-1 | {row} |", "")["ordered"]) is ordered


def test_expired_content_can_be_anything():
    facts = {"window": suite_rules.source_facts("Expired and scheduled offers are not shown.", "")["window"]}
    a = {**http("TC-A", GOOD), "title": "An expired offer is not returned"}
    b = {**http("TC-B", GOOD), "title": "A coupon that has not started yet does not show"}
    assert suite(a, b, facts=facts) == []
    assert any(f.startswith("scheduled") for f in suite(a, facts=facts))
    state = {**http("TC-C", GOOD), "title": "An expired plan shows the renew text"}
    assert any(f.startswith("expired") for f in suite(state, b, facts=facts))


def test_a_flagged_feature_is_tested_on_and_off():
    facts = {"gated": suite_rules.source_facts("It ships behind a feature flag.", "")["gated"]}
    on = http("TC-A", GOOD, precondition="The new_page flag is on for this user.")
    off = http("TC-B", GOOD.replace("/x", "/y"), precondition="The new_page flag is off for this user.",
               persona="P2")
    users = {**USERS, "P2": {**USERS["P1"], "label": "new_page off", "states": ["new_page is off"]}}
    assert [f.split(":")[0] for f in suite(on, facts=facts)] == ["flag off"]
    assert suite(on, off, users=users, facts=facts) == []
    assert suite(on, facts=facts, questions=[{"flag": "no off state", "tested_as": "x"}]) == []


def test_each_named_flag_is_tested_off():
    rfc = ("It ships behind the new_cart feature flag.\n**Flag**: behind its own `quick_pay` flag.\n"
           "The `is_multiple` flag is set once.")
    facts = {"flags": suite_rules.source_facts(rfc, "")["flags"]}
    assert facts == {"flags": ["new_cart", "quick_pay"]}
    off = http("TC-A", GOOD, precondition="The new_cart flag is off; quick_pay is on.")
    assert [f.split(":")[0] for f in suite(off, facts=facts)] == ["flag quick_pay"]
    assert suite(off, facts=facts, questions=[{"flag": "quick_pay", "tested_as": "x"}]) == []
    assert suite(off, facts=facts, questions=[{"flag": "new_cart", "tested_as": "x"}])
    assert suite(http("TC-A", GOOD), facts={"flags": ["new_cart"]}) == []


def test_every_response_field_is_named_or_excused():
    contract = ('Request body:\n```json\n{"coupon": 1}\n```\n**Response 200:**\n'
                '```json\n{"total": 1, "nested": {"faqSchema": {}}}\n```\n')
    facts = {"fields": suite_rules.source_facts("", contract)["fields"]}
    assert facts == {"fields": ["total", "nested", "faqSchema"]}
    case = http("TC-A", "1. Send GET /x\n2. Assert status == 200\n3. Assert body.total == 1")
    assert [f for f in suite(case, facts=facts) if "nested, faqSchema" in f]
    assert suite(case, facts=facts, questions=[{"field": "nested, faqSchema", "tested_as": "x"}]) == []


def test_a_text_no_source_mentions_is_absent_everywhere():
    case = http("TC-A", '1. Send GET /x\n2. Assert status == 200\n3. Assert body.a.b == 1\n'
                        '4. Assert body.w[title="Merge accounts"] == null')
    assert any("always passes" in f for f in suite(case, facts={"text": "the page lists orders"}))
    assert suite(case, facts={"text": "the merge accounts row is retired"}) == []


def test_another_record_needs_no_second_round():
    row = {"page": "p", "cohort": "test id A", "client": "mweb", "components": ["x"], "marker": "QA setup S1",
           "round": 1, "confirmed_by": "x"}
    rows = {"S1": row, "S2": {**row, "cohort": "test id B", "marker": "QA setup S2", "round": 2}}
    assert any("make it round 1" in f for f in suite_rules.page_setups([], {}, rows))
    rows["S2"]["cohort"] = "test id A"
    assert not any("make it round 1" in f for f in suite_rules.page_setups([], {}, rows))


# ---- what reading Labs V3 and profile V6 showed (2026-12-25) ------------------------------------------------------
SETUP = {"page": "p", "cohort": "test id with content", "client": "mweb", "components": ["x"], "marker": "QA setup S1",
         "ids": {"test_id": ""}, "round": 1, "confirmed_by": "x"}
ON_SETUP = ("1. Send GET /t/{{S1.test_id}}\n2. Assert status == 200\n"
            '3. Require body.w[title="QA setup S1"] is present\n'
            "4. Assert body.a.b == 1")


def test_a_setup_lists_every_component_its_cases_expect():
    steps = ON_SETUP + "\n5. Assert body.w[type=offer].data.id is present\n6. Assert body.w[type=ad] == null"
    case = http("TC-A", steps, page_setup="S1")
    facts = {"components": ["offer", "ad", "list"]}
    ui = {"component": "offer"}, {"component": "ad"}, {"component": "list"}
    found = suite(case, setups={"S1": SETUP}, facts=facts, questions=list(ui))
    assert len(found) == 1 and "expect a `offer` component" in found[0]
    listed = {**SETUP, "components": ["offer: QA offer (added by the server)"]}
    assert suite(case, setups={"S1": listed}, facts=facts, questions=list(ui)) == []
    entries = {"TC-A": be_spec.parse_case("TC-A", schema.render_text(case), strict=True)[0]}
    empty = {"S1": {**SETUP, "components": []}}
    assert suite_rules.unlisted_components([case], entries, empty, facts["components"]) == []


def test_every_edge_case_of_the_rfc_is_cited_or_excused():
    rfc = ("### 4.2 Offers\n**Edge cases & failure behaviour**\n- **Lookup fails.** No link.\n  - detail\n"
           "- Guests see none.\n\n### 4.3 Other\n- not an edge case\n")
    edges = suite_rules.source_facts(rfc, "")["edges"]
    assert edges == {"4.2.1": "Lookup fails. No link.", "4.2.2": "Guests see none."}
    case = http("TC-A", GOOD, qa_comment="REQ-1, edge 4.2.1")
    found = suite(case, facts={"edges": edges})
    assert len(found) == 1 and "4.2.2 (Guests" in found[0] and "4.2.1 (" not in found[0]
    assert suite(case, facts={"edges": edges}, questions=[{"edge": "4.2.2", "tested_as": "x"}]) == []


def test_a_screen_case_leaves_shared_things_as_they_were():
    def ui(steps, surface="web", **kw):
        return {"id": "TC-U", "execution": "ui", "surface": surface, "persona": "P1", "steps": steps,
                "expected": "Saved.", **kw}
    users = {"P1": {}, "P2": {"single_use": True}}
    save = "1. Open /me\n2. Change the Gender control\n3. Tap 'Update profile'"
    other = {"id": "TC-O", "execution": "http", "persona": "P1"}
    assert "other cases share" in suite_rules.left_changed([ui(save), other], users)[0]
    disabled = ui(save, title="Save is disabled until a change")
    assert "other cases share" in suite_rules.left_changed([disabled, other], users)[0]
    assert suite_rules.left_changed([ui(save)], users) == []        # nobody else uses P1
    assert suite_rules.left_changed([ui(save + "\n4. Cleanup: change Gender back"), other], users) == []
    assert suite_rules.left_changed([ui(save, persona="P2"), {**other, "persona": "P2"}], users) == []
    assert suite_rules.left_changed([ui(save, precondition="The PUT is mocked to fail"), other], users) == []
    gone = "1. Open the last published component\n2. Unpublish it\n3. Assert the page is empty"
    assert "leaves it gone" in suite_rules.left_changed([ui(gone, "admin")], users)[0]
    assert suite_rules.left_changed([ui(gone + "\n4. Cleanup: publish it", "admin")], users) == []


def test_a_hidden_item_needs_no_round_of_its_own():
    setups = {"S1": SETUP, "S2": {**SETUP, "round": 2}}
    case = {"id": "A", "page_setup": "S2"}

    def found(path):
        return suite_rules.spare_rounds([case], {"A": {"assert": [{"path": path, "equals": None}]}}, setups)
    assert found('w[data.header="QA old offer"]')
    assert found("w[type=banner]") == found("w.1") == []


def test_a_request_says_which_client_calls_and_reads_only_documented_answers():
    assert suite_rules._described("/m/nrch/jobs", ["/m/{}/jobs"]) and not suite_rules._described("/m/a", ["/m/{}/jobs"])
    facts = {"clients": ["mobileweb"], "routes": suite_rules.source_facts("", "### 5.1 GET /t/{id}/static\n")["routes"]}
    setups = {"S1": {**SETUP, "client": "mobileweb"}}
    e = {"path": "/t/{{S1.test_id}}/static?a=1", "assert": [{"path": "a.b", "equals": 1}]}
    case = {"id": "A", "page_setup": "S1"}
    assert "which client calls" in suite_rules.unsaid([case], {"A": e}, setups, facts)[0]
    assert suite_rules.unsaid([{**case, "title": "A call with no client header"}], {"A": e}, setups, facts) == []
    sent = {**e, "headers": {"X-CLIENT": "mobileweb"}}
    assert suite_rules.unsaid([case], {"A": sent}, setups, facts) == []
    assert "is a guess" in suite_rules.unsaid([case], {"A": {**sent, "path": "/v4/t"}}, setups, facts)[0]
    assert suite_rules.unsaid([case], {"A": {**sent, "path": "/v4/t", "assert": []}}, setups, facts) == []


def test_a_selector_uses_the_field_where_the_contract_has_it():
    contract = 'Response:\n```json\n{"w": [{"type": "a", "data": {"title": "t"}}], "faqs": [{"question": "q"}]}\n```'
    items = suite_rules.source_facts("", contract)["items"]
    assert items == {"w": ["type", "data", "data.title"], "faqs": ["question"]}
    steps = '\n4. Assert body.w[data.title="t"] is present\n5. Assert body.faqs[data.question="q"] == null'
    case = http("TC-A", GOOD + steps)
    found = suite(case, facts={"items": items})
    assert len([f for f in found if "looks for" in f]) == 1 and any("they have question" in f for f in found)


def test_absence_for_a_client_is_checked_with_the_flag_on():
    def case(cid, sid, client, check):
        steps = f'1. Send GET /t with headers {{"X-CLIENT": "{client}"}}\n2. Assert status == 200\n3. Assert {check}'
        return http(cid, steps, page_setup=sid)
    setups = {"S1": {**SETUP, "cohort": "flag ON"}, "S2": {**SETUP, "cohort": "flag OFF"}}
    web = case("TC-W", "S1", "mweb", "body.w[type=offer] is present")
    app = case("TC-A", "S2", "android", "body.w[type=offer] == null")
    app_on = case("TC-B", "S1", "android", "body.w[type=offer] == null")

    def found(*cases):
        entries = {c["id"]: be_spec.parse_case(c["id"], schema.render_text(c), strict=True)[0] for c in cases}
        return suite_rules.flag_hides_absence(list(cases), entries, setups, ["offer"])
    assert len(found(web, app)) == 1 and "TC-A" in found(web, app)[0]
    assert found(web, app, app_on) == []


def test_a_persona_check_does_not_need_a_component_a_setup_lacks():
    users = {"P1": {"check": "1. Send GET /t\n2. Require body.w[type=offer].data.id is present"}}
    setups = {"S1": {**SETUP, "components": ["offer"]}, "S2": {**SETUP, "components": ["list"]}}
    one, two = ({"id": i, "persona": "P1", "page_setup": s} for i, s in (("A", "S1"), ("B", "S2")))
    assert suite_rules.persona_checks_hold([one], setups, users, ["offer"]) == []
    assert "S2" in suite_rules.persona_checks_hold([one, two], setups, users, ["offer"])[0]
    users["P1"]["check"] = "1. Send GET /me\n2. Require body.id is present"
    assert suite_rules.persona_checks_hold([one, two], setups, users, ["offer"]) == []


def test_a_page_setup_supplies_the_id_of_its_record(tmp_path):
    case = http("TC-A", ON_SETUP, page_setup="S1")
    assert suite(case, setups={"S1": SETUP}) == []
    assert any("not declared under setups.json S1.ids" in f for f in suite(case, setups={"S1": {**SETUP, "ids": {}}}))
    supplied = personas.merge(USERS, {"S1": {"ids": {"test_id": "42"}}})
    users = personas.with_setups(supplied, {"S1": SETUP})
    assert personas.fill("/t/{{S1.test_id}}", users) == ("/t/42", [])
    assert personas.fill("/t/{{S1.test_id}}", personas.with_setups(USERS, {"S1": SETUP}))[1] == ["S1.test_id"]
    assert set(users["S1"]) == {"ids"}                                      # nobody runs as a page


def test_a_value_nothing_can_fill_in_is_refused():
    assert any("nothing can fill in" in f for f in suite(http("TC-A", GOOD.replace("/x", "/x/{{fixture.id}}"))))


def test_a_case_names_the_setup_its_text_needs():
    ui = {**http("TC-B", "1. Open /t/{{S1.test_id}}", precondition="S1 is live."), "execution": "ui", "surface": "web"}
    case = http("TC-A", ON_SETUP, page_setup="S1")
    assert any("`page_setup` is empty" in f for f in suite(case, ui, setups={"S1": SETUP}))
    assert suite(case, {**ui, "page_setup": "S1"}, setups={"S1": SETUP}) == []


def test_prepared_content_is_a_page_setup():
    out = suite(http("TC-A", GOOD, precondition="An offer row is published for this user."))
    assert any("no `page_setup` says which" in f for f in out)


@pytest.mark.parametrize("step", ["Send GET /p", "Call GET /p", "As P1, call the GET /p"])
def test_another_verb_does_not_make_one_request_manual(step):
    case = {**http("TC-A", f"1. {step}\n2. Confirm the row is absent", persona=""), "execution": "manual"}
    assert any("one request decides it" in f for f in suite(case, users={}))


def test_admin_work_is_not_manual():
    case = {**http("TC-A", "1. Open the entry in the admin screen\n2. Save", persona=""), "execution": "manual"}
    assert any("surface `admin`" in f for f in suite(case, users={}))


def test_a_write_sent_as_nobody_next_to_writes_sent_as_a_user():
    user = http("TC-A", "1. Send PUT /in/v1/t/7 with body {}\n2. Assert status == 200\n3. Assert body.a.b == 1\n"
                        "4. Cleanup: Send PUT /in/v1/t/7 with body {}")
    nobody = http("TC-B", "1. Send POST /in/v1/t without auth with body {}\n2. Assert status == 200\n"
                          "3. Assert body.a.id is present", persona="")
    assert any("writes `without auth`" in f for f in suite(user, nobody))
    assert suite(nobody, users={}) == []


# ---- what running the profile cases on mars showed (2026-12-25) ---------------------------------------------------
def test_a_user_is_checked_on_the_route_its_cases_read():
    page = http("TC-A", GOOD.replace("/x", "/page"))
    me = http("TC-B", GOOD, persona="P2")
    users = {"P1": USERS["P1"], "P2": USERS["P1"]}
    route = be_spec.parse_check(USER_CHECK)[0]["path"]
    me["steps"] = me["steps"].replace("/x", route)
    found = suite(page, me, users=users)
    assert len(found) == 1 and "personas.json P1" in found[0] and "/page" in found[0], found
    many = [{**page, "id": f"TC-A-{n}", "scenario_id": f"TS-A-{n}"} for n in range(5)]
    assert all(c["id"] in suite(*many, me, users=users)[0] for c in many)      # the fixer may change only named cases
    here = {"P1": {**USERS["P1"], "check": USER_CHECK.replace(route, "/page")}, "P2": USERS["P1"]}
    assert suite(page, me, users=here) == []
    said = {"P1": {**USERS["P1"], "check_why": "the page is the same for everyone"}, "P2": USERS["P1"]}
    assert suite(page, me, users=said) == []
    refused = http("TC-A", "1. Send GET /page\n2. Assert status == 401")          # nobody can be checked there
    assert suite(refused, me, users=users) == []


@pytest.mark.parametrize("checks, expected, needed", [
    ('body.w.0.type == "card"\n4. Assert body.w.0.data.name is present', "x", False),
    ("body.w[type=card].data.name is present", "x", False),
    ("body.w[type=card].data.name is present", "The guest QA section is there", True),
    ('body.w[h="QA Row"] == null\n4. Assert body.w.0.type == "card"', "x", True),
    ("body.w.3.data.name is present", "x", True),                                  # nobody can say what that is
    ("body.flags.on == true", "x", False)])
def test_only_a_case_about_prepared_content_requires_the_marker(checks, expected, needed):
    row = {"S1": setup("QA S1", components=["already there: card", "section: QA S1 (1 row: QA Row [unpublished])"])}
    bare = f'1. Send GET /p with headers {{"X-CLIENT": "android"}}\n2. Assert status == 200\n3. Assert {checks}'
    marked = bare + '\n9. Require body.w[h="QA S1"] is present'
    users = {"P1": {**USERS["P1"], "check_why": "x"}}
    without = suite(http("TC-A", bare, page_setup="S1", expected=expected), users=users, setups=row)
    with_it = suite(http("TC-A", marked, page_setup="S1", expected=expected), users=users, setups=row)
    good, bad, says = (with_it, without, "is live") if needed else (without, with_it, "remove that `Require`")
    assert good == [] and len(bad) == 1 and says in bad[0], (good, bad)


FLAG_USERS = {"P1": {"label": "ordinary user"}, "P2": {"label": "ordinary user, new_cart off"},
              "P3": {"label": "Guest, no login"}}


def flag_users(*told, flags=("new_cart", "quick_pay"), steps="1. Open /cart"):
    cases = [{"id": f"TC-{i}", "persona": pid, "precondition": before, "steps": steps}
             for i, (pid, before) in enumerate(told)]
    return suite_rules.flag_users(cases, FLAG_USERS, list(flags))


def test_a_flag_on_and_off_needs_two_users():
    """PROFILE-PAGE-REVAMP-DMG V2: one user ran the new page and the old one, but the flag is decided per user."""
    found = flag_users(("P1", "P1 is logged in. new_cart feature flag is on."),
                       ("P1", "`new_cart` is forced off for this session; quick_pay is on."))
    assert len(found) == 1 and "TC-0 run as it with new_cart on and TC-1 with it off" in found[0]
    assert flag_users(("P1", "new_cart flag is on."), ("P2", "new_cart flag is off."), ("P1", "Logged in.")) == []
    # Two flags, each in one state for this user.
    assert flag_users(("P1", "new_cart is on; quick_pay is off"), ("P1", "quick_pay flag off")) == []


@pytest.mark.parametrize("on, off, flags", [
    ("flag on", "flag off", []), ("feature flag is enabled", "feature flag is disabled", ["new_cart"]),
    ("flag on", "new_cart is off", ["new_cart"]),
    ("feature flag `new_cart` is on", "feature flag `new_cart` = false", []),
])
def test_the_ways_a_precondition_says_a_flag_state(on, off, flags):
    assert len(flag_users(("P1", on), ("P1", off), flags=flags)) == 1


def test_what_is_not_one_user_in_two_flag_states():
    assert flag_users(("P1", "is_default true, based on order 1"), ("P1", "is_default false, the phone is off")) == []
    assert flag_users(("P3", "new_cart is on"), ("P3", "new_cart is off")) == [], "a guest has no account to move"
    assert flag_users(("P1", "new_cart is on"), ("P1", "new_cart is off"), steps="1. Mock the flag's answer") == []


def test_the_gate_asks_for_a_flag_off_user():
    cases = [http("TC-A", GOOD, precondition="new_cart is on"), http("TC-B", GOOD, precondition="new_cart is off")]
    assert any("a flag is mostly decided per user" in f for f in suite(*cases, facts={"flags": ["new_cart"]}))
