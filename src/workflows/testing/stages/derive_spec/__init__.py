"""`derive_spec` — transcribe the stored CONFIRMED `exec:http` cases into an execution spec.

`be_spec.derive` through the `CaseStore`, so this runs against the JSON store with no server. Every case
the deriver drops and every status-only (weak) entry becomes a decision record — in test_agent both lists
were printed to stdout and then lost, which is exactly the accounting a QA lead needs later ("why is this
case not in the run?").
"""

from __future__ import annotations

from pathlib import Path

from harness.contracts import EngineFailure, RunContext, Stage

from ... import be_spec, personas
from ...store import get_store
from .. import feature_of, only_cases, python_stage, read_json, read_json_gated, write_json

SPEC_OUT = "qa/spec.json"
#: which account each test user runs as, and which are not ready. No number and no value.
USERS_OUT = "qa/users.json"


def suite_personas(ctx: RunContext) -> dict[str, dict]:
    """The suite's personas with the team's filled-in copy (`--personas`, else `testing.personas`) on top, and
    the ids of its page setups, which the same copy fills in (`"S1": {"ids": {...}}`)."""
    supplied = ctx.inputs.get("personas") or ctx.flag("testing.personas", "") or ""
    if supplied and not Path(str(supplied)).expanduser().is_file():
        raise EngineFailure(f"--personas {supplied}: no such file")
    try:
        users = personas.merge(personas.load(ctx.path("qa/personas.json")), personas.load(supplied))
        return personas.with_setups(users, read_json(ctx.path("qa/setups.json"), {}))
    except ValueError as exc:
        raise EngineFailure(f"the personas file cannot be read: {exc}") from exc


def _nothing_confirmed(ctx: RunContext, store, feature: str, exec_tag: str) -> str:
    """Why the store gave no CONFIRMED `exec_tag` case, with the step that fixes it."""
    where = str(ctx.flag("testing.storage", "json"))
    stored = store.list_cases(feature)
    if not stored:
        if not ctx.path("qa/cases.json").exists():
            return f"the {where} store has no case for {feature!r} — check the feature name and testing.storage"
        return (f"this suite's cases are not in the {where} store yet (it was generated with testing.store off, or "
                f"stored elsewhere). Store them with `harness run testing --feature {feature} --run-dir {ctx.run_dir} "
                f"--stages store_cases --force`, adding `--set testing.storage=json` to keep them in the run folder, "
                f"then confirm the ones to run")
    tagged = [c for c in stored if exec_tag in (c.tags or ())]
    if not tagged:
        return f"none of the {len(stored)} cases stored for {feature!r} is tagged {exec_tag}, so none is a case to run"
    how = (f"set `status` to CONFIRMED in the cases file under {ctx.path('store')}" if where == "json"
           else f"approve them in {where}")
    return (f"{len(tagged)} {exec_tag} cases are stored for {feature!r} but none is CONFIRMED. Review the ones to run "
            f"and {how}, then re-run the same command")


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    from rfc_agent import decisions

    from ... import prepare_users  # here, so that `python -m …prepare_users` finds it not yet imported

    feature = feature_of(ctx)
    exec_tag = str(ctx.flag("testing.exec_tag", "exec:http"))
    store = get_store(ctx)
    users = suite_personas(ctx)
    asked = only_cases(ctx)
    confirmed = be_spec.confirmed_http_cases(store, feature, exec_tag=exec_tag)
    only = asked and be_spec.with_dependencies(asked, {e: tags for e, _, tags in confirmed})
    persona = {e: be_spec.persona_of(tags) for e, _, tags in confirmed if not only or e in only}
    prepared, book = prepare_users.for_run(ctx, [(persona[e], text) for e, text, _ in confirmed if e in persona], users)
    if book is not None:
        write_json(ctx.path(USERS_OUT), prepared.rows)
        prepare_users.record(ctx, stage.name, prepared)
    spec, dropped, weak, total = be_spec.derive(store, feature, exec_tag=exec_tag, personas=prepared.users)
    # "fill it in the personas file" is the wrong advice when the value was not read because nobody could log in.
    not_ready = prepared.problems()
    dropped = [(e, not_ready.get(persona.get(e, ""), why) if "needs test data" in why else why) for e, why in dropped]
    nothing = "" if total else _nothing_confirmed(ctx, store, feature, exec_tag)
    for extid in sorted(only - asked) if only else ():
        decisions.record(ctx, stage.name, "dependency_included",
                         why="a selected case depends on it, so it runs too", extid=extid)
    if only:
        spec = [e for e in spec if e["extid"] in only]
        dropped = [(e, why) for e, why in dropped if e in only]
        weak = [e for e in weak if e in only]
    not_confirmed = sorted(asked - {e["extid"] for e in spec} - {e for e, _ in dropped}) if asked else []
    write_json(ctx.path(SPEC_OUT), spec)
    write_json(ctx.path("qa/spec.report.json"),
               {"derived": len(spec), "dependencies_included": sorted(only - asked) if only else [],
                "total_http_cases": total, **({"nothing_confirmed": nothing} if nothing else {}),
                "dropped": [{"extid": e, "why": w} for e, w in dropped], "status_only": weak,
                **({"not_confirmed": not_confirmed} if not_confirmed else {}),
                "report": be_spec.report(spec, dropped, weak, total)})
    for extid, why in dropped:
        decisions.record(ctx, stage.name, "case_dropped_by_deriver",
                         why=f"{extid} is tagged {exec_tag} but its steps could not be transcribed: {why}. "
                             f"Fix the case, not the parser — a spec entry guessed from prose is how a "
                             f"green result comes to prove nothing.",
                         extid=extid, reason=why)
    for extid in not_confirmed:
        decisions.record(ctx, stage.name, "selected_case_not_runnable",
                         why=f"{extid} was selected, but the store has no CONFIRMED {exec_tag} case with that id",
                         extid=extid)
    for extid in weak:
        decisions.record(ctx, stage.name, "case_status_only",
                         why=f"{extid} derived with no body assertion — it passes on a 200 whatever the "
                             f"body says",
                         extid=extid)
    return f"derived {len(spec)}/{total} {exec_tag} cases ({len(dropped)} dropped, {len(weak)} weak)"


def _gate(ctx: RunContext) -> list[str]:
    spec, bad = read_json_gated(ctx.path(SPEC_OUT), expect=list)
    if bad:
        return bad
    report = read_json(ctx.path("qa/spec.report.json"), {}) or {}
    exec_tag = str(ctx.flag("testing.exec_tag", "exec:http"))
    if not spec and report.get("nothing_confirmed"):
        return [report["nothing_confirmed"]]
    if not spec:
        return [
            f"nothing derivable from the store's CONFIRMED {exec_tag} cases "
            f"({report.get('total_http_cases', 0)} were considered). An {exec_tag} case must name its "
            f"route and its expected status as numbered steps. Fix the cases in the suite, not the "
            f"parser." + "".join(f"\n  {d['extid']}: {d['why']}" for d in (report.get("dropped") or [])[:10])
        ]
    out = []
    for entry in spec:
        if not entry.get("path"):
            out.append(f"{entry.get('extid')}: derived entry has no path")
        if "expect_status" not in entry and not entry.get("assert"):
            out.append(f"{entry.get('extid')}: derived entry asserts nothing")
    return out


STAGE = Stage(
    name="derive_spec",
    # Not `qa/store.json`: a run started from a QSphere requirement reads cases it never uploaded, so only the store
    # can say whether there are any.
    requires=(),
    outputs=(SPEC_OUT, "qa/spec.report.json"),
    build_prompt=lambda ctx: "",
    gate=_gate,
    engine=_run,
)
