"""`store_cases` — the upsert, as a stage with a checked summary.

In test_agent this was a sentence in a prompt: "call kiwi_upsert_test_cases(feature=..., cases=[...])
exactly once" (run_chain.sh:174). Nothing verified the tool had been called, nothing recorded what it
returned, and a model that skipped it left a chain that reported success (survey §1: "a soft failure is
invisible"). Here the upsert is Python, the summary is `qa/store.json`, and the gate checks the arithmetic
the store itself reports.

Cases are stored PROPOSED. A case a human has already reviewed or edited is never overwritten: the store
reports it as protected, and each one is recorded as a `case_kept_for_human` decision so the trace shows
which of the agent's changes a reviewer's work outranked.

A store that finds a case by its id alone (QSphere) says which ids are taken (`used_ids`). A case whose id belongs to
another case gets a free one first, in every file of the run, and `qa/store.json` lists it under `renumbered`.
"""

from __future__ import annotations

from harness.contracts import RunContext, Stage

from ... import case_ids, suite_review
from ...store import get_store
from .. import feature_of, python_stage, read_json, read_json_gated, write_json

STORE_OUT = "qa/store.json"


def _free_ids(ctx: RunContext, store, feature: str, cases: list[dict]) -> dict[str, str]:
    """Give each case whose id another case has a free one -> {old id: new id}."""
    used_ids = getattr(store, "used_ids", None)
    ids = case_ids.clashes(cases, used_ids(feature)) if callable(used_ids) and cases else {}
    if not ids:
        return {}
    from .. import render_xlsx, review_cases

    qa, done = ctx.path("qa"), ctx.path(review_cases.DONE)
    record = read_json(done, {}) or {}
    reviewed = bool(record) and record.get("suite") == review_cases.digest(suite_review.snapshot(qa))
    case_ids.rename_files(qa, ids)
    if reviewed:  # only ids changed: a resumed run must not pay for a second review
        write_json(done, {**(read_json(done, {}) or {}), "suite": review_cases.digest(suite_review.snapshot(qa))})
    render_xlsx.STAGE.engine(render_xlsx.STAGE, ctx)
    return ids


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    from rfc_agent import decisions

    feature = feature_of(ctx)
    cases = read_json(ctx.path("qa/cases.json"), []) or []
    if ctx.flag("testing.dry_run", False):
        write_json(ctx.path(STORE_OUT), {"created": 0, "updated": 0, "unchanged": 0, "protected": 0,
                                         "total": len(cases), "backend": "none", "feature": feature,
                                         "dry_run": True})
        return f"dry run — {len(cases)} cases NOT written"
    from ..sources import suite_tags

    store = get_store(ctx)
    extra = suite_tags(read_json(ctx.path("qa/sources.json"), {}) or {})
    renumbered = _free_ids(ctx, store, feature, cases)
    if renumbered:
        cases = read_json(ctx.path("qa/cases.json"), []) or []
    # only a suite with suite-level tags passes them, so every other upsert is the call it always was
    summary = store.upsert_cases(feature, cases, extra_tags=extra) if extra else store.upsert_cases(feature, cases)
    if renumbered:
        summary = {**summary, "renumbered": renumbered}
        decisions.record(ctx, stage.name, "cases_renumbered",
                         why="their ids already belong to other cases in the store, so a result would have been "
                             "recorded on the wrong case", ids=renumbered)
    write_json(ctx.path(STORE_OUT), summary)
    decisions.record(ctx, stage.name, "cases_stored",
                     why="the suite was upserted into the case store; the summary is the record the "
                         "chain never kept",
                     backend=summary.get("backend"), created=summary.get("created"),
                     updated=summary.get("updated"), unchanged=summary.get("unchanged"),
                     protected=summary.get("protected"), total=summary.get("total"),
                     status=summary.get("status"))
    for extid in summary.get("protected_ids") or []:
        decisions.record(ctx, stage.name, "case_kept_for_human",
                         why="a human has reviewed or edited this case, so the regenerated version was "
                             "offered as a suggestion instead of overwriting it",
                         extid=extid)
    return (f"{summary.get('backend')}: created {summary.get('created')}, "
            f"updated {summary.get('updated')}, unchanged {summary.get('unchanged', 0)}, "
            f"kept for human {summary.get('protected', 0)} of {summary.get('total')} "
            f"(stored {summary.get('status', 'PROPOSED')})"
            + (f"; {len(renumbered)} took a new id, theirs belongs to another case" if renumbered else ""))


def _gate(ctx: RunContext) -> list[str]:
    summary, bad = read_json_gated(ctx.path(STORE_OUT), expect=dict)
    if bad:
        return bad
    if summary.get("dry_run"):
        return []  # nothing was written, so there is no arithmetic to check
    cases = read_json(ctx.path("qa/cases.json"), []) or []
    out = []
    if summary.get("error"):
        out.append(f"the store refused the upsert: {summary['error']}")
    counts = {k: summary.get(k, 0) for k in ("created", "updated", "unchanged", "protected")}
    total = summary.get("total")
    if not all(isinstance(v, int) for v in (*counts.values(), total)):
        out.append(f"{STORE_OUT} must report integer created/updated/unchanged/protected/total, got "
                   f"{counts} / total={total!r}")
    elif sum(counts.values()) != total:
        out.append(f"created + updated + unchanged + protected ({sum(counts.values())}) != total({total}) "
                   f"— some cases were accounted for nowhere, so the suite in the store is incomplete")
    if isinstance(total, int) and total != len(cases):
        out.append(f"the store reports {total} cases but cases.json has {len(cases)}")
    return out


STAGE = Stage(
    name="store_cases",
    requires=("qa/cases.json",),
    outputs=(STORE_OUT,),
    build_prompt=lambda ctx: "",
    gate=_gate,
    engine=_run,
)
