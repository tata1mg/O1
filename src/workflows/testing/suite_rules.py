"""Rules a generated suite must meet so its cases run unattended — beyond shape (`schema`) and grammar (`be_spec`).

Each one is a defect two QA reviews found in the PROFILE-PAGE-REVAMP-DMG suite (2026-12-18): cases that passed
as the wrong client, cases whose real check was "confirmed manually" in the expected result, notes written as
tests, cases that broke each other on a shared account. A review comment only fixes one suite; a gate fixes the
next one. Every failure names the case and says what to write instead — it goes back to the generator.
"""

from __future__ import annotations

import json
import re

from . import be_spec, response_paths
from . import personas as personas_mod
from .schema import BASIS_ENUM, depends_on

RE_HEADER_NAME = re.compile(r"\bX-[A-Za-z][A-Za-z-]+", re.I)
RE_BY_HAND = re.compile(r"\bmanual(?:ly)?\b|\bby hand\b|\bscann(?:ing|ed)\b|\bby eye\b", re.I)
RE_NOTE = re.compile(
    r"\bno fixed\b|\bwithout asserting\b|\b(?:document|record)s?\s+(?:the\s+)?(?:actual|observed)\b", re.I)
RE_NOTE_TITLE = re.compile(r"^\s*document\b|\bdocument(?:s|ed)?\s+(?:the\s+)?actual\b", re.I)
RE_HTTP_CODE = re.compile(r"\b(?:HTTP\s*)?[45]\d\d\b(?!\s*(?:px|ms|x\d|items|characters))")
RE_ADMIN_STEP = re.compile(r"^\s*\d+\.\s*(?:navigate|go|open|visit)\b.*"
                           r"\b(?:DMG|CMS|unified-admin|back[- ]office|admin (?:panel|tool|ui|console|page))",
                           re.I | re.M)
RE_PLACEHOLDER = re.compile(r"<[a-z][\w .-]{1,40}>", re.I)
#: Markup a request body may carry (`<li>`), which is not a value somebody forgot to fill in.
HTML_TAGS = frozenset("a b br div em font h1 h2 h3 h4 h5 h6 hr i img li ol p span strong sub sup table tbody td tfoot "
                      "th thead tr u ul".split())
RE_WIDGET_TYPE = re.compile(r"\.\d+\.type$")
RE_ORDER_TITLE = re.compile(r"\b(?:in|by) (?:\w+[- ]){0,2}(?:order|rank)\b|\brank(?:ed|ing)?\b|\bsorted\b"
                            r"|\bordered (?:\w+ )?(?:widgets|rows|items|list|sections|tiles|banners)\b", re.I)
RE_ORDER_REQ = re.compile(r"\b(?:in|by|same) (?!(?:an?|the|this|that|each|every|per) order\b)(?:[\w-]+ ){0,2}order\b"
                          r"(?! (?:to|ids?|numbers?|details?|status|history|page|summary|value|flow)\b)"
                          r"|\brank(?:ed|ing|s)?\b|\bsorted\b"
                          r"|\breorder(?:ed|ing|able)?\b", re.I)
RE_FAULT = re.compile(r"\btest double\b|\bfault[- ]injection\b|\bmocked\b|\bstubbed\b"
                      r"|\bforced (?:to|into)\b[^.\n]{0,40}\b(?:error|fail|time ?out)", re.I)
RE_OPERATOR = re.compile(r"\b(?:admin|operator|back[- ]office)\b", re.I)
RE_CREATES = re.compile(r"^\s*\d+\.\s*(?:create|add|publish|duplicate|place)\b", re.I | re.M)
RE_REFUSED = re.compile(r"\b(?:reject|error|not (?:saved|created|added)|cannot|prevent|block|disabled)", re.I)
RE_UNDOES = re.compile(r"\b(?:delete|remove|restore|unpublish|revert|discard|undo|put[^\n]{0,30} back)", re.I)
RE_SAVED = re.compile(r"\b(?:saves|saved|succeeds?|created|added|listed|accepted|appears?)\b", re.I)
RE_NEGATED = re.compile(r"\b(?:no|not|nothing|never|neither|nor|without)\b", re.I)
RE_LENGTHS = re.compile(r"(?:\b(\w+) (?:\w+ ){0,2}?)?\b(\d+)\s*(?:–|-|to)\s*(\d+) characters\b", re.I)
RE_WINDOW_RULE = re.compile(r"\b(?:expired|scheduled)\b[^.\n]{0,60}"
                            r"\b(?:dropped|hidden|filtered|not (?:shown|returned))", re.I)
RE_EXPIRED = re.compile(r"\b(?:expired|past-dated|ended)\b", re.I)
RE_FUTURE = re.compile(r"\b(?:scheduled|future-dated|not-yet-started|upcoming|not (?:yet )?started"
                       r"|starts? (?:later|in the future))\b", re.I)
#: A feature that is on for some callers only.
RE_GATED = re.compile(r"\bfeature[ -]flags?\b|\bA/B\b|\b(?:allow|deny)[- ]?lists?\b"
                      r"|\bexperiment (?:arm|variant)s?\b|\barm [AB]\b|\bpercentage rollout\b", re.I)
RE_GATE_OFF = re.compile(r"\b(?:flag|feature|experiment|rollout)\b[^.\n]{0,40}\b(?:off|disabled|false)\b|\bcontrol\b"
                         r"|\bnot (?:enrolled|eligible|in the experiment)\b|\bexcluded\b|\bdeny[- ]?list"
                         r"|\barm A\b", re.I)
RE_GATE_ON = re.compile(r"\b(?:flag|feature|experiment|rollout)\b[^.\n]{0,40}\b(?:on|enabled|true)\b|\btreatment\b"
                        r"|\bvariant\b|\b(?:is|are) enrolled\b|\ballow[- ]?list|\barm B\b", re.I)
RE_FLAG_NAME = re.compile(r"\bbehind (?:\w+ ){0,2}?`?([A-Za-z]\w*_\w+)`? (?:feature[ -])?flag\b"
                          r"|\bfeature[ -]flag\s+`?([A-Za-z]\w*_\w+)`?|`feature_flag\w*` flag\s+`(\w+)`", re.I)
RE_OFF = re.compile(r"\b(?:off|disabled|false)\b", re.I)
#: "`new_cart` flag is forced off", "flag on": (flag, name, flag, state).
RE_FLAG_STATE = re.compile(r"(?:\b(flag)\s+)?(?:`?\b([A-Za-z]\w*_\w+)\b`?\s*)?(?:\b(?:feature[ -])?(flag)\b\s*)?"
                           r"(?:=+|:|\bis\b|\bset to\b)?\s*"
                           r"(?:\b(?:forced|turned|switched)\s+)?\b(on|off|enabled|disabled|true|false)\b", re.I)
RE_LITERAL = re.compile(r'\w+="([^"]+)"')
RE_BROKEN = re.compile(r"\b(?:fail(?:s|ed|ure|ing)?|errors?|exception|time[sd]?[- ]?out|down|unreachable|unavailable|"
                       r"broken|concurrent(?:ly)?|simultaneous(?:ly)?|parallel|restart|deploy|logs?|database)\b", re.I)
RE_SEND = re.compile(r"\b(?:Send|Call|Issue|Make|Request)\b(?: \w+){0,2} (?:GET|POST|PUT|PATCH|DELETE)\b", re.I)
#: Page content somebody has to prepare before the run.
RE_PREPARED = re.compile(r"\b(?:un)?published\b|\bslotted\b|\bconfigured\b|\bseeded\b"
                         r"|\blive (?:item|banner|offer)", re.I)
RE_ADMIN_SCREEN = re.compile(r"\badmin (?:screen|panel|tool|ui|console|page)\b", re.I)
RE_SETUP_ID = re.compile(r"\b(S\d{1,2})\b")
RE_CASE_ID = re.compile(r"\bTC(?:-[A-Z0-9]+)+-\d+\b")
RE_OPENS_URL = re.compile(r"^\s*\d+\.[^\n]*\b(?:open|go to|navigate|visit)\b[^\n]*?https?://([\w.-]+)", re.I | re.M)
RE_LANDS_LAST = re.compile(r"\b(?:append|add|insert|place)ed (?:at|to) the (?:bottom|end)\b", re.I)
RE_LAST = re.compile(r"\b(?:bottom|last|end)\b", re.I)
RE_TAP = re.compile(r"\b(?:tap|click|press)(?:s|ed)?\b", re.I)
RE_GUEST = re.compile(r"\bguests?\b|\b(?:logged|signed)[- ]out\b"
                      r"|\bnot (?:logged|signed)[- ]in\b|\banonymous\b", re.I)
RE_INDEX = re.compile(r"\.(\d+)(?=\.|$)")
#: The client names a contract uses -> how a contract or a header may spell each.
CLIENTS = {"android": ("android",), "ios": ("ios",), "mobileweb": ("mobileweb", "mweb"),
           "desktopweb": ("desktopweb", "dweb")}
#: A header that says which client is calling: `X-CLIENT`, `X-Platform`, `X-1mgLabs-Platform`. Not its version, its
#: user agent, or where a webview was opened from.
RE_CLIENT_HEADER = re.compile(r"\bx-(?!webview)(?:\w+-)?(?:client|platform)\b(?!-)", re.I)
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
            and "cleanup" not in entry and not entry.get("no_auth") \
            and not (users.get(pid) or {}).get("single_use"):
        out.append(f"{cid}: it changes data and leaves it changed — add `Cleanup: Send PUT …` with the old value, or "
                   f"give it a persona with \"single_use\": true when the change cannot be undone")
    if RE_FAULT.search(f"{case.get('precondition') or ''}\n{case.get('test_data') or ''}"):
        out.append(f"{cid}: it needs another service to be broken on purpose, which one http request cannot do — tag "
                   f"it manual, or test it in the browser with a mocked response")
    if entry.get("no_auth") and pid and f"{{{{{pid}." not in str(case.get("steps") or ""):
        out.append(f"{cid}: it is sent `without auth` as persona {pid}, whose values it never uses: no user makes "
                   f"this call, so leave `persona` out")
    left = [t for t in RE_PLACEHOLDER.findall(str(case.get("steps") or ""))
            if t[1:-1].split()[0].lower() not in HTML_TAGS]
    if left:
        out.append(f"{cid}: {', '.join(sorted(set(left)))} in an http step can never run — use a persona id, "
                   f"`{{{{P1.name}}}}`, declared in qa/personas.json")
    return out


def _only_refused(expected: str) -> bool:
    """True when the expected result is a refusal and nothing else: a case that also saves something leaves it."""
    parts = [p for p in re.split(r"[.;\n]", expected) if p.strip()]
    kept = any(RE_SAVED.search(p) and not RE_REFUSED.search(p) and not RE_NEGATED.search(p) for p in parts)
    return bool(RE_REFUSED.search(expected)) and not kept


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
        steps = str(case.get("steps") or "")
        if case.get("execution") == "ui" and RE_CREATES.search(steps) and not RE_UNDOES.search(steps) \
                and not _only_refused(str(case.get("expected") or "")):
            out.append(f"{cid}: it creates something in the admin tool and leaves it there — end with a step that "
                       f"deletes or unpublishes what it made")
    elif case.get("surface") == "web" and RE_ADMIN_STEP.search(str(case.get("steps") or "")):
        out.append(f"{cid}: its steps open the admin tool, so its surface is `admin`, not `web` — a web runner would "
                   f"open the customer site")
    if case.get("execution") == "manual" and case.get("surface") in ("backend", "admin"):
        text = "\n".join(str(case.get(k) or "") for k in ("title", "precondition", "steps"))
        if len(RE_SEND.findall(text)) == 1 and not RE_BROKEN.search(text) and not RE_FAULT.search(text):
            out.append(f"{cid}: one request decides it, so it is `http`, not `manual` — put the state it needs in a "
                       f"persona or a page setup; a missing test account is no reason for `manual`")
        elif not RE_SEND.search(text) and RE_ADMIN_SCREEN.search(text) and not RE_BROKEN.search(text):
            out.append(f"{cid}: every step is done in the admin tool, so it is `ui` with surface `admin`, not `manual`")
    if case.get("needs") not in (None, "", "route-confirmation"):
        out.append(f"{cid}: needs={case.get('needs')!r} — the only value is \"route-confirmation\"")
    return out


def fixed_addresses(cases: list[dict], hosts: list[str]) -> list[str]:
    """A step that opens a host the brief gave runs on that one environment; the runner sets the address itself."""
    return [f"{c.get('id')}: a step opens {m.group(1)}, which ties the case to one environment — write the path in the "
            f"step (`Open /offers`, or the name of the admin page) and the address in Test Data"
            for c in cases if c.get("execution") == "ui"
            and (m := RE_OPENS_URL.search(str(c.get("steps") or ""))) and m.group(1).lower() in hosts]


def _follows(a: dict, b: dict) -> bool:
    """True when one of the two cases names the other in `depends_on`, so they run in a known order."""
    return str(b.get("id")) in depends_on(a) or str(a.get("id")) in depends_on(b)


def dependencies(cases: list[dict]) -> list[str]:
    ids = {str(c.get("id")): c for c in cases}
    out = []
    for cid, c in ids.items():
        told = f"{c.get('precondition') or ''}\n{c.get('steps') or ''}"
        for dep in dict.fromkeys(RE_CASE_ID.findall(told)):
            if dep == cid or dep not in ids:
                continue
            if RE_UNDOES.search(str(ids[dep].get("steps") or "")):
                out.append(f"{cid}: it uses what {dep} makes, but {dep} removes it at the end — make it in this "
                           f"case's own steps, or describe it as something that already exists")
            elif dep not in depends_on(c):
                out.append(f"{cid}: its text relies on {dep}, which may not have run — name it in `depends_on`, or "
                           f"describe the state itself")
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


def same_request(cases: list[dict], entries: dict[str, dict]) -> list[str]:
    """Two cases that send the same request, as the same user, to the same page, get the same answer: when they
    expect different ones, one of them always fails."""
    out, seen = [], {}
    by_id = {str(c.get("id")): c for c in cases}
    for c in cases:
        e = entries.get(str(c.get("id")))
        if not e:
            continue
        headers = sorted((k.lower(), v.lower()) for k, v in (e.get("headers") or {}).items())
        who = "no login" if e.get("no_auth") else str(c.get("persona") or "")
        key = json.dumps([who, e["method"], e["path"], headers, e.get("body"), str(c.get("page_setup") or "")])
        expects = {"status": e.get("expect_status"),
                   **{a["path"]: a["equals"] for a in e.get("assert", []) if "equals" in a}}
        there = {a["path"] for a in e.get("assert", []) if not _absence(a) and not a.get("empty")}
        for cid, other, others in seen.setdefault(key, []):
            if e["method"] in WRITES and _follows(c, by_id[str(cid)]):
                continue                # the second of two writes may well answer differently: that is the test
            clash = [k for k in expects if k in other and expects[k] != other[k]]
            gone = [k for a, b in ((expects, others), (other, there)) for k in a if a[k] is None and k != "status"
                    and any(p == k or p.startswith(k + ".") for p in b)]
            if gone and not clash:
                out.append(f"{c.get('id')}: sends the same request as {cid} on the same page, but {gone[0]} is there "
                           f"in one and absent in the other — one always fails. Give each its own page setup or record")
            if clash:
                out.append(f"{c.get('id')}: sends the same request as {cid} ({who}) but expects {clash[0]} "
                           f"{expects[clash[0]]!r}, not {other[clash[0]]!r} — one always fails. Change what is sent: "
                           f"a guest is a persona with its own session, not `without auth`")
        seen[key].append((c.get("id"), expects, there))
    return out


def users_of(cases: list[dict], users: dict) -> list[str]:
    """Every case a person signs in for names its user, and a single-use user serves one case, whoever runs it."""
    out, spent = [], {}
    for c in cases:
        cid, pid = c.get("id"), str(c.get("persona") or "")
        if c.get("execution") == "ui" and c.get("surface") != "admin" and not pid:
            out.append(f"{cid}: no `persona` — name the test user it runs as; a guest is a persona too")
        text = f"{c.get('precondition') or ''}\n{c.get('steps') or ''}\n{c.get('test_data') or ''}"
        named = {p for p in re.findall(r"\bP\d{1,2}\b", text) if p in users}
        if other := sorted(named - {pid}):
            out.append(f"{cid}: its text uses {', '.join(other)} but its `persona` is {pid or 'empty'}: a case runs "
                       f"as one user")
        for p in named | ({pid} if pid in users else set()):
            if (users.get(p) or {}).get("single_use"):
                spent.setdefault(p, []).append(str(cid))
    by_id = {str(c.get("id")): c for c in cases}
    for p, ids in spent.items():
        chained = all(any(_follows(by_id[a], by_id[b]) for b in ids if b != a) for a in ids)
        if len(ids) > 1 and not chained:
            out.append(f"personas.json {p}: single_use, but {len(ids)} cases use it ({', '.join(ids)}) — the first one "
                       f"spends it. Give each its own persona")
    return out


def _flag_states(text: str, flags: list[str]) -> dict[str, bool]:
    """{flag: on} as a precondition states it. A flag nobody names is the RFC's only one, else ""."""
    out = {}
    for before, name, after, state in RE_FLAG_STATE.findall(text):
        known = next((f for f in flags if f.lower() == name.lower()), "") if name else ""
        # `is_default true` is a field of a record and "based on" is no state at all: without a name the RFC gives
        # as a flag, the text has to call it one.
        if known or before or after:
            out[known or name or (flags[0] if len(flags) == 1 else "")] = not RE_OFF.fullmatch(state)
    return out


def flag_users(cases: list[dict], users: dict, flags: list[str]) -> list[str]:
    """A flag is mostly decided per user, so one test user cannot be in both states: its flag-off cases would see the
    new feature. A guest has no account to put in a group, and a mocked answer sets the state for that case alone."""
    seen: dict[tuple[str, str], dict[bool, list[str]]] = {}
    for c in cases:
        pid, before = str(c.get("persona") or ""), str(c.get("precondition") or "")
        user = users.get(pid)
        if not isinstance(user, dict) or RE_GUEST.search(str(user.get("label") or "")) \
                or RE_MOCKED.search(f"{before}\n{c.get('steps')}"):
            continue
        for name, on in _flag_states(before, flags).items():
            seen.setdefault((pid, name), {}).setdefault(on, []).append(str(c.get("id")))
    return [f"personas.json {pid}: {', '.join(by[True])} run as it with {name or 'the flag'} on and "
            f"{', '.join(by[False])} with it off, but a flag is mostly decided per user — give the cases with it "
            f"off a persona of their own, whose `label` and `states` say {name or 'the flag'} is off for this user"
            for (pid, name), by in seen.items() if len(by) == 2]


def _sent_client(entry: dict) -> tuple[str, str]:
    """(header, client) of the header that says which client is calling: `mobileweb-0.0.1` is mobileweb."""
    for k, v in (entry.get("headers") or {}).items():
        if RE_CLIENT_HEADER.fullmatch(k) and v:
            return k, _client(re.split(r"[^a-z]", str(v).lower())[0])
    return "", ""


def _client(word: str) -> str:
    return next((name for name, words in CLIENTS.items() if word.lower() in words), word.lower())


def _route(path: str) -> str:
    """The path with its ids taken out: `/v4/pincodes/110055/geo` -> `/v4/pincodes/#/geo`."""
    return "/".join("#" if re.search(r"\d{3,}|\{\{", p) else p for p in path.split("?")[0].split("/"))


def http_users(cases: list[dict], entries: dict[str, dict], users: dict, internal: list[str]) -> list[str]:
    """What the runner needs of each user an http case names, and of each route: a check it can read, a "single_use"
    that means a spent account, and a path a caller from outside can reach."""
    out = []
    runs = {str(c.get("persona")) for c in cases if c.get("persona")
            and not (entries.get(str(c.get("id"))) or {"no_auth": True}).get("no_auth")}
    anyone = {_route(e["path"]) for e in entries.values() if e.get("no_auth") and e.get("method") == "GET"
              and 200 <= int(e.get("expect_status") or 0) < 300}
    paths = {str(cid): e["path"] for cid, e in entries.items()}
    for pid, row in users.items():
        if not isinstance(row, dict):
            continue
        check, why = be_spec.parse_check(str(row.get("check") or ""))
        if check:
            paths[f"personas.json {pid}"] = check["path"]
            if _route(check["path"]) in anyone:
                out.append(f"personas.json {pid}: its `check` reads {check['path']}, which answers anyone, so it does "
                           f"not show who is calling. Read something only this user gets; when no user is involved, "
                           f"send the case `without auth` and leave the persona out")
        elif pid in runs:
            out.append(f"personas.json {pid}: http cases run as it, but the runner cannot read its `check` ({why}). It "
                       f"needs one `Send GET` that this user gets a 2xx for, and a `Require` on the body; for a guest, "
                       f"a page guests may open")
        if row.get("single_use") and RE_OPERATOR.search(str(row.get("label") or "")):
            out.append(f"personas.json {pid}: an admin login is not spent by one case, so it is not single_use. What "
                       f"the case creates stays behind: make it a `ui`/`admin` case that ends by deleting it")
    for who, path in paths.items():
        if any(path.split("?")[0].rstrip("/") == i for i in internal):
            out.append(f"{who}: {path} is internal in the contract, so a test user cannot call it — check the same "
                       f"thing in the response of the public route that uses it")
    return out


def checked_where_used(cases: list[dict], entries: dict[str, dict], users: dict) -> list[str]:
    """A user's `check` runs before each of its cases. When it reads another API this suite tests, a fault there blocks
    cases about something else: 44 of 48 profile cases waited on the new patient API, which answered 500 (2026-12-25).
    A route nobody tests here (`/me`) is a fine check."""
    def shows_user(e: dict) -> bool:
        return not e.get("no_auth") and int(e.get("expect_status") or 0) not in (401, 403)

    open_to_all = {_route(e["path"]) for e in entries.values() if e.get("no_auth") and e.get("method") == "GET"
                   and 200 <= int(e.get("expect_status") or 0) < 300}
    readable = {_route(e["path"]) for e in entries.values() if e.get("method") == "GET" and shows_user(e)
                and 200 <= int(e.get("expect_status") or 0) < 300} - open_to_all
    tested = {_route(e["path"]) for e in entries.values()}
    out = []
    for pid, row in users.items():
        check, _ = be_spec.parse_check(str(row.get("check") or "")) if isinstance(row, dict) else (None, "")
        if not check or _route(check["path"]) not in tested or str(row.get("check_why") or "").strip():
            continue
        elsewhere: dict[str, list[str]] = {}
        for c in cases:
            e = entries.get(str(c.get("id")))
            if c.get("persona") != pid or not e or not shows_user(e):
                continue
            calls = {_route(e["path"])} | ({_route(e["setup"]["path"])} if e.get("setup") else set())
            if _route(check["path"]) not in calls and _route(e["path"]) in readable:
                elsewhere.setdefault(e["path"].split("?")[0], []).append(str(c.get("id")))
        for path, ids in elsewhere.items():
            out.append(f"personas.json {pid}: its `check` reads {check['path'].split('?')[0]}, which "
                       f"{', '.join(ids)} never call. That route is itself under test, so a fault there "
                       f"blocks them too — check the user in the answer of {path}. A user whose cases call several "
                       f"routes becomes one persona per route. If {path} shows nothing of the user, keep the check "
                       f"and say so in `check_why`")
    return out


def absence_pairs(cases: list[dict], entries: dict[str, dict]) -> list[str]:
    """"Hidden for version X" is only shown by the same thing being there for another version."""
    out, there = [], {}
    for c in cases:
        for a in (entries.get(str(c.get("id"))) or {}).get("assert", []):
            if not _absence(a):
                there.setdefault(str(c.get("page_setup") or ""), []).append(a["path"])
    for c in cases:
        e = entries.get(str(c.get("id"))) or {}
        sid = str(c.get("page_setup") or "")
        if not any("version" in h.lower() for h in e.get("headers") or {}):
            continue                    # no version is sent: the page, or the kind of client, hides it
        for a in e.get("assert", []):
            if _absence(a) and "[" in a["path"] and not any(
                    p == a["path"] or p.startswith(a["path"] + ".") for p in there.get(sid, [])):
                out.append(f"{c.get('id')}: {a['path']} is absent for these headers, but no case on the same setup "
                           f"finds it with others — it would also pass if it never existed. Add that case")
    return out


def _clients(row: dict) -> set[str]:
    words = {_client(w) for w in re.findall(r"[a-z]+", str(row.get("client") or "").lower())}
    return set(CLIENTS) if "all" in words else words


def _finds(check: dict, marker: str, keys: list[str]) -> bool:
    """True when the check looks for `marker` in one of the fields a source shows it in."""
    path = check["path"].replace('\\"', '"')
    return any(re.search(rf'(?:^|[.\[]){k}="{re.escape(marker)}"', path)
               or (check.get("equals") == marker and re.search(rf"(?:^|\.){k}$", path)) for k in keys)


#: How a setup says a component is on the page without the tester adding it.
RE_STANDING = re.compile(r"^\s*already there\b|\bserver[- ]side\b|\b(?:added|sent) by the server\b", re.I)


def _prepared(row: dict, standing: bool = False) -> str:
    """The components of a setup that the tester adds, as one text; with `standing`, the ones the page always has."""
    return "\n".join(str(c) for c in row.get("components") or [] if bool(RE_STANDING.search(str(c))) is standing)


def _mentions(check: dict, marker: str) -> bool:
    return marker in json.dumps(check, ensure_ascii=False).replace('\\"', '"')


def _needs_marker(case: dict, entry: dict, sid: str, row: dict) -> bool:
    """False only when every check reads what the page always has. Prepared content, a record of the setup, or a check
    that cannot be placed all need the marker: without it a case can pass on the wrong page."""
    if f"{{{{{sid}." in str(case.get("steps") or ""):
        return True
    added, always = _prepared(row), _prepared(row, standing=True)
    marker = str(row.get("marker") or "")
    if re.search(r"\bQA\b", expected := str(case.get("expected") or "")) or marker and marker in expected:
        return True                                     # the prepared section is what the case is about

    def named(value: str, text: str) -> bool:
        return len(value) > 2 and bool(re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text))

    checks = [k for k in (*entry.get("assert", []), *entry.get("require", []),
                          *(entry.get("setup") or {}).get("require", []))
              if "path" in k and not (_mentions(k, marker) and k not in entry.get("assert", []))]
    if not checks:
        return True
    known = {k["path"].rsplit(".", 1)[0] for k in checks if RE_WIDGET_TYPE.search("." + k["path"])
             and named(str(k.get("equals")), always) and not named(str(k.get("equals")), added)}
    for k in checks:
        path = k["path"].replace('\\"', '"')
        values = [v.strip('"') for v in re.findall(r"\[[\w.]+=(\"[^\"]*\"|[^\]]*)\]", path)]
        said = [*values, *([k["equals"]] if isinstance(k.get("equals"), str) else [])]
        if any(named(v, added) for v in said):
            return True
        if values and named(values[0], always) or any(path == p or path.startswith(p + ".") for p in known):
            continue
        words = re.findall(r"[A-Za-z_]\w*", path)
        if values or RE_INDEX.search("." + path) or any(named(w, added) for w in words):
            return True
    return False


def page_setups(cases: list[dict], entries: dict[str, dict], setups, titles: dict | None = None) -> list[str]:
    """`qa/setups.json`: the configured states of a page. One cohort and client shows one page at a time, so a setup
    is the whole page, and two of them on the same cohort and client are two rounds with a page change between."""
    if not isinstance(setups, dict):
        return ["qa/setups.json is not a JSON object of page setups"]
    out, rows = [], {}
    for sid, row in setups.items():
        if not isinstance(row, dict):
            out.append(f"setups.json {sid}: not an object")
            continue
        for field in ("page", "cohort", "client", "confirmed_by"):
            if not row.get(field):
                out.append(f"setups.json {sid}: `{field}` is empty")
        if not isinstance(row.get("components"), list):
            out.append(f"setups.json {sid}: `components` must list the page's components in order ([] = empty)")
        elif _prepared(row) and not row.get("marker"):
            out.append(f"setups.json {sid}: `marker` is empty — name a text that only this setup's page shows, so a "
                       f"case can tell it is live")
        elif row["components"] and titles and row["marker"] not in titles and not str(row["marker"]).startswith("QA"):
            out.append(f"setups.json {sid}: no response in the contract shows {row['marker']!r}, so where it sits on "
                       f"the page is a guess — use a section the tester adds, titled `QA setup {sid}`")
        if not re.fullmatch(r"S\d{1,2}", str(sid)):
            out.append(f"setups.json: {sid!r} is not a setup id (S1, S2, …)")
        if not isinstance(row.get("round"), int) or row["round"] < 1:
            out.append(f"setups.json {sid}: `round` must be 1, 2, … — the test round the page is configured for")
        for other, r in rows.items():
            same = all(str(r.get(f)).strip().lower() == str(row.get(f)).strip().lower() for f in ("page", "cohort"))
            if same and r.get("round") == row.get("round") and _clients(r) & _clients(row):
                out.append(f"setups.json {sid}: same page, cohort, client and round as {other}: a page has one state "
                           f"at a time. Merge them into one page, or give one a different cohort, client or round")
            if row.get("marker") and row.get("marker") == r.get("marker"):
                out.append(f"setups.json {sid}: same marker as {other} — it does not tell the two apart")
        rows[sid] = row
    for sid, row in rows.items():
        if isinstance(row.get("round"), int) and row["round"] > 1 and not any(
                r is not row and r.get("round") == 1 and _clients(r) & _clients(row)
                and all(str(r.get(f)).strip().lower() == str(row.get(f)).strip().lower() for f in ("page", "cohort"))
                for r in rows.values()):
            out.append(f"setups.json {sid}: round {row['round']}, but no round 1 setup has its page, cohort and "
                       f"client, so nothing has to change in the middle of the run — make it round 1")
    used, claimed = set(), {}
    configured = {entries[str(c.get("id"))]["path"].split("?")[0] for c in cases
                  if c.get("page_setup") and str(c.get("id")) in entries}
    for c in cases:
        cid, sid = c.get("id"), str(c.get("page_setup") or "")
        entry = entries.get(str(cid))
        if not sid:
            if entry and RE_PREPARED.search(str(c.get("precondition") or "")):
                out.append(f"{cid}: its precondition needs content somebody prepares first, but no `page_setup` says "
                           f"which — add the page to qa/setups.json and name it, so a wrong page is BLOCKED, not "
                           f"failed")
                continue
            if named := [s for s in RE_SETUP_ID.findall(f"{c.get('precondition')}\n{c.get('steps')}") if s in setups]:
                out.append(f"{cid}: its text needs setup {named[0]}, but `page_setup` is empty — set it")
                used.update(named)
                continue
            if entry and entry["path"].split("?")[0] in configured:
                out.append(f"{cid}: reads {entry['path'].split('?')[0]} with no `page_setup`, but other cases change "
                           f"that page — name the setup it runs on; the ordinary page is a setup too")
            continue
        used.add(sid)
        if sid not in setups:
            out.append(f"{cid}: page_setup {sid!r} is not in qa/setups.json")
        if entry is None:
            continue
        needs = [*entry.get("require", []), *(entry.get("setup") or {}).get("require", [])]
        marker = str((rows.get(sid) or {}).get("marker") or "")
        if marker and not _needs_marker(c, entry, sid, rows[sid]):
            if any(_mentions(r, marker) for r in needs):
                out.append(f"{cid}: it requires {marker!r}, which the tester adds, but checks only what the page "
                           f"always has, so it is BLOCKED wherever nobody prepared the page — remove that `Require`. "
                           f"When its checks are all absences, `Require` something the ordinary page shows instead")
        elif marker and not any(_mentions(r, marker) and not _absence(r) for r in needs):
            out.append(f"{cid}: nothing shows setup {sid} is live, so it can pass or fail on the wrong page — add a "
                       f"`Require` that finds its marker {marker!r}")
        elif (keys := (titles or {}).get(marker)) and not any(_finds(r, marker, keys) for r in needs):
            out.append(f"{cid}: the contract shows {marker!r} as a `{'` or `'.join(keys)}`, but its `Require` looks "
                       f"for it in another field")
        elif sid in rows and rows[sid].get("components") == [] and not needs:
            out.append(f"{cid}: add a `Require` that shows the empty page of setup {sid} is live")
        header, sent = _sent_client(entry)
        if sent in CLIENTS and sid in rows and not _clients(rows[sid]) & {sent, "multi"}:
            out.append(f"{cid}: sends {header} {sent}, but setup {sid} is configured for {rows[sid].get('client')!r}")
        for check in (*entry.get("assert", []), *entry.get("require", [])):
            if "equals" not in check or not RE_WIDGET_TYPE.search("." + check["path"]):
                continue
            first = claimed.setdefault((sid, str(c.get("persona") or ""), entry["path"], sent, check["path"]),
                                       (check["equals"], cid))
            if first[0] != check["equals"]:
                out.append(f"{cid}: expects {check['path']} == {check['equals']!r} on setup {sid}, but "
                           f"{first[1]} expects {first[0]!r} there — give one of them its own setup")
    out += [f"setups.json {sid}: no case uses it — remove it" for sid in setups if sid not in used]
    return out


def unlisted_components(cases: list[dict], entries: dict[str, dict], setups, types: list[str]) -> list[str]:
    """A setup is all a tester prepares: a component a case expects but its setup does not list is not on the page.
    An empty page (`[]`) still shows what the server adds by itself."""
    lacking: dict[tuple[str, str], list[str]] = {}
    for c in cases:
        row = setups.get(str(c.get("page_setup") or "")) if isinstance(setups, dict) else None
        if not isinstance(row, dict) or not isinstance(row.get("components"), list) or \
                not row["components"]:
            continue
        entry, listed = entries.get(str(c.get("id"))) or {}, json.dumps(row["components"])
        for name in types:
            if not re.search(rf"\b{name}\b", listed) and any(
                    not _absence(k) and (re.search(rf'\[type="?{name}\b', k["path"].replace('\\"', '"')) or
                                         k.get("equals") == name and RE_WIDGET_TYPE.search("." + k["path"]))
                    for k in (*entry.get("assert", []), *entry.get("require", []))):
                lacking.setdefault((str(c["page_setup"]), name), []).append(str(c.get("id")))
    return [f"setups.json {sid}: {', '.join(ids[:3])}{' and others' if len(ids) > 3 else ''} expect a `{name}` "
            f"component, but the setup does not list one, so nobody puts it on the page — add it to `components` by "
            f"that name, in its place in the order (say so when the server adds it by itself)"
            for (sid, name), ids in lacking.items()]


RE_SELECTOR = re.compile(r"(\w+)\[([\w.]+)=")


def wrong_selectors(cases: list[dict], entries: dict[str, dict], items: dict[str, list[str]]) -> list[str]:
    """`items[data.title=…]` finds nothing when an item has its title directly, so the case is BLOCKED, or its absence
    check passes on every page."""
    wrong: dict[tuple[str, str], list[str]] = {}
    for c in cases:
        e = entries.get(str(c.get("id"))) or {}
        checks = (*e.get("assert", []), *e.get("require", []), *(e.get("setup") or {}).get("require", []))
        for pair in dict.fromkeys(p for k in checks for p in RE_SELECTOR.findall(k["path"])):
            if pair[0] in items and pair[1] not in items[pair[0]]:
                wrong.setdefault(pair, []).append(str(c.get("id")))
    out = []
    for (key, field), ids in wrong.items():
        near = [f for f in items[key] if f.split(".")[-1] == field.split(".")[-1]] or items[key]
        out.append(f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: looks for `{key}[{field}=…]`, but "
                   f"the items of `{key}` in the contract have no `{field}` — they have {', '.join(near[:6])}")
    return out


def flag_hides_absence(cases: list[dict], entries: dict[str, dict], setups, types: list[str]) -> list[str]:
    """With the flag off nobody gets the new component. Its absence for one client proves nothing about that client
    until the same client is also checked with the flag on."""
    off, on = {}, set()
    for c in cases:
        row = setups.get(str(c.get("page_setup") or "")) if isinstance(setups, dict) else None
        e = entries.get(str(c.get("id")))
        if not isinstance(row, dict) or not e:
            continue
        state = f"{row.get('cohort')}\n{c.get('precondition')}"
        client = _sent_client(e)[1]
        for k in e.get("assert", []):
            for name in types:
                if not re.search(rf'\[type="?{name}\b', k["path"].replace('\\"', '"')):
                    continue
                if not RE_GATE_OFF.search(state):
                    on.add((client, name))
                elif _absence(k) and k["path"].endswith("]"):
                    off.setdefault((client, name), str(c.get("id")))
    seen = {name for _, name in on}
    return [f"{cid}: checks that {client or 'a caller with no client header'} gets no `{name}`, but on a setup with "
            f"the flag off, where nobody gets it — add a case for that client on a setup with the flag on"
            for (client, name), cid in off.items() if name in seen and (client, name) not in on]


def persona_checks_hold(cases: list[dict], setups, users: dict, types: list[str]) -> list[str]:
    """A persona's check runs before each of its cases. One that needs a component of a page the setups change blocks
    every case on a setup without that component."""
    out = []
    for pid, user in users.items():
        check, _ = be_spec.parse_check(str((user or {}).get("check") or "")) if isinstance(user, dict) else (None, "")
        needs = {name for k in (check or {}).get("require", []) if not _absence(k) for name in types
                 if re.search(rf'\[type="?{name}\b', k["path"].replace('\\"', '"'))}
        lacking = {}
        for c in cases:
            row = setups.get(str(c.get("page_setup") or "")) if isinstance(setups, dict) else None
            if c.get("persona") == pid and isinstance(row, dict) and isinstance(row.get("components"), list):
                listed = json.dumps(row["components"])
                if any(not re.search(rf"\b{n}\b", listed) for n in needs):
                    lacking.setdefault(str(c["page_setup"]), c.get("id"))
        if lacking:
            out.append(f"personas.json {pid}: its check needs {', '.join(sorted(needs))} on the page, but "
                       f"{', '.join(lacking)} do not have it, so {', '.join(map(str, lacking.values()))} would be "
                       f"BLOCKED — check something every page shows of this user, or use another persona there")
    return out


RE_CHANGES = re.compile(r"^\s*\d+\.\s*(?:change|edit|fill|type|select|enter|clear|set|pick)\b", re.I | re.M)
RE_SAVES = re.compile(r"\b(?:tap|click|press)\w*\b[^\n]*\b(?:save|update|submit|confirm)\b", re.I)
RE_FAILS = re.compile(r"\b(?:reject|error|fail|not saved|cannot)", re.I)
RE_MOCKED = re.compile(r"\bmock|\bintercepted? and (?:block|abort)|\bstub", re.I)
RE_NO_HEADER = re.compile(r"\b(?:no|without|neither|missing|omits?)\b[^.\n]{0,60}\bheader|\bneither\b[^.\n]*\bx-", re.I)
RE_TAKES_AWAY = re.compile(r"\b(?:unpublish\w*|delete|remove|to draft)\b", re.I)
RE_PUTS_BACK = re.compile(r"\bclean-?up\b|\b(?:republish|restore|revert|undo|put[^\n]{0,30} back|"
                          r"change[^\n]{0,40} back|(?:original|previous|old) (?:value|state|name|order))", re.I)


def left_changed(cases: list[dict], users: dict) -> list[str]:
    """A screen case that saves as a shared user, or takes away what is already there, breaks the cases after it."""
    out = []
    for c in cases:
        steps, expected = str(c.get("steps") or ""), str(c.get("expected") or "")
        if c.get("execution") != "ui" or RE_PUTS_BACK.search(steps):
            continue
        kept = "\n".join(ln for ln in steps.splitlines() if not re.search(r"\bassert\b", ln, re.I))
        pid = str(c.get("persona") or "")
        if c.get("surface") == "admin":
            if RE_TAKES_AWAY.search(kept) and not RE_CREATES.search(steps) and not _only_refused(expected):
                out.append(f"{c.get('id')}: it takes away something that was already there and leaves it gone — end "
                           f"with a `Cleanup:` step that puts it back, or make the thing in the case's own first steps")
        elif pid in users and not (users[pid] or {}).get("single_use") and RE_CHANGES.search(steps) \
                and RE_SAVES.search(kept) and not RE_FAILS.search(str(c.get("title") or "")) \
                and sum(o.get("persona") == pid for o in cases) > 1 \
                and not RE_MOCKED.search(f"{c.get('precondition')}\n{steps}"):
            out.append(f"{c.get('id')}: it saves a change as {pid}, whom other cases share, and leaves it — end with a "
                       f"`Cleanup:` step that puts the old value back, or use a single_use persona")
    return out


def spare_rounds(cases: list[dict], entries: dict[str, dict], setups) -> list[str]:
    """Another round is a page change by hand in the middle of the run. Items that are not shown are each found by
    their own text, so expired, scheduled and unpublished ones can sit on the first round's page together."""
    out = []
    for sid, row in setups.items() if isinstance(setups, dict) else ():
        if not isinstance(row, dict) or not isinstance(row.get("round"), int) or row["round"] < 2:
            continue
        absent = [k["path"] for c in cases if c.get("page_setup") == sid
                  for k in (entries.get(str(c.get("id"))) or {}).get("assert", []) if _absence(k)]
        if absent and all(re.search(r'\[[\w.]*(?<!type)="[^"]+"\]$', p.replace('\\"', '"')) for p in absent):
            out.append(f"setups.json {sid}: round {row['round']} only to show that a named item is absent — put that "
                       f"item on the round 1 page next to what is shown there, and check it by its text")
    return out


def unsaid(cases: list[dict], entries: dict[str, dict], setups, facts: dict) -> list[str]:
    """What a request leaves to a guess: which client calls, and what a route answers that no source shows."""
    silent: dict[str, list[str]] = {}
    out = []
    for c in cases:
        e = entries.get(str(c.get("id")))
        if not e:
            continue
        row = setups.get(str(c.get("page_setup") or "")) if isinstance(setups, dict) else None
        mine = _clients(row) & set(CLIENTS) if isinstance(row, dict) else set()
        if facts.get("clients") and len(mine) == 1 and not _sent_client(e)[1] and \
                not RE_NO_HEADER.search(f"{c.get('title')}\n{c.get('precondition')}"):
            silent.setdefault(f"{c['page_setup']} ({mine.pop()})", []).append(str(c.get("id")))
        if facts.get("routes") and not _described(e["path"], facts["routes"]) and \
                any("path" in k for k in e.get("assert", [])):
            out.append(f"{c.get('id')}: the contract does not describe {e['path'].split('?')[0]}, so where a field "
                       f"sits in its answer is a guess — check its status only, or tag it manual with "
                       f"the answer to compare")
    return out + [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: run on setup {sid} but do not say "
                  f"which client calls — send the client header the contract names" for sid, ids in silent.items()]


#: `PUT` and, in the same sentence, that the stored record becomes what was sent.
RE_REPLACES = re.compile(r"\bPUT\b[^.\n]{0,120}\b(?:rebuil[dt]s?|replaces?d?|overwrit(?:es?|ten)|wipes?d?)\b"
                         r"|\b(?:rebuil[dt]s?|replaces?d?|overwrit(?:es?|ten))\b[^.\n]{0,80}\bPUT\b", re.I)
RE_NEVER_IN = re.compile(r"\bnever (?:logged|signed)[- ]in\b"
                         r"|\bfirst(?:[- ]time|[- ]ever)?[- ](?:log|sign)[- ]?(?:in|up)\b"
                         r"|\b(?:log|sign)[- ]?in\b[^.\n]{0,20}\bfor the first time\b", re.I)


def client_spelling(cases: list[dict], entries: dict[str, dict], words: dict[str, str]) -> list[str]:
    """`X-CLIENT: mweb` where the sources list the clients as mobileweb, android, ios finds no page of any client."""
    wrong: dict[tuple[str, str, str], list[str]] = {}
    for c in cases:
        for k, v in ((entries.get(str(c.get("id"))) or {}).get("headers") or {}).items():
            sent = re.split(r"[^a-z]", str(v).lower())[0]
            name = _client(sent)
            if RE_CLIENT_HEADER.fullmatch(k) and name in words and sent != words[name]:
                wrong.setdefault((k, sent, words[name]), []).append(str(c.get("id")))
    return [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: {k} is sent as {sent!r}, but the sources "
            f"list the client values as {word!r} — send that spelling, or let the brief say which one is right "
            f"({', '.join(ids)})"
            for (k, sent, word), ids in wrong.items()]


def one_field_put(cases: list[dict], entries: dict[str, dict]) -> list[str]:
    """A PUT that rebuilds the record from its body, sent with one field, wipes the rest of the record."""
    ids = [str(c.get("id")) for c in cases if (e := entries.get(str(c.get("id")))) and e["method"] == "PUT"
           and 200 <= int(e.get("expect_status") or 0) < 300 and isinstance(b := _body(e), dict) and len(b) == 1]
    return [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: the RFC says a PUT rebuilds the record "
            f"from its body, but the case sends one field, which wipes the others ({', '.join(ids)}) — send every "
            f"field the record has, or make the change on the screen that sends them all (`ui`)"] if ids else []


def impossible_checks(users: dict) -> list[str]:
    """A user who has never logged in has no session to check."""
    return [f"personas.json {pid}: this user has never logged in, so a `check` that needs their login cannot run — "
            f"leave `check` out, and let the case show the state after its own login"
            for pid, row in users.items() if isinstance(row, dict) and row.get("check")
            and "without auth" not in str(row["check"])
            and RE_NEVER_IN.search(f"{row.get('label')}\n" + "\n".join(map(str, row.get("states") or [])))]


def guessed_error_field(cases: list[dict], entries: dict[str, dict], facts: dict) -> list[str]:
    """An error table names a code. It does not say where in the answer the code sits."""
    codes = {code for _, code in facts.get("errors", []) if code}
    ids = [str(c.get("id")) for c in cases if (e := entries.get(str(c.get("id"))))
           and int(e.get("expect_status") or 0) >= 400 and any(k.get("equals") in codes for k in e.get("assert", []))]
    if not ids or not facts.get("error_unshown"):
        return []
    return [f"{ids[0]}{f' and {len(ids) - 1} more' if len(ids) > 1 else ''}: the contract lists the error codes in a "
            f"table but shows no error response, so the field that carries the code is a guess — check the status "
            f"only, keep the code in Test Data, and ask for the error format in open_questions.json"]


def order_checked(case: dict, entry: dict) -> list[str]:
    """A title that promises an order needs two positions whose content is named."""
    if not RE_ORDER_TITLE.search(str(case.get("title") or "")):
        return []
    if _orders(entry):
        return []
    return [f"{case.get('id')}: the title promises an order, but no two positions are checked for WHICH item is "
            f"there: assert `…0.<field> == \"first\"` and `…1.<field> == \"second\"`, or change the title"]


def _orders(entry: dict) -> bool:
    """True when two positions of one list are checked for their content."""
    at = {(c["path"][:m.start()], m.group(1)) for c in (*entry.get("assert", []), *entry.get("require", []))
          if c.get("equals") is not None or "matches" in c for m in RE_INDEX.finditer(c["path"])}
    return any(a[0] == b[0] and a[1] != b[1] for a in at for b in at)


#: A widget envelope: `{"type": "x", "data"`, with plain fields such as a version between the two.
RE_COMPONENT = re.compile(r'"type"\s*:\s*"(\w+)"\s*,\s*'
                          r'(?:"(?!type")\w+"\s*:\s*(?:"[^"]*"|[\w.]+)\s*,\s*)*"data"\s*:')
RE_TARGET = re.compile(r'"(?:\w*_)?(?:cta|target|target_url|link|'
                       r'on_click_link|deeplink|slug_url|redirect_url|action)"\s*:')
RE_MAX_LENGTH = re.compile(r"(?:`?(\w+)`? )?(?:>|<=|≤|at most|up to|(?:longer|more) than|"
                           r"max(?:imum)?(?:[- ]length)?(?: of)?)"
                           r"[ -]?(\d+)[ -](?:chars?|characters)\b", re.I)
RE_CODE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b|\b[A-Z]{4,}\b")


def _split_internal(contract: str) -> tuple[str, list[str]]:
    """(the contract without the internal routes a caller sees through a public one, those routes).

    An internal route is only off limits when a public response carries what it returns: the care plan part of a
    profile page. A service's own new route, internal or not, is the feature, and is tested directly."""
    parts, level = [("", [])], 0                    # (internal heading or "", its lines)
    for line in contract.splitlines():
        m = re.match(r"(#+) ", line)
        if m and (not level or len(m.group(1)) <= level):
            inside = bool(re.search(r"\binternal\b", line, re.I))
            level = len(m.group(1)) if inside else 0
            parts.append((line if inside else "", []))
        parts[-1][1].append(line)
    public = "\n".join("\n".join(lines) for head, lines in parts if not head)
    shown, kept, routes = set(re.findall(r"\w+", public)), [], []
    for head, lines in parts:
        returns = set(RE_COMPONENT.findall("\n".join(lines))) if head else set()
        if returns & shown:
            routes += [p.rstrip("/") for p in re.findall(r"(?<=\s)/[\w{}./-]+", head)]
        else:
            kept += lines
    return "\n".join(kept), list(dict.fromkeys(routes))


def _edges(rfc: str) -> dict[str, str]:
    """The RFC's "Edge cases & failure behaviour" lists, as `4.2.3` (third entry of section 4.2) -> how it starts."""
    out, section, n = {}, "", 0
    listing = False
    for line in rfc.splitlines():
        if m := re.match(r"#+\s+(\d+(?:\.\d+)*)\b", line):
            section, listing = m.group(1), False
        elif line.startswith("#"):
            listing = False
        elif re.match(r"\s*\**edge cases?\b", line, re.I):
            listing, n = bool(section), 0
        elif listing and re.match(r"[-*] ", line):
            n += 1
            out[f"{section}.{n}"] = re.sub(r"[*`]", "", line[2:]).strip()[:70]
        elif listing and line.strip() and not line.startswith((" ", "\t")):
            listing = False
    return out


def _item_fields(contract: str) -> dict[str, list[str]]:
    """For each list the contract shows as JSON, by its key: the fields its items have, as `a` or `a.b`."""
    found: dict[str, dict[str, None]] = {}

    def paths(value, lead=""):
        for k, v in value.items() if isinstance(value, dict) else ():
            yield lead + k
            yield from paths(v, f"{lead}{k}.")

    def walk(value, key=""):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, k)
        elif isinstance(value, list):
            for v in value:
                if isinstance(v, dict):
                    found.setdefault(key, {}).update(dict.fromkeys(paths(v)))
                walk(v)

    for block in re.findall(r"```json(.*?)```", contract, re.S):
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return {k: list(v) for k, v in found.items() if k}


#: A heading, a table row or a paragraph that is about a route, not one that mentions it.
RE_DESCRIBES_ROUTE = re.compile(r"#|[|*`\s]*(?:GET|POST|PUT|PATCH|DELETE)\b")


def _shape(path: str) -> str:
    """A route with every id written the same way: `/t/{id}/static` and `/t/{{S1.test_id}}/static` are one."""
    return re.sub(r"\{+[^{}]*\}+", "{}", path.split("?")[0]).rstrip("/")


def _described(path: str, routes: list[str]) -> bool:
    """True when the path fits one of the routes: an id in a case may be a real value."""
    parts = _shape(path).split("/")
    return any(len(parts) == len(r) and all(b == "{}" or a == b for a, b in zip(parts, r, strict=True))
               for r in (route.split("/") for route in routes))


def _client_words(rfc: str, contract: str, brief: str) -> dict[str, str]:
    """How the sources spell the web clients as a VALUE: next to the header itself, else in a list with android and
    ios. A client spelled two ways is left out: then nothing says which is right."""
    webs = "|".join(w for name in ("mobileweb", "desktopweb") for w in CLIENTS[name])
    found: dict[str, set[str]] = {}
    header = re.compile(rf"\bX-(?:\w+-)?(?:client|platform)\b[`\"']?\s*[:=]\s*[`\"']?({webs})\b", re.I)
    listed = re.compile(rf"\b({webs})\b[`\"']?,\s*[`\"']?android\b[`\"']?,?\s*(?:and\s+|or\s+)?[`\"']?ios\b", re.I)
    for text, pattern in ((brief, header), (contract, header), (f"{contract}\n{rfc}", listed)):
        for word in {w.lower() for w in pattern.findall(text)}:
            found.setdefault(_client(word), set()).add(word)
        if found:
            break
    return {name: next(iter(words)) for name, words in found.items() if len(words) == 1}


def _response_fields(contract: str) -> list[str]:
    """The fields of the responses the contract shows as JSON. A block is a response when the line just above it
    says so."""
    fields: dict[str, None] = {}
    for m in re.finditer(r"```json(.*?)```", contract, re.S):
        above = contract[:m.start()].rstrip().rsplit("\n", 1)[-1]
        said = re.findall(r"\b(request|response)\b", above, re.I)
        if said and said[-1].lower() == "response":
            fields.update(dict.fromkeys(re.findall(r'"(\w+)"\s*:', m.group(1))))
    return list(fields)


def _row(rfc: str, requirement: str) -> str:
    return next(ln for ln in rfc.splitlines() if re.match(rf"\|\s*\**{requirement}\**\s*\|", ln))


def source_facts(rfc: str, contract: str, brief: str = "") -> dict:
    """What the sources oblige a suite to cover: the RFC's requirement table and which of them set an order; the
    contract's clients (when a header says which one calls), internal routes, the component types it returns,
    whether a guest sees them, the errors its public routes document, its length limits, and which field shows which
    text; and whether expired or scheduled content is dropped. Each is empty when the source does not say."""
    ids = dict.fromkeys(re.findall(r"^\|\s*\**(REQ-\d+)\**\s*\|", rfc or "", re.M))
    text = (contract or "").lower()
    clients = [name for name, words in CLIENTS.items() if RE_CLIENT_HEADER.search(text) and
               any(re.search(rf"(?<![a-z]){w}(?![a-z])", text) for w in words)]
    contract = contract or ""
    public, internal = _split_internal(contract)
    found = list(RE_COMPONENT.finditer(contract))
    components = dict.fromkeys(m.group(1) for m in found)
    ends = [m.start() for m in found[1:]] + [len(contract)]
    tappable = {m.group(1) for m, end in zip(found, ends, strict=False)
                if RE_TARGET.search(contract[m.start():end].split("```")[0])}
    ordered = [r for r in ids if RE_ORDER_REQ.search(_row(rfc, r))]
    errors = dict.fromkeys((int(status), code) for status, cell in
                           re.findall(r"^\|\s*([245]\d\d)\s*\|([^|]*)\|", public, re.M)
                           for code in RE_CODE.findall(cell) or [""] if "_" in code or status[0] != "2")
    titles: dict[str, list[str]] = {}
    for key, value in re.findall(r'"(header|title|heading)"\s*:\s*"([^"]+)"', contract):
        if key not in titles.setdefault(value, []):
            titles[value].append(key)
    lengths = [(f.lower(), int(a), int(b)) for f, a, b in RE_LENGTHS.findall(contract)]
    lengths += [(f.lower(), 0, int(n)) for f, n in RE_MAX_LENGTH.findall(contract)
                if int(n) not in {high for _, _, high in lengths}]
    everything = f"{contract}\n{brief or ''}"
    shown = any(re.search(rf'"{re.escape(code)}"', everything) for _, code in errors if code) or \
        bool(re.search(r'"(?:code|error_code|error)"\s*:|`(?:body\.)?(?:error\.)?(?:code|error_code)`', everything))
    return {"shapes": response_paths.source_shapes(contract, brief or ""),
            "numbers": response_paths.number_fields(contract),
            "error_unshown": any(code for _, code in errors) and not shown,
            "client_words": _client_words(rfc or "", contract, brief or ""),
            "replaces": bool(RE_REPLACES.search(f"{rfc or ''}\n{contract}")), "errors": list(errors),
            "titles": titles, "window": bool(RE_WINDOW_RULE.search(rfc or "")),
            "lengths": list(dict.fromkeys(lengths)), "gated": bool(RE_GATED.search(rfc or "")),
            "edges": _edges(rfc or ""),
            "routes": [_shape(p) for ln in contract.splitlines() if RE_DESCRIBES_ROUTE.match(ln)
                       for p in re.findall(r"(?<=[\s`])/[\w{}./-]+", ln)],
            "fields": _response_fields(public), "items": _item_fields(contract),
            "flags": list(dict.fromkeys(next(filter(None, m.groups())) for m in RE_FLAG_NAME.finditer(rfc or "")
                                        if "feature_flag" not in (m[1] or m[2] or m[3]).lower())),
            "lands_last": [r for r in ids if RE_LANDS_LAST.search(_row(rfc, r))],
            "answers": [int(n) for n in re.findall(r"^\s{0,3}(\d{1,2})\. ", brief or "", re.M)],
            "hosts": sorted({h.lower().rstrip(".") for h in re.findall(r"https?://([\w.-]+)", brief or "")}),
            "requirements": list(ids), "clients": clients, "internal": internal, "components": list(components),
            "tappable": sorted(tappable),
            "ordered": ordered, "guest": bool(components and RE_GUEST.search(contract))}


def _strings(value, key: str = ""):
    """(field, text) of every text in a request body, which an entry holds as JSON."""
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, str(k).lower())
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, key)


def _body(entry: dict):
    try:
        return json.loads(entry.get("body") or "null")
    except (TypeError, ValueError):
        return None


def _text(case: dict) -> str:
    return "\n".join(str(case.get(k) or "") for k in ("title", "precondition", "steps", "test_data", "expected"))


def nobody_writes(cases: list[dict], entries: dict[str, dict]) -> list[str]:
    """One API is either called by a user or by a service. A write sent as nobody, next to writes sent as a user, only
    avoids saying who leaves the record behind."""
    def api(entry):
        return entry["path"].split("?")[0].split("/")[1:4]

    as_user = {tuple(api(e)): str(c.get("persona")) for c in cases if c.get("persona")
               if (e := entries.get(str(c.get("id")))) and e["method"] in WRITES and not e.get("no_auth")}
    out = []
    for c in cases:
        e = entries.get(str(c.get("id"))) or {}
        if e.get("no_auth") and e["method"] in WRITES and 200 <= int(e.get("expect_status") or 0) < 300 \
                and "cleanup" not in e and tuple(api(e)) in as_user:
            out.append(f"{c.get('id')}: it writes `without auth`, but other cases write to the same API as "
                       f"{as_user[tuple(api(e))]} — send it as a persona too, single_use when what it makes cannot be "
                       f"removed")
    return out


def made_up_absences(cases: list[dict], entries: dict[str, dict], sources: str) -> list[str]:
    """A text no source mentions is absent from every page, so checking that it is absent proves nothing."""
    if not sources:
        return []
    checks = [(c.get("id"), a) for c in cases for a in (entries.get(str(c.get("id"))) or {}).get("assert", [])]
    found = {t for _, a in checks if not _absence(a) for t in RE_LITERAL.findall(a["path"].replace('\\"', '"'))}
    return [f"{cid}: it checks that {text!r} is absent, but no source mentions that text, so the check always passes — "
            f"use the text the source gives, or leave the check out" for cid, a in checks if _absence(a)
            for text in RE_LITERAL.findall(a["path"].replace('\\"', '"'))
            if text.lower() not in sources and text not in found and not text.startswith("QA")]


def limits(cases: list[dict], entries: dict[str, dict], questions: list, facts: dict) -> list[str]:
    """The documented errors, length limits and live window: each has a case, or an open question that says why not."""
    out = []
    told = {k: " ".join(str(q[k]) for q in questions if isinstance(q, dict) and q.get(k))
            for k in ("error", "length", "window")}
    by_hand = [c for c in cases if c.get("execution") != "http"]
    for status, code in facts.get("errors", []):
        name = code or str(status)
        seen = any(e.get("expect_status") == status and code in _text(c) for c in cases
                   if (e := entries.get(str(c.get("id"))))) or any(name in _text(c) for c in by_hand)
        if not seen and name not in told["error"]:
            out.append(f"error {status} {code}".rstrip() + f": the contract documents it but no case gets it — add one "
                       f"naming `{name}` (`manual`, or `ui` with a mocked response, when it needs a broken service), "
                       f"or an open_questions.json entry with \"error\": \"{name}\" and why")
    texts = [pair for e in entries.values() for pair in _strings(_body(e))]
    for field, low, high in facts.get("lengths", []):
        named = any(k == field for k, _ in texts)
        sent = {len(s) for k, s in texts if k == field or not named}
        for n in (low - 1, low, high, high + 1) if low else (high, high + 1):
            if n < 1 or n in sent or str(n) in told["length"] or \
                    any(re.search(rf"\b{n}[- ]char", _text(c), re.I) for c in by_hand):
                continue
            size = f"{low} to {high}" if low else f"at most {high}"
            out.append(f"length {n}: the contract allows {field or 'a text of'} {size} characters but no case "
                       f"sends exactly {n} — add one. A string of that length: {'Q' + 'a' * (n - 1)}")
    if facts.get("window") and not told["window"]:
        for what, pattern in (("expired", RE_EXPIRED), ("scheduled", RE_FUTURE)):
            if not any(pattern.search(str(c.get("title") or "")) and
                       RE_NEGATED.search(f"{c.get('title')}\n{c.get('expected')}\n{c.get('steps')}".replace(
                           "== null", " not ")) for c in cases):
                out.append(f"{what} content: the RFC says it is not shown, but no case title names {what} content "
                           f"that is absent — add one, or an open_questions.json entry with a \"window\" key and why")
    return out


def coverage(cases: list[dict], entries: dict[str, dict], questions, facts: dict) -> list[str]:
    """Nothing the sources require may go missing without a word: a case, or an open_questions.json entry with why."""
    questions = questions if isinstance(questions, list) else []
    cited = set(re.findall(r"\bREQ-\d+\b", " ".join(str(c.get("requirement") or "") for c in cases)))
    told = set(re.findall(r"\bREQ-\d+\b", json.dumps(questions)))
    out = [f"{r}: no case cites it and qa/open_questions.json does not say why — write a case, or an entry that names "
           f"{r} with the reason in `tested_as`" for r in facts.get("requirements", []) if r not in cited | told]
    sent = {_sent_client(e)[1] for e in entries.values()}

    def excuses(key):
        return {str(q.get(key) or "").lower() for q in questions if isinstance(q, dict)} - {""}

    excused = excuses("client")
    for name in facts.get("clients", []) if entries else ():
        if name not in sent and not {name, *CLIENTS[name]} & excused:
            out.append(f"client {name}: the contract covers it but no http case is sent as {name}, in the header "
                       f"the contract reads the client from (`X-CLIENT`, `X-Platform`, …) — add one, or an "
                       f"open_questions.json entry with \"client\": \"{name}\" and why")
    ui = [c for c in cases if c.get("execution") == "ui" and c.get("surface") != "admin"]
    taps = " ".join(line for c in ui for line in str(c.get("steps") or "").splitlines() if RE_TAP.search(line))
    told_as = "\n".join(str(c.get(k) or "") for c in ui for k in ("title", "precondition", "steps"))
    for name in facts.get("components", []):
        if name not in facts.get("tappable", facts["components"]):
            if not re.search(rf"\b{name}\b", told_as) and name.lower() not in excuses("component"):
                out.append(f"component {name}: the contract returns it but no ui case looks at it — add a case that "
                           f"checks what it shows (name `{name}` in that step), or an open_questions.json entry with "
                           f"\"component\": \"{name}\" and why")
        elif not re.search(rf"\b{name}\b", taps) and name.lower() not in excuses("component"):
            out.append(f"component {name}: the contract returns it but no ui case taps one — add a case that sees it "
                       f"on the page, taps it (name `{name}` in that step) and checks what opens, or an "
                       f"open_questions.json entry with \"component\": \"{name}\" and why")
    if facts.get("guest") and not excuses("guest") and not RE_GUEST.search(told_as):
        out.append("guest: the contract answers a guest differently but no ui case opens the page as one — add it, or "
                   "an open_questions.json entry with a \"guest\" key and why")
    if facts.get("gated") and cases and not excuses("flag"):
        told_all = [f"{c.get('title')}\n{c.get('precondition')}" for c in cases]
        for state, pattern in (("on", RE_GATE_ON), ("off", RE_GATE_OFF)):
            if not any(pattern.search(t) for t in told_all):
                out.append(f"flag {state}: the RFC puts the feature behind a flag or an experiment, but no case says "
                           f"it runs with it {state} — add one that says so in its precondition, or an "
                           f"open_questions.json entry with a \"flag\" key and why")
    flags = facts.get("flags", [])
    for name in flags if len(flags) > 1 and cases else ():
        off = any(re.search(rf"\b{name}\b[^.;\n]{{0,40}}{RE_OFF.pattern}", f"{c.get('title')}\n{c.get('precondition')}",
                            re.I) for c in cases)
        if not off and not any(re.search(rf"\b{name}\b", said, re.I) for said in excuses("flag")):
            out.append(f"flag {name}: the RFC names several flags, but no case runs with this one off — add one whose "
                       f"precondition says `{name}` is off and that checks what is shown then, or an "
                       f"open_questions.json entry with \"flag\": \"{name}\" and why")
    checked = "\n".join(_text(c) for c in cases)
    unseen = [f for f in facts.get("fields", []) if cases and not re.search(rf"\b{f}\b", checked)
              and not any(re.search(rf"\b{f}\b", said, re.I) for said in excuses("field"))]
    if unseen:
        out.append(f"fields: the contract's responses carry {', '.join(unseen)}, but no case names them — check each "
                   f"in a case that gets that response, at the path the contract shows, or list those not worth a "
                   f"check in an open_questions.json entry with \"field\": \"name, name\" and why")
    for r in facts.get("lands_last", []):
        mine = [c for c in cases if r in re.findall(r"\bREQ-\d+\b", str(c.get("requirement") or ""))]
        if mine and not any(RE_LAST.search(str(c.get("title") or "")) for c in mine) and \
                r not in json.dumps([q for q in questions if isinstance(q, dict) and q.get("last")]):
            out.append(f"{r}: a new item lands at the bottom, but no case title that cites it says so — add one that "
                       f"adds an item and checks it is last, or an open_questions.json entry with \"last\": "
                       f"\"{r}\" and why")
    said = "\n".join(str(c.get("qa_comment") or "") for c in cases)
    noted = {str(q.get("brief")) for q in questions if isinstance(q, dict)}
    for n in facts.get("answers", []):
        if str(n) not in noted and not re.search(rf"\bbrief (?:item |answer |#)?{n}\b", said, re.I):
            out.append(f"brief {n}: no case says it tests this answer of the brief — write one for each thing it "
                       f"states and put `brief item {n}` in its qa_comment, or an open_questions.json entry with "
                       f"\"brief\": {n} and why there is nothing to test")
    def cites(text, edge):
        return re.search(rf"\bedge\b[^\n]*?(?<![\d.]){re.escape(edge)}(?![\d]|\.\d)", text, re.I)

    excused_edges = "edge " + ", ".join(str(q["edge"]) for q in questions if isinstance(q, dict) and q.get("edge"))
    if cases and (bare := [f"{k} ({v})" for k, v in facts.get("edges", {}).items()
                           if not cites(said, k) and not cites(excused_edges, k)]):
        out.append(f"edge cases: no case says it tests these entries of the RFC's edge case lists: {'; '.join(bare)} — "
                   f"test each and put `edge <number>` in that case's qa_comment, or list the ones with nothing to "
                   f"test in open_questions.json entries with \"edge\": \"number, number\" and why")
    ordering = [q for q in questions if isinstance(q, dict) and q.get("order")]
    for r in facts.get("ordered", []) if cases else ():
        mine = [c for c in cases if r in re.findall(r"\bREQ-\d+\b", str(c.get("requirement") or ""))]
        shown = any(_orders(entries[str(c.get("id"))]) if str(c.get("id")) in entries else
                    RE_ORDER_REQ.search(f"{c.get('title') or ''}\n{c.get('expected') or ''}") for c in mine)
        if mine and not shown and r not in json.dumps(ordering):
            out.append(f"{r}: it sets an order, but none of its {len(mine)} cases checks one — add a case that shows "
                       f"which item is first and which is second, or an open_questions.json entry with \"order\": "
                       f"\"{r}\" and why")
    if facts.get("ordered") and entries and not excuses("order") and not any(_orders(e) for e in entries.values()):
        out.append(f"order: {', '.join(facts['ordered'])} set an order but no http case checks which item is first and "
                   f"which is second in the response — add one, or an open_questions.json entry with an \"order\" key "
                   f"and why")
    return out


def failures(cases: list[dict], entries: dict[str, dict], users=None, setups=None, questions=None,
             facts: dict | None = None) -> list[str]:
    """Every rule. `entries` holds the parsed spec entry of each http case that parsed."""
    users = users if users is not None else {}
    known = users if isinstance(users, dict) else {}
    out: list[str] = []
    for c in cases:
        out += any_case(c)
        if (entry := entries.get(str(c.get("id")))) is not None:
            out += http_case(c, entry, known)
            out += order_checked(c, entry)
    out += same_request(cases, entries)
    out += users_of(cases, known)
    out += flag_users(cases, known, (facts or {}).get("flags", []))
    out += http_users(cases, entries, known, (facts or {}).get("internal", []))
    out += checked_where_used(cases, entries, known)
    out += absence_pairs(cases, entries)
    out += dependencies(cases)
    out += fixed_addresses(cases, (facts or {}).get("hosts", []))
    out += personas_mod.validate(users, cases, setups)
    out += nobody_writes(cases, entries)
    out += page_setups(cases, entries, setups if setups is not None else {}, (facts or {}).get("titles"))
    types = (facts or {}).get("components", [])
    out += unlisted_components(cases, entries, setups, types)
    out += wrong_selectors(cases, entries, (facts or {}).get("items", {}))
    out += flag_hides_absence(cases, entries, setups, types)
    out += persona_checks_hold(cases, setups, known, types)
    out += left_changed(cases, known)
    out += spare_rounds(cases, entries, setups)
    out += unsaid(cases, entries, setups, facts or {})
    out += client_spelling(cases, entries, (facts or {}).get("client_words", {}))
    out += one_field_put(cases, entries) if (facts or {}).get("replaces") else []
    out += impossible_checks(known)
    rows = {**{f"personas.json {k}": v for k, v in known.items() if isinstance(v, dict)},
            **{str(c.get("id")): c for c in cases}}
    out += response_paths.misplaced(rows, (facts or {}).get("shapes", []))
    out += response_paths.text_for_number(rows, (facts or {}).get("numbers", []))
    out += guessed_error_field(cases, entries, facts or {})
    out += made_up_absences(cases, entries, (facts or {}).get("text", ""))
    out += coverage(cases, entries, questions, facts or {})
    out += limits(cases, entries, questions if isinstance(questions, list) else [], facts or {})
    return out
