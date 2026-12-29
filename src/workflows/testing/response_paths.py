"""Where a response keeps its fields: what the sources say, and which reads of a suite do not agree with it.

A case that reads `body.widgets` where the service answers `{"data": {"widgets": …}}` is blocked on a correct product.
Nobody has to guess the wrapper when a source shows it. Three kinds of source count, the first that speaks for a route:
the brief (`GET /v5/profile` … `body.data.widgets`), a sample response in the contract, and how the contract says a UI
reads it (`response.data.data`: in a web client `response.data` is the body, so that object is `body.data`).
"""

from __future__ import annotations

import json
import re

from .be_spec import RE_BODYPATH

#: The keys services wrap an answer in. Nothing else is a wrapper: `body.id` and `body.patient.id` are two fields.
WRAPPERS = ("data", "result", "response", "payload")
RE_ROUTE = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE)\b\s+`?(/[^\s`\"')\]]+)")
RE_STATUS = re.compile(r"\bstatus\b\D{0,12}\b([1-5]\d\d)\b", re.I)
RE_UI_READS = re.compile(r"\bresponse\.data((?:\.\w+)+)")
RE_QUOTED_REF = re.compile(r"\bbody\.(\S+)\s*==\s*[\"'](\{\{[^{}]+\}\})[\"']\s*\.?\s*$")
RE_UI = re.compile(r"\b(?:UI|client|front[- ]?end|web app|admin app|axios)\b", re.I)


def shape(path: str) -> str:
    """A route with every id written the same way."""
    return re.sub(r"\{+[^{}]*\}+|<\w+>", "{}", path.split("?")[0]).rstrip("/.,;:")


def _same(a: str, b: str) -> bool:
    x, y = a.split("/"), b.split("/")
    return len(x) == len(y) and all(p == q or "{}" in (p, q) for p, q in zip(x, y, strict=True))


def segments(path: str) -> tuple[str, ...]:
    """`data.rows.0.columns[no=1].x` -> (data, rows, columns, x): the names, without which item."""
    return tuple(s for s in re.sub(r"\[[^\]]*\]", "", path).strip(".").split(".") if s and not s.isdigit())


def reads(text: str) -> list[tuple[str, str]]:
    """(route, path as written) for every `body.…` a case or a check reads from an answer that is not an error."""
    out, route, held, status = [], "", [], 0

    def close():
        if route and status < 400:
            out.extend((route, p) for p in held)

    for line in text.split("\n"):
        at = 0
        if m := RE_ROUTE.search(line):
            close()
            route, held, status, at = shape(m.group(1)), [], 0, m.end()
        if not status and (s := RE_STATUS.search(line, at)):
            status = int(s.group(1))
        held += [m.group(1).rstrip(".") for m in RE_BODYPATH.finditer(line, at)]
    close()
    return out


def _sections(contract: str) -> list[tuple[list[str], str]]:
    """(the routes a heading names, the text under it), for each heading that names one."""
    parts = re.split(r"(?m)^(?=#+ )", contract)
    return [(routes, p) for p in parts
            if (routes := [shape(r) for r in RE_ROUTE.findall(p.split("\n", 1)[0])])]


def source_shapes(contract: str, brief: str = "") -> list[dict]:
    """What each source says about a route -> [{"routes", "from", "paths" | "samples" | "object"}], best first."""
    out = []
    for para in (brief or "").splitlines():
        paths = [segments(p) for p in RE_BODYPATH.findall(para)]
        if paths and (routes := [shape(r) for r in RE_ROUTE.findall(para)]):
            out.append({"routes": routes, "from": "the brief", "paths": [list(p) for p in paths]})
    for routes, text in _sections(contract or ""):
        samples = []
        for m in re.finditer(r"```json(.*?)```", text, re.S):
            said = re.findall(r"\b(request|response)\b", text[:m.start()].rstrip().rsplit("\n", 1)[-1], re.I)
            try:
                sample = json.loads(m.group(1)) if said and said[0].lower() == "response" else None
            except ValueError:
                continue
            samples += [sample] if isinstance(sample, dict) else []
        if samples:
            out.append({"routes": routes, "from": "the contract's sample response", "samples": samples})
        for sentence in re.split(r"(?<=[.!?])\s", text):
            if (m := RE_UI_READS.search(sentence)) and RE_UI.search(sentence):
                out.append({"routes": routes, "from": f"the contract (`{m.group(0)}` in a web client)",
                            "object": list(segments(m.group(1)))})
    return out


def number_fields(contract: str) -> list[dict]:
    """The fields each route's samples only ever show as a bare number -> [{"routes", "fields"}]."""
    out = []
    for routes, text in _sections(contract or ""):
        shown: dict[str, set[bool]] = {}
        for block in re.findall(r"```json(.*?)```", text, re.S):
            for name, value in re.findall(r'"(\w+)"\s*:\s*("|-?\d|[\[{])', block):
                if value not in "[{":
                    shown.setdefault(name, set()).add(value != '"')
        if fields := {n for n, kinds in shown.items() if kinds == {True}}:
            out.append({"routes": routes, "fields": fields})
    return out


def text_for_number(rows: dict[str, dict], numbers: list[dict]) -> list[str]:
    """A value from a test user or a page compared as text with a field the contract shows as a number: never equal."""
    hits: dict[tuple[str, str], list[str]] = {}
    for rid, row in rows.items():
        route = ""
        for line in row_text(row).split("\n"):
            if m := RE_ROUTE.search(line):
                route = shape(m.group(1))
            if (m := RE_QUOTED_REF.search(line)) and (segs := segments(m.group(1))) and any(
                    segs[-1] in n["fields"] and any(_same(route, r) for r in n["routes"]) for n in numbers):
                hits.setdefault((route, m.group(2)), []).append(rid)
    return [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: compares a field of {route} with "
            f'"{ref}" as text, but the contract shows that field as a number, so they are never equal — write {ref} '
            f"without quotes ({', '.join(ids)})"
            for (route, ref), found in hits.items() for ids in [list(dict.fromkeys(found))]]


def _about(route: str, shapes: list[dict]) -> dict:
    return next((s for s in shapes if any(_same(route, r) for r in s["routes"])), {})


def _in_sample(value, path: tuple[str, ...]) -> bool:
    if not path:
        return True
    if isinstance(value, list):
        return any(_in_sample(v, path) for v in value)
    return isinstance(value, dict) and path[0] in value and _in_sample(value[path[0]], path[1:])


def right_path(route: str, path: str, shapes: list[dict]) -> tuple[str, str]:
    """(where the sources put what this path reads, which source) when it is not where the path looks, else ("", "")."""
    told, segs = _about(route, shapes), segments(path)
    if not told or not segs:
        return "", ""
    if paths := told.get("paths"):
        tops = {p[0] for p in paths}
        if len(tops) == 1 and (top := next(iter(tops))) in WRAPPERS and len(paths[0]) > 1 and segs[0] != top \
                and (len(paths) > 1 or segs[0] == paths[0][1]):
            return f"{top}.{path}", told["from"]
    elif samples := told.get("samples"):
        for s in samples if not any(segs[0] in s for s in samples) else ():
            for top in WRAPPERS:
                if isinstance(s.get(top), dict) and segs[0] in s[top]:
                    return f"{top}.{path}", told["from"]
    elif (obj := tuple(told.get("object") or ())) and segs[:len(obj) + 1] == (*obj, obj[-1]):
        return path.split(".", 1)[1], told["from"]
    return "", ""


def stated(route: str, path: str, shapes: list[dict]) -> bool:
    """True when a source shows that this route's answer has the field there."""
    told, segs = _about(route, shapes), segments(path)
    if paths := told.get("paths"):
        return segs[:1] in {tuple(p[:1]) for p in paths}
    if samples := told.get("samples"):
        return any(_in_sample(s, segs) for s in samples)
    obj = tuple(told.get("object") or ())
    return bool(obj) and segs[:len(obj)] == obj and segs[:len(obj) + 1] != (*obj, obj[-1])


def row_text(row: dict) -> str:
    """The part of a case or a test user that is executed."""
    return str(row.get("steps") or row.get("check") or "")


def misplaced(rows: dict[str, dict], shapes: list[dict]) -> list[str]:
    """Reads that look in another place than the source says, and one field read at two depths of the same answer."""
    wrong: dict[tuple[str, str, str], dict[str, list[str]]] = {}
    seen: dict[str, dict[tuple[str, ...], list[str]]] = {}
    for rid, row in rows.items():
        for route, path in reads(row_text(row)):
            right, source = right_path(route, path, shapes)
            if right:
                a, b = segments(path), segments(right)
                deeper = len(b) > len(a)
                key = (route, "body." if deeper else f"body.{a[0]}.{a[1]}.",
                       f"body.{b[0]}." if deeper else f"body.{a[0]}.")
                told = wrong.setdefault(key, {}).setdefault(source, [])
                if rid not in told:
                    told.append(rid)
            elif not _about(route, shapes) and rid not in (ids := seen.setdefault(route, {}).setdefault(
                    segments(path), [])):
                ids.append(rid)
    out = [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: reads the answer of {route} at "
           f"`{looks}…`, but {source} puts the fields at `{right}…` — read them there ({', '.join(ids)})"
           for (route, looks, right), by in wrong.items() for source, ids in by.items()]
    for route, paths in seen.items():
        for deep, ids in paths.items():
            if deep[0] in WRAPPERS and len(deep) > 1 and deep[1:] != deep[:1] and deep[1:] in paths:
                both = list(dict.fromkeys([*paths[deep[1:]], *ids]))
                out.append(f"{both[0]}{f' and {len(both) - 1} more' if len(both) > 1 else ''}: {route} is read at "
                           f"`body.{'.'.join(deep)}` and at `body.{'.'.join(deep[1:])}`, and only one can be there "
                           f"({', '.join(both)}) — use the one a source shows, else ask in open_questions.json")
                break
    return out


def put_back(old: dict, new: dict, shapes: list[dict]) -> tuple[dict, list[str]]:
    """The row with every read that was moved in or out of a wrapper put where it was, unless a source shows the new
    place -> (row, what was put back). A read a source calls wrong is never put back."""
    was = {(r, segments(p)) for r, p in reads(row_text(old))}
    now = {(r, segments(p)) for r, p in reads(row_text(new))}
    key = "steps" if new.get("steps") else "check"
    text, undone = row_text(new), []
    for route, path in dict.fromkeys(reads(text)):
        segs = segments(path)
        if (route, segs) in was or stated(route, path, shapes):
            continue
        back = ""
        if segs[0] in WRAPPERS and (route, segs[1:]) in was - now:
            back = path.split(".", 1)[1] if "." in path else ""
        else:
            back = next((f"{w}.{path}" for w in WRAPPERS if (route, (w, *segs)) in was - now), "")
        if back and not right_path(route, back, shapes)[0]:
            text = re.sub(rf"\bbody\.{re.escape(path)}(?![\w\[]|\.\w)", lambda _, b=back: f"body.{b}", text)
            undone.append(f"body.{path} -> body.{back}")
    return ({**new, key: text}, undone) if undone else (new, [])
