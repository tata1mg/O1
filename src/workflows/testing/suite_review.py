"""The bookkeeping of the review and fix cycle (`stages/review_cases`): findings, their proof, and what a fix may touch.

A reviewer that wrote nothing of the suite finds what no rule finds: a case that would pass on a broken product, or an
expected result no source states. In a trial on two suites (2026-12-25) it found 11 of 14 known faults, and also made
claims that were wrong. So nothing here is taken on trust: a finding needs a quote that is really in the file, the fixer
may refuse one with a reason, a fix may touch only the cases it was told about, and Python decides if the result stands.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import response_paths

SEVERITIES = ("blocker", "major", "minor")
#: What the cycle goes another round for.
SERIOUS = ("blocker", "major")
SUITE_FILES = ("cases", "scenarios", "personas", "setups", "open_questions")
OPEN, FIXED, REJECTED, UNPROVEN = "open", "fixed", "rejected", "unproven"
RE_NOTE = re.compile(r"\s*\[(?:Open|Unproven) review finding: [^\]]*\]")
RE_ELLIPSIS = re.compile(r"\s*(?:…|\.\.\.)\s*")


def snapshot(qa: Path) -> dict[str, str]:
    """The suite's files as they are, by name; a file that is not there is left out."""
    return {n: p.read_text(encoding="utf-8") for n in SUITE_FILES if (p := qa / f"{n}.json").is_file()}


def restore(qa: Path, files: dict[str, str]) -> None:
    for name in SUITE_FILES:
        path = qa / f"{name}.json"
        if name in files:
            if not path.is_file() or path.read_text(encoding="utf-8") != files[name]:
                path.write_text(files[name], encoding="utf-8")
        else:
            path.unlink(missing_ok=True)


def _plain(text: str) -> str:
    """Text without what JSON, Markdown and line breaks add, so a quote is found however it was copied."""
    text = text.replace("\\n", " ").replace('\\"', '"')
    return re.sub(r"\s+", " ", re.sub(r"[*`\\]", "", text)).strip().lower()


def proven(finding: dict, qa: Path) -> bool:
    """True when every quote is in the file it names. A quote may leave out the middle with `…`."""
    rows = finding.get("evidence")
    if not isinstance(rows, list) or not rows:
        return False
    root = qa.resolve()
    for row in rows:
        quote = str(row.get("quote") or "") if isinstance(row, dict) else ""
        name = re.sub(r"^qa/", "", str(row.get("file") or "")) if quote else ""
        path = (root / name).resolve()
        if name and not path.is_file():                 # `rfc.md` for `sources/rfc.md`: the quote still has to be there
            path = (root / "sources" / name).resolve()
        if not path.is_file() or root not in path.parents:
            return False
        parts = [p for p in map(_plain, RE_ELLIPSIS.split(quote)) if p]
        text = _plain(path.read_text(encoding="utf-8", errors="replace"))
        if sum(map(len, parts)) < 8 or not all(p in text for p in parts):
            return False
    return True


def problems(report, known: set[str]) -> list[str]:
    """What is wrong with the shape of a reviewer's report. [] = usable."""
    if not isinstance(report, dict) or not isinstance(report.get("findings"), list):
        return ["expected an object with a `findings` list"]
    out = []
    for i, f in enumerate(report["findings"], 1):
        if not isinstance(f, dict):
            out.append(f"finding {i}: not an object")
            continue
        if f.get("severity") not in SEVERITIES:
            out.append(f"finding {i}: severity {f.get('severity')!r} is not one of {list(SEVERITIES)}")
        out += [f"finding {i}: `{k}` is empty" for k in ("problem", "fix") if not f.get(k)]
        cases = f.get("cases")
        if not isinstance(cases, list):
            out.append(f"finding {i}: `cases` must be a list of case ids ([] when a case is missing)")
        elif bad := sorted({str(c) for c in cases} - known):
            out.append(f"finding {i}: {', '.join(bad[:3])} is not a case of the suite")
    return out


def merge(ledger: list[dict], report: dict, qa: Path, round_no: int) -> None:
    """Add a review's findings to the ledger, and settle the earlier ones it confirms. An earlier finding the reviewer
    says nothing about stays open: silence is not a confirmation."""
    earlier = {str(e.get("id")): e for e in report.get("earlier") or [] if isinstance(e, dict)}
    for row in ledger:
        said = earlier.get(row["id"])
        if row["state"] == OPEN and row.get("action") and said and said.get("state") == "closed":
            row["state"] = REJECTED if row["action"] == "rejected" else FIXED
        elif row["state"] == OPEN and said and said.get("why"):
            row["still_open"] = str(said["why"])
    for i, f in enumerate(report["findings"], 1):
        ledger.append({"id": f"R{round_no}-{i}", "round": round_no, "state": OPEN if proven(f, qa) else UNPROVEN,
                       **{k: f.get(k) for k in ("severity", "cases", "problem", "evidence", "fix")}})


def checker_findings(failures: list[str], known: set[str]) -> list[dict]:
    """What the rules in code say about a suite written before them, as findings: a fix has to clear those too."""
    def named(text):
        return [c for c in dict.fromkeys(re.findall(r"\bTC(?:-[A-Z0-9]+)+-\d+\b", text)) if c in known]

    return [{"id": f"C-{i}", "round": 0, "state": OPEN, "severity": "major", "problem": text, "evidence": [],
             "fix": "as the text says", "cases": named(text)} for i, text in enumerate(failures, 1)]


def _rows(files: dict[str, str], name: str) -> dict:
    data = json.loads(files.get(name) or ("[]" if name in ("cases", "scenarios") else "{}"))
    return {str(r.get("id")): r for r in data} if isinstance(data, list) else data


def changed_cases(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """The cases that differ, are new or are gone."""
    a, b = _rows(before, "cases"), _rows(after, "cases")
    return sorted(k for k in {*a, *b} if a.get(k) != b.get(k))


def keep_to_the_findings(before: dict[str, str], after: dict[str, str], flagged: set[str]) -> tuple[str, list[str]]:
    """The fixed `cases.json` with every case nobody asked to change put back -> (text, the ids put back).

    A case may also follow its test user or its page when that one changed, and a new case may be added."""
    old, new = _rows(before, "cases"), _rows(after, "cases")
    moved = {k for name in ("personas", "setups") for a, b in [(_rows(before, name), _rows(after, name))]
             for k in {*a, *b} if a.get(k) != b.get(k)}
    out, undone = [], []
    for cid, row in new.items():
        was = old.get(cid)
        free = was is None or cid in flagged or moved & {str(was.get("persona")), str(was.get("page_setup"))}
        if was is not None and row != was and not free:
            undone.append(cid)
            row = was
        out.append(row)
    for cid, was in old.items():
        if cid not in new and cid not in flagged:
            undone.append(cid)
            out.append(was)
    return json.dumps(out, indent=2, ensure_ascii=False) + "\n", sorted(undone)


def todo(ledger: list[dict]) -> list[dict]:
    """What a fixer may still work on: open, and not left to a person."""
    return [r for r in ledger if r["state"] == OPEN and not r.get("for_a_person")]


def put_paths_back(before: dict[str, str], after: dict[str, str], shapes: list[dict]) -> tuple[dict[str, str],
                                                                                              dict[str, list[str]]]:
    """A fix may not move where a response is read on a guess: every such move that no source shows is put back.

    In the first trial a reviewer read `response.data.data` as `body.data.data`, and a right path became a wrong one in
    the check 17 cases depend on. -> (the files to write, {case or test user: what was put back})"""
    files, undone = {}, {}
    for name in ("cases", "personas"):
        old, new = _rows(before, name), _rows(after, name)
        rows = {}
        for rid, row in new.items():
            was = old.get(rid)
            rows[rid] = row
            if isinstance(was, dict) and isinstance(row, dict) and was != row:
                rows[rid], moves = response_paths.put_back(was, row, shapes)
                if moves:
                    undone[rid] = moves
        if rows != new:
            files[name] = json.dumps(list(rows.values()) if name == "cases" else rows, indent=2,
                                     ensure_ascii=False) + "\n"
    return files, undone


def leave_to_a_person(ledger: list[dict], undone: dict[str, list[str]], cases: dict[str, dict]) -> None:
    """The findings that asked for a move that was put back stay open, and no fixer gets them again."""
    touched = {cid for cid, c in cases.items() if cid in undone or str(c.get("persona")) in undone}
    moves = "; ".join(dict.fromkeys(m for ms in undone.values() for m in ms))
    for r in todo(ledger):
        asks = f"{r.get('problem')} {r.get('fix')}"
        named = any(re.search(rf"\b{re.escape(k)}\b", asks) for k in undone)
        if r["round"] and (named or touched & {str(c) for c in r["cases"] or []}) \
                and re.search(r"\b(?:body|data)\.\w", asks):
            r["for_a_person"], r["action"] = True, ""
            r["note"] = f"no source shows the new place, so it was put back ({moves}): ask the API's developers"


RE_ASSERT = re.compile(r"\bAssert\s+body\.(?:data\.)?(\S+)\s+(.+)")
RE_ABSENT = re.compile(r"(?:==\s*null\b|is\s+(?:absent|empty|not present)\b)", re.I)


def _reversed(old: dict, new: dict) -> str:
    """The field that had to be there and now must not be, or the other way round, else ""."""
    def expects(row):
        said: dict[str, set[bool]] = {}
        for path, rest in RE_ASSERT.findall(str(row.get("steps") or "")):
            said.setdefault(path, set()).add(bool(RE_ABSENT.match(rest)))
        return said
    was, now = expects(old), expects(new)
    return next((p for p in was if p in now and len(was[p]) == 1 and was[p].isdisjoint(now[p])), "")


def keep_the_meaning(before: dict[str, str], after: dict[str, str], refused: list[str]) -> tuple[str, dict, dict]:
    """A fix may not turn what a case expects into its opposite, or make a case that ran on its own a manual one.

    Such a case is put back, unless the gate refused it as it was: then the change stays, since the old case is known
    to be wrong. A person decides on both. -> (cases.json, {id: why it was put back}, {id: why a person must look})"""
    old, new = _rows(before, "cases"), _rows(after, "cases")
    told = "\n".join(refused)
    back, look, out = {}, {}, []
    for cid, row in new.items():
        was, why = old.get(cid), ""
        if was and (field := _reversed(was, row)):
            why = f"a fix reversed what the case expects of `{field}`"
        elif was and row.get("execution") == "manual" and was.get("execution") != "manual":
            why = f"a fix made the case manual, and it ran on its own before (`{was.get('execution')}`)"
        if why and re.search(rf"{re.escape(cid)}(?![\w-])", told):
            look[cid] = why
        elif why:
            back[cid], row = why, was
        out.append(row)
    return json.dumps(out, indent=2, ensure_ascii=False) + "\n", back, look


def for_a_person(ledger: list[dict], round_no: int, back: dict[str, str], look: dict[str, str]) -> None:
    """What `keep_the_meaning` found, as open findings that no fixer gets."""
    for r in todo(ledger):
        ids = {str(c) for c in r["cases"] or []}
        if r["round"] and ids and ids <= set(back):
            r["for_a_person"], r["action"] = True, ""
            r["note"] = f"{'; '.join(dict.fromkeys(back[i] for i in sorted(ids)))}: put back, a person decides"
    n = 0
    for found, end, fix in ((back, "it was put back", "Read the finding about this case, and change it by hand if the "
                                                      "sources agree with it."),
                            (look, "the change was kept, because the old case was refused by the checks",
                             "Check that the case still tests the same thing, or give it a way to run on its own.")):
        for why in dict.fromkeys(found.values()):
            n += 1
            ledger.append({"id": f"P{round_no}-{n}", "round": round_no, "severity": "major", "state": OPEN,
                           "cases": [c for c, w in found.items() if w == why], "problem": f"{why}; {end}", "fix": fix,
                           "evidence": [], "for_a_person": True, "action": "", "note": ""})


def report(ledger: list[dict]) -> str:
    """What a person has to look at, as a page: what is open, and what the reviewer said without a proof that holds."""
    lines = ["# Review findings for a person", ""]
    for state, title, why in (
            (OPEN, "Still open", "The cycle could not settle these."),
            (UNPROVEN, "Not proven", "A quote was not word for word in the file it names, so nothing was changed. "
                                     "The finding can still be right: read it.")):
        rows = [r for r in ledger if r["state"] == state]
        lines += [f"## {title}: {len(rows)}", "", why, ""] if rows else []
        for r in rows:
            where = ", ".join(map(str, r["cases"] or [])) or "a missing case"
            lines += [f"- **{r['id']}, {r['severity']}** ({where}): {r['problem']}", f"  - Suggested: {r['fix']}"]
            lines += [f"  - {r[k]}" for k in ("note", "still_open") if r.get(k)]
        lines += [""] if rows else []
    return "\n".join(lines if len(lines) > 2 else [*lines, "Nothing is left to look at.", ""])


def note_open(cases: list[dict], ledger: list[dict]) -> list[dict]:
    """Every serious finding that is open or not proven is written on its cases, where the person who approves them
    reads it."""
    told: dict[str, list[str]] = {}
    for row in ledger:
        if row["state"] in (OPEN, UNPROVEN) and row["severity"] in SERIOUS:
            text = f"{row['severity']}: {row['problem']}".replace("[", "(").replace("]", ")")
            for cid in row["cases"] or []:
                told.setdefault(str(cid), []).append(f"{row['state'].capitalize()} review finding: {text}")
    out = []
    for c in cases:
        comment = RE_NOTE.sub("", str(c.get("qa_comment") or ""))
        notes = "".join(f" [{t}]" for t in told.get(str(c.get("id")), []))
        out.append({**c, "qa_comment": (comment + notes).strip()} if notes or comment != (c.get("qa_comment") or "")
                   else c)
    return out


def tally(ledger: list[dict]) -> dict:
    return {state: {s: sum(r["state"] == state and r["severity"] == s for r in ledger) for s in SEVERITIES}
            for state in (FIXED, REJECTED, OPEN, UNPROVEN)}
