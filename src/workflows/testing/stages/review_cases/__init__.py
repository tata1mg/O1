"""`review_cases` — a fresh reviewer reads the suite, a fixer corrects what it found, before anything is uploaded.

    review -> fix -> check (Python) -> confirm -> fix -> check -> confirm

Two rounds at most (`testing.review_rounds`), and a second one only for a blocker or a major. The reviewer never
edits: the suite is put back if it does. The fixer edits only what the findings name. When the gate fails after a fix,
the fixer gets one more turn; when it still fails, the fix is undone and its findings stay open. So the suite that
leaves this stage passes the same gate as the one that came in, or is the one that came in.

A fix may not move where a response is read unless a source shows the new place: Python puts that back.

What stays open, and what the reviewer could not prove, is written on the cases for the person who approves them, and
in `qa/review.md`. Rules the reviewer suggests go to
`qa/rule_suggestions.json`: a person decides if one becomes a rule. Nothing reads that file.

A suite loaded with `--from-cases` is left as it is: that path runs without a model, and those cases are not ours
to edit.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from pathlib import Path

from harness.contracts import EngineFailure, RunContext, Stage, StageResult

from ... import suite_review as sr
from ..._io import parse_json
from .. import feature_of, read_json, read_json_gated, write_json
from ..generate_cases import CHECK_SUITE, load_suite, side_files, suite_failures

SKILLS = Path(__file__).resolve().parents[2] / "skills"
REVIEWER, FIXER = SKILLS / "qa-suite-reviewer" / "SKILL.md", SKILLS / "qa-suite-fixer" / "SKILL.md"
REVIEW_OUT, RULES_OUT, PERSON_OUT = "qa/review.json", "qa/rule_suggestions.json", "qa/review.md"
#: The rounds' own files. `done.json` says which suite was reviewed: this stage changes files an earlier stage wrote,
#: so a resumed run sees new inputs and calls it again.
WORK, DONE = "qa/review", "qa/review/done.json"


def _failures(ctx: RunContext) -> list[str]:
    cases, scenarios, bad = load_suite(ctx.run_dir)
    side, bad2 = side_files(ctx.run_dir)
    return bad or bad2 or suite_failures(
        cases, scenarios, rules=not ctx.inputs.get("from_cases"), **side,
        require_case_per_scenario=bool(ctx.flag("testing.require_case_per_scenario", True)))


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _case_ids(ctx: RunContext) -> set[str]:
    return {str(c.get("id")) for c in read_json(ctx.path("qa/cases.json"), []) or []}


def review_prompt(ctx: RunContext, round_no: int, ledger: list[dict], changed: list[str]) -> str:
    lines = [
        f"Review the QA suite for feature {feature_of(ctx)}. Suite files, in {ctx.path('qa')}: cases.json, "
        "scenarios.json, personas.json, setups.json, open_questions.json. Sources: the files in "
        f"{ctx.path('qa/sources')}.", ""]
    if round_no > 1:
        lines += [
            f"This is a confirmation, round {round_no}. Another agent worked on the earlier findings. They are in "
            f"{ctx.path(f'{WORK}/round{round_no}.earlier.json')} with what it did (`action`) and why (`note`).",
            "1. For each of them, read the cases as they are now, and put it in `earlier`: closed when the fault is "
            "gone, or when a refusal is right; open with the reason when it is not.",
            "2. Look for new faults only in what changed: " + (", ".join(changed) or "no case") + ", and the test "
            "users and page setups those cases use.", ""]
        if left := [r for r in ledger if r["state"] == sr.OPEN and r.get("for_a_person")]:
            lines += ["A person decides on these, so do not report them again: "
                      + " ".join(f"{r['id']}: {str(r['problem'])[:200]}" for r in left), ""]
    lines += [f"Write your report to {ctx.path(f'{WORK}/round{round_no}.review.json')}, in the skill's format, and "
              f"nothing else. Do not edit the suite."]
    return "\n".join(lines)


def fix_prompt(ctx: RunContext, round_no: int, count: int, failures: list[str]) -> str:
    lines = [
        f"Fix the QA suite for feature {feature_of(ctx)}. {count} findings are in "
        f"{ctx.path(f'{WORK}/round{round_no}.todo.json')}. Edit these files in {ctx.path('qa')}: cases.json, "
        "scenarios.json, personas.json, setups.json, open_questions.json. The sources are in "
        f"{ctx.path('qa/sources')}.",
        f"Write what you did with each finding to {ctx.path(f'{WORK}/round{round_no}.fixes.json')}, in the skill's "
        "format.",
        "", "Check the suite with this one command, and nothing else, after your edits:", "", f"  {CHECK_SUITE}"
        + ("" if ctx.flag("testing.require_case_per_scenario", True) else " --allow-unrealised")]
    if failures:
        lines += ["", "Your last edits are in the files, but the gate refuses the suite. Correct exactly this:",
                  *(f"- {f}" for f in failures)]
    return "\n".join(lines)


def _session(stage: Stage, ctx: RunContext, skill: Path, label: str, prompt: str, spent: list) -> None:
    from harness.engines import Containment, EngineRequest
    from harness.events import events_path

    from .. import _source_roots, _stage_persona

    _stage_persona(skill, ctx.run_dir, skill.parent.name)
    fixing = skill == FIXER
    req = EngineRequest(
        prompt=f"Use the {skill.parent.name} skill.\n\n{prompt}", cwd=ctx.run_dir, label=f"{stage.name}.{label}",
        trace_path=events_path(ctx.run_dir, f"{stage.name}.{label}"),
        timeout_s=int(ctx.flag("timeout_s", 2400)), skill_path=skill, model=(ctx.flag("model", "") or None),
        containment=Containment(writable_roots=(ctx.run_dir,), readable_roots=tuple(_source_roots(ctx))),
        native_ctx={"stage": stage if fixing else dataclasses.replace(stage, allow_commands=()), "ctx": ctx})
    res = ctx.engine.run(req)
    spent.append((label, getattr(res.summary, "cost_usd", None) or 0, res.duration_s))


def _review(stage: Stage, ctx: RunContext, round_no: int, ledger: list[dict], changed: list[str], spent: list,
            rules: list) -> str:
    """One review session, added to the ledger -> why it could not be used, or ""."""
    qa = ctx.path("qa")
    out = ctx.path(f"{WORK}/round{round_no}.review.json")
    write_json(ctx.path(f"{WORK}/round{round_no}.earlier.json"),
               [r for r in ledger if r["state"] == sr.OPEN and r.get("action")])
    prompt, why = review_prompt(ctx, round_no, ledger, changed), ""
    before = sr.snapshot(qa)
    for attempt in ("", ".again"):
        out.unlink(missing_ok=True)
        try:
            _session(stage, ctx, REVIEWER, f"review{round_no}{attempt}",
                     prompt + (f"\n\nYour last report could not be used: {why}" if why else ""), spent)
        finally:
            sr.restore(qa, before)
        report, why = parse_json(out)
        why = why or "; ".join(sr.problems(report, _case_ids(ctx))[:8])
        if not why:
            sr.merge(ledger, report, qa, round_no)
            rules += [r for r in report.get("rule_suggestions") or [] if isinstance(r, dict) and r.get("rule")]
            return ""
    return why


def _fix(stage: Stage, ctx: RunContext, round_no: int, ledger: list[dict], allowed: int, spent: list) -> list[str]:
    """One fix, checked -> the cases it changed. Undone as a whole when the gate still refuses it."""
    qa = ctx.path("qa")
    todo = sr.todo(ledger)
    write_json(ctx.path(f"{WORK}/round{round_no}.todo.json"), todo)
    fixes = ctx.path(f"{WORK}/round{round_no}.fixes.json")
    fixes.unlink(missing_ok=True)
    before, bad, undone, moved, back, look = sr.snapshot(qa), [], [], {}, {}, {}
    refused = _failures(ctx)
    flagged = {str(c) for r in todo for c in r["cases"] or []}
    for attempt in ("", ".again"):
        _session(stage, ctx, FIXER, f"fix{round_no}{attempt}", fix_prompt(ctx, round_no, len(todo), bad), spent)
        bad = [w for n in before if (w := parse_json(qa / f"{n}.json")[1])]
        if not bad:             # first, so that one case put back does not cost the whole round at the gate
            text, back, look = sr.keep_the_meaning(before, sr.snapshot(qa), refused)
            if back:
                (qa / "cases.json").write_text(text, encoding="utf-8")
            bad = _failures(ctx)
        if not bad or attempt:
            if len(bad) <= allowed:
                files, moved = sr.put_paths_back(before, sr.snapshot(qa), side_files(ctx.run_dir)[0]["facts"]["shapes"])
                for name, text in files.items():
                    (qa / f"{name}.json").write_text(text, encoding="utf-8")
                text, undone = sr.keep_to_the_findings(before, sr.snapshot(qa), flagged)
                if undone:
                    (qa / "cases.json").write_text(text, encoding="utf-8")
                if undone or moved:
                    bad = _failures(ctx)
            break
    done, why = parse_json(fixes)
    said = {str(d.get("id")): d for d in done if isinstance(d, dict)} if not why and isinstance(done, list) else {}
    if len(bad) > allowed:
        sr.restore(qa, before)
        for r in todo:
            r["note"] = f"a fix was tried and undone, because the gate refused it: {bad[0][:200]}"
        return []
    for r in todo:
        d = said.get(r["id"]) or {}
        r["action"] = "rejected" if d.get("action") == "rejected" else "fixed" if d.get("action") == "fixed" else ""
        r["note"] = str(d.get("note") or "")
    if moved:
        sr.leave_to_a_person(ledger, moved, {str(c.get("id")): c for c in read_json(ctx.path("qa/cases.json"), [])})
    sr.for_a_person(ledger, round_no, back, look)
    return sr.changed_cases(before, sr.snapshot(qa))


def _engine(stage: Stage, ctx: RunContext) -> StageResult:
    from rfc_agent import decisions

    t0, qa = time.monotonic(), ctx.path("qa")
    done = read_json(ctx.path(DONE), {}) or {}
    if done.get("suite") == _digest(sr.snapshot(qa)) and done.get("review"):
        write_json(ctx.path(REVIEW_OUT), done["review"])
        return StageResult(final_text="this suite is already reviewed", engine_desc="python",
                           duration_s=time.monotonic() - t0)
    if ctx.inputs.get("from_cases"):
        write_json(ctx.path(REVIEW_OUT), {"skipped": "loaded with --from-cases", "gate_at_start": len(_failures(ctx))})
        return StageResult(final_text="not reviewed: the suite was loaded with --from-cases", engine_desc="python",
                           duration_s=time.monotonic() - t0)
    if ctx.engine is None:
        raise EngineFailure("review_cases needs a model engine — run it through the harness CLI.")
    write_json(ctx.path("qa/cases.json"), sr.note_open(read_json(ctx.path("qa/cases.json"), []) or [], []))
    ctx.path(WORK).mkdir(parents=True, exist_ok=True)
    write_json(ctx.path(f"{WORK}/before.json"), sr.snapshot(qa))
    start = _failures(ctx)
    ledger: list[dict] = sr.checker_findings(start, _case_ids(ctx))
    spent: list = []
    rules: list = []
    if why := _review(stage, ctx, 1, ledger, [], spent, rules):
        raise EngineFailure(f"review_cases: the reviewer's report could not be used: {why}")
    stopped, changed = "", []
    for n in range(1, int(ctx.flag("testing.review_rounds", 2)) + 1):
        todo = sr.todo(ledger)
        if not todo or (n > 1 and not any(r["severity"] in sr.SERIOUS for r in todo)):
            break
        now = _fix(stage, ctx, n, ledger, len(start), spent)
        if not now and not any(r.get("action") or r.get("for_a_person") for r in todo):
            stopped = f"fix {n} changed nothing that holds"
            break
        changed = sorted({*changed, *now})
        if stopped := _review(stage, ctx, n + 1, ledger, now, spent, rules):
            stopped = f"the check of fix {n} could not be read, so its findings stay open: {stopped}"
            break
    left = set(_failures(ctx))                      # the code's own findings are settled by the code
    for r in ledger:
        if r["round"] == 0:
            r["state"] = sr.OPEN if r["problem"] in left else sr.FIXED
    told = {r["problem"] for r in ledger if r["round"] == 0}
    new = sr.checker_findings([f for f in sorted(left) if f not in told], _case_ids(ctx))
    ledger += [{**r, "id": f"{r['id']}-end"} for r in new]
    write_json(ctx.path("qa/cases.json"), sr.note_open(read_json(ctx.path("qa/cases.json"), []), ledger))
    write_json(ctx.path(RULES_OUT), rules)
    ctx.path(PERSON_OUT).write_text(sr.report(ledger), encoding="utf-8")
    review = {"tally": sr.tally(ledger), "changed_cases": changed, "stopped": stopped, "gate_at_start": len(start),
              "gate_at_end": len(left), "findings": ledger,
              "sessions": [{"name": n, "cost_usd": round(c, 4), "duration_s": round(d)} for n, c, d in spent]}
    write_json(ctx.path(REVIEW_OUT), review)
    write_json(ctx.path(DONE), {"suite": _digest(sr.snapshot(qa)), "review": review})
    t = review["tally"]
    text = "; ".join(f"{k} {sum(v.values())}" for k, v in t.items()) + f"; {len(changed)} cases changed"
    if any(t["open"].values()) or any(t["unproven"].values()):
        text += f"; read {PERSON_OUT}"
    decisions.record(ctx, stage.name, "suite_reviewed", why=text, open_serious=sum(t["open"][s] for s in sr.SERIOUS))
    return StageResult(final_text=text + (f"\n{stopped}" if stopped else ""), duration_s=time.monotonic() - t0,
                       cost_usd=sum(c for _, c, _ in spent) or None, engine_desc=f"review x{len(spent)} sessions")


def _gate(ctx: RunContext) -> list[str]:
    review, bad = read_json_gated(ctx.path(REVIEW_OUT), expect=dict)
    if bad:
        return bad
    left = _failures(ctx)
    return left if len(left) > int(review.get("gate_at_start") or 0) else []


STAGE = Stage(
    name="review_cases",
    requires=("qa/cases.json", "qa/scenarios.json", "qa/sources.json"),
    outputs=(REVIEW_OUT,),
    build_prompt=lambda ctx: "",
    gate=_gate,
    engine=_engine,
    allow_commands=(CHECK_SUITE,),
)
