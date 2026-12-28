"""Playwright for web UI cases — the runner seam `derive_ui` and `execute_web` share.

One test per CONFIRMED `exec:ui` + `surface:web` case, in `qa/ui/tests/<extid>.spec.ts`, titled with the
case id. The title IS the mapping back to the store: nothing else (file names, describe blocks) is trusted
to say which case a result belongs to.

The runner is the Node project in `tools/ui-runner` (pinned `@playwright/test`, installed once per machine
with `npm ci`). A run dir does not get its own `node_modules`: `qa/ui/node_modules` is a symlink to the
runner's, so a spec's `import { test } from '@playwright/test'` resolves without an install per run.

Status mapping, in the vocabulary `kiwi_runner` set (FAIL is a defect, BLOCKED is the environment, ERROR is
the harness):

  passed                                   -> PASS
  skipped (test.skip with a reason)        -> BLOCKED   a prerequisite the test checked for is missing
  failed / timedOut, the page never loaded -> BLOCKED   net::ERR_*, a navigation timeout, a 5xx document
  failed / timedOut, anything else         -> FAIL      the page loaded and an assertion did not hold
  interrupted, or the browser never ran    -> ERROR

Login. A recorded session (`--ui-auth`) expires; a test account whose number and OTP never change does not.
With `--ui-login <file>`, `tests/login.setup.ts` (written by `derive_ui`, titled `login`) runs first as a
Playwright setup project: it reads the number and OTP from `UI_LOGIN_PHONE` / `UI_LOGIN_OTP`, logs in, and
saves the session to `STORAGE_STATE`, which every case then starts from. The login step is not a case: it
is never recorded or attached to the store, so its trace — which holds what was typed — stays in the run
dir. If it fails, the cases never run and are recorded BLOCKED with the login error, not FAIL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

#: The Node project holding the pinned Playwright (repo root / tools / ui-runner).
RUNNER_DIR = Path(__file__).resolve().parents[3] / "tools" / "ui-runner"
UI_DIR = "qa/ui"
TESTS_DIR = "tests"
PLAN = "plan.json"
CASES = "cases.json"
#: {"login_required": bool} — written by derive_ui, read by its gate and by check_ui.
SETTINGS = "settings.json"
REPORT = "report.json"
#: Playwright's HTML report of the last run: `npx playwright show-report <qa/ui>/html-report` (traces inside).
HTML_REPORT = "html-report"
#: The helper specs match and count API calls with (tools/ui-runner), copied beside every run's specs.
API_CALLS = "api-calls.ts"
LOGIN_SPEC = "login.setup.ts"
LOGIN_TITLE = "login"
#: The environment variables the login step reads; no other spec may touch them.
LOGIN_ENV = ("UI_LOGIN_PHONE", "UI_LOGIN_OTP")
#: Per-file ceiling for evidence uploaded to the store. XML-RPC sends a file base64 in one request, and on
#: plutokiwi-agent a 940 KB screenshot (1.25 MB on the wire) failed while 286 KB ones went through, and the
#: broken upload took the execution's comment with it (2026-11-05). Larger files stay local; the comment
#: names them.
MAX_ATTACH = 700 * 1024

CONFIG = """\
// Written by the testing workflow (workflows/testing/ui_web.py) on every run. Edits are overwritten.
import { defineConfig, devices } from '@playwright/test';

const device = process.env.UI_DEVICE ? devices[process.env.UI_DEVICE] : {};
if (process.env.UI_DEVICE && !device) throw new Error(`unknown Playwright device ${process.env.UI_DEVICE}`);

// UI_LOGIN=1: tests/login.setup.ts logs in first and writes STORAGE_STATE; the cases depend on it.
const login = process.env.UI_LOGIN === '1';
const state = process.env.STORAGE_STATE || undefined;
const part = process.env.UI_RUN ? `-${process.env.UI_RUN}` : '';

export default defineConfig({
  testDir: './tests',
  timeout: Number(process.env.UI_TIMEOUT_MS || 60000),
  retries: 0,
  workers: 1,
  // UI_RUN names one login's part of a run, so the parts keep their own reports and evidence.
  outputDir: `./artifacts${part}`,
  reporter: [['json', { outputFile: `./report${part}.json` }],
             ['html', { outputFolder: `./html-report${part}`, open: 'never' }], ['list']],
  use: {
    ...device,
    baseURL: process.env.BASE_URL,
    // UI_HEADED=1: a visible browser, slowed down, so a person can watch the suite run.
    headless: process.env.UI_HEADED !== '1',
    launchOptions: { slowMo: Number(process.env.UI_SLOWMO_MS || 0) },
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    ignoreHTTPSErrors: true,
  },
  projects: [
    ...(login ? [{ name: 'login', testMatch: /login\\.setup\\.ts$/ }] : []),
    { name: 'cases', testIgnore: /login\\.setup\\.ts$/, dependencies: login ? ['login'] : [],
      use: { storageState: state } },
  ],
});
"""

RE_TEST_TITLE = re.compile(r"""\btest\(\s*(['"`])(?P<title>[^'"`]+)\1""")
RE_ABSOLUTE_URL = re.compile(r"""['"`]https?://""")
RE_SECRET_LITERAL = re.compile(
    r"""(password|passwd|secret|api[_-]?key|token|authorization|cookie)\s*[:=]\s*['"`][^'"`]{4,}""", re.I)
#: Counting or matching the page's API calls without the helper (`call_problems`).
RE_REQUEST_EVENT = re.compile(
    r"""\.(?:on|once|addListener|waitForEvent)\(\s*['"`](?:request|requestfinished|requestfailed|response)['"`]""")
RE_WAIT_FOR_CALL = re.compile(r"\.(waitForRequest|waitForResponse)\(")
_API_PATH = r"""(?:\bapi\\?/|\\?/v\d+\\?/)"""
RE_LOOSE_MATCH = re.compile(
    r"""\.(?:includes|indexOf|startsWith|endsWith|search|match)\(\s*(?:(['"`])[^'"`\n]*?"""
    + _API_PATH + r"""[^'"`\n]*\1"""
    r"""|/(?:\\.|[^/\\\n])*?""" + _API_PATH + r""")"""
    r"""|/(?:\\.|[^/\\\n])*?""" + _API_PATH + r"""(?:\\.|[^/\\\n])*/[a-z]*\.(?:test|exec)\(""")
RE_ROUTE_COUNT = re.compile(r"\+\+|\+=\s*1\b|\.push\([^)]*(?:\burl\b|\breq(?:uest)?\b|\broute\b)")
RE_HELPER_IMPORT = re.compile(r"""import\s*\{(?P<names>[^}]*)\}\s*from\s*['"]\.\./api-calls['"]""")
RE_BLOCKED = re.compile(r"net::ERR_|page\.goto: Timeout|NS_ERROR_|ERR_NAME_NOT_RESOLVED|"
                        r"Navigation failed|status of 5\d\d", re.I)


def ui_dir(run_dir: Path) -> Path:
    return run_dir / UI_DIR


def spec_name(extid: str) -> str:
    return f"{extid}.spec.ts"


def runner_problem() -> str:
    """Why the runner cannot be used, or "" when it can."""
    if not shutil.which("node"):
        return "node is not installed (Playwright needs Node 18+)"
    if not (RUNNER_DIR / "node_modules" / "@playwright" / "test").is_dir():
        return f"Playwright is not installed: run `npm ci && npx playwright install chromium` in {RUNNER_DIR}"
    return ""


def browser_problem() -> str:
    """Why the runner's own Chromium build is not installed, or "" when it is (or cannot be told).

    runner_problem() checks only the packages: `playwright test` runs headless, which needs the headless shell
    of the build @playwright/test resolves. Checked before a run (and by the preflight's `playwright` row) so a
    missing download is named up front instead of failing every test (PR #31 review)."""
    from .ui_agent import _chromium_revision, browser_cache

    revision = _chromium_revision(RUNNER_DIR / "node_modules" / "@playwright" / "test")
    if not revision:
        return ""  # a package layout we do not recognise: let Playwright speak for itself
    cache = browser_cache()
    missing = [n for n in ("chromium", "chromium_headless_shell") if not (cache / f"{n}-{revision}").is_dir()]
    if not missing:
        return ""
    return (f"Chromium build {revision} for the test runner is not installed ({', '.join(missing)}): run "
            f"`npm --prefix {RUNNER_DIR} exec playwright install chromium` (about 290 MB)")


def prepare(ui: Path) -> None:
    """Write the config and the API-call helper, and link the runner's node_modules, into a run's qa/ui."""
    (ui / TESTS_DIR).mkdir(parents=True, exist_ok=True)
    (ui / "playwright.config.mjs").write_text(CONFIG, encoding="utf-8")
    (ui / API_CALLS).write_bytes((RUNNER_DIR / API_CALLS).read_bytes())
    link = ui / "node_modules"
    target = RUNNER_DIR / "node_modules"
    if link.is_symlink() and Path(os.readlink(link)) != target:
        link.unlink()
    if not link.exists() and not link.is_symlink():
        link.symlink_to(target, target_is_directory=True)


def _playwright(ui: Path, args: list[str], env: dict | None = None, timeout: int = 120):
    cli = RUNNER_DIR / "node_modules" / "@playwright" / "test" / "cli.js"
    return subprocess.run(["node", str(cli), "test", "--config", "playwright.config.mjs", *args],
                          cwd=ui, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


def _walk_specs(suites: list[dict]):
    for suite in suites or []:
        yield from suite.get("specs") or []
        yield from _walk_specs(suite.get("suites") or [])


def list_titles(ui: Path, login: bool = False) -> tuple[list[str], str]:
    """(test titles Playwright can load, error). A spec that does not compile is an error here. With
    `login`, the login step is loaded too (as the title `login`)."""
    problem = runner_problem()
    if problem:
        return [], problem
    prepare(ui)
    try:
        proc = _playwright(ui, ["--list", "--reporter=json"], env={"UI_LOGIN": "1" if login else ""})
    except subprocess.TimeoutExpired:
        return [], "playwright --list timed out after 120s"
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        return [], (proc.stderr or proc.stdout).strip()[-1500:] or f"playwright --list exited {proc.returncode}"
    errors = [e.get("message", "") for e in report.get("errors") or []]
    if errors:
        return [], "\n".join(errors)[-1500:]
    return [s.get("title", "") for s in _walk_specs(report.get("suites") or [])], ""


def run(ui: Path, *, base_url: str, storage_state: str = "", device: str = "", timeout_s: int = 60,
        wall_s: int = 1800, login: dict | None = None, headed: bool = False, only: list[str] | None = None,
        part: str = "") -> tuple[dict | None, str]:
    """Run every spec, or `only` these cases'. -> (the JSON report, error).

    A run whose assertions failed still returns its report. `part` names one login's share of a run: its
    reports are `report-<part>.json` and `html-report-<part>`.

    `login` ({"phone", "otp"}) runs the login step first; its values go to the Playwright process's
    environment and nowhere else. Otherwise `storage_state` is a recorded session to start from.
    """
    prepare(ui)
    report = ui / (f"report-{part}.json" if part else REPORT)
    report.unlink(missing_ok=True)
    env = {"UI_RUN": part, "BASE_URL": base_url, "UI_TIMEOUT_MS": str(timeout_s * 1000), "UI_DEVICE": device,
           "STORAGE_STATE": str(Path(storage_state).expanduser()) if storage_state else "", "UI_LOGIN": "",
           "UI_HEADED": "1" if headed else "", "UI_SLOWMO_MS": "400" if headed else "0"}
    if login:
        state = ui / ".auth" / "state.json"
        state.parent.mkdir(exist_ok=True)
        env.update(UI_LOGIN="1", STORAGE_STATE=str(state), UI_LOGIN_PHONE=str(login["phone"]),
                   UI_LOGIN_OTP=str(login["otp"]))
    try:
        specs = [rf"{TESTS_DIR}/{re.escape(spec_name(e))}$" for e in only or []]
        proc = _playwright(ui, specs, env=env, timeout=wall_s)
    except subprocess.TimeoutExpired:
        return None, f"the Playwright run exceeded {wall_s}s"
    if not report.is_file():
        return None, (proc.stderr or proc.stdout).strip()[-1500:] or f"playwright exited {proc.returncode}"
    try:
        return json.loads(report.read_text()), ""
    except ValueError as exc:
        return None, f"{report.name} is not JSON: {exc}"


def classify(status: str, message: str) -> str:
    if status == "passed":
        return "PASS"
    if status == "skipped":
        return "BLOCKED"
    if status in ("failed", "timedOut"):
        if "browserType.launch" in message or "Executable doesn't exist" in message:
            return "ERROR"
        return "BLOCKED" if RE_BLOCKED.search(message) else "FAIL"
    return "ERROR"


def results(report: dict) -> list[dict]:
    """One row per CASE: {extid, status, detail, duration_s, attachments[{name, path, content_type}]}.

    The login step is not a case and gets no row. When it failed, the cases Playwright then skipped are
    BLOCKED with the login's error, so a dead login never reads as a product defect.
    """
    out = []
    login_error = ""
    for spec in _walk_specs(report.get("suites") or []):
        for test in spec.get("tests") or []:
            runs = test.get("results") or []
            last = runs[-1] if runs else {}
            status = last.get("status") or ("skipped" if test.get("status") == "skipped" else "interrupted")
            errors = [e.get("message", "") for e in (last.get("errors") or [])] or \
                     ([last["error"].get("message", "")] if last.get("error") else [])
            message = _strip_ansi("\n".join(errors)).strip()
            if spec.get("title") == LOGIN_TITLE:
                if status != "passed":
                    login_error = f"the login step {status}: {message or 'no error message'}"[:600]
                continue
            if status == "skipped":
                notes = [a.get("description", "") for a in test.get("annotations") or []
                         if a.get("type") == "skip"]
                message = "; ".join(n for n in notes if n) or "skipped by the test"
            out.append({
                "extid": spec.get("title", ""),
                "status": classify(status, message),
                "playwright_status": status,
                "detail": (message or "all assertions held")[:900],
                "duration_s": round((last.get("duration") or 0) / 1000, 2),
                "finished_at": _finished_at(last),
                "attachments": [{"name": a.get("name", ""), "path": a.get("path", ""),
                                 "content_type": a.get("contentType", "")}
                                for a in last.get("attachments") or [] if a.get("path")],
            })
    if login_error:
        for row in out:
            if row["playwright_status"] == "skipped":
                row.update(status="BLOCKED", detail=f"not run — {login_error}")
    return out


#: Screenshot shrink: phone emulation renders at ~2.6x pixel density, so a PNG is 0.3-1 MB. Half that width
#: as JPEG is ~50-150 KB and still readable.
SHOT_MAX_WIDTH = 720
SHOT_QUALITY = 72


def compact_screenshot(path: Path) -> tuple[bytes, str]:
    """(bytes, extension) for upload: the screenshot as a smaller JPEG, or the original when it cannot be
    converted. Pillow first; macOS `sips` without it; else the file as it is (the size cap still applies)."""
    import io
    import tempfile

    try:
        from PIL import Image

        with Image.open(path) as img:
            img = img.convert("RGB")
            if img.width > SHOT_MAX_WIDTH:
                img = img.resize((SHOT_MAX_WIDTH, round(img.height * SHOT_MAX_WIDTH / img.width)))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=SHOT_QUALITY, optimize=True)
            return buf.getvalue(), ".jpg"
    except ImportError:
        pass
    except OSError:
        return path.read_bytes(), path.suffix
    if shutil.which("sips"):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shot.jpg"
            proc = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(SHOT_QUALITY),
                                   "--resampleWidth", str(SHOT_MAX_WIDTH), str(path), "--out", str(out)],
                                  capture_output=True, timeout=30)
            if proc.returncode == 0 and out.is_file():
                return out.read_bytes(), ".jpg"
    return path.read_bytes(), path.suffix


def failed_requests(trace_zip: Path, base_url: str, limit: int = 10) -> list[str]:
    """`<status> <METHOD> <url>` for each 4xx/5xx response the page got from its own site, read from the
    Playwright trace — the line a QA needs when a page shows only "Something went wrong" (2026-11-04,
    jupiter: the health-record API returned 500)."""
    import zipfile
    from urllib.parse import urlsplit

    host = urlsplit(base_url).netloc
    out: list[str] = []
    try:
        with zipfile.ZipFile(trace_zip) as z:
            for name in (n for n in z.namelist() if n.endswith(".network")):
                for line in z.read(name).decode("utf-8", "replace").splitlines():
                    try:
                        snap = json.loads(line).get("snapshot") or {}
                    except ValueError:
                        continue
                    req, res = snap.get("request") or {}, snap.get("response") or {}
                    url, status = str(req.get("url", "")), res.get("status") or 0
                    if status >= 400 and urlsplit(url).netloc == host:
                        row = f"{status} {req.get('method', '?')} {url[:200]}"
                        if row not in out:
                            out.append(row)
    except (OSError, zipfile.BadZipFile):
        return []
    return out[:limit]


def _finished_at(result: dict):
    """When the test actually ended (its start + duration), tz-aware, or None when the report omits it."""
    from datetime import datetime, timedelta

    try:
        start = datetime.fromisoformat(str(result["startTime"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    return start + timedelta(milliseconds=result.get("duration") or 0)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text or "")


# ---- the derive_ui contract --------------------------------------------------------------------------


def validate(plan: dict, cases: list[dict], ui: Path, titles: list[str] | None, list_error: str = "",
             roots: list[Path] = (), login_required: bool = False) -> list[str]:
    """Every gate failure for `qa/ui/plan.json` and the spec files it names.

    `titles` is what `playwright --list` loaded (None: not checked). `roots` are the repo snapshots a
    locator's `source` may point into. `login_required`: the run logs in with a test account, so the plan
    must carry the login step.
    """
    out: list[str] = []
    for section in ("tests", "skipped"):
        if not isinstance(plan.get(section), list):
            out.append(f"plan.json: `{section}` missing or not a list")
    if out:
        return out
    known = {c["extid"] for c in cases}
    tested = [t.get("extid") for t in plan["tests"] if isinstance(t, dict)]
    skipped = [s.get("extid") for s in plan["skipped"] if isinstance(s, dict)]
    for extid in sorted(set(tested) & set(skipped)):
        out.append(f"{extid}: in both `tests` and `skipped`")
    for extid in sorted({e for e in tested + skipped if e} - known):
        out.append(f"{extid}: not a CONFIRMED web UI case (see {CASES})")
    for extid in sorted(known - set(tested) - set(skipped)):
        out.append(f"{extid}: neither tested nor skipped — write its test, or skip it with a reason")
    for dup in sorted({e for e in tested if tested.count(e) > 1}):
        out.append(f"{dup}: listed twice in `tests`")
    for row in plan["skipped"]:
        if isinstance(row, dict) and not str(row.get("reason", "")).strip():
            out.append(f"{row.get('extid')}: skipped with no reason")
    for row in plan["tests"]:
        if isinstance(row, dict):
            out += _check_test(row, ui, roots)
    login = plan.get("login")
    if login_required and plan["tests"] and not isinstance(login, dict):
        out.append(f"plan.json: no `login` — this run logs in with a test account: write {TESTS_DIR}/"
                   f"{LOGIN_SPEC} and describe it under `login`")
    if isinstance(login, dict):
        out += _check_login(login, ui, roots)
    if not isinstance(login, dict) and (ui / TESTS_DIR / LOGIN_SPEC).is_file():
        out.append(f"{TESTS_DIR}/{LOGIN_SPEC} exists but plan.json has no `login` — delete it or describe it")
    on_disk = {p.name for p in (ui / TESTS_DIR).glob("*.spec.ts")} if (ui / TESTS_DIR).is_dir() else set()
    for stray in sorted(on_disk - {spec_name(e) for e in tested if e}):
        out.append(f"{TESTS_DIR}/{stray}: a spec file no `tests` entry names — delete it or list it")
    if list_error:
        out.append(f"Playwright could not load the specs: {list_error}")
    elif titles is not None:
        for extid in sorted(set(tested) - set(titles)):
            out.append(f"{extid}: Playwright did not load a test titled {extid!r}")
        if isinstance(login, dict) and LOGIN_TITLE not in titles:
            out.append(f"Playwright did not load the login step (a test titled {LOGIN_TITLE!r} in {LOGIN_SPEC})")
        for extra in sorted(set(titles) - set(tested) - {LOGIN_TITLE}):
            out.append(f"Playwright loaded a test titled {extra!r} that is not a case id in `tests`")
    return out


def _scan(text: str, start: int = 0, until_close: bool = False) -> tuple[str, int]:
    """TypeScript from `start` with its comments blanked. -> (text, end). With `until_close`, up to the `)` that
    closes the call `start` is inside. Strings and regular expressions are stepped over, so a bracket or `//`
    in one counts for nothing."""
    out, i, depth, last = [], start, 1, ""
    while i < len(text):
        ch, two = text[i], text[i:i + 2]
        if two in ("//", "/*"):
            end = text.find("\n" if two == "//" else "*/", i + 2)
            i = len(text) if end < 0 else end + (0 if two == "//" else 2)
            out.append(" ")
            continue
        if ch in "'\"`" or (ch == "/" and (not last or last in "(,=:[!&|?{};>")):
            end, in_class = i + 1, False
            while end < len(text) and (text[end] != ch or in_class) and not (text[end] == "\n" and ch != "`"):
                if ch == "/" and text[end] in "[]":
                    in_class = text[end] == "["
                end += 2 if text[end] == "\\" else 1
            out.append(text[i:end + 1])
            i, last = end + 1, ch
            continue
        depth += (ch == "(") - (ch == ")")
        if until_close and not depth:
            return "".join(out), i
        out.append(ch)
        last = last if ch.isspace() else ch
        i += 1
    return "".join(out), len(text)


def call_problems(spec: str) -> list[str]:
    """Why a spec's handling of the page's API calls cannot be trusted; [] when it can.

    `url.includes('/api/v1/x')` is also true of `/api/v1/x/other`, so a count made that way fails, or passes, for
    a call the case never named. Specs match and count with the helper (tools/ui-runner/api-calls.ts). What a
    `page.route` mock answers is its own business (`mocks` declares it), but it may not be used to count."""
    code, _ = _scan(spec)
    out, rest, at = [], [], 0
    for m in re.finditer(r"\.route\(", code):
        if m.start() < at:
            continue
        mock, end = _scan(code, m.end(), until_close=True)
        if RE_ROUTE_COUNT.search(mock):
            out.append("counts requests inside `page.route`: count with `watchApi(page)` from '../api-calls'")
        rest.append(code[at:m.end()])
        at = end
    code = "".join([*rest, code[at:]])
    if RE_REQUEST_EVENT.search(code) or "getEntriesByType(" in code or "getEntriesByName(" in code:
        out.append("listens to the page's requests itself: count with `const calls = watchApi(page)` from "
                   "'../api-calls', then `calls.expectCount('GET /api/…', n)` or `calls.expectNever('/api/…')`")
    loose = bool(RE_LOOSE_MATCH.search(code))
    for m in RE_WAIT_FOR_CALL.finditer(code):
        if "isCall(" not in _scan(code, m.end(), until_close=True)[0]:
            loose = True
    if loose:
        out.append("matches an API address loosely, which also matches longer addresses: use "
                   "`isCall('GET /api/…')` from '../api-calls' in `waitForRequest` / `waitForResponse`, and "
                   "`watchApi(page)` to count")
    imported = {n.split(" as ")[0].strip() for m in RE_HELPER_IMPORT.finditer(code) for n in m["names"].split(",")}
    out += [f"uses `{name}` without `import {{ {name} }} from '../api-calls'`"
            for name in ("watchApi", "isCall") if re.search(rf"\b{name}\(", code) and name not in imported]
    watch, opens = re.search(r"\bwatchApi\(", code), re.search(r"\.goto\(", code)
    if watch and opens and opens.start() < watch.start():
        out.append("`watchApi(page)` comes after `page.goto`: calls made while the page opens would be missed")
    if re.search(r"\.(?:expectCount|expectNever)\(", code) and not re.search(r"await\s+\w+\.loaded\(", code):
        out.append("judges API calls without `await calls.loaded(<an element only the loaded page shows>)`: a page "
                   "that never loaded makes no calls")
    return out


def _check_test(row: dict, ui: Path, roots: list[Path]) -> list[str]:
    extid = row.get("extid") or "<no extid>"
    spec = ui / TESTS_DIR / spec_name(extid)
    if not spec.is_file():
        return [f"{extid}: {TESTS_DIR}/{spec_name(extid)} does not exist"]
    text = spec.read_text(encoding="utf-8", errors="replace")
    out = []
    titles = [m.group("title") for m in RE_TEST_TITLE.finditer(text)]
    if titles != [extid]:
        out.append(f"{extid}: the spec must hold exactly one test, titled {extid!r} (found {titles or 'none'})")
    if RE_ABSOLUTE_URL.search(text):
        out.append(f"{extid}: an absolute URL in the spec — use paths (`page.goto('/route')`); the base URL "
                   f"is the run's --base-url")
    if RE_SECRET_LITERAL.search(text):
        out.append(f"{extid}: a credential-looking literal in the spec — login happens before the case "
                   f"(the login step, or a recorded session), never in it")
    if any(v in text for v in LOGIN_ENV):
        out.append(f"{extid}: reads the login credentials ({', '.join(LOGIN_ENV)}) — only {LOGIN_SPEC} may")
    if "waitForTimeout(" in text:
        out.append(f"{extid}: `waitForTimeout` is a fixed sleep — wait on the element with a web-first "
                   f"assertion (`await expect(locator).toBeVisible()`)")
    out += [f"{extid}: {why}" for why in call_problems(text)]
    if "page.route(" in text and not row.get("mocks"):
        out.append(f"{extid}: the spec mocks the network (`page.route`) but `mocks` in plan.json does not "
                   f"declare it — list each mocked URL and the precondition it stands in for")
    locators = row.get("locators")
    if not isinstance(locators, list) or not locators:
        out.append(f"{extid}: no `locators` — every element the test touches must cite where it is defined")
        return out
    for loc in locators:
        if not isinstance(loc, dict) or not loc.get("locator") or not loc.get("source"):
            out.append(f"{extid}: a locator entry needs `locator` and `source`")
            continue
        why = _source_problem(str(loc["source"]), roots)
        if why:
            out.append(f"{extid}: locator {loc['locator']!r} cites {loc['source']!r} — {why}")
    return out


def _check_login(login: dict, ui: Path, roots: list[Path]) -> list[str]:
    spec = ui / TESTS_DIR / LOGIN_SPEC
    if not spec.is_file():
        return [f"login: {TESTS_DIR}/{LOGIN_SPEC} does not exist"]
    text = spec.read_text(encoding="utf-8", errors="replace")
    out = []
    titles = [m.group("title") for m in RE_TEST_TITLE.finditer(text)]
    if titles != [LOGIN_TITLE]:
        out.append(f"login: {LOGIN_SPEC} must hold exactly one test, titled {LOGIN_TITLE!r} (found "
                   f"{titles or 'none'})")
    for var in LOGIN_ENV:
        if f"process.env.{var}" not in text:
            out.append(f"login: {LOGIN_SPEC} must read the {'number' if 'PHONE' in var else 'OTP'} from "
                       f"process.env.{var}, never a literal")
    if "process.env.STORAGE_STATE" not in text or "storageState(" not in text:
        out.append(f"login: {LOGIN_SPEC} must save the session with "
                   f"`page.context().storageState({{ path: process.env.STORAGE_STATE }})`")
    if RE_ABSOLUTE_URL.search(text):
        out.append("login: an absolute URL in the login step — use a path; the base URL is the run's")
    if re.search(r"""['"`]\+?\d{6,}['"`]""", text):
        out.append("login: a number literal in the login step — the number and OTP come from the environment")
    locators = login.get("locators")
    if not isinstance(locators, list) or not locators:
        out.append("login: no `locators` — every element the login step touches must cite where it is defined")
        return out
    for loc in locators:
        if not isinstance(loc, dict) or not loc.get("locator") or not loc.get("source"):
            out.append("login: a locator entry needs `locator` and `source`")
            continue
        why = _source_problem(str(loc["source"]), roots)
        if why:
            out.append(f"login: locator {loc['locator']!r} cites {loc['source']!r} — {why}")
    return out


def _source_problem(source: str, roots: list[Path]) -> str:
    path, _, line = source.rpartition(":")
    if not path or not line.isdigit():
        return "write it as <file>:<line>"
    candidates = [Path(path).expanduser()] if Path(path).is_absolute() else [r / path for r in roots]
    hit = next((p for p in candidates if p.is_file()), None)
    if hit is None:
        return "no such file in the repo snapshot"
    n = sum(1 for _ in hit.open(encoding="utf-8", errors="replace"))
    return "" if 1 <= int(line) <= n else f"line {line} is past the end of the file ({n} lines)"
