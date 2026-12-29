"""Where a test user's own values come from: value name -> a GET route and how to pick it. One reviewed file a service.

    {"patient_id": {"get": "/v4/user/patients", "list": ["patients", "data"], "where": {"source": "profile"},
                    "pick": ["id"], "is": "the Self patient"}}

`list` and `pick` name the places to look, first match wins ("" = the whole answer). `where` chooses the row; `none`
says a row like that must NOT be there. `row` is for an answer that holds the one record itself, where null means the
user has none (`"row": ["data.patient", "patient"]`). `as` translates a value and `one_of` limits it. `is` says in
words whose value it is, for the message when the user has none. A file of the same name under
`<accounts folder>/values/` adds to the shipped one and wins over it: that is where an entry a person has confirmed is
saved.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..be_execute import dig, is_missing

HERE = Path(__file__).parent
#: What is wrong when a value cannot be read: the user has not got it, is in another state, or the answer is not the
#: shape the entry describes.
MISSING, STATE, SHAPE = "missing value", "wrong state", "unreadable answer"


def slug(service: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(service or "").lower()).strip("-")


def load(service: str, folder: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    name = slug(service)
    for path in (HERE / f"{name}.json", Path(folder) / "values" / f"{name}.json") if name else ():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} is not valid JSON (line {exc.lineno}): {exc.msg}") from None
        rows = {k: v for k, v in data.items() if not k.startswith("_")} if isinstance(data, dict) else {"": None}
        for value, entry in rows.items():
            if not isinstance(entry, dict) or not str(entry.get("get") or "").startswith("/") or not entry.get("pick"):
                raise ValueError(f"{path}: {value or 'the file'} needs `get` (a GET route) and `pick` (the field)")
        out.update(rows)
    return out


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _same(a, b) -> bool:
    return a.lower() == b.lower() if isinstance(a, str) and isinstance(b, str) else a == b


def _fits(row: dict, want: dict) -> bool:
    return all(_same(row.get(k), v) for k, v in want.items())


def _keys(payload) -> str:
    return ", ".join(sorted(map(str, payload))[:12]) if isinstance(payload, dict) else type(payload).__name__


def pick(entry: dict, payload) -> tuple[object, str, str]:
    """One value out of an answer -> (value, "", "") or (None, what kind of problem, why). `why` quotes field names of
    the answer, never its values."""
    who = entry.get("is") or "the record"
    row = payload
    if "row" in entry:
        found = [v for p in as_list(entry["row"]) if not is_missing(v := dig(payload, p))]
        if not found or not isinstance(found[0], dict | None):
            return None, SHAPE, f"{entry['get']} has no record where the value list looks (it has: {_keys(payload)})"
        if not found[0]:
            return None, STATE, f"this user has no {who.removeprefix('the ')}"
        row = found[0]
    if "list" in entry:
        found = [payload if p == "" else dig(payload, p) for p in as_list(entry["list"])]
        rows = next((f for f in found if isinstance(f, list)), None)
        if rows is None:
            return None, SHAPE, f"{entry['get']} has no list where the value list looks (it has: {_keys(payload)})"
        rows = [r for r in rows if isinstance(r, dict)]
        asked = {**entry.get("where", {}), **entry.get("none", {})}
        unknown = [k for k in asked if rows and not any(k in r for r in rows)]
        if unknown:
            return None, SHAPE, f"no row of {entry['get']} has `{unknown[0]}` (they have: {_keys(rows[0])})"
        if entry.get("none") and any(_fits(r, entry["none"]) for r in rows):
            return None, STATE, f"{who} cannot be read: this user already has a record with {_words(entry['none'])}"
        row = next((r for r in rows if _fits(r, entry.get("where", {}))), None)
        if row is None:
            return None, STATE, f"this user has no {who.removeprefix('the ')} ({_words(entry.get('where', {}))})"
    got = [v for p in as_list(entry["pick"]) if not is_missing(v := dig(row, p))]
    if not got:
        return None, SHAPE, f"{entry['get']} has no `{as_list(entry['pick'])[0]}` (it has: {_keys(row)})"
    value = got[0]
    if value in (None, "", [], {}):
        return None, MISSING, f"{who} has no `{as_list(entry['pick'])[0]}` saved"
    value = entry.get("as", {}).get(str(value), entry.get("as", {}).get(str(value).lower(), value))
    if entry.get("one_of") and value not in entry["one_of"]:
        return None, SHAPE, f"`{as_list(entry['pick'])[0]}` is not one of {', '.join(map(str, entry['one_of']))}"
    return value, "", ""


def _words(want: dict) -> str:
    return " and ".join(f"{k} = {json.dumps(v)}" for k, v in want.items()) or "any"
