"""`execute_web` — run the Playwright tests `derive_ui` wrote and record each case's outcome in the store.

The web counterpart of `execute_be`, with the same shape: one store run named `<feature> · <env> · <build>`
(the SAME run the backend cases land in, when env and build match), one execution per case, a local
results file (`qa/ui/results.json`) so a run whose terminal scrolled away still has its evidence, and the
failure screenshot and trace attached to the execution they explain.

The run attaches every case in `plan.json` — tested AND skipped. A skipped case stays IDLE in the run: it is
the reviewer's to execute by hand, and leaving it out would make the run look complete when it is not.

Login. With an accounts file for the environment, every account in one command: the cases are grouped by the
account that serves their test user (`..web_users`), each group runs with that account's session, guests run logged
out, and an account that is not ready blocks only its own cases. All of it is one store run. `testing.ui_account`
limits a run to one account. Two overrides, for one login for every case: `--ui-login <file>`, a JSON file
`{"phone": …, "otp": …}` — the login step `derive_ui` wrote runs first, and the values go to the Playwright process's
environment only, never into results, logs, the store, or a case's evidence (the login step is not a case, so its
trace is never attached); and `--ui-auth <file>`, a recorded session (`npx playwright codegen --save-storage=…`),
passed through, never read; it expires with the session.

OFF by default (`testing.execute_web`): it drives a browser against a live environment as a real user.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from harness.contracts import EngineFailure, GateFailure, RunContext, Stage

from ... import ui_record, ui_web, web_users
from ...store import finish_run, get_store
from .. import feature_of, only_cases, python_stage, read_json, read_json_gated, write_json

RESULTS_OUT = f"{ui_web.UI_DIR}/results.json"
PLAN_IN = f"{ui_web.UI_DIR}/{ui_web.PLAN}"
#: The tags a web UI case carries in the store (schema.case_tags).
WEB_TAGS = ("exec:ui", "surface:web")


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    feature = feature_of(ctx)
    plan = read_json(ctx.path(PLAN_IN), {}) or {}
    tested = [t["extid"] for t in plan.get("tests") or [] if isinstance(t, dict) and t.get("extid")]
    skipped = [s["extid"] for s in plan.get("skipped") or [] if isinstance(s, dict) and s.get("extid")]
    book = web_users.active(ctx)
    store = get_store(ctx)
    users, no_test = web_users.Plan([web_users.Group("", web_users.AS_BEFORE, list(tested))]), []
    if book is not None:
        only = only_cases(ctx)
        selected = [c for c in store.list_cases(feature, status="CONFIRMED", tags=WEB_TAGS)
                    if not only or c.extid in only]
        users = web_users.assign(ctx, book, selected)
        chosen = {c.extid for c in selected} - set(users.left_out)
        no_test = sorted(chosen - set(tested) - set(skipped) - set(users.blocked))
        skipped = [e for e in skipped if e in chosen and e not in users.blocked]
        for g in users.groups:
            g.extids = [e for e in g.extids if e in tested]
        users.groups = [g for g in users.groups if g.extids]
    if not any(g.extids for g in users.groups) and not users.blocked:
        raise GateFailure("no Playwright test to run: derive_ui tested no case (see qa/ui/plan.json — every "
                          "CONFIRMED web UI case was skipped, or none is CONFIRMED yet)."
                          + (f" Left for another account's run: {len(users.left_out)}." if users.left_out else "")
                          + (f" No test is written yet for {', '.join(no_test)}." if no_test else ""))
    auth = str(ctx.inputs.get("ui_auth") or ctx.flag("testing.ui_auth", "") or "")
    env_name = str(ctx.inputs.get("env") or ctx.flag("testing.env", "") or "")
    template = str(ctx.flag("testing.base_url_template", "") or "")
    base_url = str(ctx.inputs.get("base_url") or ctx.flag("testing.base_url", "") or "") or \
        (template.format(env=env_name) if template and env_name else "")
    build = str(ctx.inputs.get("build") or ctx.flag("testing.build", "") or "")
    if not base_url.startswith(("http://", "https://")):
        raise EngineFailure("execute_web needs --base-url, the web app's origin on the target environment "
                            "(e.g. https://jupiter.1mg.com), or testing.base_url_template with --env.")
    if not env_name or not build:
        raise EngineFailure("execute_web needs --env and --build: they name the run and are recorded on "
                            "every execution.")
    as_before = any(g.kind == web_users.AS_BEFORE for g in users.groups)
    login = _login(ctx) if as_before else None
    if login and not (ctx.path(ui_web.UI_DIR) / ui_web.TESTS_DIR / ui_web.LOGIN_SPEC).is_file():
        raise EngineFailure("--ui-login was given but derive_ui wrote no login step: rerun derive_ui with "
                            "--ui-login so it writes tests/login.setup.ts.")
    if as_before and auth and not Path(auth).expanduser().is_file():
        raise EngineFailure(f"--ui-auth {auth} does not exist. Record it with `npx playwright codegen "
                            f"--save-storage=<file> <base url>` and log in.")
    problem = ui_web.runner_problem() or ui_web.browser_problem()
    if problem:
        raise EngineFailure(f"execute_web: {problem}")
    if book is not None:
        web_users.check_origin(book, base_url)
        users = web_users.prepare(ctx, book, users)
        web_users.record_plan(ctx, stage.name, users)

    def login_of(group: web_users.Group) -> str:
        return group.login if group.kind != web_users.AS_BEFORE else \
            "test account (login step)" if login else "recorded session" if auth else "none"

    logins = [login_of(g) for g in users.groups]
    header = {"feature": feature, "environment": env_name, "build": build, "base_url": base_url,
              "login": ", ".join(dict.fromkeys(logins)) or "none",
              "device": str(ctx.flag("testing.ui_device", "") or "desktop"),
              "tests": len(tested), "not_automated": skipped}
    if book is not None:
        header.update(tests=sum(len(g.extids) for g in users.groups), blocked=len(users.blocked),
                      left_out=users.left_out, no_test=no_test)
    running = [e for g in users.groups for e in g.extids]
    run = store.create_run(feature, build, env_name, [*running, *users.blocked, *skipped], require_tag="exec:ui")
    header.update(run_id=run.run_id, run_url=run.url, skipped_unconfirmed=list(run.skipped_unconfirmed),
                  skipped_wrong_execution=list(run.skipped_wrong_execution))

    ui = ctx.path(ui_web.UI_DIR)
    attached = set(run.attached)
    results, tally, reports = [], {}, {}

    def record(row: dict, name: str, secrets: dict | None = None, account: str = "") -> None:
        tally[row["status"]] = tally.get(row["status"], 0) + 1
        kept = ui_record.record_row(ctx, stage.name, store, run.run_id, row, {**header, "login": name}, secrets)
        results.append({**kept, **({"account": account} if account else {})})

    for extid, why in users.blocked.items():
        if extid in attached:
            record(_not_run(extid, "BLOCKED", why), "not logged in")
    for number, group in enumerate(users.groups, 1):
        by_file = book is not None
        # each part keeps its own report; a single-use account has one part per case
        part = f"{number}-{re.sub(r'[^A-Za-z0-9_-]', '_', group.name or 'as-before')}" if by_file else ""
        if by_file:
            for extid in group.extids:
                web_users.start(ctx, book, group, extid)
        step = login if group.kind == web_users.AS_BEFORE else None
        report, err = ui_web.run(ui, base_url=base_url, login=step,
                                 storage_state=auth if group.kind == web_users.AS_BEFORE else group.state,
                                 device=str(ctx.flag("testing.ui_device", "") or ""),
                                 timeout_s=int(ctx.flag("testing.ui_timeout_s", 60)),
                                 headed=bool(ctx.flag("testing.ui_headed", False)),
                                 **({"only": group.extids, "part": part} if by_file else {}))
        if report is None and not by_file:
            raise EngineFailure(f"Playwright did not produce a report: {err}")
        if group.kind == web_users.ACCOUNT:
            web_users.scrub(group, *(ui / f"{n}-{part}" for n in ("artifacts", ui_web.HTML_REPORT)),
                            ui / f"report-{part}.json")
        reports[part or "all"] = str(ui / (f"{ui_web.HTML_REPORT}-{part}" if part else ui_web.HTML_REPORT))
        rows = {r["extid"]: r for r in ui_web.results(report or {})}
        if by_file:  # a case Playwright says nothing about still gets its line
            rows = {e: rows.get(e) or _not_run(e, "ERROR", f"Playwright reported nothing for it: {err or 'no result'}")
                    for e in group.extids}
        secrets = step or ({"phone": group.phone, "otp": book.otp} if group.phone else None)
        for row in rows.values():
            if row["extid"] in attached:  # else not CONFIRMED any more, or retagged since derive_ui
                record(row, login_of(group), secrets, group.name)
    closed = finish_run(store, run.run_id)
    write_json(ctx.path(RESULTS_OUT), {**header, "results": results, "tally": tally,
                                       "html_report": next(iter(reports.values()), ""),
                                       **({"html_reports": reports} if len(reports) > 1 else {}),
                                       **({"finish_run_error": closed} if closed else {})})
    text = "  ".join(f"{k}={v}" for k, v in sorted(tally.items())) or "nothing recorded"
    if no_test:
        text += f"  ·  no test written yet for {len(no_test)}"
    return text + (f"  ·  {len(users.left_out)} left for another account's run" if users.left_out else "")


def _not_run(extid: str, status: str, why: str) -> dict:
    return {"extid": extid, "status": status, "playwright_status": "not run", "detail": why[:900], "duration_s": 0.0,
            "finished_at": None, "attachments": []}


def _login(ctx: RunContext) -> dict | None:
    """{"phone", "otp"} from the --ui-login file, or None. Its values are handed to Playwright and dropped."""
    raw = ctx.inputs.get("ui_login") or ctx.flag("testing.ui_login", "")
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise EngineFailure(f"--ui-login {path}: not a readable JSON file ({type(exc).__name__})") from None
    if not isinstance(data, dict) or not all(str(data.get(k) or "").strip() for k in ("phone", "otp")):
        raise EngineFailure(f'--ui-login {path} must be a JSON object with non-empty "phone" and "otp"')
    return {"phone": str(data["phone"]).strip(), "otp": str(data["otp"]).strip()}


def _gate(ctx: RunContext) -> list[str]:
    data, bad = read_json_gated(ctx.path(RESULTS_OUT), expect=dict)
    if bad:
        return bad
    results = data.get("results")
    if not isinstance(results, list):
        return [f"{RESULTS_OUT} has no results array"]
    out = [] if results else ["no web UI case was executed — the run recorded nothing"]
    for row in results:
        for field in ("extid", "status", "detail", "duration_s"):
            if field not in row:
                out.append(f"{row.get('extid', '<no extid>')}: results row is missing {field!r}")
        if row.get("status") not in ("PASS", "FAIL", "BLOCKED", "ERROR"):
            out.append(f"{row.get('extid')}: status {row.get('status')!r} is not PASS/FAIL/BLOCKED/ERROR")
    tally = data.get("tally") or {}
    if isinstance(tally, dict) and sum(tally.values()) != len(results):
        out.append(f"tally sums to {sum(tally.values())} but there are {len(results)} results")
    return out


STAGE = Stage(
    name="execute_web",
    requires=(PLAN_IN,),
    outputs=(RESULTS_OUT,),
    build_prompt=lambda ctx: "",
    gate=_gate,
    engine=_run,
)
