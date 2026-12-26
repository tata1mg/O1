"""Case ids that are free in the store the suite is going to.

Every generated suite numbers its cases from 01, and QSphere finds a case by its id. The profile suite of
2026-12-25 shared 26 ids with approved cases that test something else: an upload would have kept the old cases, and a
result for the new one would have been recorded on the old one. So before an upload, a case whose id belongs to
another case takes the next free number. The same case keeps its id, whoever reviewed it.
"""

from __future__ import annotations

import re
from pathlib import Path

#: The run's own files that name cases. `qa/sources` and the parts are inputs, and `store.json` is about to be written.
FILES = ("*.json", "*.md", "review/done.json")
NOT = ("store.json", "sources.json")


def plain_title(title, extid: str) -> str:
    """The title without the id QSphere shows in front of it."""
    text = str(title or "").strip()
    return text.removeprefix(f"[{extid}]").strip() if extid else text


def _words(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _same(case: dict, row: dict) -> bool:
    """The same case: its title, or its steps (a reviewer may have reworded one of the two)."""
    extid, steps = str(case.get("id") or ""), _words(row.get("steps"))
    return _words(case.get("title")) == _words(plain_title(row.get("title"), extid)) or \
        bool(steps) and steps == _words(case.get("steps"))


def clashes(cases: list[dict], used: dict[str, list[dict]]) -> dict[str, str]:
    """{id: free id} for each case whose id another case already has. `used` is {id: the cases that have it}, each
    with its `title` and `steps`."""
    ids = [str(c.get("id") or "") for c in cases]
    top: dict[str, int] = {}
    for extid in (*ids, *used):
        head, _, number = extid.rpartition("-")
        if head and number.isdigit():
            top[head] = max(top.get(head, 0), int(number))
    out = {}
    for case, extid in zip(cases, ids, strict=True):
        rows, head = used.get(extid) or [], extid.rpartition("-")[0]
        if rows and head in top and not any(_same(case, r) for r in rows):
            top[head] += 1
            out[extid] = f"{head}-{top[head]:02d}"
    return out


def rename(text: str, ids: dict[str, str]) -> str:
    """`text` with each case id, and the scenario id that goes with it, changed. One pass: a new id is never
    changed again."""
    if not ids:
        return text
    tails = {old[3:]: new[3:] for old, new in ids.items()}
    pattern = re.compile(r"(?<![\w-])(T[CS]-)(" + "|".join(map(re.escape, tails)) + r")(?![\w]|-\w)")
    return pattern.sub(lambda m: m.group(1) + tails[m.group(2)], text)


def rename_files(qa: Path, ids: dict[str, str]) -> list[str]:
    """Change the ids in every file of the suite -> the names of the files that changed."""
    changed = []
    for path in sorted({p for pattern in FILES for p in qa.glob(pattern)}):
        if path.name in NOT:
            continue
        text = path.read_text(encoding="utf-8")
        if (new := rename(text, ids)) != text:
            path.write_text(new, encoding="utf-8")
            changed.append(path.name)
    return changed
