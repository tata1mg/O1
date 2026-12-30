"""Candidate approaches (docs/INVESTIGATE.md "Approaches"): load, check, own, look up, compare, decide, render.

The lead proposes up to three approaches in 1a (work/approaches.json), each with the touch points it changes.
Python then:
- builds ONE list of unique touch points (work/touchpoints.json): the same function touched by two approaches is
  checked once, and each unique touch point has exactly one owning tracer;
- gives each hop shared by two tracers' flows one owner, so it is traced once;
- looks up, without a model, what is mechanical about each touch point: where it is defined, its signature, its
  call sites, and for each library call an approach relies on, the pinned version and how the repo calls it today
  (facts/<tracer>.touchpoints.md). Tracers judge whether the change holds; they don't search for these again.
After 1c the lead's comparison (work/comparison.json) is checked and rendered (work/approaches.md); the human
approves one approach at the approach pause (work/decision.json); Draft renders §3 Options from these files.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

MAX_APPROACHES = 3
SHAPES = ("direct", "restructure")
VERDICTS = ("viable", "viable_with_fixes", "not_viable")
CHECK_VERDICTS = ("holds", "breaks", "partly", "unverifiable")
PRECEDENT_VERDICTS = ("pattern", "none")  # a precedent: how the codebase already does it, or no such thing
_ID_RE = re.compile(r"^A\d+$")
_TP_ID_RE = re.compile(r"^A\d+-TP\d+$")
CHECK_LINE_RE = re.compile(r"^\s*[-*]\s*(TP\d+)\s*[:—-]?\s*(holds|breaks|partly|unverifiable|pattern|none)\b",
                           re.I | re.M)
_P_ID_RE = re.compile(r"^P\d+$")
_LOCKFILES = (
    "uv.lock", "poetry.lock", "Pipfile.lock", "requirements.txt", "requirements/base.txt", "requirements/prod.txt",
    "setup.cfg", "pyproject.toml", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "package.json",
    "Package.resolved", "Podfile.lock", "go.sum", "Gemfile.lock",
)  # fmt: skip
_TEST_RE = re.compile(r"(^|/)(__tests__|tests?|specs?|__mocks__|fixtures)(/|$)|\.(test|spec)\.", re.I)
_VENDOR_DIRS = ("site-packages", "node_modules")


# ---- load & check (1a) ------------------------------------------------------------------------------


def _norm(s: str) -> str:
    return re.sub(r"[\s*_`>#|-]+", " ", str(s or "")).strip().lower()


def check(approaches: dict | None, flows: dict, scope: dict, prd: str | None = None) -> list[str]:
    """Errors in work/approaches.json (empty = valid), each written for the lead to fix in one pass.

    prd: the PRD text; when given, an approach marked source "prd" must quote it (prd_quote)."""
    if not isinstance(approaches, dict):
        return ["work/approaches.json was not written: propose 1-3 candidate approaches (see FILE FORMATS)"]
    errs: list[str] = []
    items = approaches.get("approaches") or []
    if not items:
        errs.append("approaches.json has no approaches: propose 1-3")
    if len(items) > MAX_APPROACHES:
        errs.append(f"{len(items)} approaches, limit {MAX_APPROACHES}: keep the genuinely different ones")
    ids = [a.get("id") for a in items]
    if len(set(ids)) != len(ids):
        errs.append("approaches.json has duplicate approach ids")
    in_scope = {r["repo"]: r for r in scope.get("repos") or []}
    hop_repos = {h.get("repo") for f in flows.get("flows") or [] for h in f.get("hops") or []}
    traced = {r for t in flows.get("tracers") or [] for r in t.get("repos") or []}
    seen_tp: set[str] = set()
    from_prd = [a for a in items if a.get("source") == "prd"]
    if len(from_prd) > 1:
        errs.append("more than one approach has source \"prd\": the PRD's own implementation is one approach")
    for a in items:
        aid = str(a.get("id") or "?")
        if a.get("source") not in (None, "", "prd", "agent"):
            errs.append(f"{aid}: source is \"prd\" (the PRD's own implementation) or left out")
        if a.get("source") == "prd":
            quote = str(a.get("prd_quote") or "").strip()
            if not quote:
                errs.append(f"{aid}: source \"prd\" needs prd_quote — the PRD text that describes this implementation")
            elif prd is not None and _norm(quote) not in _norm(prd):
                errs.append(f"{aid}: prd_quote is not in raw/prd.md — copy the PRD's words exactly")
        if not _ID_RE.match(aid):
            errs.append(f"{aid}: approach ids are A1, A2, A3")
        if a.get("shape") not in SHAPES:
            errs.append(f"{aid}: shape must be one of {', '.join(SHAPES)}")
        if not str(a.get("name") or "").strip() or not str(a.get("idea") or "").strip():
            errs.append(f"{aid}: needs a name and an idea")
        tps = a.get("touch_points") or []
        if not tps:
            errs.append(f"{aid}: no touch_points — list every function or file the approach changes")
        for tp in tps:
            tid = str(tp.get("id") or "?")
            if not _TP_ID_RE.match(tid) or not tid.startswith(aid + "-"):
                errs.append(f"{aid}: touch point id {tid} must look like {aid}-TP1")
            if tid in seen_tp:
                errs.append(f"duplicate touch point id {tid}")
            seen_tp.add(tid)
            repo = tp.get("repo")
            if not repo or not (tp.get("path") or tp.get("symbol")):
                errs.append(f"{tid}: needs a repo and a path or symbol")
                continue
            if not str(tp.get("change") or "").strip():
                errs.append(f"{tid}: say what changes there ('change')")
            if repo in in_scope and in_scope[repo].get("path") and repo not in traced:
                errs.append(
                    f"{tid}: repo {repo} is read by no tracer"
                    + ("" if repo in hop_repos else " and is in no flow's hops")
                    + " — add the hop to the flow that passes through it and give it to a tracer"
                )
        for dep in a.get("relies_on") or []:
            if not isinstance(dep, dict) or not dep.get("repo") or not dep.get("call"):
                errs.append(f"{aid}: each relies_on entry is {{repo, package, call, as_used}}")
    pids = []
    for pr in approaches.get("precedents") or []:
        pid = str((pr or {}).get("id") or "?")
        pids.append(pid)
        if not _P_ID_RE.match(pid):
            errs.append(f"precedent {pid}: ids are P1, P2, …")
        if not str(pr.get("capability") or "").strip() or not pr.get("repo"):
            errs.append(f"precedent {pid}: needs 'capability' (what the new feature does) and 'repo' (where the "
                        "codebase already does it)")  # fmt: skip
        if pr.get("kind") not in (None, "", "data"):
            errs.append(f"precedent {pid}: kind is \"data\" (data the feature needs) or left out")
        if pr.get("kind") == "data":
            if not _values(pr):
                errs.append(f"precedent {pid}: a data precedent needs 'values' — the data's own values and other "
                            "names to search for")
            repo = pr.get("repo")
            if repo in in_scope and in_scope[repo].get("path") and repo not in traced:
                errs.append(f"precedent {pid}: {repo} could hold this data but no tracer reads it — add the hop to "
                            "the flow that passes through it and give it to a tracer, or drop the entry")
    if len(set(pids)) != len(pids):
        errs.append("approaches.json has duplicate precedent ids")
    return errs


# ---- one owner per touch point and per shared hop (option 2) ----------------------------------------


def _values(pr: dict) -> list[str]:
    raw = pr.get("values")
    return [str(v).strip() for v in raw if str(v).strip()] if isinstance(raw, list) else []


def _tp_key(tp: dict) -> tuple[str, str, str]:
    return (str(tp.get("repo") or ""), str(tp.get("path") or "").lstrip("/"), str(tp.get("symbol") or ""))


def registry(approaches: dict, flows: dict, scope: dict) -> list[dict]:
    """Unique touch points across all approaches, each owned by exactly one tracer (None: not checkable here).

    Owner: among the tracers that read the repo, the one whose flows' hops mention the path or symbol; ties and
    misses go to the tracer with the fewest touch points so far, so the work spreads."""
    in_scope = {r["repo"]: r for r in scope.get("repos") or []}
    by_flow = {f.get("id"): f for f in flows.get("flows") or []}
    tracers = flows.get("tracers") or []
    load: dict[str, int] = {t.get("id"): 0 for t in tracers}
    unique: dict[tuple, dict] = {}
    for a in approaches.get("approaches") or []:
        for tp in a.get("touch_points") or []:
            k = _tp_key(tp)
            rec = unique.get(k)
            if rec is None:
                rec = unique[k] = {"repo": k[0], "path": k[1], "symbol": k[2], "used_by": [], "changes": {}}
            rec["used_by"].append(tp.get("id"))
            rec["changes"][tp.get("id")] = str(tp.get("change") or "")
    for pr in approaches.get("precedents") or []:  # how the codebase already does a capability the feature adds
        data = pr.get("kind") == "data"
        # no path or symbol yet: nothing says two of them are the same thing, so each keeps its own check
        same = "" if pr.get("path") or pr.get("symbol") else str(pr.get("id") or "")
        k = (*_tp_key(pr), "data" if data else "precedent", same)
        rec = unique.get(k)
        if rec is None:
            rec = unique[k] = {"repo": k[0], "path": k[1], "symbol": k[2], "used_by": [], "changes": {},
                               "kind": "precedent", "data": data}  # fmt: skip
        rec["used_by"].append(pr.get("id"))
        rec["changes"][pr.get("id")] = (
            f"DATA — where this already exists: {pr.get('capability') or ''} (search for: {', '.join(_values(pr))})"
            if data else f"how the codebase already does: {pr.get('capability') or ''}")
    out = []
    for i, rec in enumerate(unique.values(), 1):
        rec["key"] = f"TP{i}"
        repo = rec["repo"]
        if repo not in in_scope:
            rec["owner"], rec["unchecked"] = None, "not in scope"
        elif not in_scope[repo].get("path"):
            rec["owner"], rec["unchecked"] = None, "no snapshot"
        else:
            readers = [t for t in tracers if repo in (t.get("repos") or [])]
            if not readers:
                rec["owner"], rec["unchecked"] = None, "no tracer reads this repo"
            else:
                needle = [x for x in (rec["path"], rec["symbol"], Path(rec["path"]).name) if x]

                def mentions(t: dict, needle=needle) -> bool:
                    text = json.dumps([by_flow.get(f) for f in t.get("flows") or []])
                    return any(n in text for n in needle)

                pick = min(readers, key=lambda t: (not mentions(t), load.get(t.get("id"), 0)))
                rec["owner"] = pick.get("id")
                load[rec["owner"]] = load.get(rec["owner"], 0) + 1
        out.append(rec)
    return out


def hop_owners(flows: dict) -> dict[tuple[str, str], str]:
    """{(repo, anchor): owning tracer} for map-anchored hops that two or more tracers' flows share."""
    by_flow = {f.get("id"): f for f in flows.get("flows") or []}
    seen: dict[tuple[str, str], list[str]] = {}
    for t in flows.get("tracers") or []:
        for fid in t.get("flows") or []:
            for h in (by_flow.get(fid) or {}).get("hops") or []:
                if h.get("confidence") != "map" or not str(h.get("anchor") or "").strip():
                    continue
                if h.get("repo") not in (t.get("repos") or []):
                    continue
                key = (str(h.get("repo")), str(h.get("anchor")).strip())
                owners = seen.setdefault(key, [])
                if t.get("id") not in owners:
                    owners.append(t.get("id"))
    return {k: v[0] for k, v in seen.items() if len(v) > 1}


# ---- the lookups no model needs (option 1) ----------------------------------------------------------


def _rg(args: list[str], timeout: int = 20) -> list[str]:
    try:
        cmd = ["rg", "--no-messages", *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def _def_pattern(name: str) -> str:
    n = re.escape(name)
    return (
        rf"^\s*(?:async\s+)?(?:def|class|function|func)\s+{n}\b"
        rf"|^\s*(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+{n}\s*=\s*(?:async\s*)?(?:\(|function\b|\w+\s*=>)"
        rf"|^\s*(?:public\s+|private\s+|static\s+|async\s+)*{n}\s*\([^)]*\)\s*\{{"
    )


def _signature(lines: list[str], i: int) -> str:
    """The definition starting at line index i, up to the end of its parameter list (at most 8 lines)."""
    out, depth = [], 0
    for ln in lines[i : i + 8]:
        out.append(ln.rstrip())
        depth += ln.count("(") - ln.count(")")
        if depth <= 0 and ("(" in "".join(out) or ln.rstrip().endswith((":", "{"))):
            break
    return "\n".join(out)


def lookup(rec: dict, snap: Path, cap: int = 20) -> dict:
    """Definition, signature and call sites of one touch point, from the repo snapshot. Paths are repo-relative."""
    repo, rel, sym = rec["repo"], rec["path"], rec["symbol"]
    name = sym.rsplit(".", 1)[-1] if sym else ""
    info: dict = {"file_exists": None, "defined_at": None, "signature": None, "callers": [], "test_callers": [],
                  "callers_truncated": False, "note": ""}  # fmt: skip
    if rel:
        info["file_exists"] = (snap / rel).is_file()
    if not name:
        return info
    files = [snap / rel] if rel and (snap / rel).is_file() else []
    if not files:  # path missing or not given: find the definition anywhere in the repo
        hits = _rg(["-l", "-e", _def_pattern(name), str(snap)])
        files = [Path(h) for h in hits[:3]]
        if len(hits) > 1:
            info["note"] = f"{len(hits)} definitions of {name} in {repo}; showing the first"
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        rx = re.compile(_def_pattern(name))
        for i, ln in enumerate(lines):
            if rx.search(ln):
                info["defined_at"] = f"{repo}/{f.relative_to(snap)}:{i + 1}"
                info["signature"] = _signature(lines, i)
                break
        if info["defined_at"]:
            break
    if len(name) < 4:
        info["note"] = (info["note"] + "; " if info["note"] else "") + "name too short to list callers reliably"
        return info
    defined_file = info["defined_at"].rsplit(":", 1)[0] if info["defined_at"] else None
    hits = _rg(["-n", "-e", rf"\b{re.escape(name)}\s*\(", "-e", rf"<{re.escape(name)}[\s/>]", str(snap)])
    calls, tests = [], []
    for h in hits:
        m = re.match(r"(.+?):(\d+):(.*)", h)
        if not m:
            continue
        rel_f = str(Path(m.group(1)).relative_to(snap)) if m.group(1).startswith(str(snap)) else m.group(1)
        if any(d in rel_f.split("/") for d in _VENDOR_DIRS):
            continue
        cite = f"{repo}/{rel_f}:{m.group(2)}"
        if defined_file and cite.rsplit(":", 1)[0] == defined_file and re.search(_def_pattern(name), m.group(3)):
            continue  # the definition itself
        row = {"at": cite, "line": m.group(3).strip()[:160]}
        (tests if _TEST_RE.search(rel_f) else calls).append(row)
    info["callers_truncated"] = len(calls) > cap
    info["callers"], info["test_callers"] = calls[:cap], tests[:cap]
    return info


def library_lookup(dep: dict, snap: Path, cap: int = 8) -> dict:
    """For a library call an approach relies on: the pinned version (lockfiles in the snapshot), how the repo calls
    it today, and its definition if the package source happens to be in the snapshot."""
    pkg, call = str(dep.get("package") or ""), str(dep.get("call") or "")
    name = call.rsplit(".", 1)[-1].split("(")[0]
    out: dict = {"package": pkg, "call": call, "as_used": dep.get("as_used", ""), "pinned": [], "usages": [],
                 "definition": None}  # fmt: skip
    if pkg:
        for lf in _LOCKFILES:
            p = snap / lf
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in re.finditer(rf"(?im)^.*\b{re.escape(pkg)}\b.*$", text):
                out["pinned"].append(f"{lf}: {m.group(0).strip()[:140]}")
                if len(out["pinned"]) >= 4:
                    break
            if out["pinned"]:
                # uv.lock / poetry.lock: the version is on the line after `name = "<pkg>"`
                m = re.search(rf'name = "{re.escape(pkg)}"\s*\nversion = "([^"]+)"', text)
                if m:
                    out["pinned"].insert(0, f"{lf}: {pkg} == {m.group(1)}")
                break
    if name and len(name) >= 4:
        for h in _rg(["-n", "--glob", "!**/node_modules/**", "--glob", "!**/site-packages/**",
                      "-e", rf"\b{re.escape(name)}\s*\(", str(snap)])[: cap * 3]:  # fmt: skip
            m = re.match(r"(.+?):(\d+):(.*)", h)
            if m and not re.search(_def_pattern(name), m.group(3)):
                rel_f = str(Path(m.group(1)).relative_to(snap)) if m.group(1).startswith(str(snap)) else m.group(1)
                at = f"{dep.get('repo')}/{rel_f}:{m.group(2)}"
                out["usages"].append({"at": at, "line": m.group(3).strip()[:160]})
            if len(out["usages"]) >= cap:
                break
        vendored = [snap / d for d in _VENDOR_DIRS if (snap / d).is_dir()] + list(snap.glob("**/site-packages"))[:2]
        for root in vendored:
            hits = _rg(["-n", "-m", "1", "-e", _def_pattern(name), str(root)])
            if hits:
                out["definition"] = hits[0][:200]
                break
    return out


def prepass(run_dir: Path, approaches: dict, flows: dict, scope: dict) -> list[dict]:
    """Build work/touchpoints.json and one facts/<tracer>.touchpoints.md per owning tracer. Returns the registry."""
    reg = registry(approaches, flows, scope)
    in_scope = {r["repo"]: r for r in scope.get("repos") or []}
    snap = lambda repo: run_dir / "_snap" / repo  # noqa: E731
    for rec in reg:
        if rec.get("owner"):
            rec["lookup"] = lookup(rec, snap(rec["repo"]))
    deps = []
    for a in approaches.get("approaches") or []:
        for dep in a.get("relies_on") or []:
            if not isinstance(dep, dict):
                continue
            repo = dep.get("repo")
            entry = {"approach": a.get("id"), **dep}
            if repo in in_scope and in_scope[repo].get("path"):
                entry["lookup"] = library_lookup(dep, snap(repo))
            deps.append(entry)
    (run_dir / "work").mkdir(exist_ok=True)
    (run_dir / "work" / "touchpoints.json").write_text(
        json.dumps({"touch_points": reg, "libraries": deps}, indent=2), encoding="utf-8"
    )
    for t in flows.get("tracers") or []:
        mine = [r for r in reg if r.get("owner") == t.get("id")]
        my_deps = [d for d in deps if d.get("repo") in (t.get("repos") or []) and d.get("lookup")]
        path = run_dir / "facts" / f"{t.get('id')}.touchpoints.md"
        if not mine and not my_deps:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(exist_ok=True)
        path.write_text(render_lookups(mine, my_deps), encoding="utf-8")
    return reg


def render_lookups(tps: list[dict], deps: list[dict]) -> str:
    lines = [
        "# Touch points to check (looked up without a model — trust these, don't search for them again)",
        "",
        "Open the files only to judge whether each approach's change holds.",
    ]
    for r in tps:
        lk = r.get("lookup") or {}
        where = f"{r['repo']}/{r['path']}" if r["path"] else r["repo"]
        lines += ["", f"## {r['key']} {where}" + (f" · `{r['symbol']}`" if r["symbol"] else "")]
        for tid, ch in r["changes"].items():
            lines.append(f"- {tid} wants to: {ch}")
        if lk.get("file_exists") is False:
            lines.append(f"- ⚠ {r['path']} does not exist in the {r['repo']} snapshot")
        if lk.get("defined_at"):
            lines += [f"- defined at {lk['defined_at']}:", "```", lk.get("signature") or "", "```"]
        elif r["symbol"]:
            lines.append(f"- ⚠ no definition of `{r['symbol']}` found — searched the {r['repo']} snapshot")
        if lk.get("callers"):
            more = " (more not shown)" if lk.get("callers_truncated") else ""
            lines.append(f"- call sites ({len(lk['callers'])}{more}):")
            lines += [f"  - {c['at']}  `{c['line']}`" for c in lk["callers"]]
        elif r["symbol"]:
            lines.append(f"- call sites: none found — searched `{r['symbol'].rsplit('.', 1)[-1]}(` in {r['repo']}")
        if lk.get("test_callers"):
            lines.append(f"- tests that call it ({len(lk['test_callers'])}):")
            lines += [f"  - {c['at']}" for c in lk["test_callers"]]
        if lk.get("note"):
            lines.append(f"- note: {lk['note']}")
    if deps:
        lines += ["", "## Library calls the approaches rely on"]
        for d in deps:
            lk = d.get("lookup") or {}
            lines.append(f"- {d.get('approach')}: {d.get('package') or '?'} · `{d.get('call')}` used as "
                         f"`{d.get('as_used') or '?'}`")  # fmt: skip
            lines += [f"  - pinned: {p}" for p in lk.get("pinned") or []] or ["  - pinned: no lockfile entry found"]
            if lk.get("definition"):
                lines.append(f"  - definition (vendored): {lk['definition']}")
            if lk.get("usages"):
                lines.append("  - how this repo calls it today:")
                lines += [f"    - {u['at']}  `{u['line']}`" for u in lk["usages"]]
            else:
                lines.append("  - no existing calls in this repo — the signature cannot be confirmed offline")
    return "\n".join(lines) + "\n"


def brief_section(tracer: dict, reg: list[dict], shared: dict[tuple[str, str], str], flows: dict) -> list[str]:
    """Lines appended to a tracer's brief: its touch points to check, and shared hops another tracer owns."""
    out: list[str] = []
    mine = [r for r in reg if r.get("owner") == tracer.get("id") and r.get("kind") != "precedent"]
    if mine:
        out += ["", "## Approach touch points you own (check each once — facts/"
                f"{tracer.get('id')}.touchpoints.md has the lookups)"]  # fmt: skip
        for r in mine:
            sym = f" `{r['symbol']}`" if r["symbol"] else ""
            out.append(f"- {r['key']} {r['repo']}/{r['path'] or '?'}{sym} — used by {', '.join(r['used_by'])}")
    prec = [r for r in reg if r.get("owner") == tracer.get("id") and r.get("kind") == "precedent"]
    if prec:
        out += ["", "## Precedents you own — find how the codebase already does each, and report the pattern"]
        for r in prec:
            where = f"{r['repo']}/{r['path']}" if r["path"] else f"{r['repo']} (find where)"
            sym = f" `{r['symbol']}`" if r["symbol"] else ""
            out.append(f"- {r['key']} {where}{sym} — {'; '.join(r['changes'].values())}")
    by_flow = {f.get("id"): f for f in flows.get("flows") or []}
    skip = []
    for fid in tracer.get("flows") or []:
        for h in (by_flow.get(fid) or {}).get("hops") or []:
            owner = shared.get((str(h.get("repo")), str(h.get("anchor") or "").strip()))
            if owner and owner != tracer.get("id"):
                skip.append(f"- {fid} hop {h.get('n')} ({h.get('repo')}: {h.get('what')}) — traced by {owner}")
    if skip:
        out += ["", "## Shared hops another tracer owns — don't trace them in depth; record only the shape you hand "
                "to them or get back"] + skip  # fmt: skip
    return out


def check_tracer(tracer_id: str, facts_text: str, reg: list[dict]) -> list[str]:
    """Must-fix: an owned touch point with no line under '## Approach checks'."""
    mine = [r["key"] for r in reg if r.get("owner") == tracer_id]
    if not mine:
        return []
    m = re.search(r"^## +Approach checks\b(.*?)(?=^## |\Z)", facts_text, re.M | re.S)
    found = {k.upper() for k, _ in CHECK_LINE_RE.findall(m.group(1))} if m else set()
    missing = [k for k in mine if k not in found]
    if not missing:
        return []
    return [
        f"'## Approach checks' has no line for {', '.join(missing)} — one line each: "
        "`- TPn holds|breaks|partly|unverifiable — why (repo/path:line)`"
    ]


def check_results(run_dir: Path, reg: list[dict]) -> dict[str, dict]:
    """{TPn: {verdict, text, by}} from the owners' '## Approach checks' sections."""
    out: dict[str, dict] = {}
    for f in sorted((run_dir / "facts").glob("T*.md")):
        if f.name.endswith(".touchpoints.md"):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^## +Approach checks\b(.*?)(?=^## |\Z)", text, re.M | re.S)
        if not m:
            continue
        for line in m.group(1).splitlines():
            lm = CHECK_LINE_RE.match(line)
            if lm:
                out[lm.group(1).upper()] = {"verdict": lm.group(2).lower(), "text": line.strip()[2:], "by": f.stem}
    for r in reg:
        if r["key"] not in out and r.get("unchecked"):
            out[r["key"]] = {"verdict": "unverifiable", "text": f"not checked: {r['unchecked']}", "by": None}
    return out


TRACER_PRECEDENTS = (
    "9. Precedents you own (your brief lists them): where the codebase already does what the new feature will do —\n"
    "   share a file, build a PDF, download inside the app's webview, submit feedback, add a widget type to a page.\n"
    "   Find that code (the brief gives a path when the lead knew one) and report the PATTERN a new feature must\n"
    "   copy: the steps in order, the calls and their arguments, the config or registration it needs, and the\n"
    "   platform workarounds it carries (timing, user-gesture rules, webview bridges). If the codebase has no such\n"
    "   thing, say so and quote the searches you ran.\n"
    "10. Precedents marked DATA: find every place in that repo that already holds or computes this data, whatever it\n"
    "   is called there. Search by its VALUES as well as by its names, singular and plural, ignoring case, in\n"
    "   constants, enums, models, migrations, config and API clients: a source often comes from another service and\n"
    "   is merged in a manager. A path in your brief is one source the lead saw, not the end of the search: there is\n"
    "   often a second one. For each source report where it is, what it returns, how much it covers (which of\n"
    "   the needed items and values it has, which it lacks), and which pages or endpoints use it today."
)
TRACER_METHOD = (
    "8. Approach touch points you own (your brief lists them; {lookups} has their definitions, signatures, call\n"
    "   sites and library usages — looked up already: trust them and don't search for them again). For each, open\n"
    "   what you need and judge the change it is given: does the function exist as the change assumes, does the\n"
    "   signature fit, does every call site (tests included) still work, does the shape it returns still suit\n"
    "   every reader, does the library accept the call as written? Report facts about the given change — don't\n"
    "   propose a different one."
)
TRACER_OUTPUT = (
    "After the flow blocks, add one block:\n"
    "## Approach checks\n"
    "- TP1 holds — why (repo/path:line)\n"
    "- TP2 breaks — what breaks, for whom (repo/path:line)\n"
    "One line per touch point you own: holds | breaks | partly | unverifiable (say what could not be checked).\n"
    "For each precedent you own: `- TPn pattern — the steps a new feature must copy (repo/path:line)` or\n"
    "`- TPn none — searched: <what you searched>`.\n"
    "For one marked DATA: `- TPn pattern — each source (repo/path:line), what it covers and lacks, who uses it`, or\n"
    "`none` with every search you ran, values included. A partial or differently named source is a `pattern`,\n"
    "never `partly`: say what it lacks in the line.\n"
)


# ---- the comparison (1c) ----------------------------------------------------------------------------


def check_comparison(comparison: dict | None, approaches: dict, questions: dict | None = None) -> list[str]:
    if not isinstance(comparison, dict):
        return ["work/comparison.json was not written (see the format in the instructions)"]
    errs: list[str] = []
    ids = [a.get("id") for a in approaches.get("approaches") or []]
    rows = {c.get("id"): c for c in comparison.get("approaches") or []}
    for aid in ids:
        c = rows.get(aid)
        if not c:
            errs.append(f"comparison.json has no entry for {aid}")
            continue
        if c.get("verdict") not in VERDICTS:
            errs.append(f"{aid}: verdict must be one of {', '.join(VERDICTS)}")
        if c.get("verdict") == "viable_with_fixes" and not c.get("fixes"):
            errs.append(f"{aid}: viable_with_fixes needs the fixes listed")
        if not isinstance(c.get("merit"), dict) or not c["merit"]:
            errs.append(f"{aid}: 'merit' must say ownership, coupling, reuse, testability, debt")
        if not isinstance(c.get("cost"), dict) or not c["cost"]:
            errs.append(f"{aid}: 'cost' must say repos, changes, migration, risk")
    for aid in rows:
        if aid not in ids:
            errs.append(f"comparison.json: unknown approach {aid}")
    rec = comparison.get("recommendation") or {}
    if rec.get("id") not in ids:
        errs.append("comparison.json: recommendation.id must be one of the approaches")
    elif (rows.get(rec.get("id")) or {}).get("verdict") == "not_viable":
        errs.append("comparison.json: the recommended approach is not_viable")
    if not rec.get("reasons"):
        errs.append("comparison.json: recommendation.reasons is empty")
    known_q = {q.get("id") for q in (questions or {}).get("questions") or []}
    for aid, c in rows.items():
        stray = [q for q in c.get("questions") or [] if known_q and q not in known_q]
        if stray:
            errs.append(f"{aid}: questions {', '.join(stray)} are not in work/open_questions.json")
    return errs


def prd_approach(approaches: dict | None) -> str | None:
    """The id of the approach the PRD itself describes, if any."""
    return next((a.get("id") for a in (approaches or {}).get("approaches") or [] if a.get("source") == "prd"), None)


def failed(c: dict | None) -> bool:
    """The checks found the approach does not hold as written."""
    return (c or {}).get("verdict") == "not_viable"


def tags(aid: str, prd_id: str | None, rec_id: str | None, c: dict | None = None) -> list[str]:
    out = []
    if aid == prd_id:
        out.append("PRD")
    if aid == rec_id:
        out.append("Recommended")
    if aid == prd_id and failed(c):
        out.append("Failed checks")
    return out


def tag_text(t: list[str]) -> str:
    return " ".join(f"[{x}]" for x in t)


def _cell(v) -> str:
    if isinstance(v, list):
        v = ", ".join(str(x) for x in v)
    return str(v if v not in (None, "") else "—").replace("|", "\\|").replace("\n", " ")


def render_comparison(approaches: dict, comparison: dict, reg: list[dict], results: dict[str, dict]) -> str:
    """work/approaches.md — what the human reads at the approach pause."""
    rows = {c.get("id"): c for c in comparison.get("approaches") or []}
    rec = comparison.get("recommendation") or {}
    prd_id = prd_approach(approaches)
    lines = ["# Approaches", "", f"Recommended: **{rec.get('id')}** — " + "; ".join(rec.get("reasons") or []), ""]
    if prd_id:
        pc = rows.get(prd_id) or {}
        lines[-1:] = (["", f"From the PRD: **{prd_id}**"
                       + (" (also the recommendation)" if prd_id == rec.get("id") else "")
                       + (f" — **failed the checks**: {pc.get('why') or ''}" if failed(pc) else ""), ""])  # fmt: skip
    lines += ["| | Approach | Shape | Verdict | Engineering merit | Cost of change |", "|---|---|---|---|---|---|"]
    for a in approaches.get("approaches") or []:
        c = rows.get(a.get("id")) or {}
        merit = "; ".join(f"{k}: {_cell(v)}" for k, v in (c.get("merit") or {}).items())
        cost = "; ".join(f"{k}: {_cell(v)}" for k, v in (c.get("cost") or {}).items())
        star = (" " + tag_text(tags(a.get("id"), prd_id, rec.get("id"), c))).rstrip()
        lines.append(f"| {a.get('id')}{star} | {_cell(a.get('name'))} | {a.get('shape')} | "
                     f"{_cell(c.get('verdict'))} | {_cell(merit)} | {_cell(cost)} |")  # fmt: skip
    by_tp = {tid: r for r in reg for tid in r["used_by"]}
    for a in approaches.get("approaches") or []:
        c = rows.get(a.get("id")) or {}
        t = tag_text(tags(a.get("id"), prd_id, rec.get("id"), c))
        lines += ["", f"## {a.get('id')} {a.get('name')} ({a.get('shape')}){' ' + t if t else ''}", "",
                  str(a.get("idea") or "")]
        if a.get("source") == "prd" and a.get("prd_quote"):
            lines += ["", f"> PRD: {a['prd_quote']}"]
        if failed(c) and c.get("why"):
            lines += ["", f"Why it fails the checks: {c['why']}"]
        if c.get("fixes"):
            lines += ["", "Fixes needed:"] + [f"- {x}" for x in c["fixes"]]
        lines += ["", "Touch points:"]
        for tp in a.get("touch_points") or []:
            r = by_tp.get(tp.get("id")) or {}
            res = results.get(r.get("key", ""), {})
            lines.append(f"- {tp.get('id')} {tp.get('repo')}/{tp.get('path') or '?'}"
                         + (f" `{tp.get('symbol')}`" if tp.get("symbol") else "")
                         + f" — {tp.get('change')} → **{res.get('verdict', 'not checked')}**"
                         + (f" ({res['text']})" if res.get("text") else ""))  # fmt: skip
        if c.get("questions"):
            lines += ["", "Open questions if chosen: " + ", ".join(c["questions"])]
    if approaches.get("precedents"):
        lines += ["", "## Precedents — how the codebase already does what the feature adds", ""]
        for pr in approaches["precedents"]:
            r = by_tp.get(pr.get("id")) or {}
            res = results.get(r.get("key", ""), {})
            lines.append(f"- {pr.get('id')} {pr.get('capability')} — {pr.get('repo')}/{pr.get('path') or '?'}"
                         f" → **{res.get('verdict', 'not checked')}**"
                         + (f" ({res['text']})" if res.get("text") else ""))  # fmt: skip
    return "\n".join(lines) + "\n"


def summary_line(a: dict, c: dict) -> str:
    """One line per approach for the pause list."""
    cost = c.get("cost") or {}
    bits = [a.get("shape", ""), str(c.get("verdict") or "").replace("_", " ")]
    if cost.get("repos"):
        bits.append(f"repos: {_cell(cost['repos'])}")
    if cost.get("changes") or cost.get("changes_estimate"):
        bits.append(f"~{cost.get('changes') or cost.get('changes_estimate')} changes")
    return " · ".join(b for b in bits if b)


# ---- the decision and Draft's §3 --------------------------------------------------------------------


def load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def approved(run_dir: Path) -> tuple[dict | None, dict | None, dict | None]:
    """(decision, approaches, comparison) when an approach was approved, else (None, None, None)."""
    work = run_dir / "work"
    decision = load(work / "decision.json")
    if not decision or not decision.get("approach"):
        return None, None, None
    return decision, load(work / "approaches.json") or {}, load(work / "comparison.json") or {}


def render_options(decision: dict, approaches: dict, comparison: dict) -> str:
    """The body of §3 and its '## Recommendation' — generated, so the RFC never reopens the choice."""
    rows = {c.get("id"): c for c in comparison.get("approaches") or []}
    lines = ["| Option | Idea | Pros | Cons |", "|---|---|---|---|"]
    for a in approaches.get("approaches") or []:
        c = rows.get(a.get("id")) or {}
        merit = "; ".join(f"{k}: {_cell(v)}" for k, v in (c.get("merit") or {}).items())
        cost = "; ".join(f"{k}: {_cell(v)}" for k, v in (c.get("cost") or {}).items())
        verdict = str(c.get("verdict") or "").replace("_", " ")
        t = tag_text(tags(a.get("id"), prd_approach(approaches), (comparison.get("recommendation") or {}).get("id"), c))
        tagged = f" {t}" if t else ""
        lines.append(f"| {a.get('id')} {_cell(a.get('name'))} ({a.get('shape')}){tagged} | {_cell(a.get('idea'))} | "
                     f"{_cell(merit)} | {_cell(verdict)}; {_cell(cost)} |")  # fmt: skip
    chosen = next((a for a in approaches.get("approaches") or [] if a.get("id") == decision.get("approach")), {})
    rec = comparison.get("recommendation") or {}
    prd_id = prd_approach(approaches)
    pick = decision.get("approach")
    t = tag_text(tags(pick, prd_id, rec.get("id"), rows.get(pick)))
    lines += ["", f"## Recommendation: {pick} {chosen.get('name', '')}".rstrip() + (f" {t}" if t else ""), ""]
    if pick == rec.get("id"):
        lines += [f"{i}. {r}" for i, r in enumerate(rec.get("reasons") or [], 1)]
    else:
        why = f" ({'; '.join(rec.get('reasons') or [])})" if rec.get("reasons") else ""
        lines.append(f"Chosen over the agent's recommended {rec.get('id')}{why}.")
    if pick == prd_id and chosen.get("prd_quote"):
        lines += ["", f"> PRD: {chosen['prd_quote']}"]
    if pick == prd_id and failed(rows.get(pick)):
        lines += ["", f"The checks found it does not hold as written: {(rows.get(pick) or {}).get('why') or ''} "
                      "The design below follows the human's notes on this."]  # fmt: skip
    elif prd_id and pick != prd_id:
        pc = rows.get(prd_id) or {}
        reason = f" — it failed the checks: {pc.get('why')}" if failed(pc) else ""
        lines += ["", f"The PRD's own approach was {prd_id}{reason}."]
    lines.append("")
    who = {"human": "you", "prd-default": "default — the PRD's approach (no pick was made)",
           "default": "default — the agent's recommendation (unattended run)"}.get(decision.get("chosen_by"), "default")
    notes = f", with notes: {decision['feedback']}" if decision.get("feedback") else ""
    lines.append(f"*Chosen by {who}{notes}.*")
    return "\n".join(lines)


def insert_options(rfc: str, body: str) -> str:
    """Replace everything between '## 3. …' and '## 4. …' with the heading and the generated body (idempotent)."""
    m = re.search(r"^(##\s+3\.?\s[^\n]*)\n(.*?)(?=^##\s+4\.?\s)", rfc, re.M | re.S)
    if not m:
        return rfc
    return rfc[: m.end(1)] + "\n\n" + body + "\n\n" + rfc[m.end(2) :]


def approved_paths(approaches: dict, approach_id: str, extra: list[dict] | None = None) -> set[str]:
    out = set()
    for a in approaches.get("approaches") or []:
        if a.get("id") == approach_id:
            for tp in a.get("touch_points") or []:
                if tp.get("path"):
                    out.add(f"{tp.get('repo')}/{str(tp['path']).lstrip('/')}")
    for tp in extra or []:
        if tp.get("path"):
            out.add(f"{tp.get('repo')}/{str(tp['path']).lstrip('/')}")
    return out
