"""`QSphereCaseStore` — generated cases uploaded to QSphere as drafts for review (way 1, flow 1).

QSphere (the in-house TCMS, repo 1mg-qa-intelligence) takes cases written elsewhere on
`POST <url>/worker/import/cases` with an agent token (`qsp_…`, write access; it acts as the person who made it).
The cases land under `service` → `requirement` (created when missing, named after the feature) as drafts. A
later upload of the same `service + source + case id` updates a draft nobody edited and leaves a reviewed or
edited case alone — QSphere's rule, reported back as `kept_reviewed` and counted here as `protected`.

The mapping mirrors QSphere's own `testagent_cases.cases_from_rows` (origin/master 3747ad3), so a case looks
the same whether O1 uploads it or QSphere's worker imports it, but for the title: QSphere's lists do not show the case
id, so O1 puts it in front of the title and takes it off when it reads the case. The case id is `external_id`, its code
(FUNC, NEG, EDGE…) gives the category, the surface the platform, the module the group (`kiwi_category`), the
QA comment the reference. QSphere keeps the first 15 tags, so they are chosen and ordered here.

Flow 2 (running the approved cases from the terminal) goes through QSphere's MCP execution tools (`POST <url>/mcp`,
same token; QSphere c3ddded, live on staging since 2026-12-18): `get_requirement_cases` reads the requirement's
cases back, `create_execution` opens one execution per feature + env + build, `post_case_result` records each case,
`upload_evidence` (or the raw `POST /mcp/evidence/{execution_id}` for a big file) keeps its files, and
`finish_execution` closes it. What QSphere does not do yet is worked around here and listed in
PLAN-qsphere-execute.md (asks A1-A9): no error status (ERROR is `blocked`, "harness error: ..."), no comment on a
result (the comment joins the result's output while the execution is open), no link the UI opens (attachment_url
is ""), and steps moved into a reusable step come back only as a reference (such a case is INCOMPLETE: never run,
listed among a run's skipped).

The token is read from `O1_QSPHERE_TOKEN`, else from `testing.qsphere_auth_file` (chmod 600). Never from
config.json, never logged. A run QSphere's own worker started (`O1_LAUNCHER=qsphere`) never gets this store:
`get_store` gives it the JSON store (F3).
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from ..case_ids import plain_title
from ..schema import TYPE_CODES, render_text, run_tags
from . import Case, Run, check_scope

TOKEN_ENV = "O1_QSPHERE_TOKEN"
TIMEOUT_S = 60
#: QSphere's `ImportedCase` / `CasesImport` limits (backend/app/api/workers.py). Over them the whole upload is
#: refused with a 422, so every field is cut to fit here.
MAX_CASES, MAX_EXTID, MAX_TITLE, MAX_REQUIREMENT, MAX_SERVICE = 2000, 120, 240, 160, 120
MAX_STEPS, MAX_PRECONDITIONS, MAX_TEST_DATA, MAX_EXPECTED = 200, 100, 200, 40000
MAX_GROUP, MAX_REFERENCE, MAX_TEXT = 300, 400, 4000
#: QSphere stores only the first 15 tags of a case (`case.tags[:15]` in `_case_fields`, since 3edb403).
MAX_TAGS = 15
#: the id's code -> QSphere category (testagent_cases.CATEGORY)
CATEGORY = {"FUNC": "functional", "NEG": "negative", "EDGE": "boundary", "VALID": "functional", "UI": "functional",
            "SEC": "security", "ERR": "negative", "PERM": "security", "DVAL": "functional", "BOUND": "boundary",
            "REGR": "regression", "API": "api", "PERF": "performance", "STATE": "functional"}
#: O1 surface -> QSphere platform (testagent_cases.PLATFORM); anything else is QSphere's `cross_platform`
PLATFORM = {"backend": "api", "android": "android", "ios": "ios", "web": "web"}
PRIORITY = ("critical", "high", "medium", "low")
_UUID_ONLY = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_NUMBERING = re.compile(r"^\s*(?:\d+[.)]|[-*])\s*")


#: QSphere's result statuses for O1's (`mcp_execution.RESULT_STATUSES` has no error: ERROR is blocked, ask A7)
RESULT_STATUS = {"PASS": "passed", "FAIL": "failed", "BLOCKED": "blocked", "ERROR": "blocked"}
MAX_REASON, MAX_OUTPUT = 4000, 20000
#: what QSphere takes per kind of evidence (`mcp_execution.LIMITS`), and which extension is which kind
EVIDENCE_LIMITS = {"screenshot": 10_000_000, "json": 10_000_000, "log": 10_000_000, "video": 100_000_000,
                   "trace": 100_000_000}
EVIDENCE_KIND = {"png": "screenshot", "jpg": "screenshot", "jpeg": "screenshot", "json": "json", "log": "log",
                 "txt": "log", "yaml": "log", "yml": "log", "md": "log", "webm": "video", "mp4": "video",
                 "zip": "trace"}
#: above this a file goes as the raw body of POST /mcp/evidence/{id}, not as base64 in a tool call (limit 20 MB)
RAW_ABOVE = 5_000_000
#: an approved case whose steps QSphere moved into a reusable step (`flow_refs`): not run (ask A1)
INCOMPLETE = "INCOMPLETE"
INCOMPLETE_WHY = ("its steps are partly in a QSphere reusable step, which QSphere does not return to O1; "
                  "running the rest would test something else")


class QSphereError(RuntimeError):
    """QSphere refused or could not be reached; the message says which and what to do."""


class QSphereToolError(QSphereError):
    """An MCP tool answered with a refusal (`isError`); the message is QSphere's own."""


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
            f"scenario:{case['scenario_id']}" if case.get("scenario_id") else "", *run_tags(case), code.lower(), *extra]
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
        "title": f"[{extid}] {plain_title(title, extid)}"[:MAX_TITLE],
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
    """One QSphere case (its ManualTestCase fields, as `get_requirement_cases` returns them) as O1's `Case`.

    The canonical dict is rebuilt so `render_text`, `be_spec.parse_case` and the agents read it as they read a
    case O1 wrote: steps numbered one per line, QSphere's "None." placeholders back to "n/a". `exec:` and
    `surface:` come from the case's tags, which O1 uploads among the 15 QSphere keeps; when a person removed them,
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
        "title": plain_title(row.get("title"), extid),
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
    """Generated cases to QSphere as drafts (flow 1); the approved ones read back, run, recorded with their evidence
    (flow 2, over MCP). See the module docstring for what QSphere does not do yet."""

    name = "qsphere"

    def __init__(self, *, url: str, token: str, service: str, source: str = "test-agent",
                 upload_status: str = "PROPOSED", opener=None) -> None:
        self.url = (url or "").rstrip("/")
        self._token = token
        self.service = (service or "").strip()
        self.source = (source or "test-agent").strip()
        self.upload_status = upload_status
        self._urlopen = opener or urllib.request.urlopen
        self._lock = threading.RLock()
        self._runs: dict[str, dict] = {}            # execution id (or pending handle) -> its state
        self._open: dict[tuple, dict] = {}          # (feature, env, build) -> the open execution's state
        self._files: dict[str, set[str]] = {}       # object -> names uploaded in this process
        self.last_error = ""

    # ---- http -----------------------------------------------------------------------------------------

    def _missing(self) -> list[str]:
        return [n for n, v in (("testing.qsphere_url", self.url), ("testing.qsphere_service", self.service),
                               (f"a token ({TOKEN_ENV} or testing.qsphere_auth_file)", self._token)) if not v]

    def _post(self, path: str, body: dict) -> dict:
        return self._send(path, json.dumps(body).encode(), "application/json")

    def _send(self, path: str, data: bytes, content_type: str) -> dict:
        missing = self._missing()
        if missing:
            raise QSphereError(f"QSphere is not set up: missing {', '.join(missing)} "
                               "(run `preflight setup-qsphere` and put the token in its file)")
        req = urllib.request.Request(f"{self.url}{path}", data=data, method="POST",
                                     headers={"Content-Type": content_type, "Accept": "application/json",
                                              "Authorization": f"Bearer {self._token}"})
        try:
            with self._urlopen(req, timeout=TIMEOUT_S) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise QSphereError(self._refusal(exc.code, exc.read() if exc.fp else b"")) from None
        except (urllib.error.URLError, OSError) as exc:
            raise QSphereError(f"QSphere at {self.url} cannot be reached: {getattr(exc, 'reason', exc)}") from None
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            raise QSphereError(f"QSphere at {self.url}{path.split('?')[0]} did not answer with JSON") from None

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
               413: "the file is over QSphere's limit for its kind",
               422: "QSphere refused the request's content"}.get(code, "QSphere refused the request")
        return f"HTTP {code}: {why}" + (f" — {detail}" if detail else "")

    # ---- CaseStore: generation --------------------------------------------------------------------------

    def used_ids(self, feature: str) -> dict[str, list[dict]]:
        """{case id: the cases that have it, each with `title` and `steps`}, in the whole service: QSphere finds a
        case by its id there, whatever its requirement. Rejected cases count, they keep their id. A draft of this
        feature does not: nobody approved it, and a regenerated suite updates it in place."""
        own, out = (feature or "").strip()[:MAX_REQUIREMENT], {}
        for req in self.requirements():
            title = str(req.get("title") or "")
            for row in self._requirement_cases(title, rejected=True) if title else ():
                extid = str(row.get("external_id") or "").strip()
                if extid and not (title == own and row.get("review_status") == "draft"):
                    out.setdefault(extid, []).append({"title": str(row.get("title") or ""),
                                                      "steps": _joined(row.get("steps"), numbered=True)})
        return out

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

    # ---- MCP (flow 2: reading cases back, running them, results and evidence) ------------------------------------

    #: the MCP tools flow 2 needs (QSphere c3ddded; live on staging since 2026-12-18)
    EXECUTION_TOOLS = ("get_requirement_cases", "create_execution", "post_case_result", "upload_evidence",
                       "finish_execution")
    #: QSphere's ceiling for a screenshot, JSON or log (`mcp_execution.LIMITS`): what the stages upload at most
    max_attachment = EVIDENCE_LIMITS["screenshot"]

    def _rpc(self, method: str, params: dict) -> dict:
        reply = self._post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
            raise QSphereError(f"QSphere's {method} failed: {reply['error'].get('message') or reply['error']}")
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict):
            raise QSphereError(f"QSphere's {method} answer could not be read")
        return result

    def _mcp(self, tool: str, arguments: dict):
        """One MCP tool call -> its answer, parsed. QSphere's refusal raises `QSphereToolError` in its own words."""
        result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
        try:
            text = str(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError):
            raise QSphereError(f"QSphere's {tool} answer could not be read") from None
        if result.get("isError"):
            raise QSphereToolError(f"QSphere refused {tool}: {text}")
        try:
            return json.loads(text)
        except ValueError:
            return text

    def execution_available(self) -> bool:
        """Whether this QSphere's MCP lists every tool flow 2 needs (`tools/list`: read-only)."""
        try:
            listed = self._rpc("tools/list", {}).get("tools") or []
        except QSphereError:
            return False
        names = {str(t.get("name")) for t in listed if isinstance(t, dict)}
        return all(tool in names for tool in self.EXECUTION_TOOLS)

    def services(self) -> list[str]:
        """Every QSphere service's name (`list_services`, read-only): what a run can file its cases under."""
        rows = self._mcp("list_services", {})
        return [str(s.get("name") or "").strip() for s in rows if isinstance(s, dict)] if isinstance(rows, list) else []

    def health(self) -> dict:
        """Token, reachability and the service through the read-only `list_services`; `execute` says whether the
        flow 2 tools are there."""
        missing = self._missing()
        if missing:
            return {"ok": False, "setup": True, "error": f"missing {', '.join(missing)}"}
        try:
            services = self._mcp("list_services", {})
        except QSphereError as exc:
            return {"ok": False, "error": str(exc)}
        if not isinstance(services, list):
            return {"ok": False, "error": "QSphere's list_services answer could not be read"}
        names = [str(s.get("name") or "") for s in services if isinstance(s, dict)]
        wanted = self.service.lower()
        match = next((s for s in services if isinstance(s, dict) and wanted in
                      (str(s.get("id") or "").lower(), str(s.get("name") or "").strip().lower())), None)
        if match is None:
            return {"ok": False, "error": f"QSphere has no service {self.service!r}", "services": names}
        return {"ok": True, "service": str(match.get("name") or self.service), "url": self.url,
                "execute": self.execution_available()}

    # ---- CaseStore: reading cases back ----------------------------------------------------------------------------

    def requirements(self) -> list[dict]:
        """The service's requirements (`list_requirements`): what `execute --feature` can name."""
        rows = self._mcp("list_requirements", {"service": self.service})
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def _requirement_cases(self, feature: str, rejected: bool = False) -> list[dict]:
        requirement = (feature or "").strip()[:MAX_REQUIREMENT]
        asked = {"service": self.service, "requirement": requirement}
        if rejected:
            asked["include_rejected"] = True
        try:
            reply = self._mcp("get_requirement_cases", asked)
        except QSphereToolError as exc:
            if "which requirement" in str(exc):  # QSphere's words when there is no requirement of that name
                return []
            raise
        rows = reply.get("test_cases") if isinstance(reply, dict) else None
        if not isinstance(rows, list):
            raise QSphereError("QSphere's get_requirement_cases answer could not be read")
        return [r for r in rows if isinstance(r, dict)]

    def list_cases(self, feature: str, *, status: str | None = None, tags: tuple[str, ...] = ()) -> list[Case]:
        return self._cases(feature, status=status, tags=tags)[0]

    def _cases(self, feature: str, *, status: str | None = None,
               tags: tuple[str, ...] = ()) -> tuple[list[Case], dict[str, str]]:
        """-> (cases, {O1 id: QSphere id}).

        The requirement's cases that O1 can name (they carry an O1 id as `external_id`). Rejected cases are not
        returned (QSphere leaves them out). An approved case whose steps QSphere moved into a reusable step reads
        back INCOMPLETE, never CONFIRMED: QSphere returns only a reference to those steps (ask A1), and running the
        rest of the case would test something else."""
        ids: dict[str, str] = {}
        out: list[Case] = []
        for row in self._requirement_cases(feature):
            extid = str(row.get("external_id") or "").strip()
            if not extid or extid in ids:  # written in QSphere itself (no O1 id), or a second case with that id
                continue
            ids[extid] = str(row.get("id") or "")
            case = case_from_qsphere(row)
            if case.status == "CONFIRMED" and row.get("flow_refs"):
                case.status = INCOMPLETE
            if status is not None and case.status != status:
                continue
            if any(t not in case.tags for t in tags):
                continue
            out.append(case)
        return out, ids

    # ---- CaseStore: runs, results, evidence --------------------------------------------------------------------

    def create_run(self, feature: str, build: str, env: str, extids: list[str] | None = None,
                   require_tag: str | None = None) -> Run:
        """QSphere's execution for feature + env + build, opened when the first case is attached. A second call
        in the same process for the same feature, env and build adds its cases to that execution (a stage attaches
        its `exec:ui` cases, then its `exec:manual` ones); a finished execution is never reused. An approved case
        that is INCOMPLETE is never attached; every one carrying `require_tag` is reported among the skipped, whether
        or not the caller selected it (callers select from CONFIRMED cases, so it would otherwise vanish)."""
        cases, ids = self._cases(feature)
        attached, unconfirmed, wrong, incomplete = [], [], [], []
        for case in cases:
            if case.status == INCOMPLETE:
                if not require_tag or require_tag in case.tags:
                    incomplete.append(case.extid)
                continue
            if extids is not None and case.extid not in extids:
                continue
            if case.status != "CONFIRMED":
                unconfirmed.append(case.extid)          # the review gate
                continue
            if require_tag and require_tag not in case.tags:
                exec_tag = next((t for t in case.tags if t.startswith("exec:")), None)
                wrong.append(f"{case.extid} ({exec_tag or 'no exec: tag'})")
                continue
            attached.append(case.extid)
        with self._lock:
            key = (feature, env, build)
            state = self._open.get(key)
            if state is None:
                state = {"key": key, "execution": "", "handle": f"pending:{feature}|{env}|{build}", "ids": {},
                         "results": {}, "finished": False}
                self._open[key] = state
                self._runs[state["handle"]] = state
            if attached and not state["execution"]:
                name = f"O1 · {feature} · {env or 'no env'} · {build or 'no build'}"[:120]
                args = {"service": self.service, "name": name,
                        **({"environment": env[:50]} if env else {}), **({"build_version": build} if build else {})}
                reply = self._mcp("create_execution", args)
                state["execution"] = str(reply.get("execution_id") or "") if isinstance(reply, dict) else ""
                if not state["execution"]:
                    raise QSphereError("QSphere's create_execution returned no execution_id")
                self._runs[state["execution"]] = state
            for extid in attached:
                state["ids"][extid] = ids[extid]
            run_id = state["execution"] or state["handle"]
        return Run(run_id=run_id, plan_id=feature, build=build, environment=env, attached=tuple(attached),
                   skipped_unconfirmed=tuple(unconfirmed),
                   skipped_wrong_execution=tuple(wrong + [f"{e} (not run: {INCOMPLETE_WHY})" for e in incomplete]),
                   url="")

    def _post_result(self, state: dict, extid: str, fields: dict) -> None:
        args = {"execution_id": state["execution"], "case": state["ids"][extid], **fields}
        self._mcp("post_case_result", args)
        state["results"][extid] = args

    def record_execution(self, run_id: str, extid: str, status: str, *, actual: str = "",
                         duration_s: float | None = None, props: dict | None = None,
                         finished_at: datetime | None = None) -> str:
        """One case's result. PASS, FAIL and BLOCKED are QSphere's passed, failed and blocked. ERROR (the harness,
        not the product) has no status of its own in QSphere: it is `blocked`, the reason starting "harness error:".
        `props` and `finished_at` go into the output as `key: value` lines. The case is named by its QSphere id.
        -> `<execution id>:<case id>`, what `attach` and `comment_execution` take."""
        if status not in RESULT_STATUS:
            raise ValueError(f"status must be one of {', '.join(RESULT_STATUS)}, not {status!r}")
        with self._lock:
            state = self._runs.get(run_id)
            if state is None or not state["execution"]:
                raise RuntimeError(f"no QSphere execution {run_id!r} in this process — was create_run called?")
            if extid not in state["ids"]:
                raise RuntimeError(f"no execution for extid {extid} in run {run_id} — was the case attached?")
            detail = str(actual or "").strip()
            lines = [f"O1 status: {status}"]
            lines += [f"{k}: {v}" for k, v in (props or {}).items() if v not in (None, "")]
            if finished_at is not None:
                stamp = finished_at if finished_at.tzinfo else finished_at.replace(tzinfo=UTC)
                lines.append(f"finished_at: {stamp.isoformat(timespec='seconds')}")
            fields: dict = {"status": RESULT_STATUS[status],
                            "output": ("\n".join(lines) + (f"\n\n{detail}" if detail else ""))[:MAX_OUTPUT]}
            if status != "PASS":
                why = detail or "no detail was given"
                fields["reason"] = (f"harness error: {why}" if status == "ERROR" else why)[:MAX_REASON]
            if duration_s is not None:
                fields["duration_ms"] = int(round(float(duration_s) * 1000))
            self._post_result(state, extid, fields)
            state.get("own_output", {}).pop(extid, None)   # a new result: earlier comments belong to the old one
            state.get("comments", {}).pop(extid, None)
            return f"{state['execution']}:{state['ids'][extid]}"

    def _target(self, scope: str, target_id: str) -> tuple[str, str]:
        """(execution id, case id or "") for an attachment."""
        if scope == "run":
            state = self._runs.get(target_id)
            return (state["execution"] if state else target_id), ""
        execution, _, case = str(target_id).partition(":")
        return execution, case

    def attach(self, scope: str, target_id: str, name: str, content: bytes, *, replace: bool = False) -> bool:
        """A file on a case's result (`execution`) or on the whole execution (`run`); QSphere has no files on a
        case or a plan, so those return False. The kind comes from the extension. A file over QSphere's limit
        for its kind, or of a kind QSphere does not take, is not sent (False; it stays in the run folder).
        QSphere keeps every upload, so the same name is sent once per object in this process unless `replace`
        (then QSphere holds both: ask A5). Never raises on QSphere's refusal: the stage keeps the file locally."""
        check_scope(scope)
        if scope not in ("execution", "run"):
            return False
        kind = EVIDENCE_KIND.get(Path(name).suffix.lower().lstrip("."))
        if not kind or not content or len(content) > EVIDENCE_LIMITS[kind]:
            return False
        with self._lock:
            execution, case = self._target(scope, target_id)
            if not execution or (scope == "execution" and not case):
                return False
            seen = self._files.setdefault(f"{scope}:{target_id}", set())
            if name in seen and not replace:
                return True
            try:
                if len(content) > RAW_ABOVE:
                    self._raw_evidence(execution, case, kind, name, content)
                else:
                    self._mcp("upload_evidence", {"execution_id": execution, **({"case": case} if case else {}),
                                                  "kind": kind, "filename": name,
                                                  "content_base64": base64.b64encode(content).decode()})
            except QSphereError as exc:
                self.last_error = str(exc)
                return False
            seen.add(name)
            return True

    def _raw_evidence(self, execution: str, case: str, kind: str, name: str, content: bytes) -> dict:
        """A big file as the raw body of `POST /mcp/evidence/{execution_id}` (QSphere takes base64 up to 20 MB)."""
        query = urllib.parse.urlencode({"kind": kind, "filename": name, **({"case": case} if case else {})})
        return self._send(f"/mcp/evidence/{urllib.parse.quote(execution)}?{query}", content, "application/octet-stream")

    def attachment_url(self, scope: str, target_id: str, name: str) -> str:
        """"": QSphere returns an API path that needs a person signed in, not a page its UI opens (ask A3). The
        stages then write "(attached)" instead of a link."""
        check_scope(scope)
        return ""

    def comment_execution(self, execution_id: str, text: str) -> bool:
        """QSphere has no comments on a result (ask A2). While the execution is open, the comment is added to the
        result's output by posting the result again (QSphere replaces the result in place and keeps its evidence).
        Once it is finished, or from another process (convert_flows), nothing can be added: False, and the
        comment stays in the run folder. Never raises."""
        body = str(text or "").strip()
        if not body:
            return False
        try:
            with self._lock:
                execution, _, case = str(execution_id).partition(":")
                state = self._runs.get(execution)
                extid = next((e for e, q in (state or {}).get("ids", {}).items() if q == case), None)
                previous = state["results"].get(extid) if state and extid else None
                if not previous or state["finished"]:
                    return False
                said = state.setdefault("comments", {}).setdefault(extid, [])
                if body in said:
                    return True
                # the result's own output (status, props, detail) first, at most half; the comments in what is left
                own = state.setdefault("own_output", {}).setdefault(extid, str(previous.get("output") or ""))
                own = own[:MAX_OUTPUT // 2]
                joined = "\n\n---\n\n".join([own, *said, body] if own else [*said, body])[:MAX_OUTPUT]
                fields = {k: v for k, v in previous.items() if k not in ("execution_id", "case")}
                self._post_result(state, extid, {**fields, "output": joined})
                said.append(body)
                return True
        except Exception as exc:  # a lost comment is lost evidence, not a failed run
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def finish_run(self, run_id: str) -> dict:
        """Close the execution (`finish_execution`). QSphere leaves cases that were attached and never reported as
        they were. An execution never opened (nothing attached) is not created just to be closed."""
        with self._lock:
            state = self._runs.get(run_id)
            if state is not None and (not state["execution"] or state["finished"]):
                return {}
            reply = self._mcp("finish_execution", {"execution_id": state["execution"] if state else run_id})
            if state is not None:
                state["finished"] = True
                self._open.pop(state["key"], None)  # the next create_run opens a new execution
            return reply if isinstance(reply, dict) else {}
