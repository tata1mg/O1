"""Parse reviewers' Markdown findings, check them (liberally), merge them into review/review.md.

The only structure relied on is the `### <SEVERITY>: <claim>` heading (docs/REVIEW.md "Finding format").
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from ..investigate import checks as s1

SEVERITIES = ("BLOCKER", "MAJOR", "MINOR")
CAUSES = ("code-claim", "pattern", "requirement", "consistency", "other")
_CAUSE = re.compile(r"^\s*-\s*Cause:\s*`?([a-z-]+)", re.I | re.M)
_HEAD = re.compile(r"^###\s+([A-Za-z]+)\s*[:—-]\s*(.+?)\s*$", re.MULTILINE)


def parse(text: str) -> list[dict]:
    """[{severity, claim, body, recognised}] in file order."""
    out = []
    heads = list(_HEAD.finditer(text))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        body = text[m.end() : end]
        body = re.split(r"^(?:##\s|Verdict:)", body, maxsplit=1, flags=re.MULTILINE)[0].strip()
        sev = m.group(1).upper()
        cm = _CAUSE.search(body)
        cause = cm.group(1).lower() if cm else ""
        out.append(
            {
                "severity": sev if sev in SEVERITIES else "MINOR",
                "claim": m.group(2).strip(),
                "body": body,
                "recognised": sev in SEVERITIES,
                "cause": cause if cause in CAUSES else ("other" if cause else ""),
            }
        )
    return out


def check(findings: list[dict], repos: dict[str, dict], run_dir: Path) -> list[str]:
    """Flags only — never a retry (docs: Checks)."""
    flags = []
    for i, f in enumerate(findings, 1):
        b = f["body"].lower()
        missing = [
            k
            for k, key in (("Evidence", "evidence:"), ("Failure scenario", "failure scenario:"), ("Fix", "fix:"))
            if key not in b and not (k == "Failure scenario" and f["severity"] == "MINOR")
        ]
        if missing:
            flags.append(f'#{i} "{f["claim"][:60]}": missing {", ".join(missing)}')
        if not f["recognised"]:
            flags.append(f'#{i} "{f["claim"][:60]}": no recognised severity — counted as MINOR')
        broken, _ = s1.citations(f["body"], repos, run_dir)
        if broken:
            f["unverified"] = True
            flags.append(f'#{i} "{f["claim"][:60]}": evidence unverified ({broken[0]})')
    return flags


def counts(findings: list[dict]) -> dict[str, int]:
    return {s: sum(1 for f in findings if f["severity"] == s) for s in SEVERITIES}


def causes(reviews: dict[str, dict]) -> dict[str, int]:
    """BLOCKER/MAJOR findings per cause ("untagged" when the reviewer gave none)."""
    out: dict[str, int] = {}
    for r in reviews.values():
        for f in r["findings"]:
            if f["severity"] != "MINOR":
                k = f.get("cause") or "untagged"
                out[k] = out.get(k, 0) + 1
    return out


def merge(reviews: dict[str, dict]) -> str:
    """reviews: reviewer id -> {"title", "findings", "flags", "status"} (cross-cutting first, then flows)."""
    order = sorted(reviews, key=lambda r: (r != "R-X", r))
    total = {s: 0 for s in SEVERITIES}
    lines = ["# Review", "", "| Reviewer | Blocker | Major | Minor | Status |", "|---|---|---|---|---|"]
    for rid in order:
        c = counts(reviews[rid]["findings"])
        for s in SEVERITIES:
            total[s] += c[s]
        lines.append(
            f"| {rid} — {reviews[rid]['title']} | {c['BLOCKER']} | {c['MAJOR']} | {c['MINOR']} | "
            f"{reviews[rid]['status']} |"
        )
    lines.append(f"| **Total** | **{total['BLOCKER']}** | **{total['MAJOR']}** | **{total['MINOR']}** | |")
    by_cause = causes(reviews)
    if by_cause:
        ranked = sorted(by_cause.items(), key=lambda x: -x[1])
        lines += ["", "Blocker/major by cause: " + " · ".join(f"{k} {v}" for k, v in ranked)]
    for rid in order:
        r = reviews[rid]
        lines += ["", f"## {rid} — {r['title']}", ""]
        if r["status"] == "not reviewed":
            lines.append("⚠ **Not reviewed** — the reviewer failed twice; this part has had no independent review.")
            continue
        if not r["findings"]:
            lines.append("All its findings were also raised by another reviewer — folded into theirs."
                         if r.get("folded") else "Sound — no findings.")  # fmt: skip
        for i, f in enumerate(r["findings"], 1):
            tag = " · ⚠ evidence unverified" if f.get("unverified") else ""
            lines += [f"### {rid}.{i} {f['severity']}: {f['claim']}{tag}", f["body"], ""]
        if r.get("dismissed"):
            lines += ["**Dismissed gate items**", r["dismissed"], ""]
    folded = sum(r.get("folded", 0) for r in reviews.values())
    if folded:
        lines += ["", f"*{folded} finding(s) raised by more than one reviewer were folded into one — see "
                      "\"Also raised by\" under each.*"]  # fmt: skip
    flags = [(rid, x) for rid in order for x in reviews[rid]["flags"]]
    if flags:
        lines += ["", "## Flags from the checks", ""] + [f"- {rid} {x}" for rid, x in flags]
    return "\n".join(lines).rstrip() + "\n"


def dismissed(text: str) -> str:
    m = re.search(r"^##\s+Dismissed gate items\s*$(.*?)(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def flow_parts(rfc: str, flow: dict) -> tuple[str, list[str]]:
    """(the flow's design section number, CHANGE ids that carry one of its REQs)."""
    fid = flow.get("id", "")
    m = re.search(rf"^###\s+(4\.\d+)\s+.*\b{re.escape(fid)}\b", rfc, re.MULTILINE)
    section = f"§{m.group(1)}" if m else f"the §4 subsection for {fid}"
    reqs = set(flow.get("reqs") or [])
    changes = []
    for cm in re.finditer(r"^#{3,4}\s+(CHANGE-\d+)\b(.*)$", rfc, re.MULTILINE):
        if reqs & set(re.findall(r"REQ-\d+", cm.group(2))):
            changes.append(cm.group(1))
    return section, changes


def shared_owners(parts: dict[str, list[str]]) -> dict[str, dict]:
    """CHANGE blocks two or more flows carry, each given to one owning flow (spread over the flows).

    parts: flow id -> its CHANGE ids. Returns change id -> {"owner": flow id, "flows": [flow ids]}."""
    by_change: dict[str, list[str]] = {}
    for fid, changes in parts.items():
        for c in changes:
            by_change.setdefault(c, []).append(fid)
    load = {fid: 0 for fid in parts}
    out = {}
    num = lambda c: int(re.sub(r"\D", "", c) or 0)  # noqa: E731
    for c in sorted((c for c, fs in by_change.items() if len(fs) > 1), key=num):
        fs = by_change[c]
        owner = min(fs, key=lambda f: (load[f], fs.index(f)))
        load[owner] += 1
        out[c] = {"owner": owner, "flows": fs}
    return out


# ---- duplicates across reviewers --------------------------------------------------------------------

_CITE = re.compile(r"([\w.-]+(?:/[\w.-]+)+\.\w+):(\d+)(?:-(\d+))?")
_STOP = set("the a an of to in on is and or for with that this it its by as be are not no from at so but which when"
            " can".split())  # fmt: skip
_RANK = {s: i for i, s in enumerate(SEVERITIES)}
SIMILAR = 0.12  # share of claim words in common, on top of overlapping code citations


def _cites(f: dict) -> set[tuple[str, int, int]]:
    ev = re.split(r"failure scenario", f["body"], maxsplit=1, flags=re.I)[0]
    return {(p, int(a), int(b or a)) for p, a, b in _CITE.findall(ev)}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]{3,}", text.lower()) if w not in _STOP}


def same_issue(f1: dict, f2: dict, slack: int = 3) -> bool:
    """Two findings about the same problem: their evidence cites overlapping lines of the same file, and their
    claims share enough words."""
    c1, c2 = _cites(f1), _cites(f2)
    if not any(p1 == p2 and a1 <= b2 + slack and a2 <= b1 + slack
               for (p1, a1, b1), (p2, a2, b2) in itertools.product(c1, c2)):  # fmt: skip
        return False
    w1, w2 = _words(f1["claim"]), _words(f2["claim"])
    return len(w1 & w2) / max(1, len(w1 | w2)) >= SIMILAR


def dedupe(reviews: dict[str, dict]) -> int:
    """Fold BLOCKER/MAJOR findings that two reviewers raised about the same problem into one, kept with the
    reviewer that should own it (a flow reviewer before the cross-cutting one), at the higher severity; the
    other's claim and fix are appended to it ("Also raised by"), so nothing is lost and the lead fixes it once.
    Edits `reviews` in place; returns how many findings were folded."""
    items = [(rid, f) for rid in sorted(reviews, key=lambda r: (r == "R-X", r))
             for f in reviews[rid]["findings"] if f["severity"] != "MINOR"]  # fmt: skip
    parent = list(range(len(items)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    for i, j in itertools.combinations(range(len(items)), 2):
        if items[i][0] != items[j][0] and same_issue(items[i][1], items[j][1]):
            parent[root(j)] = root(i)
    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(root(i), []).append(i)
    folded = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        keep_rid, keep = items[members[0]]
        for i in members[1:]:
            rid, f = items[i]
            if _RANK[f["severity"]] < _RANK[keep["severity"]]:
                keep["severity"] = f["severity"]
            fix = re.search(r"^\s*-\s*Fix:\s*(.+)$", f["body"], re.M | re.I)
            keep["body"] += (f"\n- Also raised by {rid} ({f['severity']}): {f['claim']}"
                             + (f"\n  - Its fix: {fix.group(1).strip()}" if fix else ""))  # fmt: skip
            keep.setdefault("also", []).append(rid)
            reviews[rid]["findings"] = [x for x in reviews[rid]["findings"] if x is not f]
            reviews[rid]["folded"] = reviews[rid].get("folded", 0) + 1
            folded += 1
    return folded
