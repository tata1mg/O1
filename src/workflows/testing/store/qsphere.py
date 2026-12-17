"""`QSphereCaseStore` — generated cases uploaded to QSphere as drafts for review (way 1, flow 1).

QSphere (the in-house TCMS, repo 1mg-qa-intelligence) takes cases written elsewhere on
`POST <url>/worker/import/cases` with an agent token (`qsp_…`, write access; it acts as the person who made it).
The cases land under `service` → `requirement` (created when missing, named after the feature) as drafts. A
later upload of the same `service + source + case id` updates a draft nobody edited and leaves a reviewed or
edited case alone — QSphere's rule, reported back as `kept_reviewed` and counted here as `protected`.

The mapping mirrors QSphere's own `testagent_cases.cases_from_rows` (origin/master 3747ad3), so a case looks
the same whether O1 uploads it or QSphere's worker imports it: the case id is `external_id`, the id's code
(FUNC, NEG, EDGE…) gives the category, the surface the platform, the module the group (`kiwi_category`), the
QA comment the reference. QSphere keeps the first 8 tags, so they are chosen and ordered here.

Generation only. Reading cases back and every execution call (`create_run`, `record_execution`, `attach`,
`attachment_url`, `comment_execution`, `list_cases`) raise `NotImplementedError` naming the store: executing
cases from QSphere and sending results back is flow 2, not built.

The token is read from `O1_QSPHERE_TOKEN`, else from `testing.qsphere_auth_file` (chmod 600). Never from
config.json, never logged. A run QSphere's own worker started (`O1_LAUNCHER=qsphere`) never gets this store:
`get_store` gives it the JSON store (F3).
"""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from ..schema import TYPE_CODES, render_text
from . import Case, Run

TOKEN_ENV = "O1_QSPHERE_TOKEN"
TIMEOUT_S = 60
#: QSphere's `ImportedCase` / `CasesImport` limits (backend/app/api/workers.py). Over them the whole upload is
#: refused with a 422, so every field is cut to fit here.
MAX_CASES, MAX_EXTID, MAX_TITLE, MAX_REQUIREMENT, MAX_SERVICE = 2000, 120, 240, 160, 120
MAX_STEPS, MAX_PRECONDITIONS, MAX_TEST_DATA, MAX_EXPECTED = 200, 100, 200, 40000
MAX_GROUP, MAX_REFERENCE, MAX_TEXT = 300, 400, 4000
#: QSphere stores only the first 8 tags of a case (`case.tags[:8]` in `_case_fields`).
MAX_TAGS = 8
#: the id's code -> QSphere category (testagent_cases.CATEGORY)
CATEGORY = {"FUNC": "functional", "NEG": "negative", "EDGE": "boundary", "VALID": "functional", "UI": "functional",
            "SEC": "security", "ERR": "negative", "PERM": "security", "DVAL": "functional", "BOUND": "boundary",
            "REGR": "regression", "API": "api", "PERF": "performance", "STATE": "functional"}
#: O1 surface -> QSphere platform (testagent_cases.PLATFORM); anything else is QSphere's `cross_platform`
PLATFORM = {"backend": "api", "android": "android", "ios": "ios", "web": "web"}
PRIORITY = ("critical", "high", "medium", "low")
_UUID_ONLY = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_NUMBERING = re.compile(r"^\s*(?:\d+[.)]|[-*])\s*")


class QSphereError(RuntimeError):
    """QSphere refused or could not be reached; the message says which and what to do."""


def read_token(token_file: str) -> str:
    """The agent token: `O1_QSPHERE_TOKEN`, else the token file. '' when neither has one."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        return token
    path = Path(token_file or "").expanduser()
    try:
        return path.read_text(encoding="utf-8").strip() if token_file and path.is_file() else ""
    except OSError:
        return ""


def auth_file_open_to_others(token_file: str) -> bool:
    path = Path(token_file or "").expanduser()
    return bool(token_file) and path.is_file() and bool(path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


def _text(value) -> str:
    if isinstance(value, list):
        return "\n".join(str(v) for v in value).strip()
    return str(value or "").strip()


_STEP_START = re.compile(r"^\s*\d+[.)]\s*")


def _lines(value, limit: int) -> list[str]:
    """O1's numbered steps as QSphere's list of steps, numbering removed. A line that does not start a new number
    belongs to the step above (a pretty-printed JSON request body), so it is kept inside that step: split into
    steps of its own, `be_spec` could not put the body back together after a round trip. Steps with no numbering
    at all are one per line, bullets removed."""
    raw = [line for line in _text(value).replace("\r", "").split("\n")]
    if not any(_STEP_START.match(line) for line in raw):
        out = [_NUMBERING.sub("", line).strip() for line in raw]
        return [line[:MAX_TEXT] for line in out if line][:limit]
    steps: list[str] = []
    for line in raw:
        if _STEP_START.match(line) or re.match(r"^\s*[-*]\s+", line) or not steps:
            steps.append(_NUMBERING.sub("", line).strip())
        elif line.strip():
            steps[-1] += "\n" + line.rstrip()
    return [step[:MAX_TEXT] for step in steps if step.strip()][:limit]


def _single(value) -> list[str]:
    text = _text(value)
    return [text[:MAX_TEXT]] if text and text.lower() != "n/a" else []


def code_of(extid: str) -> str:
    """TC-<FEATURE>-<MODULE>-<CODE>-<NN> -> CODE (QSphere's own reading of the id)."""
    return extid.rsplit("-", 2)[-2] if extid.count("-") >= 3 else ""


def case_tags(case: dict, source: str, extra: tuple[str, ...] = ()) -> list[str]:
    """At most 8 (QSphere keeps no more), most useful first: where it came from, how it runs, where it runs, its
    scenario, its code, then the suite-level tags (`source:`, `jira:`)."""
    code = code_of(_text(case.get("id")))
    tags = [source, f"exec:{case['execution']}" if case.get("execution") else "",
            f"surface:{case['surface']}" if case.get("surface") else "",
            f"scenario:{case['scenario_id']}" if case.get("scenario_id") else "", code.lower(), *extra]
    out: list[str] = []
    for tag in tags:
        if tag and tag not in out:
            out.append(tag[:100])
    return out[:MAX_TAGS]


def imported_case(case: dict, source: str, extra: tuple[str, ...] = ()) -> dict:
    """One O1 case as QSphere's `ImportedCase`. Raises ValueError for a case QSphere cannot take at all."""
    extid = _text(case.get("id"))
    title = _text(case.get("title"))
    if not extid or len(extid) > MAX_EXTID:
        raise ValueError(f"case id {extid!r} must be 1-{MAX_EXTID} characters for QSphere")
    if len(title) < 3:
        raise ValueError(f"{extid}: QSphere needs a title of at least 3 characters")
    priority = _text(case.get("priority")).lower()
    note = _text(case.get("qa_comment"))
    row = {
        "external_id": extid,
        "title": title[:MAX_TITLE],
        "priority": priority if priority in PRIORITY else "medium",
        "category": CATEGORY.get(code_of(extid), "functional"),
        "platform": PLATFORM.get(_text(case.get("surface")).lower(), "cross_platform"),
        "preconditions": _single(case.get("precondition"))[:MAX_PRECONDITIONS],
        "steps": _lines(case.get("steps"), MAX_STEPS),
        "test_data": _single(case.get("test_data"))[:MAX_TEST_DATA],
        "expected_result": _text(case.get("expected"))[:MAX_EXPECTED],
        "tags": case_tags(case, source, extra),
        "kiwi_category": _text(case.get("module"))[:MAX_GROUP] or None,
        "reference": None if not note or note.lower() == "n/a" or _UUID_ONLY.match(note) else note[:MAX_REFERENCE],
    }
    return {k: v for k, v in row.items() if v is not None}


# ---- reading cases back (flow 2) -------------------------------------------------------------------------------

#: QSphere review status -> the store status O1's stages gate on (only CONFIRMED cases run)
REVIEW = {"approved": "CONFIRMED", "draft": "PROPOSED", "rejected": "DISABLED"}
#: QSphere platform -> O1 surface (`cross_platform` has none)
SURFACE = {"api": "backend", "android": "android", "ios": "ios", "web": "web", "mobile_web": "web"}
_TYPE_OF_CODE = {code: name for name, code in TYPE_CODES.items()}
#: what QSphere writes when a list is empty (`_case_fields`: ["None."]), and O1's own empty marker
_EMPTY = {"", "none", "none.", "n/a", "na"}


def _joined(values, numbered: bool = False) -> str:
    items = [str(v).strip() for v in (values if isinstance(values, list) else [values]) if v is not None]
    items = [v for v in items if v.lower() not in _EMPTY]
    return "\n".join(f"{i}. {v}" for i, v in enumerate(items, 1)) if numbered else "\n".join(items)


def case_from_qsphere(row: dict) -> Case:
    """One QSphere case (its ManualTestCase fields, as QX-1 returns them) as O1's `Case`.

    The canonical dict is rebuilt so `render_text`, `be_spec.parse_case` and the agents read it as they read a
    case O1 wrote: steps numbered one per line, QSphere's "None." placeholders back to "n/a". `exec:` and
    `surface:` come from the case's tags, which O1 uploads among the 8 QSphere keeps; when a person removed them,
    the surface is taken from the platform and the execution is `manual` (nothing runs it automatically)."""
    extid = str(row.get("external_id") or "").strip()
    tags = [str(t) for t in row.get("tags") or [] if str(t).strip()]
    execution = next((t.split(":", 1)[1] for t in tags if t.startswith("exec:")), "") or "manual"
    surface = next((t.split(":", 1)[1] for t in tags if t.startswith("surface:")), "") or \
        SURFACE.get(str(row.get("platform") or "").lower(), "")
    for tag in (f"exec:{execution}", f"surface:{surface}" if surface else ""):
        if tag and tag not in tags:
            tags.append(tag)
    code = code_of(extid)
    parts = extid.split("-")
    case = {
        "id": extid,
        "scenario_id": next((t.split(":", 1)[1] for t in tags if t.startswith("scenario:")), ""),
        "module": str(row.get("group_name") or "").strip() or (parts[2] if len(parts) > 4 else ""),
        "title": str(row.get("title") or "").strip(),
        "priority": str(row.get("priority") or "medium").strip().capitalize(),
        "execution": execution, "surface": surface,
        "precondition": _joined(row.get("preconditions")) or "n/a",
        "steps": _joined(row.get("steps"), numbered=True),
        "test_data": _joined(row.get("test_data")) or "n/a",
        "expected": str(row.get("expected_result") or "").strip(),
        "type": _TYPE_OF_CODE.get(code, "Functional"),
        "status": "Not Tested", "qa_comment": "n/a",
    }
    return Case(extid=extid, text=render_text(case), status=REVIEW.get(str(row.get("review_status") or ""),
                                                                       "PROPOSED"),
                tags=tuple(tags), summary=case["title"], priority=case["priority"], case=case)
    # store_id stays "": the stages read it as Kiwi's case number (Maestro flows named `KIWI-<n>`, "Kiwi #<n>"),
    # which a QSphere id is not. The store keeps QSphere's own ids itself.


class QSphereCaseStore:
    """Uploads generated cases to QSphere as drafts. See the module docstring for what it does not do."""

    name = "qsphere"

    def __init__(self, *, url: str, token: str, service: str, source: str = "test-agent",
                 upload_status: str = "PROPOSED", opener=None) -> None:
        self.url = (url or "").rstrip("/")
        self._token = token
        self.service = (service or "").strip()
        self.source = (source or "test-agent").strip()
        self.upload_status = upload_status
        self._open = opener or urllib.request.urlopen

    # ---- http -----------------------------------------------------------------------------------------

    def _missing(self) -> list[str]:
        return [n for n, v in (("testing.qsphere_url", self.url), ("testing.qsphere_service", self.service),
                               (f"a token ({TOKEN_ENV} or testing.qsphere_auth_file)", self._token)) if not v]

    def _post(self, path: str, body: dict) -> dict:
        missing = self._missing()
        if missing:
            raise QSphereError(f"QSphere is not set up: missing {', '.join(missing)} "
                               "(run `preflight setup-qsphere` and put the token in its file)")
        req = urllib.request.Request(f"{self.url}{path}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json",
                                              "Authorization": f"Bearer {self._token}"})
        try:
            with self._open(req, timeout=TIMEOUT_S) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise QSphereError(self._refusal(exc.code, exc.read() if exc.fp else b"")) from None
        except (urllib.error.URLError, OSError) as exc:
            raise QSphereError(f"QSphere at {self.url} cannot be reached: {getattr(exc, 'reason', exc)}") from None
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            raise QSphereError(f"QSphere at {self.url}{path} did not answer with JSON") from None

    def _refusal(self, code: int, raw: bytes) -> str:
        try:
            data = json.loads(raw or b"{}")
            detail = data.get("detail") if isinstance(data, dict) else ""
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                detail = data["error"].get("message")
        except ValueError:
            detail = raw[:300].decode(errors="replace")
        detail = json.dumps(detail)[:600] if isinstance(detail, list) else str(detail or "").strip()
        why = {401: "the token was refused (wrong, revoked or expired, or made on another QSphere): make a new "
                    "one in Configuration -> Agent access",
               403: "the token has no write access: make one with access 'write'",
               404: f"QSphere has no such route or service (service {self.service!r}); check testing.qsphere_url "
                    "and testing.qsphere_service, and that the server runs a QSphere with /worker/import/cases",
               422: "QSphere refused the cases' shape"}.get(code, "QSphere refused the request")
        return f"HTTP {code}: {why}" + (f" — {detail}" if detail else "")

    # ---- CaseStore: generation --------------------------------------------------------------------------

    def upsert_cases(self, feature: str, cases: list[dict], extra_tags: tuple[str, ...] = ()) -> dict:
        if self.upload_status != "PROPOSED":
            raise QSphereError("testing.upload_status=CONFIRMED is refused for the QSphere store: cases arrive "
                               "as drafts and are approved in QSphere")
        rows = [c for c in cases if isinstance(c, dict)]
        ids = [_text(c.get("id")) for c in rows]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise QSphereError(f"cases.json repeats case ids {repeated}: QSphere would keep only the first of each")
        if len(rows) > MAX_CASES:
            raise QSphereError(f"{len(rows)} cases: QSphere takes at most {MAX_CASES} in one upload")
        requirement = (feature or "").strip()[:MAX_REQUIREMENT]
        if len(requirement) < 2:
            raise QSphereError(f"feature {feature!r} is too short to name a QSphere requirement")
        try:
            payload = [imported_case(c, self.source, tuple(extra_tags)) for c in rows]
        except ValueError as exc:
            raise QSphereError(str(exc)) from None
        if not payload:
            return {"created": 0, "updated": 0, "unchanged": 0, "protected": 0, "protected_ids": [], "total": 0,
                    "backend": self.name, "feature": feature, "status": "PROPOSED"}
        reply = self._post("/worker/import/cases", {"service": self.service[:MAX_SERVICE], "requirement": requirement,
                                                    "source": self.source, "cases": payload})
        created, updated, kept = (int(reply.get(k) or 0) for k in ("created", "updated", "kept_reviewed"))
        return {
            # QSphere counts an unedited draft it rewrote as updated, even when nothing changed: no `unchanged`
            "created": created, "updated": updated, "unchanged": 0, "protected": kept,
            "protected_ids": [],  # QSphere says how many it kept, not which
            "total": len(rows), "backend": self.name, "feature": feature, "status": "PROPOSED",
            "service": str(reply.get("service") or self.service),
            "requirement": str(reply.get("requirement") or requirement),
            "source": self.source, "url": self.url,
        }

    #: the routes running cases from the terminal needs (proposal QX-1..QX-5); `execution_available` checks them
    EXECUTION_ROUTES = ("/worker/cases", "/worker/executions")

    def execution_available(self) -> bool:
        """Whether this QSphere has the routes flow 2 needs. An OPTIONS request answers 405 for a route that exists
        and 404 for one that does not, with no token and nothing read or written."""
        for path in self.EXECUTION_ROUTES:
            req = urllib.request.Request(f"{self.url}{path}", method="OPTIONS")
            try:
                with self._open(req, timeout=TIMEOUT_S):
                    pass
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return False
            except (urllib.error.URLError, OSError):
                return False
        return True

    def health(self) -> dict:
        """Token, reachability and the service, through the read-only MCP tool `list_services`."""
        missing = self._missing()
        if missing:
            return {"ok": False, "setup": True, "error": f"missing {', '.join(missing)}"}
        try:
            reply = self._post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "list_services", "arguments": {}}})
        except QSphereError as exc:
            return {"ok": False, "error": str(exc)}
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict) or result.get("isError"):
            err = (reply.get("error") or {}).get("message") if isinstance(reply, dict) else ""
            return {"ok": False, "error": f"QSphere's list_services failed: {err or result}"}
        try:
            services = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            return {"ok": False, "error": "QSphere's list_services answer could not be read"}
        names = [str(s.get("name") or "") for s in services if isinstance(s, dict)]
        wanted = self.service.lower()
        match = next((s for s in services if isinstance(s, dict) and wanted in
                      (str(s.get("id") or "").lower(), str(s.get("name") or "").strip().lower())), None)
        if match is None:
            return {"ok": False, "error": f"QSphere has no service {self.service!r}", "services": names}
        return {"ok": True, "service": str(match.get("name") or self.service), "url": self.url,
                "execute": self.execution_available()}

    # ---- CaseStore: not supported (flow 2) ------------------------------------------------------------------

    def _flow2(self, what: str):
        raise NotImplementedError(f"{what} is not supported with testing.storage=qsphere: the QSphere store only "
                                  "uploads generated cases for review. Execute from QSphere (its Run button), or "
                                  "run with testing.storage=json or kiwi")

    def list_cases(self, feature: str, *, status: str | None = None, tags: tuple[str, ...] = ()) -> list:
        self._flow2("reading cases back")

    def create_run(self, feature: str, build: str, env: str, extids: list[str] | None = None,
                   require_tag: str | None = None) -> Run:
        self._flow2("a test run")

    def record_execution(self, run_id: str, extid: str, status: str, *, actual: str = "",
                         duration_s: float | None = None, props: dict | None = None,
                         finished_at: datetime | None = None) -> str:
        self._flow2("recording an execution")

    def attach(self, scope: str, target_id: str, name: str, content: bytes, *, replace: bool = False) -> bool:
        self._flow2("attaching a file")

    def attachment_url(self, scope: str, target_id: str, name: str) -> str:
        self._flow2("an attachment link")

    def comment_execution(self, execution_id: str, text: str) -> bool:
        self._flow2("commenting on an execution")
