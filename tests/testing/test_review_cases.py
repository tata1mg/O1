"""The review and fix cycle: a finding needs proof, a fix touches what it was told to, and a bad fix is undone."""

from __future__ import annotations

import json

import pytest

from harness.contracts import EngineFailure
from harness.engines import EngineResult
from harness.events import TraceSummary
from workflows.testing import (
    WORKFLOW,
    be_spec,
    compose_pipeline,
    response_paths,
    schema,
    status,
    suite_review,
    suite_rules,
)
from workflows.testing.stages import read_json, write_json
from workflows.testing.stages.review_cases import _failures as STAGE_FAILURES

STAGE = WORKFLOW.stage("review_cases")


class Agents:
    """Plays the reviewer and the fixer: one function per session label, given the run's `qa/` folder."""

    name = "fake"

    def __init__(self, **plays):
        self.plays, self.calls, self.prompts = plays, [], []

    def run(self, req):
        label = req.label.split(".", 1)[1]
        self.calls.append(label)
        self.prompts.append(req.prompt)
        qa = req.cwd / "qa"
        kind, n = label.split(".")[0][:-1], label.split(".")[0][-1]
        got = self.plays[label.replace(".", "_")](qa)
        if got is not None:
            write_json(qa / "review" / f"round{n}.{'review' if kind == 'review' else 'fixes'}.json", got)
        return EngineResult(summary=TraceSummary(cost_usd=0.5, got_result=True), duration_s=2.0, engine_desc="fake",
                            prompt_sent=req.prompt, trace_path=req.trace_path)


def finding(cases, severity="major", quote="REQ-1 slots", **kw):
    return {"severity": severity, "cases": cases, "problem": "checks the wrong thing", "fix": "check the slot",
            "evidence": [{"file": "sources/rfc.md", "quote": quote}], **kw}


def edit(qa, cid, **change):
    rows = json.loads((qa / "cases.json").read_text())
    write_json(qa / "cases.json", [{**r, **change} if r["id"] == cid else r for r in rows])


@pytest.fixture
def ctx(sourced_ctx):
    write_json(sourced_ctx.path("qa/sources.json"), {"feature": "RSE-1", "sources": []})
    src = sourced_ctx.path("qa/sources")
    src.mkdir()
    (src / "rfc.md").write_text("# RFC\nREQ-1 **slots** are shown.\n")
    return sourced_ctx


def go(ctx, **plays):
    ctx.engine = Agents(**plays)
    out = STAGE.engine(STAGE, ctx)
    assert STAGE.gate(ctx) == []
    return read_json(ctx.path("qa/review.json")), out


def by_id(ctx):
    return {c["id"]: c for c in read_json(ctx.path("qa/cases.json"))}


def closed(*ids):
    return {"findings": [], "earlier": [{"id": i, "state": "closed", "why": "ok"} for i in ids]}


def test_a_clean_review_ends_the_cycle(ctx):
    before = by_id(ctx)
    review, _ = go(ctx, review1=lambda qa: {"findings": []})
    assert ctx.engine.calls == ["review1"] and by_id(ctx) == before and review["findings"] == []


def test_a_finding_is_fixed_and_confirmed(ctx):
    a = next(iter(by_id(ctx)))

    def fix(qa):
        edit(qa, a, title="A better title")
        return [{"id": "R1-1", "action": "fixed", "note": "done"}]

    review, out = go(ctx, review1=lambda qa: {"findings": [finding([a])], "rule_suggestions": [{"rule": "r"}]},
                     fix1=fix, review2=lambda qa: closed("R1-1"))
    assert ctx.engine.calls == ["review1", "fix1", "review2"] and out.cost_usd == 1.5
    assert by_id(ctx)[a]["title"] == "A better title" and review["changed_cases"] == [a]
    assert review["tally"]["fixed"]["major"] == 1 and "R1-1" in ctx.path("qa/review/round2.earlier.json").read_text()
    assert read_json(ctx.path("qa/rule_suggestions.json")) == [{"rule": "r"}]


def test_a_fix_leaves_the_other_cases_alone(ctx):
    a, b, *_ = by_id(ctx)

    def fix(qa):
        edit(qa, a, title="Asked for")
        edit(qa, b, title="Not asked for")
        return [{"id": "R1-1", "action": "fixed"}]

    go(ctx, review1=lambda qa: {"findings": [finding([a])]}, fix1=fix, review2=lambda qa: closed("R1-1"))
    assert by_id(ctx)[a]["title"] == "Asked for" and by_id(ctx)[b]["title"] != "Not asked for"


def test_a_fix_the_gate_refuses_is_undone_and_stays_open_on_the_case(ctx):
    a, before = next(iter(by_id(ctx))), by_id(ctx)

    def fix(qa):
        edit(qa, a, title="")
        return [{"id": "R1-1", "action": "fixed"}]

    review, _ = go(ctx, review1=lambda qa: {"findings": [finding([a], "blocker")]}, fix1=fix, fix1_again=fix)
    assert ctx.engine.calls == ["review1", "fix1", "fix1.again"] and "gate refuses" in ctx.engine.prompts[2]
    row = by_id(ctx)[a]
    assert row["title"] == before[a]["title"] and "[Open review finding: blocker: checks" in row["qa_comment"]
    assert review["tally"]["open"]["blocker"] == 1 and review["changed_cases"] == []


def test_a_refusal_the_reviewer_accepts_is_closed_and_one_it_does_not_goes_another_round(ctx):
    a = next(iter(by_id(ctx)))

    def no(qa):
        return [{"id": "R1-1", "action": "rejected", "note": "the RFC says so"},
                {"id": "R1-2", "action": "rejected", "note": "no"}]

    still = {"findings": [], "earlier": [{"id": "R1-1", "state": "closed"},
                                         {"id": "R1-2", "state": "open", "why": "the quote is about another page"}]}
    review, _ = go(ctx, review1=lambda qa: {"findings": [finding([a]), finding([a])]}, fix1=no,
                   review2=lambda qa: still, fix2=lambda qa: [], review3=lambda qa: closed())
    assert [f["state"] for f in review["findings"]] == ["rejected", "open"]
    assert review["findings"][1]["still_open"].startswith("the quote is about")


def test_silence_does_not_close_a_finding(ctx):
    a = next(iter(by_id(ctx)))
    review, _ = go(ctx, review1=lambda qa: {"findings": [finding([a], "minor")]},
                   fix1=lambda qa: [{"id": "R1-1", "action": "fixed"}], review2=lambda qa: closed())
    assert review["tally"]["open"]["minor"] == 1 and ctx.engine.calls[-1] == "review2"      # no round for a minor


def test_a_quote_that_is_not_in_the_file_drops_the_finding(ctx):
    a = next(iter(by_id(ctx)))
    review, _ = go(ctx, review1=lambda qa: {"findings": [finding([a], quote="slots are hidden for everyone")]})
    assert ctx.engine.calls == ["review1"] and review["tally"]["unproven"]["major"] == 1


@pytest.mark.parametrize("evidence, ok", [
    ([{"file": "sources/rfc.md", "quote": "REQ-1 slots are  shown"}], True),       # Markdown and spaces do not matter
    ([{"file": "qa/sources/rfc.md", "quote": "REQ-1 … are shown."}], True),
    ([{"file": "sources/rfc.md", "quote": "RFC"}], False),                        # too short to prove anything
    ([{"file": "../../../etc/hosts", "quote": "localhost and more"}], False), ([], False), ("text", False),
])
def test_what_counts_as_proof(ctx, evidence, ok):
    assert suite_review.proven({"evidence": evidence}, ctx.path("qa")) is ok


def test_the_reviewer_cannot_edit_the_suite(ctx):
    before = by_id(ctx)

    def sly(qa):
        (qa / "cases.json").write_text("[]")
        return {"findings": []}

    go(ctx, review1=sly)
    assert by_id(ctx) == before


def test_an_unusable_report_is_asked_for_once_more(ctx):
    bad = {"findings": [finding(["TC-NOPE-1"])]}
    go(ctx, review1=lambda qa: bad, review1_again=lambda qa: {"findings": []})
    assert "TC-NOPE-1 is not a case" in ctx.engine.prompts[1]
    ctx.path("qa/review/done.json").unlink()
    ctx.engine = Agents(review1=lambda qa: bad, review1_again=lambda qa: None)
    with pytest.raises(EngineFailure, match="could not be used"):
        STAGE.engine(STAGE, ctx)


def test_a_resumed_run_does_not_pay_for_the_same_review_twice(ctx):
    a = next(iter(by_id(ctx)))
    first, _ = go(ctx, review1=lambda qa: {"findings": [finding([a])]}, fix1=lambda qa: [], review2=lambda qa: closed())
    ctx.path("qa/review.json").unlink()
    again, out = go(ctx)
    assert again == first and ctx.engine.calls == [] and out.cost_usd is None


def test_an_older_suite_brings_its_gate_failures_as_findings(ctx):
    a = next(iter(by_id(ctx)))
    edit(ctx.path("qa"), a, basis="")

    def fix(qa):
        edit(qa, a, basis="rfc")
        return [{"id": "C-1", "action": "fixed"}]

    review, _ = go(ctx, review1=lambda qa: {"findings": []}, fix1=fix, review2=lambda qa: closed("C-1"))
    assert (review["gate_at_start"], review["gate_at_end"]) == (1, 0) and review["findings"][0]["state"] == "fixed"


def test_a_suite_loaded_from_a_file_is_left_as_it_is(ctx):
    before, ctx.inputs["from_cases"] = by_id(ctx), "suite.json"
    review, out = go(ctx)
    assert ctx.engine.calls == [] and by_id(ctx) == before
    assert review["skipped"] and "not reviewed" in out.final_text
    assert "not reviewed" in status.milestone(ctx.run_dir, "review_cases")


def test_it_is_on_unless_turned_off():
    class F(dict):
        def get(self, name):
            return dict.__getitem__(self, name)

    from harness.flags import registry

    assert registry()["testing.review"].default is True
    assert WORKFLOW.default_pipeline[:4] == ("sources", "generate_cases", "review_cases", "render_xlsx")
    assert compose_pipeline(F({})) == WORKFLOW.default_pipeline
    assert "review_cases" not in compose_pipeline(F({"testing.review": False}))


# ---- the rules that came with it ---------------------------------------------------------------------------------
def http(cid, steps, **kw):
    return {"id": cid, "title": "t", "execution": "http", "surface": "backend", "persona": "P1", "basis": "rfc",
            "precondition": "", "test_data": "", "expected": "ok", "steps": steps, **kw}


def entries(*cases):
    out = {c["id"]: be_spec.parse_case(c["id"], schema.render_text(c), strict=True) for c in cases}
    assert all(e for e, _ in out.values()), out
    return {k: e for k, (e, _) in out.items()}


def get(client):
    return http("TC-A-1", f'1. Send GET /p with headers {{"X-CLIENT": "{client}"}}\n2. Assert status == 200\n'
                          f'3. Assert body.a.b == 1')


@pytest.mark.parametrize("rfc, contract, word", [
    ("ranked for mobileweb, android and ios", "Headers: X-CLIENT.", {"mobileweb": "mobileweb"}),
    ("", "MWeb (`X-1mgLabs-Platform: mWeb`)", {"mobileweb": "mweb"}),
    ("its android, ios and mweb targets", "X-CLIENT", {}),
    ("for mobileweb, android, ios and for mweb, android, ios", "", {}),
])
def test_the_clients_spelling_comes_from_the_sources(rfc, contract, word):
    assert suite_rules.source_facts(rfc, contract)["client_words"] == word


def test_a_client_sent_in_another_spelling_is_named():
    c = get("mweb")
    assert "'mobileweb'" in suite_rules.client_spelling([c], entries(c), {"mobileweb": "mobileweb"})[0]
    for fine in (get("mobileweb-1.2"), get("android")):
        assert suite_rules.client_spelling([fine], entries(fine), {"mobileweb": "mobileweb"}) == []


def test_a_put_that_rebuilds_the_record_needs_all_of_it():
    assert suite_rules.source_facts("On a full PUT the row is rebuilt from the payload", "")["replaces"]
    assert not suite_rules.source_facts("A PUT saves one field.", "")["replaces"]
    put = '1. Send PUT /t/1 with body {}\n2. Assert status == {}'
    one = http("TC-A-1", put.replace("{}", '{"name": "a"}', 1).replace("{}", "200"))
    two = http("TC-B-1", put.replace("{}", '{"name": "a", "b": 1}', 1).replace("{}", "200"))
    refused = http("TC-C-1", put.replace("{}", '{"name": ""}', 1).replace("{}", "400"))
    out = suite_rules.one_field_put([one, two, refused], entries(one, two, refused))
    assert len(out) == 1 and "TC-A-1" in out[0] and "TC-B-1" not in out[0]


@pytest.mark.parametrize("label, bad", [
    ("Has never logged in before", True), ("Brand-new, first-time-login account", True),
    ("A Paytm silent login for the first time", True), ("Logged in, no orders", False)])
def test_a_user_who_never_logged_in_has_no_check(label, bad):
    user = {"label": label, "states": [], "check": "1. Send GET /me\n2. Require body.id is present"}
    assert bool(suite_rules.impossible_checks({"P1": user})) is bad
    assert suite_rules.impossible_checks({"P1": {**user, "check": ""}}) == []


def test_an_error_code_needs_a_field_a_source_shows():
    table = "| Status | Code | When |\n|---|---|---|\n| 400 | BAD_NAME | too short |\n"
    c = http("TC-A-1", '1. Send GET /p\n2. Assert status == 400\n3. Assert body.code == "BAD_NAME"')
    silent, shown = (suite_rules.source_facts("", t) for t in (table, table + 'Body: `{"code": "BAD_NAME"}`'))
    assert suite_rules.guessed_error_field([c], entries(c), silent)
    assert suite_rules.guessed_error_field([c], entries(c), shown) == []


def test_a_number_from_a_test_user_is_written_without_quotes():
    text = "1. Send GET /p\n2. Assert status == 200\n3. Assert body.a.id == {}"
    e = be_spec.parse_case("A", text.format("{{P1.id}}"), strict=True)[0]
    assert e["assert"][0]["equals"] == "{{P1.id}}"
    assert be_spec.parse_case("A", text.format("812"), strict=True)[0]["assert"][0]["equals"] == 812


CONTRACT = """### 5.1 `PUT /t/{id}` (also `GET /t/{id}`)
**Response, 200.** The test object, read by the UI as `response.data.data`, gains `x`.
### 5.2 GET /page
**Response 200:**
```json
{"data": {"state": "on", "rows": [{"id": 1}]}, "is_success": true}
```
"""
BRIEF = "Seen live: `GET /v5/p` returns everything inside `data`: `body.data.widgets`, `body.data.bg`."


def read(route, *paths, status=200):
    return {"steps": "\n".join([f"1. Send GET {route}", f"2. Assert status == {status}",
                                *(f"{i}. Assert body.{p} == 1" for i, p in enumerate(paths, 3))])}


@pytest.mark.parametrize("route, path, right", [
    ("/v5/p", "widgets[type=a].data.x", "body.data."), ("/v5/p", "data.widgets", ""), ("/v5/p", "other", "body.data."),
    ("/t/{{P1.id}}", "data.data.faqs[id=1].x", "body.data."), ("/t/5001", "data.faqs", ""),
    ("/page", "state", "body.data."), ("/page", "data.state", ""), ("/page", "is_success", ""), ("/page", "nav.x", ""),
    ("/elsewhere", "widgets", ""),
])
def test_a_read_that_looks_beside_the_answer_is_named(route, path, right):
    got = response_paths.misplaced({"TC-A-1": read(route, path)}, response_paths.source_shapes(CONTRACT, BRIEF))
    assert bool(got) is bool(right) and (not right or f"at `{right}…`" in got[0])


def test_an_error_answer_has_its_own_shape():
    shapes = response_paths.source_shapes(CONTRACT, BRIEF)
    assert response_paths.misplaced({"TC-A-1": read("/v5/p", "code", status=400)}, shapes) == []


def test_a_test_users_check_and_a_ui_step_are_read_too():
    rows = {"personas.json P1": {"check": "1. Send GET /t/{{P1.id}}\n2. Require body.data.data.id == {{P1.id}}"},
            "TC-A-1": {"steps": "1. Save.\n2. Then send GET /v5/p and assert body.widgets[a=b] is present."}}
    got = response_paths.misplaced(rows, response_paths.source_shapes(CONTRACT, BRIEF))
    assert len(got) == 2 and got[0].startswith("personas.json P1") and got[1].startswith("TC-A-1")


def test_one_field_at_two_depths_is_named_when_no_source_shows_which():
    two = {"TC-A-1": read("/z", "data.faqs"), "TC-A-2": read("/z", "data.data.faqs")}
    assert "only one can be there" in response_paths.misplaced(two, [])[0]
    fine = {"TC-A-1": read("/z", "id", "patient.id", "data", "data.data")}
    assert response_paths.misplaced(fine, []) == []


@pytest.mark.parametrize("route, old, new, kept", [
    ("/z", "data.id", "data.data.id", False), ("/z", "faqs[id=\"1\"].x", "data.faqs[id=1].x", False),
    ("/z", "data.id", "id", False), ("/v5/p", "widgets[type=a]", "data.widgets[type=a]", True),
    ("/t/{{P1.id}}", "data.data.id", "data.id", True), ("/t/{{P1.id}}", "data.id", "data.data.id", False),
    ("/page", "state", "data.state", True), ("/z", "widgets[type=a]", "widgets[w=1]", True),
    ("/z", "data.a", "data.b", True),
])
def test_a_read_moves_only_where_a_source_shows_it(route, old, new, kept):
    shapes = response_paths.source_shapes(CONTRACT, BRIEF)
    row, undone = response_paths.put_back(read(route, old), read(route, new), shapes)
    assert bool(undone) is not kept
    want = new if kept else {"data.faqs[id=1].x": "faqs[id=1].x"}.get(new, old)      # the other half of a fix stays
    assert f"body.{want} " in row["steps"]


def test_a_guessed_move_is_put_back_and_left_to_a_person(ctx):
    write_json(ctx.path("qa/personas.json"), users := {
        **(read_json(ctx.path("qa/personas.json"), {}) or {}),
        "P9": {"label": "x", "states": [], "check": "1. Send GET /z\n2. Require body.data.id is present"}})
    allowed = len(STAGE_FAILURES(ctx))
    a = next(iter(by_id(ctx)))

    def fix(qa):
        moved = {**users, "P9": {**users["P9"], "check": users["P9"]["check"].replace("data.id", "data.data.id")}}
        write_json(qa / "personas.json", moved)
        edit(qa, a, title="A better title")
        return [{"id": f["id"], "action": "fixed"} for f in read_json(qa / "review/round1.todo.json")]

    wrong = finding([], "blocker", problem="P9's check reads body.data.id, not body.data.data.id")
    review, _ = go(ctx, review1=lambda qa: {"findings": [wrong, finding([a])]}, fix1=fix,
                   fix1_again=fix, review2=lambda qa: closed("R1-1", "R1-2"),
                   fix2=lambda qa: [], fix2_again=lambda qa: [], review3=lambda qa: closed())
    rows = {f["id"]: f for f in review["findings"]}
    assert read_json(ctx.path("qa/personas.json"))["P9"] == users["P9"] and by_id(ctx)[a]["title"] == "A better title"
    assert rows["R1-1"]["state"] == "open" and rows["R1-1"]["for_a_person"] and rows["R1-2"]["state"] == "fixed"
    asked = next(p for c, p in zip(ctx.engine.calls, ctx.engine.prompts, strict=True) if c == "review2")
    assert "do not report them again: R1-1" in asked and "put back" in ctx.path("qa/review.md").read_text()
    assert allowed >= len(STAGE_FAILURES(ctx))


def _suite(*rows):
    return {"cases": json.dumps(list(rows))}


def _case(cid, *steps, execution="http"):
    return {"id": cid, "execution": execution, "steps": "\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1))}


def test_a_fix_may_not_reverse_a_case_or_make_it_manual():
    asks = "Send GET /z", "Assert status == 200"
    old = _suite(_case("TC-A", *asks, "Assert body.html == null"), _case("TC-B", *asks), _case("TC-C", *asks),
                 _case("TC-D", *asks, "Assert body.x == 9"))
    new = _suite(_case("TC-A", *asks, "Assert body.data.html is present"), _case("TC-B", *asks, execution="manual"),
                 _case("TC-C", *asks, execution="manual"), _case("TC-D", *asks, "Assert body.x == 10"))
    text, back, look = suite_review.keep_the_meaning(old, new, ["TC-C and 1 more: wipes the record (TC-C, TC-B-2)"])
    rows = {c["id"]: c for c in json.loads(text)}
    assert set(back) == {"TC-A", "TC-B"} and set(look) == {"TC-C"}
    assert rows["TC-A"]["steps"].endswith("== null") and rows["TC-B"]["execution"] == "http"
    assert rows["TC-C"]["execution"] == "manual" and rows["TC-D"]["steps"].endswith("10")


def test_a_case_made_manual_is_put_back_and_shown_to_a_person(ctx):
    a = next(c for c, row in by_id(ctx).items() if row["execution"] == "http")
    was = by_id(ctx)[a]

    def fix(qa):
        by_hand = "\n8. Look up the other record in the admin tool.\n9. Check that its name is unchanged."
        edit(qa, a, execution="manual", steps=was["steps"] + by_hand)
        return [{"id": "R1-1", "action": "fixed"}]

    review, _ = go(ctx, review1=lambda qa: {"findings": [finding([a])]}, fix1=fix, fix1_again=fix,
                   review2=lambda qa: closed())
    row = next(f for f in review["findings"] if f["id"] == "R1-1")
    assert by_id(ctx)[a]["execution"] == was["execution"] and row["state"] == "open" and row["for_a_person"]
    assert "ran on its own before" in ctx.path("qa/review.md").read_text()


def test_an_id_the_contract_shows_as_a_number_is_not_compared_as_text():
    contract = '## PUT /v1/tests/{id}\n```json\n{"faqs": [{"id": 812, "code": "a"}]}\n```\n'
    numbers = response_paths.number_fields(contract)
    rows = {n: {"check": f"1. Send GET /v1/tests/{{{{P1.t}}}}\n2. Require body.data.{want}"}
            for n, want in {"P1": 'id == "{{P1.t}}"', "P2": "id == {{P1.t}}", "P3": 'code == "{{P1.t}}"'}.items()}
    out = response_paths.text_for_number(rows, numbers)
    assert len(out) == 1 and out[0].startswith("P1:") and "without quotes" in out[0]


def test_a_finding_without_proof_is_shown_and_not_fixed(ctx):
    a = next(iter(by_id(ctx)))
    _, out = go(ctx, review1=lambda qa: {"findings": [finding([a], quote="slots are hidden for everyone"),
                                                      finding([], quote="nobody wrote this sentence")]})
    page = ctx.path("qa/review.md").read_text()
    assert ctx.engine.calls == ["review1"] and "Not proven: 2" in page and "a missing case" in page
    assert "[Unproven review finding: major: checks" in by_id(ctx)[a]["qa_comment"] and "qa/review.md" in out.final_text
    assert "[" not in suite_review.note_open([by_id(ctx)[a]], [])[0]["qa_comment"]       # and taken off again


def test_a_source_file_is_found_without_its_folder(ctx):
    assert suite_review.proven({"evidence": [{"file": "rfc.md", "quote": "REQ-1 slots are shown"}]}, ctx.path("qa"))
