"""O1-8 — a suite from a PRD, a Jira ticket or a brief, with the RFC optional.

What must hold: each single requirement source is enough; `--prd P --rfc P` is EXACTLY what it was (its inventory,
its prompt — pinned by golden files captured before the change — and its tags); a suite without an RFC is told to
mark its assumptions, carries `source:` / `jira:` tags, passes preflight, and leaves its web cases to the browser
agent. The Jira fetch is Scope's, faked here: no network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.contracts import PipelineConfigError
from rfc_agent.scope import atlassian as at
from workflows.testing import jira as jira_mod
from workflows.testing import preflight, resolve_inputs, schema, ui_agent
from workflows.testing.stages import derive_ui, sources, store_cases, write_json
from workflows.testing.stages import generate_cases as gen
from workflows.testing.store.json_store import JsonCaseStore
from workflows.testing.store.kiwi import MANAGED_TAG_PREFIXES, _tag_diff

GOLDEN = Path(__file__).parent / "fixtures" / "prompts"
TICKET = '{"data": {"key": "CWB-1831", "fields": {"summary": "Cancel a care plan", "description": "…"}}}'


class FakeSession:
    """Plays Scope's connector session: `getJiraIssue` per key, the reply verbatim (or an error for `bad`)."""

    def __init__(self, bad=(), missing=()):
        self.bad, self.missing, self.asked = set(bad), set(missing), []

    def fetch(self, pages=(), page_descendants=(), jira=()):
        self.asked.append(list(jira))
        calls = [at.ToolCall(name="getJiraIssue", input={"cloudId": "x", "issueIdOrKey": k},
                             text=("not found" if k in self.bad else TICKET.replace("CWB-1831", k)),
                             is_error=k in self.bad)
                 for k in jira if k not in self.missing]
        return at.TurnResult(calls=calls)


@pytest.fixture
def fake_jira(monkeypatch):
    session = FakeSession()
    real = jira_mod.fetch

    def fetch(run_dir, wanted, cfg, *, connect=None):
        return real(run_dir, wanted, cfg, connect=lambda stack, rd, c: session)

    monkeypatch.setattr(jira_mod, "fetch", fetch)
    return session


def run_sources(ctx) -> tuple[dict, list[str]]:
    sources.STAGE.engine(sources.STAGE, ctx)
    return json.loads(ctx.path("qa/sources.json").read_text()), sources.STAGE.gate(ctx)


def write(tmp_path, name, text) -> str:
    p = tmp_path / "src" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return str(p)


# ---- the sources gate --------------------------------------------------------------------------------------------


def test_a_prd_alone_is_enough(ctx, tmp_path):
    ctx.inputs["prd"] = write(tmp_path, "prd.md", "# PRD\nREQ-1\n")
    inv, failures = run_sources(ctx)
    assert failures == [] and inv["grounding"] == sources.NO_RFC


def test_a_jira_ticket_alone_is_enough_and_is_fetched_byte_exact(ctx, fake_jira):
    ctx.inputs["jira"] = "cwb-1831"
    inv, failures = run_sources(ctx)
    assert failures == []
    row = next(r for r in inv["sources"] if r["key"] == "jira")
    assert (row["label"], row["status"], row["jira_key"]) == ("Jira CWB-1831", "present", "CWB-1831")
    text = Path(row["local"]).read_text()
    assert text.startswith("---\nsource_url: jira CWB-1831\n") and text.endswith(TICKET)   # Scope's own file shape
    assert Path(row["local"]) == ctx.path("qa/sources/jira-CWB-1831.md")


def test_a_brief_alone_is_enough_and_is_kept_verbatim(ctx):
    ctx.inputs["brief"] = "careplan cancel journey: the user cancels from the plan page"
    inv, failures = run_sources(ctx)
    assert failures == []
    row = next(r for r in inv["sources"] if r["key"] == "brief")
    assert "careplan cancel journey: the user cancels from the plan page" in Path(row["local"]).read_text()


def test_nothing_to_test_from_is_refused(ctx):
    _, failures = run_sources(ctx)
    assert len(failures) == 1 and "--prd, --jira KEY or --brief TEXT" in failures[0]


def test_a_named_source_that_is_not_there_still_stops_the_run(ctx, tmp_path):
    ctx.inputs.update({"prd": str(tmp_path / "typo.md"), "brief": "the cart"})
    _, failures = run_sources(ctx)
    assert any(f.startswith("PRD is missing") and "typo.md" in f for f in failures)


def test_several_tickets_are_fetched_once_and_a_resume_fetches_none(ctx, fake_jira):
    ctx.inputs["jira"] = "CWB-1, cwb-2,CWB-1"
    run_sources(ctx)
    assert fake_jira.asked == [["CWB-1", "CWB-2"]]
    run_sources(ctx)
    assert fake_jira.asked == [["CWB-1", "CWB-2"]]                  # already in inputs/: nothing spent


def test_a_ticket_that_cannot_be_read_stops_before_generation(ctx, monkeypatch):
    real = jira_mod.fetch
    monkeypatch.setattr(jira_mod, "fetch", lambda rd, w, cfg, connect=None: real(
        rd, w, cfg, connect=lambda s, r, c: FakeSession(bad={"CWB-9"})))
    ctx.inputs["jira"] = "CWB-9"
    with pytest.raises(PipelineConfigError, match="Jira CWB-9 could not be read"):
        sources.STAGE.engine(sources.STAGE, ctx)


def test_a_bad_key_and_no_site_are_said_plainly(ctx, tmp_path):
    with pytest.raises(ValueError, match="not a Jira key"):
        jira_mod.keys("CWB_1831")
    with pytest.raises(at.AtlassianError, match="ATLASSIAN.SITE"):
        jira_mod.fetch(tmp_path, ["CWB-1"], None)                   # the real connect, stopped before any session


# ---- PRD + RFC: exactly as before --------------------------------------------------------------------------------


def _prd_rfc_ctx(ctx_factory, tmp_path, *, contract=False, plan=False, per_scenario=True):
    src = tmp_path / "src"
    src.mkdir(parents=True)
    (src / "prd.md").write_text("# PRD\nREQ-1\n")
    (src / "rfc.md").write_text("# RFC\n## Open questions\nQ1\n")
    inputs = {"feature": "RSE-1", "prd": str(src / "prd.md"), "rfc": str(src / "rfc.md")}
    if contract:
        (src / "contract.md").write_text("GET /x\n")
        inputs["contract"] = str(src / "contract.md")
    if plan:
        (src / "plan.md").write_text("verify: x\n")
        inputs["plan"] = str(src / "plan.md")
    return ctx_factory(tmp_path / "run", inputs=inputs, flags={"testing.require_case_per_scenario": per_scenario}), src


@pytest.mark.parametrize("name, kw", [("rfc_bare", {}),
                                      ("rfc_contract_plan", {"contract": True, "plan": True, "per_scenario": False})])
def test_the_prd_rfc_prompt_is_byte_identical_to_before(ctx_factory, tmp_path, name, kw):
    """Golden files of the RFC-run prompt. Last changed on purpose 2026-12-24 (open questions, admin surface,
    route confirmation, the personas/setups/open_questions files); any other difference is an accident."""
    ctx, src = _prd_rfc_ctx(ctx_factory, tmp_path, **kw)
    inv, failures = run_sources(ctx)
    assert failures == []
    got = (gen._build_prompt(ctx).replace(str(ctx.run_dir), "<RUN>").replace(str(src), "<SRC>")
           .replace(gen.CHECK_SUITE, "<CHECK_SUITE>"))
    assert got == (GOLDEN / f"generate_cases.{name}.txt").read_text()


def test_the_prd_rfc_inventory_and_tags_are_unchanged(ctx_factory, tmp_path, clean_cases):
    ctx, _ = _prd_rfc_ctx(ctx_factory, tmp_path)
    inv, _ = run_sources(ctx)
    assert set(inv) == {"feature", "rfc_run_dir", "sources"}                 # no `grounding`, no new rows
    assert [r["label"] for r in inv["sources"]] == ["PRD", "RFC", "API Contract", "Implementation Plan", "Figma",
                                                    "Test Data"]
    assert sources.suite_tags(inv) == ()
    write_json(ctx.path("qa/cases.json"), clean_cases)
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    stored = json.loads(JsonCaseStore(ctx.run_dir / "store")._cases_path("RSE-1").read_text())
    for c in clean_cases:
        assert stored[c["id"]]["tags"] == schema.case_tags(c, "RSE-1")


# ---- the prompt variant ------------------------------------------------------------------------------------------


def test_without_an_rfc_the_prompt_asks_for_assumptions_and_drops_the_rfc_paragraphs(ctx, tmp_path, fake_jira):
    ctx.inputs.update({"prd": write(tmp_path, "prd.md", "# PRD\n"), "jira": "CWB-1831", "brief": "cancel flow"})
    run_sources(ctx)
    prompt = gen._build_prompt(ctx)
    assert "There is NO RFC in this run" in prompt and "`ASSUMED:`" in prompt
    assert "Never invent a route, URL, deep link or field name." in prompt
    assert "The RFC is the grounded technical design" not in prompt and '"Open questions"' not in prompt
    assert "tag every backend\ncase `manual`" in prompt
    for label in ("PRD:", "Jira CWB-1831:", "Brief:"):
        assert label in prompt
    # the output contract is the same as an RFC run's: same two files, same gate command
    assert str(ctx.path("qa/cases.json")) in prompt and gen.CHECK_SUITE in prompt


# ---- tags --------------------------------------------------------------------------------------------------------


def test_suite_tags_name_the_sources_and_the_tickets():
    def inv(*keys, rfc=False):
        rows = [{"key": k, "status": "present", **({"jira_key": "CWB-1"} if k == "jira" else {})} for k in keys]
        if rfc:
            rows.append({"key": "rfc", "status": "present"})
        return {"sources": rows, **({} if rfc else {"grounding": sources.NO_RFC})}

    assert sources.suite_tags(inv("prd")) == ("source:prd",)
    assert sources.suite_tags(inv("jira", "brief")) == ("source:jira", "source:brief", "jira:CWB-1")
    assert sources.suite_tags(inv("prd", rfc=True)) == ()                          # plain PRD+RFC: unchanged
    assert sources.suite_tags(inv("prd", "jira", rfc=True)) == ("source:prd", "source:rfc", "source:jira",
                                                                "jira:CWB-1")
    assert sources.suite_tags({"sources": []}) == ()                               # a hand-made inventory


def test_a_text_suite_is_stored_with_its_tags_and_an_rfc_regeneration_removes_them(ctx, tmp_path, clean_cases,
                                                                                  fake_jira):
    ctx.inputs.update({"jira": "CWB-1831"})
    run_sources(ctx)
    write_json(ctx.path("qa/cases.json"), clean_cases)
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    path = JsonCaseStore(ctx.run_dir / "store")._cases_path("RSE-1")
    row = json.loads(path.read_text())[clean_cases[0]["id"]]
    assert {"source:jira", "jira:CWB-1831"} <= set(row["tags"]) and row["status"] == "PROPOSED"
    store_cases.STAGE.engine(store_cases.STAGE, ctx)                                  # same suite again
    assert json.loads(ctx.path("qa/store.json").read_text())["unchanged"] == len(clean_cases)

    store = JsonCaseStore(ctx.run_dir / "store")                                      # later, from an RFC run
    summary = store.upsert_cases("RSE-1", clean_cases)
    assert summary["updated"] == len(clean_cases)
    assert not any(t.startswith(schema.SUITE_TAG_PREFIXES)
                   for t in json.loads(path.read_text())[clean_cases[0]["id"]]["tags"])


def test_kiwi_manages_the_suite_tags_like_exec():
    assert set(schema.SUITE_TAG_PREFIXES) <= set(MANAGED_TAG_PREFIXES)

    class Rpc:
        class Tag:
            @staticmethod
            def filter(q):
                return [{"name": n} for n in ("extid:TC-A-B-FUNC-01", "source:brief", "jira:OLD-1", "team:labs")]

    stale, missing = _tag_diff(Rpc, 1, ["extid:TC-A-B-FUNC-01", "source:jira", "jira:CWB-1"])
    assert stale == ["source:brief", "jira:OLD-1"] and missing == ["source:jira", "jira:CWB-1"]  # team: is a person's


# ---- preflight -----------------------------------------------------------------------------------------------------


def by_id(rows):
    return {r["id"]: r for r in rows}


def test_preflight_passes_without_an_rfc_when_something_says_what_to_test(tmp_path):
    prd = write(tmp_path, "prd.md", "# PRD\n")
    checks = by_id(preflight.check_sources("F-1", None, {"prd": prd}))
    assert checks["prd"]["level"] == "ok" and checks["rfc"]["level"] == "warn" and "kind" not in checks["rfc"]
    checks = by_id(preflight.check_sources("F-1", None, {"jira": "CWB-1831"}))
    assert checks["jira"]["level"] == "ok" and checks["prd"]["level"] == checks["rfc"]["level"] == "warn"
    assert not any(c["level"] == "fail" for c in checks.values())


def test_preflight_still_fails_with_nothing_or_with_a_mistyped_path(tmp_path):
    checks = by_id(preflight.check_sources("F-1", None, {}))
    assert checks["prd"]["level"] == checks["rfc"]["level"] == "fail"
    checks = by_id(preflight.check_sources("F-1", None, {"brief": "x", "rfc": str(tmp_path / "typo.md")}))
    assert checks["rfc"]["level"] == "fail"


# ---- web cases go to the browser agent -----------------------------------------------------------------------------


def test_a_no_rfc_suites_web_cases_are_skipped_by_derive_ui_and_taken_by_ui_agent(ctx, tmp_path, clean_cases,
                                                                                 approve, monkeypatch):
    ctx.inputs["brief"] = "the cart page"
    run_sources(ctx)
    cases = [dict(c) for c in clean_cases[:3]]
    for c, surface in zip(cases, ("web", "web", "android"), strict=True):
        c.update(execution="ui", surface=surface)
    write_json(ctx.path("qa/cases.json"), cases)
    store_cases.STAGE.engine(store_cases.STAGE, ctx)
    approve(ctx.run_dir / "store")
    monkeypatch.setattr(derive_ui.ui_web, "runner_problem", lambda: pytest.fail("no Playwright is needed"))

    result = derive_ui.STAGE.engine(derive_ui.STAGE, ctx)
    plan = json.loads(ctx.path(derive_ui.PLAN_OUT).read_text())
    web = [c["id"] for c in cases[:2]]
    assert plan["tests"] == [] and plan["routed_to"] == "ui-agent"
    assert sorted(r["extid"] for r in plan["skipped"]) == sorted(web)
    assert all("execute ui-agent" in r["reason"] for r in plan["skipped"])
    assert result.engine_desc == "python" and derive_ui.STAGE.gate(ctx) == []
    from workflows.testing.store import get_store

    assert sorted(c.extid for c in ui_agent.select_cases(get_store(ctx), "RSE-1")) == sorted(web)


def test_with_source_roots_or_an_rfc_derive_ui_is_unchanged(ctx, ctx_factory, tmp_path):
    ctx.inputs["brief"] = "the cart page"
    run_sources(ctx)
    ctx.flags._v["testing.ui_source_roots"] = str(tmp_path)
    assert derive_ui._route_to_agent(derive_ui.STAGE, ctx) is None
    rfc_ctx, _ = _prd_rfc_ctx(ctx_factory, tmp_path / "other")
    run_sources(rfc_ctx)
    assert derive_ui._route_to_agent(derive_ui.STAGE, rfc_ctx) is None


# ---- the command line --------------------------------------------------------------------------------------------


def test_harness_run_testing_takes_jira_and_brief():
    from harness.cli import build_parser

    args = build_parser().parse_args(["run", "testing", "--feature", "F", "--jira", "CWB-1,CWB-2",
                                      "--brief", "cancel journey"])
    inputs = resolve_inputs(args)
    assert inputs["jira"] == "CWB-1,CWB-2" and inputs["brief"] == "cancel journey"
    assert inputs["prd"] is None and inputs["rfc"] is None


# ---- prerequisites and status on a no-RFC suite ---------------------------------------------------------------------


def test_a_no_rfc_suite_skips_prerequisites_without_a_model_call(ctx, clean_cases):
    from workflows.testing.stages import prerequisites as prereq

    ctx.inputs["brief"] = "the cart page"
    run_sources(ctx)
    write_json(ctx.path("qa/cases.json"), clean_cases)
    ctx.engine = None                                      # any model call would fail on this
    result = prereq.STAGE.engine(prereq.STAGE, ctx)
    assert result.engine_desc == "python" and "without an RFC" in result.final_text
    assert prereq.STAGE.gate(ctx) == []
    assert json.loads(ctx.path(prereq.DOC_OUT).read_text()) == {"skipped": prereq.NO_RFC_REASON}
    assert "without an RFC" in ctx.path(prereq.MD_OUT).read_text()


def test_an_rfc_suite_still_runs_prerequisites_through_the_model(ctx_factory, tmp_path, clean_cases, monkeypatch):
    from workflows.testing.stages import prerequisites as prereq

    ctx, _ = _prd_rfc_ctx(ctx_factory, tmp_path)
    run_sources(ctx)
    write_json(ctx.path("qa/cases.json"), clean_cases)
    called = []
    monkeypatch.setattr(prereq, "run_engine_stage", lambda stage, c, skill: called.append(stage.name))
    prereq.STAGE.engine(prereq.STAGE, ctx)
    assert called == ["prerequisites"]


def test_status_says_where_the_suite_came_from_and_how_many_cases_rest_on_a_guess(ctx, clean_cases, fake_jira):
    from workflows.testing import status

    ctx.inputs.update({"jira": "CWB-1831", "brief": "cancel flow"})
    run_sources(ctx)
    cases = [dict(c) for c in clean_cases]
    cases[0]["qa_comment"] = "ASSUMED: the button is called Cancel plan"
    write_json(ctx.path("qa/cases.json"), cases)
    out = status.report(ctx.run_dir)
    assert out["source"] == {"origin": "", "grounding": "no-rfc", "sources": ["jira", "brief"],
                             "jira": ["CWB-1831"]}
    assert out["cases"]["assumed"] == 1
