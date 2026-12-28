"""Web cases by the account that serves their test user: grouping, one login each, one browser session each, and both
runners (scripted and agent-driven) over them. The site is a stand-in on 127.0.0.1; nothing leaves the machine.
"""

from __future__ import annotations

import base64
import io
import json
import re
import threading
import zipfile
from http.server import ThreadingHTTPServer

import pytest
from test_prepare_users import FAMILY, NORMAL, OTP, POOL1, POOL2, Site, logins
from test_ui_agent_stage import AgentEngine, failing, passing

from harness.contracts import EngineFailure, GateFailure
from rfc_agent.hooks import approve_readonly
from workflows.testing import accounts, ui_agent, ui_web, web_users
from workflows.testing.stages import derive_ui, execute_ui_agent, execute_web, store_cases, write_json

#: case -> its test user. All `exec:ui` + `surface:web`.
CASES = {"TC-W-HOME-01": "P2", "TC-W-HOME-02": "P38", "TC-W-FAM-01": "P18", "TC-W-GUEST-01": "P1",
         "TC-W-NEW-01": "P19", "TC-W-NEW-02": "P20", "TC-W-EMPTY-01": "P50", "TC-W-NOBODY-01": "P60",
         "TC-W-LOGIN-01": "P2", "TC-W-FIRST-01": "P31", "TC-W-PLAIN-01": ""}
HOME1, HOME2, FAM, GUEST, NEW1, NEW2, EMPTY, NOBODY, LOGIN, FIRST, PLAIN = CASES
ROWS = {"normal_user": {"phone": NORMAL, "personas": {"RSE-1": ["P2", "P38"]}},
        "family": {"phone": FAMILY, "personas": {"RSE-1": ["P18"]}},
        "new_user": {"phones": [POOL1, POOL2], "personas": {"RSE-1": ["P19", "P20"]}},
        "empty_user": {"phone": "", "personas": {"RSE-1": ["P50"]}},
        "guest": {"login": "none", "personas": {"RSE-1": ["P1"]}}}
USERS = {"P1": {"states": ["not logged in"]}, "P2": {"states": ["logged in"]}, "P18": {"states": ["logged in"]},
         "P19": {"states": ["logged in"], "single_use": True}, "P20": {"states": ["logged in"], "single_use": True},
         "P31": {"states": ["existing user, not yet logged in"], "single_use": True}, "P38": {"states": ["logged in"]},
         "P50": {"states": ["logged in"]}, "P60": {"states": ["logged in"]}}
SECRETS = (OTP, NORMAL, FAMILY, POOL1, POOL2)


class WebSite(Site):
    def do_GET(self):
        if self.path != "/me":
            return super().do_GET()
        who = self._who()
        self.server.pages.append(who)
        self._say(200, f"<html><body><p>{'user ' + who if who else 'nobody'}</p></body></html>",
                  ["session=fresh-session-value; HttpOnly"])


@pytest.fixture
def site():
    s = ThreadingHTTPServer(("127.0.0.1", 0), WebSite)
    s.home_breaks, s.pages = False, []
    s.seen, s.expired, s.profile, s.otp_status, s.put_status = [], set(), 200, 200, 200
    s.page = (200, '<input type="hidden" id="_csrf" name="_csrf" value="tok"/>',
              ["_csrf_mweb=s", "city=Gurgaon", "__cf_bm=bot"])
    threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def write_rows(site, rows=ROWS, **top):
    origin = f"http://127.0.0.1:{site.server_port}"
    return accounts.save(accounts.root() / "mars.json", {"kind": "prestag", "origin": origin, "otp": OTP,
                                                         "accounts": rows, **top})


@pytest.fixture
def web_ctx(tmp_path, ctx_factory, clean_cases, approve, site, monkeypatch):
    """A reviewed suite with one web case per situation, the environment's accounts file, and a ready runner."""
    rfc = tmp_path / "rfc-run"
    (rfc / "_snap" / "web").mkdir(parents=True)
    write_rows(site)
    origin = f"http://127.0.0.1:{site.server_port}"
    c = ctx_factory(tmp_path / "run", flags={"testing.agent_hosts": "127.0.0.1", "testing.agent_parallel": 2},
                    inputs={"feature": "RSE-1", "env": "mars", "build": "b1", "base_url": origin,
                            "rfc_run_dir": str(rfc)})
    cases = []
    for extid, pid in CASES.items():
        case = {**clean_cases[0], "id": extid, "execution": "ui", "surface": "web", "persona": pid,
                "steps": "1. Complete a fresh login with phone OTP" if extid == LOGIN else "1. Open /me"}
        cases.append(case)
    write_json(c.path("qa/sources.json"), {"feature": "RSE-1", "rfc_run_dir": str(rfc), "sources": []})
    write_json(c.path("qa/cases.json"), cases)
    write_json(c.path("qa/personas.json"), USERS)
    store_cases.STAGE.engine(store_cases.STAGE, c)
    approve(c.run_dir / "store")
    monkeypatch.setattr(ui_agent, "browser_problem", lambda browser="": "")
    return c


def with_tests(ctx, extids, body="  await page.goto('/me');\n"):
    ui = ctx.path(ui_web.UI_DIR)
    write_json(ui / ui_web.PLAN, {"tests": [{"extid": e} for e in extids], "skipped": []})
    (ui / ui_web.TESTS_DIR).mkdir(parents=True, exist_ok=True)
    for e in extids:
        (ui / ui_web.TESTS_DIR / ui_web.spec_name(e)).write_text(
            "import { test, expect } from '@playwright/test';\n" f"test('{e}', async ({{ page }}) => {{\n{body}}});\n")
    return ui


def fake_playwright(monkeypatch, said=lambda extid: "passed"):
    """Stands in for the browser: remembers what each part was started with. -> the list of parts."""
    parts = []

    def run(ui, **kw):
        parts.append(kw)
        found = [(e, said(e)) for e in kw.get("only") or []]
        return {"suites": [{"specs": [{"title": e, "tests": [{"results": [
            {"status": s, "duration": 5, "errors": [], "attachments": []}]}]} for e, s in found if s]}]}, ""

    monkeypatch.setattr(ui_web, "run", run)
    monkeypatch.setattr(ui_web, "runner_problem", lambda: "")
    monkeypatch.setattr(ui_web, "browser_problem", lambda: "")
    return parts


def run_web(ctx):
    execute_web.STAGE.engine(execute_web.STAGE, ctx)
    assert execute_web.STAGE.gate(ctx) == []
    return json.loads(ctx.path(execute_web.RESULTS_OUT).read_text())


def run_agent(ctx, engine):
    ctx.engine = engine
    execute_ui_agent.STAGE.engine(execute_ui_agent.STAGE, ctx)
    assert execute_ui_agent.STAGE.gate(ctx) == []
    return json.loads(ctx.path(execute_ui_agent.RESULTS_OUT).read_text())


def rows(res):
    return {r["extid"]: r for r in res["results"]}


def left_in(folder):
    """Every byte a run left in its folder, archives opened."""
    out = b""
    for p in folder.rglob("*"):
        if p.is_file() and not p.is_symlink():
            out += p.read_bytes()
            data = p.read_bytes()
            zips = [data] if p.suffix == ".zip" else [
                base64.b64decode(b) for b in re.findall(rb"data:application/zip;base64,([A-Za-z0-9+/=]+)", data)]
            for one in zips:
                with zipfile.ZipFile(io.BytesIO(one)) as z:
                    out += b"".join(z.read(n) for n in z.namelist())
    return out.decode(errors="replace")


# ---- the scripted run --------------------------------------------------------------------------------------------
def test_one_command_runs_every_account_and_every_case_gets_an_answer(web_ctx, site, monkeypatch):
    with_tests(web_ctx, CASES)
    parts = fake_playwright(monkeypatch)
    opened, store = [], execute_web.get_store(web_ctx)
    create = store.create_run
    monkeypatch.setattr(type(store), "create_run", lambda self, *a, **kw: opened.append(a) or create(*a, **kw))
    res = run_web(web_ctx)
    got = rows(res)
    assert len(opened) == 1 and set(got) == set(CASES)  # one store run, and nobody disappeared
    assert {e for e, r in got.items() if r["status"] == "PASS"} == {HOME1, HOME2, FAM, GUEST, NEW1, NEW2, PLAIN}
    itself = "tests the login itself"
    for extid, why in ((EMPTY, "no number is typed for it"), (NOBODY, "no account in"), (LOGIN, itself),
                       (FIRST, itself)):
        assert got[extid]["status"] == "BLOCKED" and why in got[extid]["detail"], extid
    assert len(res["html_reports"]) == len(parts)
    by = {tuple(p["only"]): p for p in parts}
    assert set(by) == {(HOME1, HOME2), (FAM,), (GUEST,), (NEW1,), (NEW2,), (PLAIN,)}
    assert by[(GUEST,)]["storage_state"] == "" == by[(PLAIN,)]["storage_state"]
    assert len({p["part"] for p in parts}) == len(parts) and logins(site) == 4
    states = {k: p["storage_state"] for k, p in by.items() if p["storage_state"]}
    assert len(set(states.values())) == 4
    assert (got[HOME1]["account"], got[NEW1]["account"]) == ("normal_user", "new_user")
    said = left_in(web_ctx.run_dir)
    assert not any(s in said for s in SECRETS)
    run_web(web_ctx)
    assert logins(site) == 4  # the logins are used again; the new users' numbers are spent


def test_a_browser_session_is_private_outside_the_run_and_holds_only_the_login(web_ctx, site):
    book = web_users.active(web_ctx)
    plan = web_users.prepare(web_ctx, book, web_users.Plan([web_users.Group(
        "normal_user", web_users.ACCOUNT, [HOME1], "P2", book.accounts["normal_user"])]))
    path = plan.groups[0].state
    assert web_ctx.run_dir not in accounts.Path(path).parents and NORMAL not in path
    assert oct(accounts.Path(path).stat().st_mode & 0o777) == "0o600"
    state = json.loads(accounts.Path(path).read_text())
    cookies = {c["name"]: c for c in state["cookies"]}
    assert {"authToken", "loggedIn", "userId", "city"} <= set(cookies) and "__cf_bm" not in cookies
    assert cookies["authToken"]["httpOnly"] and cookies["authToken"]["domain"] == "127.0.0.1"
    assert not cookies["userId"]["httpOnly"] and state["origins"] == []
    assert NORMAL not in repr(plan) and OTP not in repr(plan)


def test_an_account_that_cannot_log_in_blocks_only_its_own_cases(web_ctx, site, monkeypatch):
    nobodys = {"phone": "9111111111", "personas": {"RSE-1": ["P18"]}}
    write_rows(site, {**ROWS, "family": nobodys})
    with_tests(web_ctx, [HOME1, FAM, GUEST])
    fake_playwright(monkeypatch)
    got = rows(run_web(web_ctx))
    assert got[FAM]["status"] == "BLOCKED" and "login failed" in got[FAM]["detail"]
    assert got[HOME1]["status"] == got[GUEST]["status"] == "PASS"


def test_one_accounts_browser_failing_does_not_stop_the_others(web_ctx, monkeypatch):
    with_tests(web_ctx, [HOME1, HOME2, FAM])
    fake_playwright(monkeypatch)
    good = ui_web.run
    monkeypatch.setattr(ui_web, "run",
                        lambda ui, **kw: (None, "browser crashed") if FAM in kw["only"] else good(ui, **kw))
    got = rows(run_web(web_ctx))
    assert got[FAM]["status"] == "ERROR" and "browser crashed" in got[FAM]["detail"]
    assert got[HOME1]["status"] == "PASS"


def test_a_single_use_number_is_spent_when_its_case_starts_and_not_before(web_ctx, site, monkeypatch):
    book = web_users.active(web_ctx)
    with_tests(web_ctx, [NEW1])
    parts = fake_playwright(monkeypatch, said=lambda e: "")  # the browser starts and says nothing
    stored = execute_web.get_store(web_ctx).list_cases("RSE-1")
    web_users.prepare(web_ctx, book, web_users.assign(web_ctx, book, stored))
    assert not accounts.used(book)
    assert rows(run_web(web_ctx))[NEW1]["status"] == "ERROR" and len(accounts.used(book)) == 1
    run_web(web_ctx)
    assert len(accounts.used(book)) == 2 and parts[0]["storage_state"] != parts[1]["storage_state"]
    res = rows(run_web(web_ctx))
    assert "all 2 of its single-use numbers are used" in res[NEW1]["detail"] and len(parts) == 2


@pytest.mark.parametrize("account, ran, left", [("normal_user", {HOME1, HOME2}, FAM), ("guest", {GUEST}, HOME1)])
def test_ui_account_limits_the_run_to_one_account(web_ctx, monkeypatch, account, ran, left):
    web_ctx.flags._v["testing.ui_account"] = account
    with_tests(web_ctx, CASES)
    fake_playwright(monkeypatch)
    res = run_web(web_ctx)
    assert {e for e, r in rows(res).items() if r["status"] == "PASS"} == ran
    assert left in res["left_out"] and f"not {account}" in res["left_out"][left]


def test_what_cannot_be_used_is_refused_before_anyone_logs_in(web_ctx, site, monkeypatch):
    with_tests(web_ctx, [HOME1])
    parts = fake_playwright(monkeypatch)
    web_ctx.flags._v["testing.ui_account"] = "nobody"
    with pytest.raises(EngineFailure, match="has normal_user"):
        run_web(web_ctx)
    web_ctx.flags._v["testing.ui_account"] = ""
    web_ctx.inputs["base_url"] = "https://www.1mg.com"
    with pytest.raises(EngineFailure, match="accounts file is for http://127.0.0.1"):
        run_web(web_ctx)
    assert not parts and not site.seen


def test_an_override_on_the_command_line_wins_and_one_in_config_does_not(web_ctx, tmp_path):
    auth = tmp_path / "state.json"
    auth.write_text("{}")
    web_ctx.flags._v["testing.ui_auth"] = str(auth)
    assert web_users.active(web_ctx) is not None
    web_ctx.inputs["ui_auth"] = str(auth)
    assert web_users.active(web_ctx) is None
    web_ctx.inputs.update(ui_auth="", ui_login="x.json")
    assert web_users.active(web_ctx) is None
    web_ctx.inputs.update(ui_login="", env="venus")  # an environment with no file runs as it always did
    assert web_users.active(web_ctx) is None


def test_tests_are_written_only_for_cases_somebody_can_run(web_ctx, monkeypatch):
    monkeypatch.setattr(ui_web, "runner_problem", lambda: "")
    monkeypatch.setattr(derive_ui, "run_engine_stage", lambda *a, **kw: None)
    web_ctx.flags._v["testing.ui_login"] = "somewhere.json"
    derive_ui.STAGE.engine(derive_ui.STAGE, web_ctx)
    asked = {c["extid"] for c in json.loads(web_ctx.path(derive_ui.CASES_OUT).read_text())}
    assert asked == {HOME1, HOME2, FAM, GUEST, NEW1, NEW2, PLAIN}
    assert derive_ui.login_required(web_ctx)  # for PLAIN, which names no test user
    web_ctx.flags._v["testing.cases"] = f"{HOME1},{EMPTY}"
    derive_ui.STAGE.engine(derive_ui.STAGE, web_ctx)
    assert not derive_ui.login_required(web_ctx)


def test_a_case_with_no_test_yet_is_named(web_ctx, monkeypatch):
    with_tests(web_ctx, [HOME1])
    fake_playwright(monkeypatch)
    assert set(run_web(web_ctx)["no_test"]) == {HOME2, FAM, GUEST, NEW1, NEW2, PLAIN}
    web_ctx.flags._v["testing.cases"] = FAM
    with pytest.raises(GateFailure, match=f"No test is written yet for {FAM}"):
        run_web(web_ctx)


@pytest.mark.skipif(bool(ui_web.runner_problem() or ui_web.browser_problem()), reason="Playwright not installed")
def test_the_real_browser_opens_signed_in_as_each_account(web_ctx, site):
    ui = with_tests(web_ctx, [HOME1, HOME2, FAM, GUEST])
    fail = "  await page.goto('/me');\n  await expect(page.getByText('nope')).toBeVisible({ timeout: 300 });\n"
    for extid, text in ((HOME1, f"user {NORMAL}"), (FAM, f"user {FAMILY}"), (GUEST, "nobody")):
        spec = ui / ui_web.TESTS_DIR / ui_web.spec_name(extid)
        spec.write_text(spec.read_text().replace("page.goto('/me');", "page.goto('/me');\n"
                        f"  await expect(page.getByText('{text}')).toBeVisible({{ timeout: 3000 }});"))
    broken = ui / ui_web.TESTS_DIR / ui_web.spec_name(HOME2)
    broken.write_text(broken.read_text().replace("  await page.goto('/me');\n", fail))
    got = rows(run_web(web_ctx))
    assert {e: r["status"] for e, r in got.items() if r["status"] != "BLOCKED"} == {
        HOME1: "PASS", HOME2: "FAIL", FAM: "PASS", GUEST: "PASS"}
    assert sorted(site.pages) == ["", NORMAL, NORMAL, FAMILY] and logins(site) == 2
    assert list(ui.rglob("*.zip"))  # HOME2 failed, so its trace is kept, without the session it was made with
    kept = "".join(left_in(d) for d in ui.iterdir() if d.is_dir() and d.name.endswith("-normal_user"))
    assert "/me" in kept and "toBeVisible" in kept
    for secret in (f"t-{NORMAL}", "fresh-session-value", NORMAL):
        assert kept.count(secret) == 0, secret


@pytest.mark.skipif(bool(ui_web.runner_problem() or ui_web.browser_problem()), reason="Playwright not installed")
def test_every_accounts_browser_has_the_api_call_helper(web_ctx, site):
    """Written before the helper existed for this run folder: the run itself must bring it, for each part."""
    body = ("  const calls = watchApi(page);\n  await page.goto('/me');\n"
            "  await calls.loaded(page.locator('body'));\n  await calls.expectNever('/api/v1/old');\n")
    ui = with_tests(web_ctx, [HOME1, FAM, GUEST], body)
    for spec in (ui / ui_web.TESTS_DIR).glob("*.spec.ts"):
        spec.write_text("import { watchApi } from '../api-calls';\n" + spec.read_text())
    assert not (ui / ui_web.API_CALLS).exists()
    got = rows(run_web(web_ctx))
    assert {e: got[e]["status"] for e in (HOME1, FAM, GUEST)} == dict.fromkeys((HOME1, FAM, GUEST), "PASS")


# ---- the agent-driven run ------------------------------------------------------------------------------------------
def state_of(req):
    args = req.containment.mcp_servers[ui_agent.SERVER]["args"]
    return args[args.index("--storage-state") + 1] if "--storage-state" in args else ""


def test_an_agent_starts_signed_in_as_its_cases_account(web_ctx, site):
    engine = AgentEngine({e: passing(e) for e in CASES})
    res = run_agent(web_ctx, engine)
    got = rows(res)
    req = {r.label.split(".")[1]: r for r in engine.requests}
    assert set(got) == set(CASES) and set(req) == {HOME1, HOME2, FAM, GUEST, NEW1, NEW2, PLAIN}
    assert state_of(req[HOME1]) == state_of(req[HOME2]) != state_of(req[FAM]) and not state_of(req[GUEST])
    assert (got[HOME1]["login"], got[GUEST]["login"]) == ("account normal_user", "none")
    assert "no number is typed for it" in got[EMPTY]["reason"] and got[EMPTY]["status"] == "BLOCKED"
    assert "tests the login itself" in got[LOGIN]["reason"] and logins(site) == 4
    for r in engine.requests:  # what a session is told and given
        seen = r.prompt + json.dumps(r.env) + json.dumps(r.containment.mcp_servers)
        assert not any(s in seen for s in (*SECRETS, "authToken")) and "storage-state" not in r.prompt
        assert r.env[approve_readonly.ONLY_DECLARED_ENV] and not {"Grep", "Glob"} & set(r.containment.allowed_tools)
        assert "Read(~/.config/test-users/**)" in r.native_ctx["stage"].disallowed_tools
    assert len(accounts.used(web_users.active(web_ctx))) == 2
    assert not any(s in left_in(web_ctx.run_dir) for s in SECRETS)


def test_what_an_agent_read_off_the_page_is_masked(web_ctx, site):
    shown = f"+91 {NORMAL[:5]} {NORMAL[5:]}"

    def writes(folder, req):
        verdict = passing(HOME1) | {"reason": f"the page shows {shown} and asha@example.com"}
        (folder / "a.png").write_bytes(b"png")
        (folder / "page.yml").write_text(f"- text: {shown}")
        (folder / ui_agent.NOTES).write_text(f"- the header shows {NORMAL}\n")
        (folder / ui_agent.VERDICT).write_text(json.dumps(verdict))
        log = web_ctx.path(f"logs/{req.label}.stream.jsonl")
        log.parent.mkdir(exist_ok=True)
        log.write_text(json.dumps({"text": shown, "cookie": f"t-{NORMAL}"}))

    web_ctx.flags._v.update({"testing.cases": f"{HOME1},{FAM},{GUEST}", "testing.agent_parallel": 1})
    engine = AgentEngine({HOME1: writes, FAM: passing(FAM), GUEST: passing(GUEST)})
    got = rows(run_agent(web_ctx, engine))
    assert got[HOME1]["status"] == "PASS"
    said = left_in(web_ctx.run_dir) + engine.requests[-1].prompt
    assert NORMAL not in said and shown not in said and "asha@example.com" not in said and "[masked]" in said


def test_a_single_use_case_that_fails_is_not_run_again(web_ctx):
    web_ctx.flags._v["testing.cases"] = f"{NEW1},{FAM}"
    engine = AgentEngine({NEW1: failing(NEW1), FAM: [failing(FAM), failing(FAM)]})
    got = rows(run_agent(web_ctx, engine))
    assert sorted(r.label.split(".", 1)[1] for r in engine.requests) == sorted([NEW1, FAM, f"{FAM}.confirm"])
    assert "uses up its test user" in got[NEW1]["confirmation"] and got[FAM]["confirmed"]


# ---- which cases log in themselves -----------------------------------------------------------------------------------
@pytest.mark.parametrize("text, states, own", [
    ("Complete a fresh login", [], True), ("Open the login overlay and choose phone OTP login", [], True),
    ("Complete Truecaller login", [], True), ("On the CompleteProfile step, submit", [], True),
    ("Open the page", ["existing user, not yet logged in"], True),
    ("User is logged in. Open /profile", ["logged in"], False),
    ("Tap change number, see the OTP screen, then cancel", ["logged in"], False),
    ("Tap the login button in the header", ["not logged in"], False)])
def test_a_case_that_performs_the_login_is_told_apart(text, states, own):
    assert web_users.own_login(text, {"states": states}) is own


def test_a_preview_asks_nothing_of_the_site(web_ctx, site):
    stored = execute_web.get_store(web_ctx).list_cases("RSE-1")
    got = web_users.preview(web_ctx.run_dir, "mars", web_ctx.flags._v, "RSE-1", stored)
    assert got["accounts"]["normal_user"] == [HOME1, HOME2] and got["accounts"]["guest"] == [GUEST]
    assert set(got["blocked"]) == {EMPTY, NOBODY, LOGIN, FIRST} and not site.seen
    assert not re.search(r"\d{10}", json.dumps(got))


def test_pending_says_who_runs_as_whom(web_ctx, site, monkeypatch):
    from workflows.testing import execute, preflight

    monkeypatch.setattr(execute, "load_config", lambda: None)
    monkeypatch.setattr(execute, "resolved_flags", lambda cfg: web_ctx.flags._v)
    monkeypatch.setattr(preflight, "store_for", lambda flags, run_dir: execute_web.get_store(web_ctx))
    with_tests(web_ctx, [HOME1])
    got = execute.pending(web_ctx.run_dir, "mars")
    assert set(got["new"]) == {HOME2, FAM, GUEST, NEW1, NEW2, PLAIN} and EMPTY in got["users"]["blocked"]
    agent = execute.pending_agent(web_ctx.run_dir, env="mars", account="family")
    assert agent["will_run"] == [FAM] and agent["needs_session"] == [] and not site.seen
    assert "has normal_user" in execute.pending(web_ctx.run_dir, "mars", "nobody")["users"]["error"]


def test_the_launcher_passes_the_account_and_the_overrides(web_ctx):
    from workflows.testing import execute

    for kind in ("web", "ui-agent"):
        cmd = execute.command(kind, web_ctx.run_dir, env="mars", build="b", ui_account="family")
        assert "testing.ui_account=family" in cmd
    assert "testing.ui_account" not in " ".join(execute.command("web", web_ctx.run_dir, env="mars", build="b"))
    assert "--ui-login" in execute.command("web", web_ctx.run_dir, env="mars", build="b", ui_login="/x.json")


def test_init_offers_accounts_for_web_users_but_not_for_those_only_a_login_case_needs(web_ctx):
    from workflows.testing import prepare_users

    got = prepare_users.init(web_ctx.run_dir, "mars", web_ctx.flags._v.get, [])
    assert [p for pids in got["would_add"].values() for p in pids] == ["P60"]
