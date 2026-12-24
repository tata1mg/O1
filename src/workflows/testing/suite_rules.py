"""Rules a generated suite must meet so its cases run unattended — beyond shape (`schema`) and grammar (`be_spec`).

Each one is a defect two QA reviews found in the PROFILE-PAGE-REVAMP-DMG suite (2026-12-18): cases that passed
as the wrong client, cases whose real check was "confirmed manually" in the expected result, notes written as
tests, cases that broke each other on a shared account. A review comment only fixes one suite; a gate fixes the
next one. Every failure names the case and says what to write instead — it goes back to the generator.
"""

from __future__ import annotations

import re

from . import personas as personas_mod
from .schema import BASIS_ENUM, depends_on

RE_HEADER_NAME = re.compile(r"\bX-[A-Za-z][A-Za-z-]+", re.I)
RE_BY_HAND = re.compile(r"\bmanual(?:ly)?\b|\bby hand\b|\bscann(?:ing|ed)\b|\bby eye\b", re.I)
RE_NOTE = re.compile(
    r"\bno fixed\b|\bwithout asserting\b|\b(?:document|record)s?\s+(?:the\s+)?(?:actual|observed)\b", re.I)
RE_NOTE_TITLE = re.compile(r"^\s*document\b|\bdocument(?:s|ed)?\s+(?:the\s+)?actual\b", re.I)
RE_HTTP_CODE = re.compile(r"\b(?:HTTP\s*)?[45]\d\d\b(?!\s*(?:px|ms|x\d|items|characters))")
RE_ADMIN_STEP = re.compile(r"^\s*\d+\.\s*(?:navigate|go|open|visit)\b.*"
                           r"\b(?:DMG|unified-admin|admin (?:panel|tool|ui|console))",
                           re.I | re.M)
RE_PLACEHOLDER = re.compile(r"<[a-z][\w .-]{1,40}>", re.I)
RE_WIDGET_TYPE = re.compile(r"\.\d+\.type$")
WRITES = ("POST", "PUT", "PATCH", "DELETE")


def _proves_nothing(check: dict) -> bool:
    """An assertion any healthy answer passes: a top-level key that exists, or the envelope's own success flag."""
    path = check["path"]
    if path.rsplit(".", 1)[-1] in ("is_success", "success"):
        return True
    return "." not in path and "[" not in path and bool(check.get("present") or check.get("non_empty"))


def _absence(check: dict) -> bool:
    return "equals" in check and check["equals"] is None


def http_case(case: dict, entry: dict, users: dict) -> list[str]:
    """The rules for one `execution: http` case and the spec entry its steps parse to."""
    cid, out = case.get("id"), []
    sent = {h.lower() for r in (entry, entry.get("setup") or {}) for h in (r.get("headers") or {})}
    unsent = sorted({h for h in RE_HEADER_NAME.findall(str(case.get("test_data") or "")) if h.lower() not in sent})
    if unsent and not entry.get("no_auth"):
        out.append(f"{cid}: Test Data names {', '.join(unsent)} but the request does not send it — put it on step 1: "
                   f"`with headers {{\"{unsent[0]}\": \"…\"}}`")
    if RE_BY_HAND.search(str(case.get("expected") or "")):
        out.append(f"{cid}: the expected result asks for a check by hand, which an http run never does — write it as "
                   f"an Assert step (`[key=value]` selectors, `== null` for absent, `is empty`), or tag it manual")
    checks = entry.get("assert") or []
    if checks and all(_proves_nothing(c) for c in checks):
        out.append(f"{cid}: its only body checks ({', '.join(c['path'] for c in checks)}) pass on any healthy "
                   f"response — assert the field this case is about")
    if checks and all(_absence(c) for c in checks) and not entry.get("require"):
        out.append(f"{cid}: it only checks that something is absent — also assert something the response must "
                   f"contain, or an empty response passes")
    pid = str(case.get("persona") or "")
    if not pid and not entry.get("no_auth"):
        out.append(f"{cid}: no `persona` — name the test user it runs as, or write the request `without auth`")
    if entry.get("method") in WRITES and 200 <= int(entry.get("expect_status") or 0) < 300 \
            and "cleanup" not in entry and not (users.get(pid) or {}).get("single_use"):
        out.append(f"{cid}: it changes data and leaves it changed — add `Cleanup: Send PUT …` with the old value, or "
                   f"give it a persona with \"single_use\": true when the change cannot be undone")
    left = RE_PLACEHOLDER.findall(str(case.get("steps") or ""))
    if left:
        out.append(f"{cid}: {', '.join(sorted(set(left)))} in an http step can never run — use a persona id, "
                   f"`{{{{P1.name}}}}`, declared in qa/personas.json")
    return out


def any_case(case: dict) -> list[str]:
    cid, out = case.get("id"), []
    if case.get("basis") not in BASIS_ENUM:
        out.append(f"{cid}: basis={case.get('basis')!r} — name the document the expected result comes from, one of "
                   f"{list(BASIS_ENUM)}")
    if RE_NOTE_TITLE.search(str(case.get("title") or "")) or \
            RE_NOTE.search(f"{case.get('expected') or ''}\n{case.get('steps') or ''}"):
        out.append(f"{cid}: this is a note, not a test — it has no pass or fail. Test the part a source gives an "
                   f"answer for; put the rest in qa/open_questions.json")
    if case.get("surface") == "admin":
        code = RE_HTTP_CODE.search(f"{case.get('title') or ''}\n{case.get('expected') or ''}")
        if code and case.get("execution") == "ui":
            out.append(f"{cid}: a person using the admin tool cannot see HTTP {code.group(0)} — expect the message "
                       f"on the screen")
    elif case.get("surface") == "web" and RE_ADMIN_STEP.search(str(case.get("steps") or "")):
        out.append(f"{cid}: its steps open the admin tool, so its surface is `admin`, not `web` — a web runner would "
                   f"open the customer site")
    if case.get("needs") not in (None, "", "route-confirmation"):
        out.append(f"{cid}: needs={case.get('needs')!r} — the only value is \"route-confirmation\"")
    return out


def dependencies(cases: list[dict]) -> list[str]:
    ids = {str(c.get("id")): c for c in cases}
    out = []
    for cid, c in ids.items():
        for dep in depends_on(c):
            if dep not in ids:
                out.append(f"{cid}: depends_on {dep}, which is not a case in the suite")
            elif c.get("execution") == "http" and ids[dep].get("execution") != "http":
                out.append(f"{cid}: depends_on {dep}, which is {ids[dep].get('execution')} — an http run cannot run it "
                           f"first. Describe the state it leaves as a page setup or a persona instead")
        seen, todo = set(), depends_on(c)
        while todo:
            d = todo.pop()
            if d == cid:
                out.append(f"{cid}: depends on itself through {', '.join(sorted(seen)) or cid}")
                break
            if d in ids and d not in seen:
                seen.add(d)
                todo += depends_on(ids[d])
    return out


def page_setups(cases: list[dict], entries: dict[str, dict], setups) -> list[str]:
    """`qa/setups.json`: the configured states of a page. Two cases on one setup cannot expect different things in
    the same place — on staging only one of them can be true."""
    if not isinstance(setups, dict):
        return ["qa/setups.json is not a JSON object of page setups"]
    out, claimed = [], {}
    for sid, row in setups.items():
        for field in ("page", "cohort", "client", "components", "confirmed_by"):
            if not isinstance(row, dict) or not row.get(field):
                out.append(f"setups.json {sid}: `{field}` is empty")
    used = set()
    for c in cases:
        sid = str(c.get("page_setup") or "")
        if not sid:
            continue
        used.add(sid)
        if sid not in setups:
            out.append(f"{c.get('id')}: page_setup {sid!r} is not in qa/setups.json")
        entry = entries.get(str(c.get("id"))) or {}
        for check in (*entry.get("assert", []), *entry.get("require", [])):
            if "equals" not in check or not RE_WIDGET_TYPE.search("." + check["path"]):
                continue
            key = (sid, str(c.get("persona") or ""), check["path"])
            first = claimed.setdefault(key, (check["equals"], c.get("id")))
            if first[0] != check["equals"]:
                out.append(f"{c.get('id')}: expects {check['path']} == {check['equals']!r} on setup {sid}, but "
                           f"{first[1]} expects {first[0]!r} there — give one of them its own setup")
    out += [f"setups.json {sid}: no case uses it — remove it" for sid in setups if sid not in used]
    return out


def failures(cases: list[dict], entries: dict[str, dict], users=None, setups=None) -> list[str]:
    """Every rule. `entries` holds the parsed spec entry of each http case that parsed."""
    users = users if users is not None else {}
    known = users if isinstance(users, dict) else {}
    out: list[str] = []
    for c in cases:
        out += any_case(c)
        if (entry := entries.get(str(c.get("id")))) is not None:
            out += http_case(c, entry, known)
    out += dependencies(cases)
    out += personas_mod.validate(users, cases)
    out += page_setups(cases, entries, setups if setups is not None else {})
    return out
