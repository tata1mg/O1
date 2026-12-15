"""Draft — write the RFC, then gate it. Design: docs/DRAFT.md.

    python -m rfc_agent.draft --run-dir <run dir after Investigate> [--fresh]
    python -m rfc_agent.draft --run-dir <run dir> --check-only      # re-run the gate (e.g. after a hand edit)

The Investigate lead is resumed (warm) and writes out/rfc.md + out/coverage.json; citations are checked as it writes
(write-time hook). Python renders the §2 coverage table and References, then runs the gate (coverage, structure,
CHANGE blocks, secrets, Mermaid lint, citations as a final assertion): must-fix items go back to the lead once;
whatever is still wrong becomes a known issue for review (out/check.json) and the run continues.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from harness.cli_errors import FriendlyParser

from .. import observe
from ..config import get_config
from ..investigate import agent as ag
from ..investigate import approaches as ap
from ..investigate.cli import _code_reads, _mmss, _read
from ..investigate.config import resolve as resolve_investigate
from ..investigate.plan import load_json
from ..investigate.progress import Progress
from ..legacy_names import config_section, migrate_run_dir
from . import coverage, gate, mermaid_check, postcheck

PROMPT = Path(__file__).with_name("prompts") / "write.md"
WRITES = ("out/rfc.md", "out/coverage.json")
DEFAULTS = {
    "TIMEOUT_S": 1200,
    "SIZE_TARGET_KB": "25–40",
    "CODE_READS": 20,
    # after the gate: Sonnet checkers read the files the RFC relies on that no tracer read, before the review
    "POSTCHECK": True,
    "POSTCHECK_MAX_FILES": 30,
    "POSTCHECK_PER_AGENT": 10,
    "POSTCHECK_TIMEOUT_S": 600,
}
APPROVED_FILES = (
    ", work/decision.json — the approach the human approved, work/approaches.json + work/comparison.json — the "
    "candidates and how they compared, work/touchpoints.json — each touch point and how it was checked"
)
OPTIONS_APPROVED = (
    "## 3. Options — heading only: the options table and \"## Recommendation\" are generated from\n"
    "     work/approaches.json and work/decision.json. The human approved {approach}: design {approach} only — don't\n"
    "     reopen the choice or design another option. Its touch points were checked (work/touchpoints.json and the\n"
    "     tracers' \"## Approach checks\"); apply the fixes work/comparison.json lists for it, and the human's\n"
    "     notes in work/decision.json. A file it needs that is not one of its touch points is unchecked: say why it\n"
    "     is needed.\n"
    "     Smaller choices inside the design are stated where they apply, with a one-line reason."
)
OPTIONS_FREE = (
    "## 3. Options — 2–3 genuinely different overall approaches as a table (Option · Idea · Pros · Cons),\n"
    "     then \"## Recommendation: <option>\" with ≤ 4 reasons (scalability → loose coupling → fit with existing\n"
    "     code → operational simplicity → the PRD's constraints). Smaller choices inside the design are stated where\n"
    "     they apply, with a one-line reason.{approach}"
)


def _approved_paths(work: Path, decision: dict | None, approaches: dict | None) -> set[str] | None:
    """repo/path of every touch point the approved approach was checked on (None: no approach was approved)."""
    if not decision:
        return None
    extra = (_read(work / "extra_touchpoints.json") or {}).get("touch_points") or []
    return ap.approved_paths(approaches or {}, decision["approach"], extra)


def settings(cfg) -> dict:
    s1 = resolve_investigate(cfg)
    user = {k: v for k, v in config_section(cfg, "DRAFT").items() if not str(k).startswith("_")}
    return {
        **DEFAULTS,
        "LEAD_MODEL": s1["LEAD_MODEL"],
        "LEAD_EFFORT": s1["LEAD_EFFORT"],
        "CHECK_MODEL": s1["TRACER_MODEL"],
        "CHECK_EFFORT": s1.get("TRACER_EFFORT", "medium"),
        "CHECK_CALL_BUDGET": s1.get("TRACER_CALL_BUDGET", 80),
        **user,
    }


@observe.entry("draft")
def main(argv: list[str] | None = None) -> int:
    p = FriendlyParser(prog="python -m rfc_agent.draft", description="Draft: write the RFC.")
    p.add_argument("--run-dir", required=True, help="the run folder, after Investigate")
    p.add_argument("--fresh", action="store_true", help="write again even if out/rfc.md exists")
    p.add_argument("--check-only", action="store_true", help="don't write — re-run the gate on out/rfc.md")
    from ..axon_agent import add_engine_args, apply_engine_args

    add_engine_args(p)
    args = p.parse_args(argv)
    apply_engine_args(args.engine, args.stage_engine)
    run_dir = Path(args.run_dir).expanduser().resolve()
    migrate_run_dir(run_dir)
    work = run_dir / "work"
    if not (work / "understanding.md").exists() or not (work / "reqs.json").exists():
        print(f"draft: {run_dir} has no work/understanding.md — run Investigate first", file=sys.stderr)
        return 1
    cfg = get_config()
    s = settings(cfg)
    prog = Progress(run_dir, stage="draft")
    state_path = work / "draft.state.json"
    state = {} if args.fresh else (_read(state_path) or {})
    t0 = time.monotonic()
    runs: list[dict] = []
    session = (
        (run_dir / "logs" / "lead.session").read_text().strip()
        if (run_dir / "logs" / "lead.session").exists()
        else (_read(work / "investigate.state.json") or {}).get("lead_session")
    )
    (run_dir / "out").mkdir(exist_ok=True)

    def lead(prompt: str, step: str) -> ag.AgentResult:
        nonlocal session
        spec = ag.AgentSpec(
            "lead",
            s["LEAD_MODEL"],
            s["LEAD_EFFORT"],
            ("Read", "Grep", "Glob", "Write", "Edit"),
            WRITES,
            timeout_s=int(s["TIMEOUT_S"]),
            check_files=("out/rfc.md",),  # citations checked at write time
        )
        prog.agent("lead", state="running", step=step)
        r = ag.run(spec, prompt, run_dir, cfg, resume=session, on_event=prog.tick, stage="draft", step=step)
        if not r.ok and session:  # not resumable → a fresh lead that reads the files first
            prog.milestone("fallback", "the lead's session could not be resumed — starting a fresh lead")
            r = ag.run(
                spec,
                "First read work/reqs.json, work/flows.json, facts/, work/understanding.md, "
                "work/open_questions.json" + (" and work/decision.json" if decision else "") + ".\n\n" + prompt,
                run_dir,
                cfg,
                on_event=prog.tick,
                stage="draft",
                step=step,
            )
        if r.session_id:
            session = r.session_id
            (run_dir / "logs" / "lead.session").write_text(r.session_id)
        runs.append(
            {
                "step": step,
                "ok": r.ok,
                "seconds": r.seconds,
                "cost_usd": round(r.cost_usd, 4),
                "tool_calls": r.tool_calls,
                "code_reads": _code_reads(Path(r.stream)),
                "error": r.error,
                "stream": Path(r.stream).name,
            }
        )
        prog.agent("lead", state="done" if r.ok else "failed", seconds=r.seconds, add_cost_usd=r.cost_usd)
        return r

    decision, approaches, comparison = ap.approved(run_dir)  # an approach approved at Investigate's approach pause
    rfc_path, cov_path = run_dir / "out" / "rfc.md", run_dir / "out" / "coverage.json"
    if args.check_only and not rfc_path.exists():
        print(f"draft: {rfc_path} is missing — run Draft without --check-only first", file=sys.stderr)
        return 1
    if not args.check_only and (state.get("written") != "done" or not rfc_path.exists()):
        prog.step("2")
        prog.milestone("start", "Draft: the lead is writing the RFC")
        answers = (
            ", work/answers.md — the human's answers, treat them as fact" if (work / "answers.md").exists() else ""
        )
        prompt = (
            PROMPT.read_text(encoding="utf-8")
            .replace("{{ANSWERS}}", answers)
            .replace("{{APPROVED}}", APPROVED_FILES if decision else "")
            .replace("{{OPTIONS}}", (OPTIONS_APPROVED if decision else OPTIONS_FREE).format(
                approach=(decision or {}).get("approach", "")))
            .replace("{{CODE_READS}}", str(s["CODE_READS"]))
            .replace("{{SIZE_TARGET_KB}}", str(s["SIZE_TARGET_KB"]))
        )
        r = lead(prompt, "write")
        if not r.ok and not rfc_path.exists():
            print(f"draft: the lead failed: {r.error}", file=sys.stderr)
            return 1
        missing = [w for w in WRITES if not (run_dir / w).exists()]
        if missing or not r.ok:
            prog.milestone("fix", f"{', '.join(missing) or 'the RFC'} not finished — asking the lead once")
            lead(
                "You did not finish: write "
                + (", ".join(missing) or "the rest of out/rfc.md")
                + " now, as instructed, then reply done.",
                "finish",
            )
            if not rfc_path.exists():
                print("draft: out/rfc.md was not written", file=sys.stderr)
                return 1
        state["written"] = "done"
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    reqs, _ = load_json(work / "reqs.json")
    flows, _ = load_json(work / "flows.json")
    reqs, flows = reqs or {}, flows or {}
    scope = _read(run_dir / "scope.json") or {}

    def render() -> dict:
        cov, _ = load_json(cov_path)
        rfc = rfc_path.read_text(encoding="utf-8")
        rfc = coverage.insert_table(rfc, coverage.render_table(cov or {}, reqs))
        if decision:
            rfc = ap.insert_options(rfc, ap.render_options(decision, approaches or {}, comparison or {}))
        rfc = coverage.insert_references(rfc, coverage.references(scope))
        rfc_path.write_text(rfc, encoding="utf-8")
        return cov or {}

    def check() -> dict:
        cov, cerr = load_json(cov_path)
        return gate.run_all(
            run_dir,
            rfc_path.read_text(encoding="utf-8"),
            cov,
            cerr,
            reqs,
            flows,
            scope,
            str(s.get("SIZE_TARGET_KB", "25–40")),
            approved=_approved_paths(work, decision, approaches),
        )

    def content_hash() -> str:
        h = hashlib.sha256()
        for rel in WRITES:
            f = run_dir / rel
            h.update(f.read_bytes() if f.exists() else b"")
        return h.hexdigest()[:16]

    # ---- the gate ------------------------------------------------------------------------------------
    render()
    mm = mermaid_check.repair_file(rfc_path)  # mechanical Mermaid repairs first; what still fails goes to the gate
    res = check()
    observe.gate(
        "draft",
        res["must_fix"],
        res["flags"],
        kind="draft",
        round_label="check-only" if args.check_only else None,
        stage="draft",
    )
    before = res
    c = res["counts"]
    head = f"Gate: {c['citations']} citations, {c['changes']} CHANGEs, {c['diagrams']} diagrams checked"
    fixed = False
    if res["must_fix"] and state.get("gate_fixed_for") != content_hash():
        summary_line = ", ".join(f"{len(v)} {k.replace('_', ' ')}" for k, v in res["must_fix"].items())
        prog.milestone("gate", f"{head} · {summary_line} → back to the lead once")
        listing = []
        for k, items in res["must_fix"].items():
            listing.append(f"{k.replace('_', ' ').capitalize()}:")
            listing += [f"- {x}" for x in items]
        lead(
            "The gate found these problems in out/rfc.md / out/coverage.json. Fix each one in place — don't "
            "rewrite untouched sections (the §2 coverage table and References are regenerated) — then reply "
            "done:\n" + "\n".join(listing),
            "gate-fix",
        )
        render()
        state["gate_fixed_for"] = content_hash()
        res = check()
        observe.gate("draft", res["must_fix"], res["flags"], kind="draft", round_label="after-fix", stage="draft")
        fixed = True
    # ---- post-Draft checks: code the RFC relies on that no tracer read ----------------------------------
    dchecks = state.get("draft_checks")
    if not args.check_only and s["POSTCHECK"] and dchecks is None:
        files = postcheck.unchecked(rfc_path.read_text(encoding="utf-8"), run_dir, scope)
        dchecks = {"files": len(files), "checked": [], "breaks": [], "cost_usd": 0.0}
        if files:
            batches = postcheck.groups(files, int(s["POSTCHECK_PER_AGENT"]), int(s["POSTCHECK_MAX_FILES"]))
            prog.milestone("postcheck", f"Checking {min(len(files), int(s['POSTCHECK_MAX_FILES']))} file(s) the RFC "
                           f"relies on that no tracer read — {len(batches)} checker(s)")  # fmt: skip
            rfc_now = rfc_path.read_text(encoding="utf-8")

            def run_check(i_batch: tuple[int, tuple[str, list[str]]]) -> dict:
                i, (repo, paths) = i_batch
                cid, out = f"D{i}", f"facts/D{i}.md"
                spec = ag.AgentSpec(cid, s["CHECK_MODEL"], s["CHECK_EFFORT"], ("Read", "Grep", "Glob", "Write", "Edit"),
                                    (out,), call_budget=int(s["CHECK_CALL_BUDGET"]),
                                    timeout_s=int(s["POSTCHECK_TIMEOUT_S"]), check_files=(out,))  # fmt: skip
                prog.agent(cid, state="running")
                r = ag.run(spec, postcheck.prompt(rfc_now, repo, paths, out, int(s["CHECK_CALL_BUDGET"])), run_dir,
                           cfg, on_event=prog.tick, stage="draft", step="postcheck")  # fmt: skip
                prog.agent(cid, state="done" if r.ok else "failed", seconds=r.seconds, cost_usd=round(r.cost_usd, 3))
                runs.append({"step": f"postcheck-{cid}", "ok": r.ok, "seconds": r.seconds,
                             "cost_usd": round(r.cost_usd, 4), "tool_calls": r.tool_calls, "error": r.error,
                             "stream": Path(r.stream).name})  # fmt: skip
                f = run_dir / out
                return {"id": cid, "repo": repo, "files": paths, "cost": r.cost_usd,
                        "results": postcheck.results(f.read_text(encoding="utf-8")) if f.exists() else []}  # fmt: skip

            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                done = list(pool.map(run_check, enumerate(batches, 1)))
            for d in done:
                dchecks["checked"] += [x["file"] for x in d["results"]]
                dchecks["breaks"] += [x["text"] for x in d["results"] if x["verdict"] in ("breaks", "partly")]
                dchecks["cost_usd"] = round(dchecks["cost_usd"] + d["cost"], 4)
            if dchecks["breaks"]:
                prog.milestone("postcheck", f"Checks found {len(dchecks['breaks'])} problem(s) → back to the lead once")
                lead(
                    "Checkers just read code the RFC relies on that no tracer had read (their notes: facts/D*.md). "
                    "They found these problems. Fix each in out/rfc.md (and out/coverage.json if a REQ's status "
                    "changes) — don't rewrite untouched sections. If you disagree with one, keep the RFC and add a "
                    "one-line note where it applies, citing the code. Then reply done:\n"
                    + "\n".join(f"- {x}" for x in dchecks["breaks"]),
                    "postcheck-fix",
                )
                render()
                res = check()
                observe.gate("draft", res["must_fix"], res["flags"], kind="draft", round_label="after-postcheck",
                             stage="draft")  # fmt: skip
            else:
                prog.milestone("postcheck", "Checks found no problems in the unread files")
        state["draft_checks"] = dchecks
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    # a diagram that still does not parse is shown as plain code under a note, never as a block that errors on render
    shown_now = mermaid_check.quarantine(rfc_path)
    after_text = rfc_path.read_text(encoding="utf-8")
    shown_total = len(mermaid_check.quarantined(after_text))
    prev_reasons = ((_read(run_dir / "out" / "check.json") or {}).get("mermaid") or {}).get("reasons") or []
    mstats = {
        "parser": mm["parser"],
        "total": len(mermaid_check.blocks(after_text)) + shown_total,
        "failed_first_parse": len(mm["failed_initial"]),
        "repaired_automatically": mm["repaired"],
        "fixed_by_lead": max(0, len(mm["failed_after_repair"]) - len(shown_now)),
        "shown_as_code": shown_total,
        "reasons": ([{"line": f["line"], "error": f["error"]} for f in shown_now]
                    or (prev_reasons if shown_total else [])),
    }
    observe.mermaid(mstats, stage="draft", round_label="check-only" if args.check_only else None)
    if mstats["failed_first_parse"] or shown_total:
        prog.milestone(
            "mermaid",
            f"Mermaid: {mstats['total']} diagram(s) · {mstats['failed_first_parse']} failed the first parse · "
            f"{mstats['repaired_automatically']} repaired automatically · "
            f"{mstats['fixed_by_lead']} fixed by the lead · {shown_total} shown as code",
        )
    status = "known_issues" if res["must_fix"] else ("fixed" if before["must_fix"] else "clean")
    (run_dir / "out" / "check.json").write_text(
        json.dumps(
            {
                "status": status,
                "must_fix_before_fix": before["must_fix"] if fixed else {},
                "known_issues": res["must_fix"],
                "flags": res["flags"],
                "counts": res["counts"],
                "mermaid": mstats,
                **({"draft_checks": dchecks} if dchecks else {}),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    state["gate_status"] = status
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    cov, _ = load_json(cov_path)
    st = coverage.stats(rfc_path.read_text(encoding="utf-8"), cov or {})
    total = round(time.monotonic() - t0, 1)
    cost = sum(x["cost_usd"] for x in runs)
    prev = _read(run_dir / "logs" / "draft.json") or {}
    all_runs = (prev.get("runs") or []) + runs
    # cost_usd is the stage's whole cost, every run in the file. It used to be this invocation's alone, so the gate
    # re-check that Revise runs after each round (no agent, $0) overwrote it with 0 and Draft's cost vanished from the
    # run's totals (measured: a $3.72 Draft shown as $0, the run $3.72 short).
    (run_dir / "logs" / "draft.json").write_text(
        json.dumps(
            {
                "settings": s,
                "seconds_this_invocation": total,
                "cost_usd": round(sum(x["cost_usd"] for x in all_runs), 3),
                "agent_seconds": round(sum(x.get("seconds") or 0 for x in all_runs), 1),
                "runs": all_runs,
                "gate": status,
                **st,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    sts = st["statuses"]
    if not args.check_only:
        prog.milestone(
            "written",
            f"RFC written: {st['size_kb']} KB, {st['design_sections']} flow section(s), {st['changes']} CHANGE(s), "
            f"{sum(sts.values())} REQs ({sts['covered']} covered, {sts['assumes']} assume a question, "
            f"{sts['deferred']} deferred, {sts['open']} open)",
        )
    gate_line = {"clean": f"{head} · clean", "fixed": "Gate: clean after the fix"}.get(
        status,
        f"Gate: {sum(len(v) for v in res['must_fix'].values())} known issue(s) left for review ("
        + ", ".join(f"{len(v)} {k.replace('_', ' ')}" for k, v in res["must_fix"].items())
        + ")",
    )
    prog.milestone(
        "done", f"{gate_line} · {len(res['flags'])} flag(s) for review · {_mmss(total)}, ${cost:.2f} → {rfc_path}"
    )
    prog.step("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
