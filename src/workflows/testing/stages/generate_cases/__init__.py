"""`generate_cases` — the generator persona, headless, gated.

D14: the interactive skill becomes a stage. The prompt below is `run_chain.sh:131-178` re-expressed: same
source list, same contract-verbatim rule, same plan `verify:` treatment, same open-questions rule, same
execution/surface tagging paragraph — asking for JSON instead of an xlsx (D8), and with the storage call
removed because `store_cases` owns that now.

The gate is what test_agent never had. It runs the schema validators, then re-parses every `exec:http`
case's steps through `be_spec.parse_case` — the SAME parser the deriver will use later. WHY that matters:
in test_agent the http step grammar was written in the SKILL, restated in the shell prompt, and encoded a
third time as regexes in be_spec.py, and the three only agreed by luck. A case that does not parse now
fails generation instead of silently dropping out of the executable set weeks later.
"""

from __future__ import annotations

import sys
from pathlib import Path

from harness.contracts import RunContext, Stage, StageResult, guidance_path

from ... import be_spec, schema, suite_rules
from ..._io import parse_json
from .. import feature_of, guidance_note, read_json, read_json_gated, run_engine_stage, write_json

SKILL_PATH = Path(__file__).resolve().parents[2] / "skills" / "qa-test-case-generator" / "SKILL.md"
#: The gate, runnable by the model: `python check_suite.py` from the run dir prints exactly what this stage's
#: gate will say. Allowlisted for this stage only (Stage.allow_commands).
CHECK_SUITE = f"{sys.executable} {Path(__file__).resolve().parents[2] / 'check_suite.py'}"


#: The no-RFC variant's grounding paragraph (O1-8): what to do when nothing describes the implementation.
NO_RFC_RULES = [
    "There is NO RFC in this run: the sources above (a PRD, Jira tickets and/or a brief) say what the feature",
    "should do, and nothing here describes how it is built. Generate from what they state, and no further:",
    "",
    "- Mark every assumption. Anything a case needs that the sources do not state (a screen name, a",
    "  message, a rule, a value) goes in that case's qa_comment, starting `ASSUMED:` and saying what was",
    "  assumed. Step text may name what a source names, and nothing more specific.",
    "- Never invent a route, URL, deep link or field name.",
    "- Size the suite to the sources. Do not pad to reach a count: a one-line brief gives a small suite.",
    "  The Negative + Edge Case per module rule still holds.",
    "- `requirement` on each case is the Jira key it comes from, `PRD`, or `brief`.",
    "- When a Jira ticket and the brief or the PRD disagree, the ticket wins; note the conflict in qa_comment.",
    "",
]


def _build_prompt(ctx: RunContext) -> str:
    from ..sources import no_rfc

    feature = feature_of(ctx)
    inv = read_json(ctx.path("qa/sources.json"), {}) or {}
    # An RFC run's prompt is EXACTLY what it always was (pinned by a golden test); only a run without an RFC gets
    # the variant, and only in the paragraphs that talk about the RFC.
    grounded = not no_rfc(inv)
    rows = {r["label"]: r for r in inv.get("sources", [])}
    present = [r for r in inv.get("sources", []) if r["status"] == "present"]
    missing = [r for r in inv.get("sources", []) if r["status"] != "present"]

    lines = [
        f"Produce an execution-ready QA suite for feature {feature}.",
        "",
        "Sources (read each file before generating):",
        "",
    ]
    lines += [f"{r['label']}: {r.get('local') or r['path']}" for r in present]
    if missing:
        lines += [
            "",
            "Not available (report each in your Step 0 inventory with this status, and do not pretend "
            "otherwise):",
        ]
        lines += [f"{r['label']}: {r['status']}{' — ' + r['note'] if r['note'] else ''}" for r in missing]
    if grounded:
        lines += [
            "",
            "The RFC is the grounded technical design produced from that PRD — use it for the implementation",
            "detail the PRD leaves out, and the PRD for intended behaviour.",
            "",
        ]
    else:
        lines += ["", *NO_RFC_RULES]
    if rows.get("API Contract", {}).get("status") == "present":
        lines += [
            "The API Contract is the authority on every route, request shape, response field, nullability",
            "rule and error/empty state. Copy routes and parameter names from it VERBATIM — never",
            "paraphrase a route, never reconstruct one from RFC prose or a code citation, and never invent",
            "query parameters. A case whose route is wrong is worse than a missing case: it runs, it goes",
            "green against the wrong endpoint, and nobody notices. If the contract does not cover an",
            "endpoint a case needs but the RFC names one, write the case with the RFC's route and set",
            "`needs`: \"route-confirmation\" — it is not run until a person confirms the route. When no source",
            "names a route, tag the case `manual` and say so in its qa_comment.",
            "",
        ]
    elif not grounded:
        lines += [
            "There is NO API contract in this run, so no backend case can name a route: tag every backend",
            "case `manual` and say why in its qa_comment.",
            "",
        ]
    else:
        lines += [
            "There is NO API contract in this run. Do not reconstruct routes from RFC prose or code",
            "citations: tag any case that would need a route you cannot copy verbatim as `manual` and say",
            "why in its qa_comment. Measured on TASK-29354-V2 without a contract: 1 of 3 generated BE",
            "cases named a route that actually works.",
            "",
        ]
    if rows.get("Implementation Plan", {}).get("status") == "present":
        lines += [
            "The Implementation Plan's CHANGE blocks carry a `verify:` line each — that is the author's own",
            "statement of how the change should be proven. Treat those as required coverage, not",
            "suggestions.",
            "",
        ]
    if grounded:
        lines += [
            'Treat anything listed in the RFC under "Open questions" as an explicit coverage gap: do NOT',
            "invent expected behaviour for it, and do NOT write a case that records what happens. Test the",
            "part a source gives an answer for, and list the rest in qa/open_questions.json. Where the PRD and",
            "the RFC disagree, the case follows the RFC, has `basis`: \"rfc\" and names the difference in its",
            "qa_comment; list that difference too.",
            "",
        ]
    lines += [
        "Every case MUST carry both `execution` (http|ui|manual) and `surface` (backend|android|ios|web|admin),",
        'per the skill\'s "Execution & Surface tagging" section. These become the store tags',
        "`exec:<execution>` and `surface:<surface>`, and the BE executor runs ONLY `exec:http` cases — an",
        "untagged case never runs and nobody notices. Tag `http` only where one request against the",
        "deployed service, asserting on that single response, is enough to verify the case.",
        "",
        "Write exactly these files, per the skill's 'Harness output contract' section:",
        "",
        f"  {ctx.path('qa/personas.json')}  (the test users the cases name)",
        f"  {ctx.path('qa/setups.json')}  (the configured page states the cases need; {{}} when none)",
        f"  {ctx.path('qa/open_questions.json')}  (a list; [] when none)",
        f"  {ctx.path('qa/parts')}/<MODULE>.json  (one per module: {{\"scenarios\": [...], \"cases\": [...]}})",
        "",
        "Work ONE MODULE AT A TIME, one part file per message: work out a module's scenarios and cases, write its",
        "file, then start on the next module. Do not plan every case up front and do not put two modules in one",
        "message: a message that runs over the output limit is cut off and everything in it is lost. Split a module",
        "of more than about 20 cases into two files (`<MODULE>.1.json`, `<MODULE>.2.json`). Python joins the parts",
        "into the two files below. When you are fixing a previous attempt, edit those two:",
        "",
        f"  {ctx.path('qa/cases.json')}",
        f"  {ctx.path('qa/scenarios.json')}",
        "",
        "Do not build a workbook and do not write anywhere else — the run dir is the single audit trail",
        "for this feature. A deterministic gate reads the files the moment you finish; every rule in that",
        "contract is checked mechanically, including that each `execution: http` case's steps parse under",
        "the http step grammar.",
        "",
        "To check your files, run this ONE command from the run dir after writing them (and again after",
        "any fix). It is the gate itself: ids and their patterns, scenario<->case links, duplicates,",
        "Negative + Edge coverage per module, required fields, http step grammar, and the skill's 'Cases that",
        "run unattended' rules. It also lists the",
        "requirement refs the cases cite and the counts by execution and module:",
        "",
        f"  {CHECK_SUITE}" + ("" if ctx.flag("testing.require_case_per_scenario", True)
                              else " --allow-unrealised"),
        "",
        "Do not hand-roll jq/grep checks for any of that: they repeat the gate, each costs a full turn,",
        "and compound shell forms are denied in this sandbox.",
        "",
        "In your final message, report the Step 0 resource inventory table, the scenario/case counts by",
        "module, and how many cases you tagged `execution: http`.",
    ]
    return "\n".join(lines) + guidance_note(ctx, "generate_cases")


def _engine(stage: Stage, ctx: RunContext):
    """`--from-cases` short-circuits the model; everything else still gates the suite.

    test_agent had no such path: a failure anywhere after generation meant regenerating the whole suite
    from scratch, with new model output and possibly drifted ids (survey §10.4). An existing suite —
    hand-edited, or carried over from a previous run — is loaded and then held to exactly the same gate.
    """
    import time

    from ... import load_from_cases

    src = ctx.inputs.get("from_cases")
    if src:
        t0 = time.monotonic()
        cases, scenarios = load_from_cases(src)
        write_json(ctx.path("qa/cases.json"), cases)
        write_json(ctx.path("qa/scenarios.json"), scenarios)
        return StageResult(
            final_text=f"loaded {len(cases)} cases and {len(scenarios)} scenarios from {src}",
            duration_s=time.monotonic() - t0, engine_desc="python:from_cases")
    if not guidance_path(ctx.run_dir, stage.name).exists():  # a fresh attempt, not a revision
        for stale in (*part_files(ctx.run_dir), ctx.path("qa/cases.json"), ctx.path("qa/scenarios.json")):
            stale.unlink(missing_ok=True)
    result = run_engine_stage(stage, ctx, SKILL_PATH)
    _join_parts(ctx)
    return result


def part_files(run_dir: Path) -> list[Path]:
    """`qa/parts/<MODULE>.json`, in name order: the suite while the generator is still writing it.

    One message cannot hold a whole suite: 108 cases' scenarios took 60,943 of a message's 64,000 output tokens
    (2026-12-18), and the next suite was cut off mid-file and lost its 40 minutes (2026-12-24)."""
    return sorted((Path(run_dir) / "qa" / "parts").glob("*.json"))


def load_suite(run_dir: Path) -> tuple[list, list, list[str]]:
    """The suite on disk -> (cases, scenarios, failures). Part files are laid over `cases.json`/`scenarios.json`,
    each replacing its own modules, so a revision can rewrite one module without repeating the others."""
    parts = part_files(run_dir)
    suite: dict[str, list] = {"cases": [], "scenarios": []}
    for name in suite:
        path = Path(run_dir) / "qa" / f"{name}.json"
        if parts and not path.is_file():
            continue
        value, bad = read_json_gated(path, expect=list)
        if bad:
            return [], [], bad
        suite[name] = value
    written: dict[str, list] = {"cases": [], "scenarios": []}
    for path in parts:
        part, why = parse_json(path)
        if why or not isinstance(part, dict) or not all(isinstance(part.get(k), list) for k in suite):
            return [], [], [f"qa/parts/{path.name}: {why or 'expected an object with `scenarios` and `cases` lists'}"]
        for name in written:
            written[name] += part[name]
    modules = {r.get("module") for rows in written.values() for r in rows if isinstance(r, dict)}
    for name in suite:
        suite[name] = [r for r in suite[name] if not isinstance(r, dict) or r.get("module") not in modules]
        suite[name] += written[name]
    return suite["cases"], suite["scenarios"], []


def _join_parts(ctx: RunContext) -> None:
    """Write the joined suite and drop the parts. Parts that do not read stay: the gate names the broken one."""
    parts = part_files(ctx.run_dir)
    if not parts:
        return
    cases, scenarios, bad = load_suite(ctx.run_dir)
    if bad:
        return
    write_json(ctx.path("qa/cases.json"), cases)
    write_json(ctx.path("qa/scenarios.json"), scenarios)
    for p in parts:
        p.unlink()


def _gate(ctx: RunContext) -> list[str]:
    cases, scenarios, bad = load_suite(ctx.run_dir)
    if bad:
        return bad
    side, bad = side_files(ctx.run_dir)
    if bad:
        return bad
    # A suite loaded with --from-cases was written before these rules, or by hand: it is held to its shape only.
    return suite_failures(cases, scenarios, rules=not ctx.inputs.get("from_cases"), **side,
                          require_case_per_scenario=bool(ctx.flag("testing.require_case_per_scenario", True)))


def side_files(run_dir: Path) -> tuple[dict, list[str]]:
    """The suite's companions, and what its sources oblige it to cover -> ({"users": …, "setups": …, "questions": …,
    "facts": …}, failures)."""
    out, bad = {}, []
    for key, name in (("users", "personas"), ("setups", "setups"), ("questions", "open_questions")):
        path = Path(run_dir) / "qa" / f"{name}.json"
        if path.is_file():
            out[key], why = parse_json(path)
            if why:
                bad.append(f"qa/{name}.json: {why}")
    texts = [p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
             for p in (Path(run_dir) / "qa" / "sources" / f"{n}.md" for n in ("rfc", "contract", "brief"))]
    out["facts"] = suite_rules.source_facts(*texts)
    sources = sorted((Path(run_dir) / "qa" / "sources").glob("*.md"))
    out["facts"]["text"] = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sources).lower()
    return out, bad


def suite_failures(cases: list, scenarios: list, *, require_case_per_scenario: bool = True, rules: bool = True,
                   users: dict | None = None, setups: dict | None = None, questions: list | None = None,
                   facts: dict | None = None) -> list[str]:
    """The gate's checks on an already-parsed suite — shared with `check_suite.py`, so the model's check
    and the gate cannot disagree."""
    failures = schema.validate_suite(cases, scenarios, require_case_per_scenario=require_case_per_scenario)
    # The http grammar check: the same parser the deriver runs, so "executable" is decided once.
    entries: dict[str, dict] = {}
    for c in schema.http_cases(cases):
        entry, why = be_spec.parse_case(str(c.get("id") or "<no id>"), schema.render_text(c), strict=rules)
        if entry is None:
            failures.append(f"{c.get('id')}: tagged execution=http but its steps do not parse — {why}. "
                            f"Either restate the steps in the required Send/Assert forms or retag the "
                            f"case ui/manual.")
            continue
        entries[str(c.get("id"))] = entry
        if "expect_status" not in entry:
            failures.append(f"{c.get('id')}: tagged execution=http but no `Assert status == <code>` step — "
                            f"the status is always stated, never assumed.")
    if rules:
        failures += suite_rules.failures([c for c in cases if isinstance(c, dict)], entries, users, setups,
                                         questions, facts)
    return failures


STAGE = Stage(
    name="generate_cases",
    requires=("qa/sources.json",),
    outputs=("qa/cases.json", "qa/scenarios.json"),
    build_prompt=_build_prompt,
    gate=_gate,
    engine=_engine,
    retry_on_gate_failure=1,
    revise_on_retry=True,
    allow_commands=(CHECK_SUITE,),
)
