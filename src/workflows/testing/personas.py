"""Personas — the few test users a suite needs, and the values its steps borrow from them.

One captured curl used to be the identity of every `http` case, so a case written for a guest, or for a user
with no patients, ran as whoever captured the curl. A case now names its persona. The generator writes
`qa/personas.json` (who is needed, never who it is); the team fills a copy — a captured curl per persona and
its real ids — and passes it as `--personas`. Steps refer to an id as `{{P2.candidate_id}}`, so no case
carries a made-up id and nothing has to be regenerated when the real one arrives.

    {"P2": {"label": "Family-member default, no Self patient", "states": ["..."],
            "ids": {"candidate_id": ""}, "check": "1. Send GET /x\\n2. Require body.y == ...",
            "single_use": false, "owner": "", "curl": ""}}

JSON, not YAML: O1 has no YAML dependency and the executor has to read this file. `curl` is a PATH to a captured
curl. No password, OTP or cookie belongs in the file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

RE_PERSONA_ID = re.compile(r"^P\d{1,2}$")
#: `{{P2.candidate_id}}` — a value the persona supplies at run time.
RE_REF = re.compile(r"\{\{\s*(P\d{1,2})\.([A-Za-z_]\w*)\s*\}\}")
#: A credential must never be typed into this file.
SECRET_KEYS = ("otp", "password", "token", "cookie", "secret")


def load(path: str | Path | None) -> dict[str, dict]:
    """The personas in a file, {} when there is no file. A file that exists and is broken raises ValueError:
    running every case as nobody is not a fallback anyone asked for."""
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError(f"{p}: expected an object of personas, {{\"P1\": {{...}}}}")
    return data


def merge(suite: dict[str, dict], supplied: dict[str, dict]) -> dict[str, dict]:
    """The suite's personas with what the team filled in on top. An empty supplied value never erases."""
    out = {k: dict(v) for k, v in suite.items()}
    for pid, row in supplied.items():
        base = out.setdefault(pid, {})
        ids = {**(base.get("ids") or {}), **{k: v for k, v in (row.get("ids") or {}).items() if v != ""}}
        base.update({k: v for k, v in row.items() if k != "ids" and v not in ("", None, [])})
        base["ids"] = ids
    return out


def fill(text: str, personas: dict[str, dict]) -> tuple[str, list[str]]:
    """`text` with every `{{P.id}}` replaced -> (text, the refs that have no value yet)."""
    missing: list[str] = []

    def sub(m: re.Match) -> str:
        value = (personas.get(m.group(1), {}).get("ids") or {}).get(m.group(2), "")
        if value in ("", None):
            missing.append(f"{m.group(1)}.{m.group(2)}")
            return m.group(0)
        return str(value)

    return RE_REF.sub(sub, text or ""), sorted(set(missing))


def _curl_shaped(value) -> bool:
    return bool(re.match(r"\s*curl\s", str(value or "")))


def validate(personas, cases: list[dict]) -> list[str]:
    """The gate on the generator's `qa/personas.json` against its suite. [] = pass."""
    if not isinstance(personas, dict):
        return ["qa/personas.json is not a JSON object of personas"]
    out: list[str] = []
    for pid, row in personas.items():
        if not RE_PERSONA_ID.match(str(pid)):
            out.append(f"personas.json: {pid!r} is not a persona id (P1, P2, …)")
        if not isinstance(row, dict):
            out.append(f"personas.json {pid}: not an object")
            continue
        for field in ("label", "states"):
            if not row.get(field):
                out.append(f"personas.json {pid}: `{field}` is empty")
        if not isinstance(row.get("ids") or {}, dict):
            out.append(f"personas.json {pid}: `ids` must be an object of name -> value")
        for key in row:
            if str(key).lower() in SECRET_KEYS:
                out.append(f"personas.json {pid}: remove {key!r} — no credential belongs in this file")
        if _curl_shaped(row.get("curl")):
            out.append(f"personas.json {pid}: `curl` is the path of a file, never the curl itself")
    used: set[str] = set()
    for c in cases:
        cid, pid = c.get("id"), str(c.get("persona") or "")
        if pid:
            used.add(pid)
            if pid not in personas:
                out.append(f"{cid}: persona {pid!r} is not in qa/personas.json")
        for ref_pid, name in RE_REF.findall(str(c.get("steps") or "")):
            row = personas.get(ref_pid)
            if not isinstance(row, dict) or name not in (row.get("ids") or {}):
                out.append(f"{cid}: {{{{{ref_pid}.{name}}}}} is not declared under personas.json {ref_pid}.ids")
            used.add(ref_pid)
    out += [f"personas.json {pid}: no case uses it — remove it" for pid in personas if pid not in used]
    return out
