"""`derive_ui` — Playwright tests for the CONFIRMED web UI cases, locators cited from the front-end source.

The UI counterpart of `derive_spec`, and an engine stage where that one is Python: an http case's steps are
a grammar a parser can transcribe, a UI case's are prose ("Assert the OneVoiceButton element is visible")
that has to be resolved against the code that renders it. So Python does the parts that are not judgement
— which cases (CONFIRMED, `exec:ui`, `surface:web`, read from the store, exactly as the run will attach
them), which source trees (the RFC run's repo snapshots under `_snap/`, or `testing.ui_source_roots`) —
and a model writes one test per case. The gate (`..ui_web.validate`) holds it to: every case tested or
skipped with a reason, one test per spec titled with its case id, no hosts or credentials in a spec, every
locator citing a file and line that exist in the snapshot, and Playwright loading every spec.

No CONFIRMED web UI case -> no model call: the plan is written empty and the stage says so.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from harness.contracts import RunContext, Stage, StageResult

from ... import ui_web, web_users
from ...store import get_store
from .. import feature_of, guidance_note, only_cases, read_json, read_json_gated, run_engine_stage, write_json

SKILL_PATH = Path(__file__).resolve().parents[2] / "skills" / "qa-ui-playwright" / "SKILL.md"
CHECK_UI = f"{sys.executable} {Path(__file__).resolve().parents[2] / 'check_ui.py'}"

CASES_OUT = f"{ui_web.UI_DIR}/{ui_web.CASES}"
ROOTS_OUT = f"{ui_web.UI_DIR}/roots.json"
PLAN_OUT = f"{ui_web.UI_DIR}/{ui_web.PLAN}"
SETTINGS_OUT = f"{ui_web.UI_DIR}/{ui_web.SETTINGS}"
#: The tags a web UI case carries in the store (schema.case_tags).
WEB_TAGS = ("exec:ui", "surface:web")


def login_required(ctx: RunContext) -> bool:
    """The plan must carry the login step: the run logs in with `--ui-login`. With an accounts file each account's
    session is made before the browser starts, so only cases that name no test user still need the step."""
    asked = bool(ctx.inputs.get("ui_login") or ctx.flag("testing.ui_login", ""))
    if asked and web_users.active(ctx) is not None:
        return bool((read_json(ctx.path(SETTINGS_OUT), {}) or {}).get("login_required"))
    return asked


def source_roots(ctx: RunContext) -> list[Path]:
    """`testing.ui_source_roots` (comma-separated), else every repo snapshot of the RFC run."""
    explicit = str(ctx.flag("testing.ui_source_roots", "") or "")
    if explicit:
        return [Path(p.strip()).expanduser() for p in explicit.split(",") if p.strip()]
    inv = read_json(ctx.path("qa/sources.json"), {}) or {}
    rfc_run = inv.get("rfc_run_dir") or ctx.inputs.get("rfc_run_dir")
    snap = Path(str(rfc_run)).expanduser() / "_snap" if rfc_run else None
    return sorted(p for p in snap.iterdir() if p.is_dir()) if snap and snap.is_dir() else []


def _build_prompt(ctx: RunContext) -> str:
    cases = read_json(ctx.path(CASES_OUT), []) or []
    roots = read_json(ctx.path(ROOTS_OUT), []) or []
    only = (read_json(ctx.path(SETTINGS_OUT), {}) or {}).get("only") or []
    lines = [
        f"Write Playwright tests for the {len(cases)} CONFIRMED web UI case(s) of feature {feature_of(ctx)}.",
        "",
        f"The cases (precondition, steps, test data, expected result): {ctx.path(CASES_OUT)}",
        "",
        "The front-end source to find routes and locators in (read-only):",
        "",
        *[f"  {r}" for r in roots],
        "",
        "Write, per the skill's 'Harness output contract':",
        "",
        f"  {ctx.path(ui_web.UI_DIR) / ui_web.TESTS_DIR}/<extid>.spec.ts   one test per case",
        f"  {ctx.path(PLAN_OUT)}   every case in `tests` (with cited locators) or `skipped` (with a reason)",
        "",
    ]
    if login_required(ctx):
        lines += [
            "This run logs in with a test account (mobile number + OTP). Before the cases, write the login step:",
            "",
            f"  {ctx.path(ui_web.UI_DIR) / ui_web.TESTS_DIR}/{ui_web.LOGIN_SPEC}   one test titled "
            f"'{ui_web.LOGIN_TITLE}'",
            "",
            "Find the login route and the number / OTP / submit elements in the source, as for the cases. Read",
            f"the number from process.env.{ui_web.LOGIN_ENV[0]} and the OTP from process.env.{ui_web.LOGIN_ENV[1]}",
            "(never write either), wait until the page shows a logged-in state, then",
            "`await page.context().storageState({ path: process.env.STORAGE_STATE })`. Describe it in plan.json",
            "under `login` (route + cited locators). The cases start already logged in: they never log in.",
            "",
        ]
    lines += [
        "To check them, run this ONE command after writing (and after any fix). It is the stage's gate, and",
        "it runs `playwright test --list`, so it also tells you whether each spec compiles:",
        "",
        f"  {CHECK_UI}",
        "",
        "Do not run Playwright against any host and do not install anything: the run executes the tests later",
        "against the environment the tester names.",
        "",
        "In your final message, give the counts (tested / skipped) and the skip reasons grouped.",
    ]
    if only:
        lines[0:1] = [
            f"Add Playwright tests for {len(only)} newly CONFIRMED web UI case(s) of feature {feature_of(ctx)}: "
            f"{', '.join(only)}.",
            "",
            f"{ctx.path(PLAN_OUT)} already covers the other {len(cases) - len(only)} case(s), with their specs in",
            f"{ctx.path(ui_web.UI_DIR) / ui_web.TESTS_DIR}: keep those entries, specs and the login step exactly as",
            "they are. Add each new case to `tests` (its spec + cited locators) or to `skipped` (with a reason).",
        ]
    return "\n".join(lines) + guidance_note(ctx, "derive_ui")


#: Why derive_ui writes no test for a web case of a suite generated without an RFC (O1-8): there is no front-end
#: snapshot to cite locators from, so the case is the browser agent's.
NO_RFC_REASON = ("generated without an RFC: there is no front-end source to cite locators from, so this case runs "
                 "through the browser agent (`execute ui-agent`), or set testing.ui_source_roots to write a test")
ROUTED_TO = "ui-agent"


def _route_to_agent(stage: Stage, ctx: RunContext) -> StageResult | None:
    """A no-RFC suite with no `testing.ui_source_roots`: skip every CONFIRMED web case with a stated reason instead
    of failing on "no front-end source". None for every other run, which goes on exactly as before."""
    from rfc_agent import decisions

    from ..sources import no_rfc

    inv = read_json(ctx.path("qa/sources.json"), {}) or {}
    if not no_rfc(inv) or str(ctx.flag("testing.ui_source_roots", "") or "").strip():
        return None
    only = only_cases(ctx)
    cases = [{"extid": c.extid, "summary": c.summary, "text": c.text}
             for c in get_store(ctx).list_cases(feature_of(ctx), status="CONFIRMED", tags=WEB_TAGS)
             if not only or c.extid in only]
    ctx.path(ui_web.UI_DIR).mkdir(parents=True, exist_ok=True)
    write_json(ctx.path(CASES_OUT), cases)
    write_json(ctx.path(ROOTS_OUT), [])
    write_json(ctx.path(SETTINGS_OUT), {"login_required": False, "only": []})
    write_json(ctx.path(PLAN_OUT), {"tests": [], "routed_to": ROUTED_TO,
                                    "skipped": [{"extid": c["extid"], "reason": NO_RFC_REASON} for c in cases]})
    for c in cases:
        decisions.record(ctx, stage.name, "ui_case_not_automated", why=NO_RFC_REASON, extid=c["extid"],
                         reason=NO_RFC_REASON)
    return StageResult(final_text=f"{len(cases)} CONFIRMED web UI case(s) left to the browser agent: the suite has "
                                  f"no RFC to take locators from", engine_desc="python")


def _engine(stage: Stage, ctx: RunContext):
    from rfc_agent import decisions

    routed = _route_to_agent(stage, ctx)
    if routed is not None:
        return routed
    problem = ui_web.runner_problem()
    if problem:
        from harness.contracts import EngineFailure

        raise EngineFailure(f"derive_ui: {problem}")
    store = get_store(ctx)
    only = only_cases(ctx)
    confirmed_cases = [c for c in store.list_cases(feature_of(ctx), status="CONFIRMED", tags=WEB_TAGS)]
    selected_cases = [c for c in confirmed_cases if not only or c.extid in only]
    needs_step, waiting = bool(ctx.inputs.get("ui_login") or ctx.flag("testing.ui_login", "")), set()
    if (book := web_users.active(ctx)) is not None:
        users = web_users.assign(ctx, book, selected_cases)
        web_users.record_plan(ctx, stage.name, users)
        # No test is written for a case nobody can run yet; one already written stays for when somebody can.
        previous = read_json(ctx.path(PLAN_OUT), None)
        has = {r.get("extid") for sec in ("tests", "skipped") for r in (previous or {}).get(sec) or []} \
            if bool(ctx.flag("testing.ui_only_new", False)) and isinstance(previous, dict) else set()
        waiting = {*users.blocked, *users.left_out} - has
        selected_cases = [c for c in confirmed_cases if c.extid in has or c in selected_cases]
        needs_step = needs_step and any(g.kind == web_users.AS_BEFORE for g in users.groups)
    cases = [{"extid": c.extid, "summary": c.summary, "text": c.text} for c in selected_cases
             if c.extid not in waiting]
    roots = source_roots(ctx)
    ui = ctx.path(ui_web.UI_DIR)
    ui_web.prepare(ui)
    # Specs from an earlier derive (another case set, e.g. `testing.cases` narrowed the run) are not this
    # plan's: the gate rejects strays. Kept beside it rather than deleted, so nothing written is lost.
    selected = {ui_web.spec_name(c["extid"]) for c in cases}
    for old in (ui / ui_web.TESTS_DIR).glob("*.spec.ts"):
        if old.name not in selected:
            keep = ui / "tests.previous"
            keep.mkdir(exist_ok=True)
            old.replace(keep / old.name)
    # Incremental (`testing.ui_only_new`): keep every test already written for a still-CONFIRMED case, drop
    # the entries of cases that are no longer CONFIRMED, and ask the model only for the cases with neither a
    # test nor a skip — so newly confirmed cases do not mean re-deriving (and re-paying for) all the rest.
    new = [c["extid"] for c in cases]
    previous = read_json(ctx.path(PLAN_OUT), None)
    if bool(ctx.flag("testing.ui_only_new", False)) and isinstance(previous, dict):
        confirmed = {c["extid"] for c in cases}
        # A test written before the rule on API calls, and breaking it, can fail for a call its case never named:
        # it is written again.
        stale = {e for e in confirmed if (spec := ui / ui_web.TESTS_DIR / ui_web.spec_name(e)).is_file()
                 and ui_web.call_problems(spec.read_text(encoding="utf-8", errors="replace"))}
        for e in sorted(stale):
            decisions.record(ctx, stage.name, "ui_test_rewritten", extid=e,
                             why="its test counts or matches API calls without the shared helper")
        kept = {sec: [r for r in previous.get(sec) or [] if isinstance(r, dict) and r.get("extid") in confirmed
                      and not (sec == "tests" and r["extid"] in stale)]
                for sec in ("tests", "skipped")}
        done = {r["extid"] for sec in kept.values() for r in sec}
        new = [e for e in new if e not in done]
        write_json(ctx.path(PLAN_OUT), {**previous, **kept})
    write_json(ctx.path(CASES_OUT), cases)
    write_json(ctx.path(ROOTS_OUT), [str(r) for r in roots])
    write_json(ctx.path(SETTINGS_OUT), {"login_required": needs_step,
                                        "only": new if len(new) < len(cases) else []})
    decisions.record(ctx, stage.name, "ui_cases_selected",
                     why="the CONFIRMED exec:ui surface:web cases the run will attach, and the source the "
                         "locators must come from",
                     cases=len(cases), roots=[str(r) for r in roots])
    if not cases:
        write_json(ctx.path(PLAN_OUT), {"tests": [], "skipped": []})
        return StageResult(final_text=f"no test to write: none of the {len(waiting)} CONFIRMED web UI cases can run "
                                      f"yet, execute_web says why" if waiting else
                           "no CONFIRMED web UI case — nothing to derive", engine_desc="python")
    if not new:
        return StageResult(final_text=f"every one of the {len(cases)} CONFIRMED web UI cases already has a test "
                                      f"or a skip — nothing new to derive", engine_desc="python")
    # The Claude engine grants reads outside the run dir only through `--add-dir` on `repos_root`
    # (`Stage.add_repos_root`); the write guard keeps that tree read-only. One directory, so the snapshots'
    # common parent.
    if not roots:
        from harness.contracts import EngineFailure

        raise EngineFailure("derive_ui: no front-end source to take locators from — the RFC run has no "
                            "_snap/ snapshot; set testing.ui_source_roots to the web repo checkout.")
    ctx.inputs["repos_root"] = os.path.commonpath([str(r) for r in roots])
    result = run_engine_stage(stage, ctx, SKILL_PATH, extra_roots=tuple(roots))
    plan = read_json(ctx.path(PLAN_OUT), {}) or {}
    for row in plan.get("skipped") or []:
        if isinstance(row, dict):
            decisions.record(ctx, stage.name, "ui_case_not_automated",
                             why="left for a person to run in the Kiwi test run",
                             extid=row.get("extid"), reason=row.get("reason"))
    return result


def _gate(ctx: RunContext) -> list[str]:
    plan, bad = read_json_gated(ctx.path(PLAN_OUT), expect=dict)
    if bad:
        return bad
    cases = read_json(ctx.path(CASES_OUT), []) or []
    if plan.get("routed_to") == ROUTED_TO:  # no-RFC suite: every case skipped with a reason, nothing to load
        skipped = {r.get("extid") for r in plan.get("skipped") or [] if isinstance(r, dict) and r.get("reason")}
        missing = [c["extid"] for c in cases if c["extid"] not in skipped]
        return ([f"{e}: neither tested nor skipped with a reason" for e in missing] +
                (["plan.json routes cases to the agent but also lists tests"] if plan.get("tests") else []))
    if not cases:
        return [] if not (plan.get("tests") or plan.get("skipped")) else \
            ["plan.json lists cases but no CONFIRMED web UI case was selected"]
    roots = [Path(r) for r in read_json(ctx.path(ROOTS_OUT), []) or []]
    ui = ctx.path(ui_web.UI_DIR)
    titles, list_error = ui_web.list_titles(ui, login=isinstance(plan.get("login"), dict))
    return ui_web.validate(plan, cases, ui, titles, list_error, roots, login_required(ctx))


STAGE = Stage(
    name="derive_ui",
    requires=("qa/sources.json",),
    outputs=(CASES_OUT, ROOTS_OUT, SETTINGS_OUT, PLAN_OUT),
    build_prompt=_build_prompt,
    gate=_gate,
    engine=_engine,
    retry_on_gate_failure=1,
    revise_on_retry=True,
    allow_commands=(CHECK_UI,),
    add_repos_root=True,
)
