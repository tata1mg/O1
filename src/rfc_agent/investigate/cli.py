"""Investigate — lead: understand and ground. Design: docs/INVESTIGATE.md.

    python -m rfc_agent.investigate --run-dir <scope run dir> [--preset balanced|fast]
                               [--req-granularity grouped|fine] [--ask] [--yes] [--confirm-file] [--fresh]

1a  lead plans (reqs.json, flows.json + tracer plan) → Python checks (one fix) → renders flows.md, briefs
P1  pause if a scope repo has no snapshot, or the plan is still invalid (Scope's repos are final: no adding)
1b  tracers + UI readers in parallel; each checked as it exits (one fix round for must-fix items)
    (with candidate approaches: each unique touch point is looked up first, without a model, and checked by its
    one owning tracer; a hop two tracers share is traced by one of them)
1c  lead resumed: integrate → understanding.md, open_questions.json; compare the approaches → comparison.json,
    rendered as work/approaches.md (checked, one fix)
PA  the approach pause: the human approves one approach (--yes takes the recommendation) → work/decision.json
1d  lead resumed: narrow understanding.md and open questions to the approved approach; a touch point it gained
    is checked by one targeted tracer (TX1)
P2  pause if --ask and there are open questions
Rerunning the same command resumes: finished steps and agents are kept.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from harness.cli_errors import FriendlyParser

from .. import observe
from ..config import get_config
from ..legacy_names import migrate_run_dir
from ..scope import confirm
from ..scope import repos as scope_repos
from . import agent as ag
from . import approaches as ap
from . import checks, pauses, plan, repo_info, ui
from .config import resolve
from .progress import Progress

LEAD_TOOLS = ("Read", "Grep", "Glob", "Write", "Edit")
PLAN_FILES = ("work/reqs.json", "work/flows.json", "work/approaches.json")
TRACER_TOOLS = ("Read", "Grep", "Glob", "Write", "Edit")
UI_TOOLS = ("Read", "Write", "Edit")


class Run:
    def __init__(self, run_dir: Path, cfg, s: dict, args):
        self.dir, self.cfg, self.s, self.args = run_dir, cfg, s, args
        self.work, self.facts = run_dir / "work", run_dir / "facts"
        self.work.mkdir(exist_ok=True)
        self.facts.mkdir(exist_ok=True)
        self.p = Progress(run_dir)
        self.state_path = self.work / "investigate.state.json"
        self.state = {} if args.fresh else _read(self.state_path) or {}
        self.agents: dict[str, dict] = self.state.get("agents", {})
        self.t0 = time.monotonic()
        self._lock = threading.RLock()
        reg = _read(self.work / "touchpoints.json") or {}
        self.registry: list[dict] = reg.get("touch_points") or []  # rebuilt in 1b; kept for a resumed 1c

    # ---- bookkeeping ----
    def save(self) -> None:
        with self._lock:  # tracers and UI readers finish concurrently
            self.state["agents"] = self.agents
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)

    def record(self, r: ag.AgentResult, role: str, **extra) -> None:
        a = self.agents.setdefault(r.label, {"role": role, "runs": []})
        a["runs"].append(
            {
                "ok": r.ok,
                "seconds": r.seconds,
                "cost_usd": round(r.cost_usd, 4),
                "tool_calls": r.tool_calls,
                "error": r.error,
                "rate_limited": r.rate_limited,
                "stream": Path(r.stream).name,
            }
        )
        a.update(extra)
        self.save()
        self.p.agent(
            r.label,
            state="done" if r.ok else "failed",
            seconds=r.seconds,
            add_cost_usd=r.cost_usd,
            tool_calls=r.tool_calls,
        )

    @property
    def scope(self) -> dict:
        return _read(self.dir / "scope.json") or {}

    def lead_spec(self, allow: tuple[str, ...]) -> ag.AgentSpec:
        return ag.AgentSpec(
            "lead",
            self.s["LEAD_MODEL"],
            self.s["LEAD_EFFORT"],
            LEAD_TOOLS,
            allow,
            timeout_s=int(self.s["LEAD_TIMEOUT_S"]),
            check_files=tuple(x for x in allow if x.endswith(".md")),  # understanding.md: checked at write time
        )

    def run_lead(self, prompt: str, allow: tuple[str, ...], step: str) -> ag.AgentResult:
        sid = self.state.get("lead_session")
        self.p.agent("lead", state="running")
        r = ag.run(self.lead_spec(allow), prompt, self.dir, self.cfg, resume=sid, on_event=self.p.tick, trace_step=step)
        if not r.ok and sid:  # session not resumable → fresh lead that re-reads the files
            r = ag.run(
                self.lead_spec(allow),
                "Start by reading work/reqs.json, work/flows.json and scope.json.\n\n" + prompt,
                self.dir,
                self.cfg,
                on_event=self.p.tick,
                trace_step=f"{step}-fresh",
            )
        if r.session_id:
            self.state["lead_session"] = r.session_id
            (self.dir / "logs" / "lead.session").write_text(r.session_id)
        self.record(r, "lead")
        return r

    # ---- 1a ----
    def step_1a(self) -> tuple[dict, dict, list[str]]:
        reqs, _ = plan.load_json(self.work / "reqs.json")
        flows, _ = plan.load_json(self.work / "flows.json")
        if self.state.get("1a") == "done" and reqs and flows:
            return reqs, flows, self._plan_errors(reqs, flows)
        self.p.step("1a")
        self.p.milestone("start", "1a: the lead is planning (requirements, flows, tracer plan)")
        self.state["approaches"] = True  # a plan made now carries candidate approaches (older runs resume without)
        r = self.run_lead(self._prompt_1a(), PLAN_FILES, "1a")
        if not r.ok:
            raise SystemExit(f"investigate: the lead failed in 1a: {r.error}")
        self.state["1a_code_reads"] = _code_reads(Path(r.stream))
        reqs, e1 = plan.load_json(self.work / "reqs.json")
        flows, e2 = plan.load_json(self.work / "flows.json")
        errs = [e for e in (e1, e2) if e] or self._plan_errors(reqs, flows)
        observe.gate("plan", errs, kind="investigate_plan", stage="investigate")
        if errs:
            self.p.milestone("plan_fix", f"plan check: {len(errs)} problem(s) — sent back to the lead once")
            self.run_lead(
                "Your plan has these problems. Fix them in work/reqs.json / work/flows.json / "
                "work/approaches.json and reply done:\n- " + "\n- ".join(errs),
                PLAN_FILES,
                "1a-plan-fix",
            )
            reqs, e1 = plan.load_json(self.work / "reqs.json")
            flows, e2 = plan.load_json(self.work / "flows.json")
            errs = [e for e in (e1, e2) if e] or self._plan_errors(reqs, flows)
            observe.gate("plan", errs, kind="investigate_plan", round_label="after-fix", stage="investigate")
        self.state["1a"] = "done"
        self.save()
        if reqs and flows:
            self._render(reqs, flows)
            reads = self.state.get("1a_code_reads", 0)
            over = (
                f" · ⚠ {reads} code reads (limit {self.s['LEAD_CODE_READS']})"
                if reads > int(self.s["LEAD_CODE_READS"])
                else ""
            )
            self.p.milestone(
                "1a_done",
                f"Plan: {len(flows.get('flows') or [])} flows, "
                f"{len(flows.get('tracers') or [])} tracers ("
                + " · ".join(f"{t.get('id')} {','.join(t.get('flows') or [])}" for t in flows.get("tracers") or [])
                + f") · {len(reqs.get('requirements') or [])} REQs ({reqs.get('granularity')}){over}",
            )
            if self.approaches:
                self.p.milestone(
                    "approaches",
                    "Approaches: "
                    + " · ".join(f"{a.get('id')} {a.get('name')} ({a.get('shape')})"
                                 for a in self.approaches.get("approaches") or []),
                )
        return reqs or {}, flows or {}, errs

    @property
    def with_approaches(self) -> bool:
        """Whether this run carries candidate approaches: every plan made by this version does; a run whose plan
        was made before (resumed) goes on without them."""
        return bool(self.state.get("approaches")) or (self.work / "approaches.json").exists()

    @property
    def approaches(self) -> dict | None:
        return plan.load_json(self.work / "approaches.json")[0] if self.with_approaches else None

    def _plan_errors(self, reqs: dict | None, flows: dict | None) -> list[str]:
        errs = plan.check(reqs or {}, flows or {}, self.scope, int(self.s["MAX_TRACERS"]))
        if self.with_approaches:  # both at once: the lead gets one fix round for all of it
            prd_md = self.dir / "raw" / "prd.md"
            prd = prd_md.read_text(encoding="utf-8", errors="replace") if prd_md.exists() else None
            errs += ap.check(self.approaches, flows or {}, self.scope, prd)
        return errs

    def _prompt_1a(self) -> str:
        files = ["- raw/prd.md — the PRD"]
        if (self.dir / "raw" / "jira.md").exists():
            files.append("- raw/jira.md — the Jira issue")
        files += [f"- raw/linked/{p.name}" for p in sorted((self.dir / "raw" / "linked").glob("*.md"))]
        if (self.dir / "raw" / "figma_index.md").exists():
            files.append("- raw/figma_index.md — the picked Figma screens (names, visible text)")
        repos = [
            f"- {r['repo']} — {r.get('source')} · {r.get('branch')}@{str(r.get('sha') or '')[:10]}"
            + (f" · _snap/{r['repo']}" if r.get("path") else " · NO SNAPSHOT")
            for r in self.scope.get("repos") or []
        ]
        g = self.s["REQ_GRANULARITY"]
        return plan.prompt(
            "lead_1a.md",
            INPUT_FILES="\n".join(files),
            REPOS="\n".join(repos),
            LEAD_CODE_READS=str(self.s["LEAD_CODE_READS"]),
            GRANULARITY=plan.GRANULARITY_TEXT[g],
            GRANULARITY_NAME=g,
            PARENT_FIELD=', "parent": "REQ-x or null"' if g == "fine" else "",
            PRESET=self.s["PRESET"],
            SPLIT_GUIDANCE=plan.SPLIT_TEXT[self.s["TRACER_SPLIT"]],
            MAX_TRACERS=str(self.s["MAX_TRACERS"]),
        )

    def _render(self, reqs: dict, flows: dict, ui_note: str = "") -> None:
        (self.work / "requirements.md").write_text(plan.render_requirements(reqs), encoding="utf-8")
        (self.work / "flows.md").write_text(
            plan.render_flows(flows, self.scope, self.s["PRESET"], int(self.s["MAX_TRACERS"]), ui_note),
            encoding="utf-8",
        )

    # ---- pause 1 ----
    def pause_1(self, reqs: dict, flows: dict, errs: list[str]) -> tuple[dict, dict]:
        if self.state.get("pause1") == "done":
            return reqs, flows
        outside, no_snap = plan.repos_needing_attention(flows, self.scope)
        if outside:  # Scope's repos are final: these hops are reported, never offered for adding
            self.p.milestone(
                "outside",
                "Not traced (outside the repos in scope): "
                + "; ".join(f"{r} ({', '.join(fs)})" for r, fs in outside.items()),
            )
        if not (no_snap or errs):
            self.state["pause1"] = "done"
            self.save()
            return reqs, flows
        self.p.step("pause1")
        items = [confirm.Item("retry", r, r, note=f"needed by {', '.join(fs)}") for r, fs in no_snap.items()]
        header = "── Investigate · Pause 1 ── flows and tracer plan (work/flows.md)\n" + "\n".join(
            f"  {t.get('id')}  {', '.join(t.get('flows') or [])}  {' → '.join(t.get('repos') or [])}"
            f"  “{t.get('why', '')}”"
            for t in flows.get("tracers") or []
        )
        if errs:
            header += (
                "\n  ⚠ the plan is still invalid after the lead's fix:\n    - "
                + "\n    - ".join(errs)
                + "\n  Give feedback (it goes to the lead once) or abort."
            )
        self.p.milestone(
            "pause1",
            f"Pause 1: {len(no_snap)} repo(s) without a snapshot{', plan invalid' if errs else ''} — waiting for you",
        )
        t = time.monotonic()
        ans = pauses.ask(
            1, self.dir, header, items, file_mode=self.args.confirm_file, accept_defaults=self.args.yes and not errs
        )
        self.state["pause1_wait_s"] = round(time.monotonic() - t, 1)
        retry = [it.key for it in ans["items"] if it.kind == "retry" and it.include]
        if retry:
            self._snapshot(retry)
        if ans["feedback"] or errs:
            note = ans["feedback"] or "(no feedback — fix the problems listed)"
            self.run_lead(
                "Feedback on your plan from the human:\n"
                + note
                + ("\nStill-open problems:\n- " + "\n- ".join(errs) if errs else "")
                + "\nRevise work/reqs.json, work/flows.json and work/approaches.json, then reply done.",
                PLAN_FILES,
                "pause1-feedback",
            )
            reqs, _ = plan.load_json(self.work / "reqs.json")
            flows, _ = plan.load_json(self.work / "flows.json")
            errs = self._plan_errors(reqs, flows)
            if errs:
                raise SystemExit("investigate: the plan is still invalid:\n- " + "\n- ".join(errs))
            self._render(reqs, flows)
        self.state["pause1"] = "done"
        self.save()
        return reqs, flows

    def _snapshot(self, names: list[str]) -> list[dict]:
        scope = self.scope
        root = Path(scope.get("repos_root") or "~").expanduser()
        self.p.milestone("snapshot", f"snapshotting {', '.join(names)} …")
        info = scope_repos.probe_all(names, root)
        recs = scope_repos.snapshot_all(
            names, root, self.dir / "_snap", branches={n: (info[n].branch, info[n].how) for n in names}
        )
        by = {r["repo"]: r for r in scope.get("repos") or []}
        for r in recs:
            by[r["repo"]] = r
        scope["repos"] = list(by.values())
        (self.dir / "scope.json").write_text(json.dumps(scope, indent=2), encoding="utf-8")
        for r in recs:
            self.p.milestone(
                "snapshot", f"{r['repo']}: {r['source']}" + (f" ({r.get('error')})" if r.get("error") else "")
            )
        return recs

    # ---- 1b ----
    def step_1b(self, reqs: dict, flows: dict) -> None:
        self.p.step("1b")
        from ..axon_agent import engine_for, resolve_context
        from ..context_backend import FLEETLENS

        if engine_for("investigate", self.cfg) == "axon":
            binding = resolve_context(self.cfg, self.dir)
            if binding.fatal:
                raise SystemExit(f"context layer unavailable: {binding.why}")
            if binding.backend == FLEETLENS:
                idx = repo_info.index_info(binding.fleetlens_http, flows, self.scope)
            else:
                idx = repo_info.mind1_index_info(binding.index, self.scope)
        else:
            idx = repo_info.index_info(_ctx_spec(self.cfg), flows, self.scope)
        (self.work / "index_age.json").write_text(json.dumps(idx, indent=2), encoding="utf-8")
        tracers = flows.get("tracers") or []
        readers = ui.plan_readers(self.dir, self.scope, flows, int(self.s["SCREENS_PER_READER"]))
        ui_note = f"{len(readers)} reader(s) · {sum(len(r['frames']) for r in readers)} screens" if readers else ""
        self._render(reqs, flows, ui_note)
        scope_repos = plan.scope_repos(self.scope)
        # one owner per unique touch point and per shared hop; the mechanical lookups done once, without a model
        self.registry = ap.prepass(self.dir, self.approaches, flows, self.scope) if self.approaches else []
        shared = ap.hop_owners(flows)
        if self.registry or shared:
            owned = sum(1 for r in self.registry if r.get("owner"))
            uses = sum(len(r["used_by"]) for r in self.registry)
            self.p.milestone(
                "touchpoints",
                f"Touch points: {len(self.registry)} unique ({uses} across the approaches), {owned} owned by a tracer"
                + (f", {len(self.registry) - owned} not checkable" if owned < len(self.registry) else "")
                + (f" · {len(shared)} shared hop(s), each traced once" if shared else ""),
            )
        jobs = []
        for t in tracers:
            entry = repo_info.entry_prepass(self.dir, t, flows) if self.s["ENTRY_PREPASS"] else None
            brief = plan.render_brief(
                t, flows, reqs, self.scope, idx, str(entry.relative_to(self.dir)) if entry else None
            )
            extra = ap.brief_section(t, self.registry, shared, flows)
            if extra:
                brief = brief.rstrip("\n") + "\n" + "\n".join(extra) + "\n"
            bp = self.work / "briefs" / f"{t['id']}.md"
            bp.parent.mkdir(exist_ok=True)
            bp.write_text(brief, encoding="utf-8")
            jobs.append(("tracer", t, brief))
        for r in readers:
            path, node_ids, texts = ui.write_reader_inputs(self.dir, r)
            r.update(node_ids=node_ids, texts=texts, screens_file=str(path.relative_to(self.dir)))
            jobs.append(("ui", r, ""))
        todo = [j for j in jobs if self.agents.get(j[1]["id"], {}).get("status") not in ("ok", "flagged")]
        self.p.milestone(
            "1b_start",
            f"1b: {len(tracers)} tracer(s) + {len(readers)} UI reader(s) running"
            + (f" ({len(jobs) - len(todo)} already done)" if len(todo) < len(jobs) else ""),
        )
        for _kind, j, _ in todo:
            self.p.agent(j["id"], state="queued")
        with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
            list(pool.map(lambda job: self._run_job(job, flows, reqs, scope_repos), todo))
        self.state["1b"] = "done"
        self.save()

    def _run_job(self, job, flows: dict, reqs: dict, scope_repos: dict) -> None:
        kind, j, brief = job
        jid = j["id"]
        facts = f"facts/{jid}.md"
        if kind == "tracer":
            spec = ag.AgentSpec(
                jid,
                self.s["TRACER_MODEL"],
                self.s["TRACER_EFFORT"],
                TRACER_TOOLS,
                (facts,),
                call_budget=int(self.s["TRACER_CALL_BUDGET"]),
                timeout_s=int(self.s["TRACER_TIMEOUT_S"]),
                check_files=(facts,),  # citations checked at write time, while the code is still in front of it
            )
            entry_hint = (
                f"- facts/{jid}.entry.json lists where each hop's route and entry function are — start there."
                if (self.facts / f"{jid}.entry.json").exists()
                else ""
            )
            owns = any(r.get("owner") == jid for r in self.registry)
            owns_prec = any(r.get("owner") == jid and r.get("kind") == "precedent" for r in self.registry)
            prompt = plan.prompt(
                "tracer.md",
                BRIEF=brief,
                ENTRY_HINT=entry_hint,
                CALL_BUDGET=str(spec.call_budget),
                FACTS_FILE=facts,
                TEMPLATE=(plan.PROMPTS / "facts_template.md").read_text(),
                APPROACH_CHECKS=(ap.TRACER_METHOD.format(lookups=f"facts/{jid}.touchpoints.md")
                                 + ("\n" + ap.TRACER_PRECEDENTS if owns_prec else "")) if owns else "",
                APPROACH_OUTPUT=ap.TRACER_OUTPUT if owns else "",
            )

            def check(j=j):
                res = checks.check_tracer(j, flows, scope_repos, self.dir)
                if owns and (self.dir / facts).exists():
                    text = (self.dir / facts).read_text(errors="replace")
                    res["must_fix"] += ap.check_tracer(jid, text, self.registry)
                return res
        else:
            spec = ag.AgentSpec(
                jid,
                self.s["UI_MODEL"],
                self.s.get("UI_EFFORT"),
                UI_TOOLS,
                (facts,),
                use_context=False,
                timeout_s=int(self.s["UI_TIMEOUT_S"]),
            )
            prompt = plan.prompt("ui_reader.md", SCREENS_FILE=j["screens_file"], FACTS_FILE=facts)
            check = lambda: checks.check_ui(j, flows, reqs, self.dir)  # noqa: E731
        self.p.agent(jid, state="running")
        r = ag.run(spec, prompt, self.dir, self.cfg, on_event=self.p.tick)
        if not r.ok:  # crash / timeout: one fresh retry
            self.record(r, kind)
            self.p.milestone("retry", f"{jid}: {r.error} — retrying once")
            r = ag.run(spec, prompt, self.dir, self.cfg, on_event=self.p.tick)
        self.record(r, kind)
        if not r.ok and not (self.dir / facts).exists():
            self._write_check(jid, {"must_fix": [f"agent failed: {r.error}"], "flags": []}, None, "untraced")
            self.p.milestone("untraced", f"{jid}: failed twice ({r.error}) — its flows are UNTRACED")
            return
        res = check()
        observe.gate(jid, res["must_fix"], res["flags"], kind=f"investigate_{kind}", stage="investigate")
        before = res
        if res["must_fix"]:
            self.p.agent(jid, state="fixing")
            self.p.milestone("check", f"{jid}: {len(res['must_fix'])} must-fix item(s) → sent back once")
            fix = ag.run(
                spec,
                "These problems were found in "
                + facts
                + ". Fix them in the file, then reply done:\n- "
                + "\n- ".join(res["must_fix"]),
                self.dir,
                self.cfg,
                resume=r.session_id,
                on_event=self.p.tick,
            )
            self.record(fix, kind)
            res = check()
            observe.gate(
                jid, res["must_fix"], res["flags"], kind=f"investigate_{kind}", round_label="after-fix",
                stage="investigate",
            )
        status = (
            "ok" if not res["must_fix"] and not res["flags"] else ("flagged" if not res["must_fix"] else "unverified")
        )
        self._write_check(jid, res, before if before is not res else None, status)
        bits = [
            f"{len(res['must_fix'])} unverified" if res["must_fix"] else "",
            f"{len(res['flags'])} flag(s)" if res["flags"] else "",
        ]
        cost = sum(x["cost_usd"] for x in self.agents[jid]["runs"])
        secs = sum(x["seconds"] for x in self.agents[jid]["runs"])
        self.p.milestone(
            "agent_done",
            f"{jid} done ({_mmss(secs)}, ${cost:.2f})"
            + (" · " + ", ".join(b for b in bits if b) if any(bits) else " · checks clean"),
        )

    def _write_check(self, jid: str, res: dict, before: dict | None, status: str) -> None:
        out = {"status": status, **res}
        if before:
            out["before_fix"] = before
        (self.facts / f"{jid}.check.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        self.agents.setdefault(jid, {"runs": []})["status"] = status
        self.save()

    # ---- 1c ----
    def step_1c(self, extra_note: str = "") -> None:
        self.p.step("1c")
        self.p.milestone("1c_start", "1c: the lead is integrating the facts")
        facts = sorted(p.name for p in self.facts.glob("T*.md") if not p.name.endswith(".touchpoints.md"))
        uifacts = sorted(p.name for p in self.facts.glob("UI*.md"))
        checksf = sorted(p.name for p in self.facts.glob("*.check.json"))
        untraced = [
            p.stem.replace(".check", "")
            for p in self.facts.glob("*.check.json")
            if (_read(p) or {}).get("status") == "untraced"
        ]
        outside, _ = plan.repos_needing_attention(_read(self.work / "flows.json") or {}, self.scope)
        if outside:
            extra_note += (
                "NOT TRACED (outside the repos in scope): "
                + "; ".join(f"{r} ({', '.join(fs)})" for r, fs in outside.items())
                + " — say what each flow assumes about them (from the tracers' Out-of-scope calls); "
                "don't guess their code.\n"
            )
        prompt = plan.prompt(
            "lead_1c.md",
            FACTS_FILES=", ".join(f"facts/{f}" for f in facts) or "(none)",
            UI_FILES=", ".join(f"facts/{f}" for f in uifacts) or "(no UI readers)",
            CHECK_FILES=", ".join(f"facts/{f}" for f in checksf) or "(none)",
            UNTRACED=(
                f"UNTRACED (agent failed): {', '.join(untraced)} — treat their flows as open questions.\n"
                if untraced
                else ""
            )
            + extra_note,
            COMPARE=plan.prompt("lead_1c_compare.md") if self.approaches else "",
        )
        allow = ("work/understanding.md", "work/open_questions.json") + (
            ("work/comparison.json",) if self.approaches else ()
        )
        r = self.run_lead(prompt, allow, "1c")
        if not r.ok:
            raise SystemExit(f"investigate: the lead failed in 1c: {r.error}")
        broken = checks.check_understanding(self.dir, plan.scope_repos(self.scope))
        observe.gate("understanding", broken, kind="investigate_understanding", stage="investigate")
        if broken:
            self.p.milestone("check", f"understanding.md: {len(broken)} broken citation(s) → back to the lead once")
            self.run_lead(
                "Fix these citations in work/understanding.md, then reply done:\n- " + "\n- ".join(broken),
                allow,
                "1c-fix",
            )
        if self.approaches:
            self._compare(allow)
        q = (_read(self.work / "open_questions.json") or {}).get("questions") or []
        text = (
            (self.work / "understanding.md").read_text(encoding="utf-8")
            if (self.work / "understanding.md").exists()
            else ""
        )
        cons = len(re.findall(r"^\s*[-*] ", _section(text, "Cross-flow constraints"), re.MULTILINE))
        self.p.milestone("1c_done", f"1c done: {cons} cross-flow constraint(s), {len(q)} open question(s)")
        self.state["1c"] = "done"
        self.save()

    def _compare(self, allow: tuple[str, ...]) -> None:
        """Check the lead's comparison (one fix round), then render work/approaches.md for the approach pause."""
        approaches = self.approaches or {}

        def errs() -> list[str]:
            return ap.check_comparison(
                plan.load_json(self.work / "comparison.json")[0], approaches, _read(self.work / "open_questions.json")
            )

        bad = errs()
        observe.gate("comparison", bad, kind="investigate_comparison", stage="investigate")
        if bad:
            self.p.milestone("check", f"comparison.json: {len(bad)} problem(s) → back to the lead once")
            fix = "Fix these in work/comparison.json, then reply done:\n- " + "\n- ".join(bad)
            self.run_lead(fix, allow, "1c-compare-fix")
            bad = errs()
            observe.gate("comparison", bad, kind="investigate_comparison", round_label="after-fix", stage="investigate")
            if bad:
                raise SystemExit("investigate: the approach comparison is still invalid:\n- " + "\n- ".join(bad))
        comparison = plan.load_json(self.work / "comparison.json")[0] or {}
        results = ap.check_results(self.dir, self.registry)
        (self.work / "approaches.md").write_text(
            ap.render_comparison(approaches, comparison, self.registry, results), encoding="utf-8"
        )
        rows = {c.get("id"): c for c in comparison.get("approaches") or []}
        rec = (comparison.get("recommendation") or {}).get("id")
        verdicts = [
            f"{a.get('id')}{'★' if a.get('id') == rec else ''} "
            + str((rows.get(a.get("id")) or {}).get("verdict", "?")).replace("_", " ")
            for a in approaches.get("approaches") or []
        ]
        self.p.milestone("comparison", "Compared: " + " · ".join(verdicts) + " → work/approaches.md")

    # ---- the approach pause ----
    def pause_approach(self) -> None:
        if not self.approaches or self.state.get("approach_pause") == "done":
            return
        approaches = self.approaches or {}
        comparison = plan.load_json(self.work / "comparison.json")[0] or {}
        rows = {c.get("id"): c for c in comparison.get("approaches") or []}
        rec = comparison.get("recommendation") or {}
        prd_id = ap.prd_approach(approaches)
        prd_row = rows.get(prd_id) or {}
        prd_failed = bool(prd_id) and ap.failed(prd_row)
        options = [
            {
                "id": a.get("id"),
                "label": str(a.get("name") or ""),
                "note": ap.summary_line(a, rows.get(a.get("id")) or {}),
                "tags": ap.tags(a.get("id"), prd_id, rec.get("id"), rows.get(a.get("id"))),
                "card": {
                    "prd_quote": a.get("prd_quote") if a.get("id") == prd_id else None,
                    "shape": a.get("shape"),
                    "idea": a.get("idea"),
                    **{k: (rows.get(a.get("id")) or {}).get(k) for k in ("verdict", "fixes", "why", "merit", "cost")},
                },
            }
            for a in approaches.get("approaches") or []
            # the PRD's own approach is always offered, failed or not: the checks may have misread it
            if not ap.failed(rows.get(a.get("id"))) or a.get("id") == prd_id
        ]
        offered = {o["id"] for o in options}
        dropped = [a.get("id") for a in approaches.get("approaches") or [] if a.get("id") not in offered]
        # the default when nobody picks: the PRD's approach — unless it failed the checks, then the human must say
        default = prd_id if prd_id and not prd_failed else str(rec.get("id") or "")
        header = (
            "── Investigate · Approach ── pick the approach the RFC is written for (work/approaches.md)\n"
            + (f"  From the PRD: {prd_id}" + (" (also recommended)" if prd_id == rec.get("id") else "") + "\n"
               if prd_id else "")
            + f"  Recommended: {rec.get('id')} — " + "; ".join(rec.get("reasons") or [])
            + (f"\n  Not viable (not offered): {', '.join(dropped)}" if dropped else "")
            + (f"\n  ⚠ The PRD's approach {prd_id} FAILED the checks: {prd_row.get('why') or '(no reason given)'}"
               + "".join(f"\n    - {x}" for x in prd_row.get("fixes") or [])
               + "\n  If the checks misread the PRD, pick it and say what they got wrong in the notes;"
               " otherwise pick another approach." if prd_failed else "")
        )
        self.p.step("approach")
        self.p.milestone(
            "approach_pause",
            f"Approach: {len(options)} to choose from, {rec.get('id')} recommended"
            + (f", {prd_id} from the PRD" if prd_id and prd_id != rec.get("id") else "")
            + (" (failed the checks)" if prd_failed else "") + " — waiting for you",
        )
        t = time.monotonic()
        ans = pauses.ask_approach(
            self.dir, header, options, default, file_mode=self.args.confirm_file, accept_defaults=self.args.yes,
            prd=prd_id, agent_recommended=str(rec.get("id") or ""), must_choose=prd_failed,
        )
        if ans["chosen_by"] == "default" and ans["approach"] == prd_id:
            ans["chosen_by"] = "prd-default"
        self.state["approach_wait_s"] = round(time.monotonic() - t, 1)
        chosen = next((a for a in approaches.get("approaches") or [] if a.get("id") == ans["approach"]), {})
        decision = {
            "approach": ans["approach"],
            "name": chosen.get("name"),
            "shape": chosen.get("shape"),
            "recommended": rec.get("id"),
            "prd": prd_id,
            "prd_failed": prd_failed,
            "chosen_by": ans["chosen_by"],
            "feedback": ans["feedback"],
        }
        (self.work / "decision.json").write_text(json.dumps(decision, indent=2), encoding="utf-8")
        self.p.milestone(
            "approach_done",
            f"Approved: {ans['approach']} {chosen.get('name', '')}"
            + (" [PRD]" if ans["approach"] == prd_id else "")
            + (
                " (the recommendation)"
                if ans["approach"] == rec.get("id")
                else f" (over the recommended {rec.get('id')})"
            )
            + (" — no pick, so the PRD's approach" if ans["chosen_by"] == "prd-default" else "")
            + (" · with notes" if ans["feedback"] else ""),
        )
        self.state["approach_pause"] = "done"
        self.state["1d"] = None
        self.save()

    # ---- 1d: narrow to the approved approach ----
    def step_1d(self, reqs: dict, flows: dict) -> None:
        decision = _read(self.work / "decision.json") or {}
        if not self.approaches or not decision.get("approach") or self.state.get("1d") == "done":
            return
        self.p.step("1d")
        self.p.milestone("1d_start", f"1d: the lead is narrowing the notes to {decision['approach']}")
        allow = ("work/understanding.md", "work/open_questions.json", "work/extra_touchpoints.json")
        fb = f"\nThe human's notes: {decision['feedback']}" if decision.get("feedback") else ""
        if decision.get("prd_failed") and decision.get("approach") == decision.get("prd"):
            fb += (
                "\nThis is the PRD's own approach, chosen although it failed the checks (work/comparison.json). "
                "Treat the human's notes as fact: re-examine every failed check in their light. A check that still "
                "breaks becomes a fix in the Approved approach section and, where it changes code no tracer "
                "checked, a touch point in work/extra_touchpoints.json; what only the PRD's authors can settle "
                "becomes an open question."
            )
        r = self.run_lead(plan.prompt("lead_1d.md", APPROACH=str(decision["approach"]), FEEDBACK=fb), allow, "1d")
        if not r.ok:
            raise SystemExit(f"investigate: the lead failed in 1d: {r.error}")
        extra = [
            tp for tp in ((_read(self.work / "extra_touchpoints.json") or {}).get("touch_points") or [])
            if isinstance(tp, dict) and tp.get("repo") and (tp.get("path") or tp.get("symbol"))
        ]
        if extra:
            self._check_extra(extra, decision["approach"], flows, reqs, allow)
        self.state["1d"] = "done"
        self.save()
        self.p.milestone("1d_done", f"1d done: notes narrowed to {decision['approach']}"
                         + (f" · {len(extra)} new touch point(s) checked" if extra else ""))

    def _check_extra(self, extra: list[dict], aid: str, flows: dict, reqs: dict, allow: tuple[str, ...]) -> None:
        """Touch points the approved approach gained after the tracers ran: one targeted tracer checks them."""
        in_scope = plan.scope_repos(self.scope)
        checkable = [tp for tp in extra if (in_scope.get(tp["repo"]) or {}).get("path")]
        if not checkable:
            return
        start = len(self.registry) + 1
        recs = []
        for i, tp in enumerate(checkable):
            tid = f"{aid}-X{i + 1}"
            rec = {"key": f"TP{start + i}", "repo": tp["repo"], "path": str(tp.get("path") or "").lstrip("/"),
                   "symbol": str(tp.get("symbol") or ""), "used_by": [tid],
                   "changes": {tid: str(tp.get("change") or "")}, "owner": "TX1"}  # fmt: skip
            rec["lookup"] = ap.lookup(rec, self.dir / "_snap" / rec["repo"])
            recs.append(rec)
        self.registry += recs
        reg = _read(self.work / "touchpoints.json") or {}
        reg["touch_points"] = self.registry
        (self.work / "touchpoints.json").write_text(json.dumps(reg, indent=2), encoding="utf-8")
        (self.facts / "TX1.touchpoints.md").write_text(ap.render_lookups(recs, []), encoding="utf-8")
        repos = sorted({r["repo"] for r in recs})
        tracer = {"id": "TX1", "flows": [], "repos": repos, "why": f"check touch points {aid} gained after approval"}
        brief = "\n".join(
            ["# Brief for tracer TX1", "", f"Why this tracer: {tracer['why']}", "", "## Repos you may read"]
            + [f"- **{r}** — _snap/{r}" for r in repos]
            + ap.brief_section(tracer, self.registry, {}, flows)
            + ["", "There are no flows to trace: write only the '## Approach checks' block."]
        )
        (self.work / "briefs").mkdir(exist_ok=True)
        (self.work / "briefs" / "TX1.md").write_text(brief + "\n", encoding="utf-8")
        self.p.milestone("extra", f"TX1: checking {len(recs)} touch point(s) the approved approach gained")
        self._run_job(("tracer", tracer, brief), flows, reqs, in_scope)
        self.run_lead(
            "Tracer TX1 checked the new touch points (facts/TX1.md, '## Approach checks'). Fold the results into the "
            "\"Approved approach\" section of work/understanding.md, then reply done.",
            allow,
            "1d-extra",
        )

    # ---- pause 2 ----
    def pause_2(self, reqs: dict, flows: dict) -> None:
        if self.state.get("pause2") == "done":
            return
        # on by default; --no-ask skips it, and so does --yes (nobody to answer: the questions go into the RFC)
        ask = self.s["ASK"] and not self.args.yes
        qs = (_read(self.work / "open_questions.json") or {}).get("questions") or [] if ask else []
        if not qs:
            self.state["pause2"] = "done"
            self.save()
            return
        self.p.step("pause2")
        items = [
            confirm.Item(
                "question", q.get("id"), q.get("question", "")[:110], note=f"blocks {', '.join(q.get('blocks') or [])}"
            )
            for q in qs
        ]
        self.p.milestone("pause2", f"Pause 2: {len(qs)} open question(s) — waiting for you")
        t = time.monotonic()
        ans = pauses.ask(
            2,
            self.dir,
            "── Investigate · Pause 2 ──",
            items,
            file_mode=self.args.confirm_file,
            accept_defaults=self.args.yes,
            questions={q.get("id"): q for q in qs},
        )
        self.state["pause2_wait_s"] = round(time.monotonic() - t, 1)
        if ans["answers"]:
            lines = ["# Answers from the human (treat as fact)", ""]
            for qid, a in ans["answers"].items():
                q = next((x for x in qs if x.get("id") == qid), {})
                lines += [f"## {qid} {q.get('question', '')}", a, ""]
            (self.work / "answers.md").write_text("\n".join(lines), encoding="utf-8")
            self.run_lead(
                "The human answered open questions — work/answers.md. Update work/understanding.md and "
                "work/open_questions.json (remove answered ones), then reply done.",
                ("work/understanding.md", "work/open_questions.json"),
                "pause2-answers",
            )
        self.state["pause2"] = "done"
        self.save()

    def finish(self) -> None:
        total = round(time.monotonic() - self.t0, 1)
        cost = sum(r["cost_usd"] for a in self.agents.values() for r in a.get("runs", []))
        throttled = sum(r.get("rate_limited", 0) for a in self.agents.values() for r in a.get("runs", []))
        summary = {
            "settings": self.s,
            "seconds_this_invocation": total,
            "cost_usd": round(cost, 3),
            "rate_limit_events": throttled,
            "agents": self.agents,
            "pause_wait_s": {k: self.state.get(k) for k in ("pause1_wait_s", "approach_wait_s", "pause2_wait_s")},
            "approach": (_read(self.work / "decision.json") or {}).get("approach"),
            "lead_code_reads_1a": self.state.get("1a_code_reads"),
        }
        (self.dir / "logs" / "investigate.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        self.p.step("done")
        self.p.milestone(
            "done",
            f"Investigate done: {_mmss(total)}, ${cost:.2f}"
            + (f", {throttled} rate-limit event(s)" if throttled else "")
            + f" → {self.work / 'understanding.md'}",
        )


# ---- helpers --------------------------------------------------------------------------------------


def _read(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mmss(s: float) -> str:
    return f"{int(s // 60)}m{int(s % 60):02d}s"


def _ctx_spec(cfg):
    from ..scope.context import spec_of

    return spec_of(cfg)


def _section(text: str, name: str) -> str:
    m = re.search(rf"^#+ *{re.escape(name)}\s*$(.*?)(?=^#+ |\Z)", text, re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return m.group(1) if m else ""


def _code_reads(stream: Path) -> int:
    n = 0
    try:
        for line in stream.read_text(encoding="utf-8").splitlines():
            if (
                '"tool_use"' in line
                and "_snap" in line
                and any(f'"name":"{t}"' in line.replace(" ", "") for t in ("Read", "Grep", "Glob"))
            ):
                n += 1
    except OSError:
        pass
    return n


@observe.entry("investigate")
def main(argv: list[str] | None = None) -> int:
    p = FriendlyParser(prog="python -m rfc_agent.investigate",
                                description="Investigate: understand and ground.")
    p.add_argument("--run-dir", required=True, help="the Scope run folder")
    p.add_argument("--preset", choices=("balanced", "fast"))
    p.add_argument("--req-granularity", choices=("grouped", "fine"))
    p.add_argument("--ask", action=argparse.BooleanOptionalAction, default=None,
                   help="Pause 2 asks the open questions (default on; --no-ask writes them into the RFC instead)")
    p.add_argument("--yes", action="store_true",
                   help="run unattended: take every pause's default (an invalid plan still stops)")
    p.add_argument("--confirm-file", action="store_true",
                   help="pauses through files (what /rfc-agent:investigate uses)")
    p.add_argument("--fresh", action="store_true", help="ignore saved progress and redo every step")
    from ..axon_agent import add_engine_args, apply_engine_args

    add_engine_args(p)
    args = p.parse_args(argv)
    apply_engine_args(args.engine, args.stage_engine)
    run_dir = Path(args.run_dir).expanduser().resolve()
    migrate_run_dir(run_dir)
    if not (run_dir / "scope.json").exists() or not (run_dir / "raw" / "prd.md").exists():
        print(f"investigate: {run_dir} has no scope.json / raw/prd.md — run Scope first", file=sys.stderr)
        return 1
    cfg = get_config()
    s = resolve(cfg, {"PRESET": args.preset, "REQ_GRANULARITY": args.req_granularity, "ASK": args.ask})
    run = Run(run_dir, cfg, s, args)
    (run.work / "investigate.config.json").write_text(json.dumps(s, indent=2), encoding="utf-8")
    run.p.milestone(
        "config",
        f"Investigate: preset {s['PRESET']}, requirements {s['REQ_GRANULARITY']}" + (", --ask" if s["ASK"] else ""),
    )
    reqs, flows, errs = run.step_1a()
    reqs, flows = run.pause_1(reqs, flows, errs)
    if run.state.get("1b") != "done" or any(
        a.get("status") not in ("ok", "flagged", "unverified", "untraced") for k, a in run.agents.items() if k != "lead"
    ):
        run.step_1b(reqs, flows)
    if run.state.get("1c") != "done":
        run.step_1c()
    run.pause_approach()
    run.step_1d(reqs, flows)
    run.pause_2(reqs, flows)
    run.finish()
    return 0


if __name__ == "__main__":
    sys.exit(main())
