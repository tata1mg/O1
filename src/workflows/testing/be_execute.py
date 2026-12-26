"""BE test executor — runs cases against a live service and classifies each outcome.

Ported from test_agent tools/be_execute.py @ ca7d4ce. `run_case`, `parse_curl` and `dig` are unchanged in
behaviour — tests/testing/test_be_execute.py holds the same 17 assertions as the original script. What
changed: the curl binary and the request timeout are flags rather than literals, the Kiwi write side moved
behind `CaseStore`, and the run loop lives in `stages/execute_be` (which also persists `qa/results.json`,
something test_agent never wrote — stdout was the only local record).

The envelope (host, auth, geo, platform, version headers) comes from a captured curl rather than being
transcribed field by field. That was a measured decision: a hand-trimmed cookie jar returned 403 Bad CSRF
Token where the full captured one returned 200, and the difference was not obvious by inspection.

Assertions come from the CONTRACT, never from the implementation — an agent that reads the handler to
decide what correct means writes tests that always pass.

The classification rule the whole module exists to protect: **a FAIL must mean a defect.** Transport
problems are ERROR or BLOCKED; only a held-and-broken assertion is a FAIL.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time

from .masking import MASK, mask, personal_path

#: Default curl binary / timeout. Overridden by flags `testing.curl_path` / `testing.timeout_s`.
DEFAULT_CURL = "/usr/bin/curl"
DEFAULT_TIMEOUT_S = 30
#: subprocess gets this much slack over the curl -m timeout so curl's own timeout wins the race.
SUBPROCESS_SLACK_S = 10


def parse_curl(text: str) -> dict:
    """Pull the reusable envelope out of a captured curl: url, method, headers, cookies."""
    text = text.strip().replace("\\\n", " ").replace("\\\r\n", " ")
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    env = {"url": None, "method": None, "headers": {}, "cookie": None, "body": None}
    i = 0
    while i < len(parts):
        p = parts[i]
        if p in ("-H", "--header") and i + 1 < len(parts):
            k, _, v = parts[i + 1].partition(":")
            env["headers"][k.strip().lower()] = v.strip()
            i += 2
        elif p in ("-b", "--cookie") and i + 1 < len(parts):
            env["cookie"] = parts[i + 1]
            i += 2
        elif p in ("-X", "--request") and i + 1 < len(parts):
            env["method"] = parts[i + 1]
            i += 2
        elif p in ("--data", "--data-raw", "-d") and i + 1 < len(parts):
            env["body"] = parts[i + 1]
            env["method"] = env["method"] or "POST"
            i += 2
        elif p.startswith("http"):
            env["url"] = p
            i += 1
        else:
            i += 1
    if env["cookie"] is None:
        env["cookie"] = env["headers"].pop("cookie", None)
    env["method"] = env["method"] or "GET"
    m = re.match(r"(https?://[^/]+)", env["url"] or "")
    env["origin"] = m.group(1) if m else None
    return env


#: One step of a path: a `[key=value]` selector, or a plain key / list index.
_RE_SEGMENT = re.compile(r'\[([\w.]+)=(?:"([^"]*)"|([^\]"]+))\]|([^.\[\]]+)')
_ABSENT = "__MISSING__"


def is_missing(value) -> bool:
    return isinstance(value, tuple) and bool(value) and value[0] == _ABSENT


def dig(obj, path: str):
    """data.mix_panel_data.labs_careplan_variant -> value, or a ("__MISSING__", path) miss marker.

    `widgets[type=banner].data` takes the first list item whose `type` is `banner`; none counts as missing."""
    cur = obj
    for m in _RE_SEGMENT.finditer(path):
        key, quoted, bare, seg = m.groups()
        if key:
            want = quoted if quoted is not None else bare
            if not isinstance(cur, list):
                return (_ABSENT, path)
            hits = [i for i in cur if not is_missing(v := dig(i, key)) and _text(v) == want]
            if not hits:
                return (_ABSENT, path)
            cur = hits[0]
            continue
        if isinstance(cur, list):
            try:
                cur = cur[int(seg)]
                continue
            except (ValueError, IndexError):
                return (_ABSENT, path)
        if not isinstance(cur, dict) or seg not in cur:
            return (_ABSENT, path)
        cur = cur[seg]
    return cur


def _text(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _missing_list(payload, path: str) -> str:
    """The list a `[key=value]` selector searches, when it is not there; else "". "No banner widget" means
    something only when there was a list of widgets to look in."""
    for m in _RE_SEGMENT.finditer(path):
        where = path[:m.start()]
        if m.group(1) and where and not isinstance(dig(payload, where), list):
            return where
    return ""


#: Keys of the response envelope the gateway and the services put around their content.
_ENVELOPE = ("data", "meta", "is_success", "status_code", "partial_complete", "error", "errors", "message")


def _wrapped(payload, checks: list[dict]) -> str:
    """Why these checks cannot be judged when the response holds under `data` what they look for at the top level,
    else "". Judged as they stand, every "is there" check would report a defect and every "is not there" one hold."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return ""
    names = list(dict.fromkeys(m.group(4) for c in checks if (m := _RE_SEGMENT.match(c["path"])) and m.group(4)))
    if any(n in payload for n in names):
        return ""  # some check does read the top level, so the case knows this shape
    content = [n for n in names if n not in _ENVELOPE]
    inside = [n for n in content if n in payload["data"]]
    if not inside and not (content and "is_success" in payload):
        return ""
    name = (inside or content)[0]
    return (f"the response is wrapped in `data`, but the case reads `{name}` at the top level — if the wrapper is "
            f"right, correct the contract and use body.data.{name}")


#: A whole object quoted in a verdict buries it.
MAX_SHOWN = 300


def _shown(path: str, got) -> str:
    """A value as a verdict quotes it. Verdicts are uploaded with the result, so a person's data is not quoted."""
    if got in (None, "", [], {}):
        return repr(got)
    if personal_path(path):
        return MASK
    text = repr(mask(got) if isinstance(got, (dict, list)) else got)
    return text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN] + "…"


def _unmet(req: dict, payload) -> str | None:
    """None when a Require holds, else what was found instead."""
    got = dig(payload, req["path"]) if payload is not None else (_ABSENT, req["path"])
    missing = is_missing(got)
    if missing and "equals" in req and req["equals"] is None and not _missing_list(payload, req["path"]):
        return None  # "Require body.x == null": the state wanted is that it is not there
    bad = (missing
           or (req.get("non_empty") and got in (None, "", [], {}))
           or (req.get("empty") and got not in ("", [], {}))
           or ("equals" in req and got != req["equals"])
           or ("matches" in req and not re.search(req["matches"], str(got))))
    if not bad:
        return None
    if missing:
        where = _missing_list(payload, req["path"])
        return f"missing (there is no `{where}` list in the response)" if where else "missing"
    return _shown(req["path"], got)


#: Headers that carry an identity. `without auth` sends none of them.
AUTH_HEADERS = ("cookie", "authorization", "x-auth-token", "x-access-token", "x-csrf-token", "x-shared-context")


#: Cookies that are there only once somebody has signed in; a visitor's session has cookies too, but not these.
_LOGIN_COOKIES = ("authtoken", "userid")


def signed_in(env: dict, headers_too: bool = True) -> bool:
    """Whether a captured curl carries somebody's login. `headers_too=False` leaves out the token headers, which a
    visitor's own session may also have."""
    if headers_too and any(env["headers"].get(h) for h in ("authorization", "x-auth-token", "x-access-token")):
        return True
    cookies = dict(c.strip().partition("=")[::2] for c in str(env.get("cookie") or "").split(";"))
    return any(v.strip() for k, v in cookies.items() if k.strip().lower() in _LOGIN_COOKIES)


def _send(req: dict, env: dict, timeout: int, curl_path: str) -> dict:
    """One request on the envelope, with the headers the request itself states on top.
    -> {code, payload, elapsed} or {error, elapsed}."""
    url = env["origin"] + req["path"] if req["path"].startswith("/") else req["path"]
    cmd = [curl_path, "-s", "-o", "-", "-w", "\n__STATUS__%{http_code}",
           "-m", str(timeout), "-X", req.get("method", env["method"]), url]
    # The body is the CASE's, never the captured curl's. The curl is the envelope (host, identity,
    # headers); its body belongs to whichever request it was captured from. Falling back to it sent that
    # one body with every POST in the suite (and with GETs too) — a request no case described.
    body = req.get("body")
    if isinstance(body, (dict, list)):  # a hand-written spec may give the body as JSON, not a string
        body = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    no_auth = bool(req.get("no_auth"))
    headers = {k: v for k, v in env["headers"].items()
               if k != "content-length" and not (no_auth and k in AUTH_HEADERS)}
    # The case's own headers win: they are what the case is about. A captured `x-client: mobileweb` next to a
    # case's `X-CLIENT: android` would send both.
    headers.update({k.lower(): v for k, v in (req.get("headers") or {}).items()})
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    if body and "content-type" not in headers:
        cmd += ["-H", "content-type: application/json"]  # curl would otherwise send form-urlencoded
    if env["cookie"] and not no_auth:
        cmd += ["-b", env["cookie"]]
    if body:
        cmd += ["--data-raw", body]

    t0 = time.time()
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout + SUBPROCESS_SLACK_S).stdout
    except subprocess.TimeoutExpired:
        return {"error": "request timed out", "elapsed": time.time() - t0}
    elapsed = round(time.time() - t0, 2)
    raw, _, code = out.rpartition("\n__STATUS__")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = None
    return {"code": (code or "0").strip(), "payload": payload, "elapsed": elapsed}


#: Why a state check did not hold: it could not be made, the login was refused, or the state is another one.
UNCHECKED, REFUSED, OTHER_STATE = "unchecked", "refused", "other_state"


def check_state(req: dict, env: dict, timeout: int = DEFAULT_TIMEOUT_S, curl_path: str = DEFAULT_CURL) -> str:
    """Send a request that only checks state and hold its Requires -> "" when they hold, else why not."""
    return state_problem(req, env, timeout, curl_path)[1]


def state_problem(req: dict, env: dict, timeout: int = DEFAULT_TIMEOUT_S,
                  curl_path: str = DEFAULT_CURL) -> tuple[str, str]:
    """`check_state` with what kind of failure it is -> (kind, why), ("", "") when every Require holds."""
    r = _send(req, env, timeout, curl_path)
    if r.get("error"):
        return UNCHECKED, r["error"]
    if not str(r["code"]).startswith("2"):
        return (REFUSED if str(r["code"]) in ("401", "403") else UNCHECKED,
                f"{req['path']} answered HTTP {r['code']}")
    if why := _wrapped(r["payload"], req.get("require", [])):
        return UNCHECKED, why
    for need in req.get("require", []):
        try:
            found = _unmet(need, r["payload"])
        except re.error as exc:
            return UNCHECKED, f"{need['path']}: /{need['matches']}/ is not a valid regular expression ({exc})"
        if found is not None:
            return OTHER_STATE, f"{need['path']} = {found}"
    return "", ""


def run_case(case: dict, env: dict, timeout: int = DEFAULT_TIMEOUT_S, curl_path: str = DEFAULT_CURL) -> dict:
    """One case: its Setup check, its request and assertions, then its Cleanup. Never raises: classifies.

    Cleanup runs once the case's own request has gone out, whatever the verdict. A failed Cleanup never changes
    the verdict; it is reported as `cleanup_error`, because the account is no longer in the state others expect."""
    if case.get("setup"):
        why = check_state(case["setup"], env, timeout, curl_path)
        if why:
            return {"status": "BLOCKED", "detail": f"setup not met: {why}", "elapsed": 0}
    result = _run_request(case, env, timeout, curl_path)
    if case.get("cleanup"):
        r = _send(case["cleanup"], env, timeout, curl_path)
        if r.get("error") or not str(r["code"]).startswith("2"):
            result["cleanup_error"] = r.get("error") or f"HTTP {r['code']}"
            result["detail"] += f" · cleanup failed ({result['cleanup_error']}): the account keeps this change"
    return result


def _run_request(case: dict, env: dict, timeout: int, curl_path: str) -> dict:
    """Issue one request and evaluate its assertions. Never raises: classifies instead."""
    r = _send(case, env, timeout, curl_path)
    if r.get("error"):
        return {"status": "ERROR", "detail": r["error"], "elapsed": r["elapsed"]}
    code, payload, elapsed = r["code"], r["payload"], r["elapsed"]
    expected = str(case.get("expect_status", ""))

    # transport-level problems are ERROR/BLOCKED, never FAIL — a FAIL must mean a defect
    if code == "0":
        return {"status": "ERROR", "detail": "no response", "elapsed": elapsed}
    # An auth refusal is a result only when the case is about being refused AND we know who was asking: it sent
    # no login, or its persona's session was checked at the start of the run. Otherwise it is an expired curl,
    # and counting it would turn every stale session into a PASS.
    known_caller = bool(case.get("no_auth") or case.get("identity_checked"))
    if code in ("401", "403") and not (code == expected and known_caller):
        return {"status": "BLOCKED", "detail": f"HTTP {code} - session or CSRF rejected; recapture the curl",
                "elapsed": elapsed, "http": code}
    # A 404 the case expects counts only when the body has the very fields the case checks: that is the service
    # answering. An edge that does not know the route answers 404 too, sometimes in JSON of its own.
    from_service = payload is not None and case.get("assert") and not any(
        is_missing(dig(payload, a["path"])) for a in case["assert"])
    if code == "404" and not (expected == "404" and from_service):
        return {"status": "BLOCKED", "detail": f"HTTP 404 - {case['path']} not reachable at this layer",
                "elapsed": elapsed, "http": code}
    # A 400 the case did not ask for almost always means the request was wrong — a missing required
    # parameter, the wrong identity — not that the service is broken. Measured 2026-08-26: the CP contract
    # documents "unchanged path/params" without listing them, so derived cases omitted types/type and four
    # came back FAIL against a service that was healthy enough to return 3 PASSes on the same endpoint
    # seconds later.
    #
    # A case that expects another refusal is different: being refused is what it tests, and the wrong error is a
    # finding. Measured on mars 2026-12-25: a guest got 400 where the contract says 401, reported as BLOCKED. A 401 or
    # 403 still needs a caller we know, as above.
    other_refusal = expected[:1] in ("4", "5") and (known_caller or expected not in ("401", "403"))
    if code == "400" and expected != "400" and not other_refusal:
        return {"status": "BLOCKED", "elapsed": elapsed, "http": code, "payload": payload,
                "detail": "HTTP 400 - the service rejected the request; check the parameters "
                          "and identity before suspecting the code"}
    if code == "429":
        return {"status": "BLOCKED", "detail": "HTTP 429 - rate limited; back off",
                "elapsed": elapsed, "http": code}
    # 502/503/504 mean the edge could not reach the origin. That is the environment, not the code, and
    # calling it FAIL is how a suite starts lying: measured 2026-08-21, a Cloudflare 503 was first
    # reported as two defects.
    if code in ("502", "503", "504"):
        return {"status": "ERROR", "detail": f"HTTP {code} - upstream unavailable (edge error, not a defect)",
                "elapsed": elapsed, "http": code}
    if payload is None:
        return {"status": "ERROR", "detail": f"HTTP {code} but body is not JSON - infrastructure page, not the API",
                "elapsed": elapsed, "http": code}

    # A pattern that will not compile cannot judge anything. The case is unusable, which is ERROR — the
    # fault is in the spec, not the service — and reporting it that way keeps the rest of the suite
    # running. Measured 2026-08-26: one mis-transcribed pattern (`^https:\`) raised re.error mid-suite and
    # took the whole run down with it, leaving 18 of 25 cases IDLE after 7 had already passed.
    for a in (*case.get("require", []), *case.get("assert", [])):
        if "matches" not in a:
            continue
        try:
            re.compile(a["matches"])
        except re.error as exc:
            return {"status": "ERROR", "http": code, "elapsed": elapsed, "payload": payload,
                    "detail": f"{a['path']}: /{a['matches']}/ is not a valid regular "
                              f"expression ({exc}) - the case's pattern was not "
                              f"transcribed correctly"}

    # Only on the status the case expects: a wrong status is a finding whatever the body looks like.
    if code == str(case.get("expect_status", code)) and (
            why := _wrapped(payload, [*case.get("require", []), *case.get("assert", [])])):
        return {"status": "BLOCKED", "http": code, "elapsed": elapsed, "payload": payload, "detail": why}

    # Preconditions first. A case whose precondition is unmet is BLOCKED, never FAIL or PASS: it did not
    # test what it claims. Measured 2026-08-21 — omitting x-client made the experiment report disabled, so
    # the endpoint returned 200 with an empty cohort and a status-only assertion would have passed while
    # verifying the wrong branch.
    for req in case.get("require", []):
        shown = _unmet(req, payload)
        if shown is not None:
            return {"status": "BLOCKED", "http": code, "elapsed": elapsed, "payload": payload,
                    "detail": f"precondition not met: {req['path']} = {shown}"
                              f"{' - ' + req['why'] if req.get('why') else ''}"}

    fails = []
    if "expect_status" in case and code != str(case["expect_status"]):
        fails.append(f"status: expected {case['expect_status']}, got {code}")
    for a in case.get("assert", []):
        got = dig(payload, a["path"]) if payload is not None else (_ABSENT, a["path"])
        if is_missing(got):
            # `equals: null` is how a case says "this must NOT be there" — the fourth slot in a
            # three-slot response, a second department that should not exist. Absent satisfies it.
            # Failing here instead would report a defect for behaving exactly as specified, which is the
            # same lie as a false PASS, pointing the other way.
            if "equals" in a and a["equals"] is None:
                if where := _missing_list(payload, a["path"]):
                    fails.append(f"{a['path']}: there is no `{where}` list to look in, so its absence proves nothing")
                continue
            if where := _missing_list(payload, a["path"]):
                fails.append(f"{a['path']}: there is no `{where}` list in the response (contract drift?)")
                continue
            parent = a["path"].rsplit(".", 1)[0] if "." in a["path"] else ""
            sib = dig(payload, parent) if parent else payload
            avail = ", ".join(list(sib)[:8]) if isinstance(sib, dict) else "n/a"
            fails.append(f"{a['path']}: key not in response (contract drift? present at "
                         f"{parent or 'root'}: {avail})")
            continue
        if "equals" in a and got != a["equals"]:
            fails.append(f"{a['path']}: expected {a['equals']!r}, got {_shown(a['path'], got)}")
        if a.get("present") and (got is None or got == ""):
            fails.append(f"{a['path']}: present but empty")
        # `is non-empty` was derived but never judged here: `[]` passed it until 2026-12-24.
        if a.get("non_empty") and got in (None, "", [], {}):
            fails.append(f"{a['path']}: expected non-empty, got {got!r}")
        if a.get("empty") and got not in ("", [], {}):
            fails.append(f"{a['path']}: expected empty, got {_shown(a['path'], got)[:120]}")
        if "matches" in a and not re.search(a["matches"], str(got)):
            fails.append(f"{a['path']}: {_shown(a['path'], got)} does not match /{a['matches']}/")

    return {"status": "FAIL" if fails else "PASS",
            "detail": "; ".join(fails) or "all assertions held",
            "elapsed": elapsed, "http": code, "payload": payload}


def in_order(spec: list[dict]) -> list[dict]:
    """Dependencies before the cases that need them; then reads before writes, so a case that changes a shared
    account runs after the ones that only look at it. Otherwise the suite's own order."""
    by_id = {c["extid"]: c for c in spec}
    out: list[dict] = []
    seen: set[str] = set()

    def place(c: dict) -> None:
        if c["extid"] in seen:
            return
        seen.add(c["extid"])  # before its dependencies: a cycle ends here instead of recursing
        for dep in c.get("depends_on", []):
            if dep in by_id:
                place(by_id[dep])
        out.append(c)

    for c in sorted(spec, key=lambda c: c.get("method", "GET") not in ("GET", "HEAD")):
        place(c)
    return out


def preflight(spec: list[dict], env: dict, timeout: int = DEFAULT_TIMEOUT_S,
              curl_path: str = DEFAULT_CURL) -> dict:
    """One real request against the first entry's path, to fail fast on a dead environment.

    Note (unchanged from test_agent): BLOCKED and 404 PASS preflight — only ERROR is fatal. The point is
    "can we reach anything at all", not "is this route right".
    """
    return run_case({"extid": "__preflight__", "path": spec[0]["path"],
                     "method": spec[0].get("method", "GET"), "body": spec[0].get("body"),
                     "headers": spec[0].get("headers"), "no_auth": spec[0].get("no_auth")},
                    env, timeout=timeout, curl_path=curl_path)
