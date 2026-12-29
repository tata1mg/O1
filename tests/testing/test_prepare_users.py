"""Preparing test users: numbers and an OTP in one private file -> each persona's login and ids.

A stand-in for the site runs on 127.0.0.1 and answers the way its source does. Nothing here leaves the machine.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harness.contracts import EngineFailure
from workflows.testing import accounts, prepare_users, user_login, user_values
from workflows.testing.stages import derive_spec, execute_be, store_cases, write_json

OTP = "448812"
#: number -> its patients. Invented numbers.
SELF = {"id": "pt-self", "name": "Asha Rao", "gender": "Female", "source": "profile", "is_default": True}
MOTHER = {"id": "pt-mother", "name": "Meena Rao", "gender": "f", "source": "labs", "is_default": True}
NORMAL, FAMILY, POOL1, POOL2 = "9000000001", "9000000002", "9000000003", "9000000004"
PEOPLE = {NORMAL: [SELF], FAMILY: [MOTHER], POOL1: [], POOL2: []}


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _say(self, code, body, cookies=()):
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _who(self):
        m = re.search(r"authToken=t-(\d+)", self.headers.get("Cookie") or "")
        return m.group(1) if m and m.group(1) not in self.server.expired else ""

    def do_GET(self):
        self.server.seen.append(("GET", self.path))
        who = self._who()
        if self.path == "/":
            if who and self.server.home_breaks:
                return self._say(500, "<title>oops</title>")
            return self._say(*self.server.page)
        if self.path == "/v5/profile":
            user = {"type": "user_details", "data": {"phone_number": f"+91 {who}" if who else None}}
            return self._say(self.server.profile, {"data": {"widgets": [user]}})
        if self.path == "/v4/user/patients?types=labs":  # mars refuses it without `types`
            return self._say(200, {"data": {"patients": PEOPLE[who]}, "is_success": True} if who else {"data": {}})
        if self.path == "/v5/user/self_patient":
            mine = next((p for p in PEOPLE.get(who, []) if p["source"] == "profile"), None)
            other = next((p for p in PEOPLE.get(who, []) if p["source"] != "profile"), None)
            return self._say(200, {"patient": mine, "candidate": other})
        self._say(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(("POST", self.path))
        if self.headers.get("x-csrf-token") != "tok" or "_csrf_mweb=s" not in (self.headers.get("Cookie") or ""):
            return self._say(403, "Bad CSRF Token")
        if self.server.otp_status == 503:  # mars when its API is down: a page that carries Cloudflare's own script
            return self._say(503, "<title>503</title><script src='/cdn-cgi/challenge-platform/x'></script>")
        if self.path.endswith("create_token"):
            kind = "existing" if body["number"] in PEOPLE else "new"
            return self._say(self.server.otp_status, {"data": {"user_flags": {"user_type": kind}}, "is_success": True})
        if body["verification_token"] != OTP:
            said = f"Invalid OTP {body['verification_token']} for {body['number']}"
            return self._say(400, {"error": {"message": said}})
        self._say(200, {"data": {"user_data": {}}}, [f"authToken=t-{body['number']}", "userId=u1", "loggedIn=true"])

    def do_PUT(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append(("PUT", self._who()))
        self._say(self.server.put_status, {"patient": {"id": "pt-new"}})


@pytest.fixture
def site():
    s = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    s.home_breaks = False
    s.seen, s.expired, s.profile, s.otp_status, s.put_status = [], set(), 200, 200, 200
    s.page = (200, '<input type="hidden" id="_csrf" name="_csrf" value="tok"/>', ["_csrf_mweb=s", "city=Gurgaon"])
    threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


ACCOUNTS = {"normal_user": {"phone": NORMAL, "personas": {"F": ["P2", "P38"]}},
            "family": {"phone": FAMILY, "personas": {"F": ["P18"]}},
            "new_user": {"phones": [POOL1, POOL2], "personas": {"F": ["P19", "P20"]}},
            "guest": {"login": "none", "personas": {"F": ["P1"]}}}
SELF_CHECK = '1. Send GET /v5/user/self_patient\n2. Require body.patient.id == "{{P2.patient_id}}"'
USERS = {
    "P1": {"label": "Guest", "states": ["not logged in"], "ids": {}},
    "P2": {"label": "Normal", "states": ["logged in"], "ids": {"patient_id": "", "gender": "", "user_id": ""},
           "check": SELF_CHECK},
    "P18": {"label": "Family", "states": ["logged in"], "ids": {"candidate_patient_id": ""}},
    "P19": {"label": "New", "states": ["logged in"], "ids": {}, "single_use": True},
    "P20": {"label": "New too", "states": ["logged in"], "ids": {}, "single_use": True},
    "P38": {"label": "Normal", "states": ["logged in"], "ids": {"name": ""}},
}


@pytest.fixture
def write_book(site):
    def write(rows=None, mode=0o600, **top):
        path = accounts.root() / "mars.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"kind": "prestag", "origin": f"http://127.0.0.1:{site.server_port}", "otp": OTP,
                                    "accounts": ACCOUNTS if rows is None else rows, **top}))
        path.chmod(mode)
        return path
    return write


def book_at(path):
    return accounts.load(path, "mars")


def go(book, wanted, users=USERS, before=None):
    return prepare_users.prepare(book, "F", wanted, users, user_values.load("Home Page", book.path.parent), {},
                                 timeout=5, before=before)


def logins(site):
    return sum(m == "POST" and p.endswith("verify_token") for m, p in site.seen)


# ---- the file --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("change, said", [
    ({"mode": 0o644}, "chmod 600"), ({"kind": "prod"}, "`kind` must be"),
    ({"origin": "https://www.1mg.com"}, "live site"),
    ({"origin": "http://mars.1mg.com"}, "https address"), ({"origin": "https://shop.example"}, "live site"),
    ({"rows": {"a": {"phone": NORMAL}, "b": {"phone": f"+91 {NORMAL}"}}}, "typed twice (a and b)"),
    ({"rows": {"a": {"phone": NORMAL, "otp": OTP}}}, "the OTP is set once"),
    ({"rows": {"a": {"phone": NORMAL, "personas": ["P1"]}}}, "`personas` is")])
def test_a_file_that_is_not_safe_or_not_clear_is_refused_without_quoting_it(write_book, change, said):
    path = write_book(**change)
    with pytest.raises(ValueError) as exc:
        accounts.load(path, "mars", live_host="shop.example")
    assert said in str(exc.value) and NORMAL not in str(exc.value) and OTP not in str(exc.value)


def test_the_file_never_lives_in_a_repository_and_its_book_never_prints_a_number(write_book):
    path = write_book()
    assert NORMAL not in repr(book_at(path)) and OTP not in repr(book_at(path))
    (path.parent / ".git").mkdir()
    with pytest.raises(ValueError, match="inside a git repository"):
        book_at(path)


def test_only_the_environments_own_file_is_picked_up(write_book, tmp_path):
    path = write_book()
    assert accounts.file_for("mars") == path and accounts.file_for("venus") is None
    assert accounts.file_for("mars", "off") is None and accounts.file_for("../mars") is None
    with pytest.raises(ValueError, match="no such file"):
        accounts.file_for("mars", str(tmp_path / "nope.json"))


# ---- logging in ------------------------------------------------------------------------------------------------
def test_one_login_serves_every_persona_of_the_account_and_is_kept(site, write_book):
    book = book_at(write_book())
    done = go(book, {"P2": {"patient_id", "gender"}, "P38": {"name"}, "P18": {"candidate_patient_id"}})
    assert done.problems() == {} and logins(site) == 2
    assert done.users["P2"]["ids"] == {"patient_id": "pt-self", "gender": "f", "user_id": ""}
    assert done.users["P38"]["ids"] == {"name": "Asha Rao"} and done.users["P38"]["curl"] == done.users["P2"]["curl"]
    assert done.users["P18"]["ids"] == {"candidate_patient_id": "pt-mother"}
    kept = accounts.root() / ".sessions" / "mars"
    assert {oct(p.stat().st_mode & 0o777) for p in kept.iterdir()} == {"0o600"}
    assert not any(NORMAL in p.name or OTP in p.read_text() for p in kept.iterdir())
    assert USERS["P2"]["ids"]["patient_id"] == ""  # the suite's own personas are not changed
    go(book, {"P2": {"patient_id"}})
    assert logins(site) == 2
    site.expired.add(NORMAL)
    assert "shows nobody signed in" in go(book, {"P2": {"patient_id"}}).problems()["P2"] and logins(site) == 3


def test_a_service_that_is_down_is_not_a_reason_to_ask_for_another_otp(site, write_book):
    book = book_at(write_book())
    go(book, {"P2": {"patient_id"}})
    site.profile = 503
    row = go(book, {"P2": {"patient_id"}}).rows["P2"]
    assert row["status"] == "not checked" and "HTTP 503" in row["why"] and logins(site) == 1


def test_a_number_that_is_no_user_is_never_verified(site, write_book):
    """Verifying the OTP of an unknown number creates an account."""
    book = book_at(write_book({"normal_user": {"phone": "9000000009", "personas": {"F": ["P2"]}}}))
    why = go(book, {"P2": set()}).problems()["P2"]
    assert "not an existing user" in why and "create an account" in why and logins(site) == 0


def test_a_refused_otp_is_reported_without_the_number_or_the_otp_and_not_tried_again(site, write_book):
    book = book_at(write_book(otp="111111"))
    done = go(book, {"P2": set(), "P38": set()})
    assert "Invalid OTP [masked] for [masked]" in done.problems()["P2"] and logins(site) == 1
    assert NORMAL not in str(done.rows) and "111111" not in str(done.rows)
    again = go(book, {"P2": set()}, before=done.rows)
    assert again.problems()["P2"] == done.problems()["P2"] and logins(site) == 1


def test_too_many_otps_stops_every_other_login(site, write_book):
    site.otp_status = 429
    done = go(book_at(write_book()), {"P2": set(), "P18": set()})
    assert "too many OTPs" in done.problems()["P2"] and "not tried" in done.problems()["P18"]
    assert sum(m == "POST" for m, _ in site.seen) == 1


def test_a_browser_check_is_reported_and_not_worked_around(site, write_book):
    site.page = (403, "<script>window._cf_chl_opt = {}</script>", [])
    why = go(book_at(write_book()), {"P2": set()}).problems()["P2"]
    assert "asks for a browser check" in why and "`curl`" in why and not any(m == "POST" for m, _ in site.seen)


def test_a_login_is_kept_when_the_page_after_it_breaks(site, write_book):
    site.home_breaks = True
    done = go(book_at(write_book()), {"P2": {"patient_id"}})
    assert not done.problems() and done.users["P2"]["ids"]["patient_id"] == "pt-self" and logins(site) == 1


def test_an_environment_that_is_down_is_not_called_a_browser_check(site, write_book):
    site.otp_status = 503
    why = go(book_at(write_book()), {"P2": set()}).problems()["P2"]
    assert "asking for the OTP answered HTTP 503" in why and "not answering right now" in why
    assert "browser check" not in why and logins(site) == 0


def test_a_guest_gets_a_session_with_no_login(site, write_book):
    from workflows.testing.be_execute import parse_curl, signed_in

    done = go(book_at(write_book()), {"P1": set()})
    env = parse_curl(open(done.users["P1"]["curl"]).read())
    assert not signed_in(env) and env["headers"]["x-city"] == "Gurgaon" and logins(site) == 0


def test_a_login_captured_by_hand_is_used_as_it_is(site, write_book, tmp_path):
    curl = tmp_path / "mine.curl"
    curl.write_text(f"curl 'http://127.0.0.1:{site.server_port}/' -b 'authToken=t-{NORMAL}'")
    book = book_at(write_book({"normal_user": {"phone": "", "curl": str(curl), "personas": {"F": ["P2"]}}}))
    assert go(book, {"P2": {"patient_id"}}).users["P2"]["ids"]["patient_id"] == "pt-self"
    by_hand = {**USERS, "P18": {**USERS["P18"], "curl": str(curl), "ids": {"candidate_patient_id": "typed"}}}
    done = go(book, prepare_users.needs([("P18", "{{P18.candidate_patient_id}}")], by_hand), by_hand)
    assert done.users["P18"]["ids"]["candidate_patient_id"] == "typed" and logins(site) == 0


def test_a_captured_login_of_somebody_else_is_not_used(site, write_book, tmp_path):
    curl = tmp_path / "other.curl"
    curl.write_text(f"curl 'http://127.0.0.1:{site.server_port}/' -b 'authToken=t-{FAMILY}'")
    book = book_at(write_book({"normal_user": {"phone": NORMAL, "curl": str(curl), "personas": {"F": ["P2"]}}}))
    why = go(book, {"P2": set()}).problems()["P2"]
    assert "somebody else is signed in" in why and FAMILY not in why


def test_a_persona_can_name_its_account(site, write_book):
    users = {"P7": {"label": "x", "states": ["y"], "ids": {}, "account": "family"},
             "P8": {"ids": {}, "account": "nope"}}
    done = go(book_at(write_book()), {"P7": set(), "P8": set(), "P9": set()}, users)
    assert done.rows["P7"]["account"] == "family" and "'nope' is not in" in done.problems()["P8"]
    assert "no account in" in done.problems()["P9"]


# ---- single-use numbers ----------------------------------------------------------------------------------------
def test_each_single_use_persona_takes_its_own_number_and_a_used_one_is_not_handed_out_again(site, write_book):
    book = book_at(write_book())
    done = go(book, {"P19": set(), "P20": set()})
    assert [done.rows[p]["slot"] for p in ("P19", "P20")] == [0, 1]
    # the second stage sees only P20, and must stay on the number whose ids are already in the cases
    assert go(book, {"P20": set()}, before=done.rows).rows["P20"]["slot"] == 1
    accounts.mark_used(book, "new_user", POOL1, "run", "TC-1")
    assert go(book, {"P19": set()}).rows["P19"]["slot"] == 1
    assert "used by an earlier run" in go(book, {"P19": set()}, before=done.rows).problems()["P19"]
    accounts.mark_used(book, "new_user", POOL2, "run", "TC-2")
    assert "all 2 of its single-use numbers are used" in go(book, {"P19": set()}).problems()["P19"]
    assert POOL1 not in (accounts.root() / ".state" / "mars.used.json").read_text()


def test_a_shared_number_never_serves_a_user_its_case_uses_up(write_book):
    book = book_at(write_book({"normal_user": {"phone": NORMAL, "personas": {"F": ["P19"]}},
                               "new_user": {"phones": [POOL1], "personas": {"F": ["P2"]}}}))
    done = go(book, {"P19": set(), "P2": set()})
    assert "needs a `phones` list" in done.problems()["P19"] and "single-use numbers" in done.problems()["P2"]


# ---- values ----------------------------------------------------------------------------------------------------
ONE = {"list": None, "row": ["data.patient", "patient"]}
SRC = {"get": "/p", "list": ["patients", ""], "where": {"source": "profile"}, "pick": ["id"], "is": "the Self patient"}


@pytest.mark.parametrize("entry, payload, kind, said", [
    ({}, {"patients": [SELF]}, "", ""), ({}, [SELF], "", ""),
    ({}, {"patients": [MOTHER]}, "wrong state", "has no Self patient"),
    ({}, {"patients": []}, "wrong state", "no Self"),
    ({}, {"people": []}, "unreadable answer", "it has: people"),
    ({}, {"patients": [{"id": "x", "name": "Asha Rao"}]}, "unreadable answer", "has `source` (they have: id, name)"),
    ({"pick": "photo"}, {"patients": [SELF]}, "unreadable answer", "no `photo`"),
    (ONE, {"data": {"patient": SELF}}, "", ""), (ONE, {"patient": SELF}, "", ""),
    (ONE, {"data": {"patient": None, "candidate": MOTHER}}, "wrong state", "this user has no Self patient"),
    (ONE, {"data": {"people": []}}, "unreadable answer", "no record where"),
    (ONE, {"data": {"patient": [SELF]}}, "unreadable answer", "no record where"),
    ({}, {"patients": [{**SELF, "id": ""}]}, "missing value", "has no `id` saved"),
    ({"pick": "gender", "one_of": ["m", "f"]}, {"patients": [SELF]}, "unreadable answer", "not one of m, f"),
    ({"none": {"source": "profile"}, "where": {"is_default": True}}, {"patients": [SELF]}, "wrong state",
     "already has")])
def test_a_value_is_read_or_the_reason_names_fields_and_no_value(entry, payload, kind, said):
    value, got, why = user_values.pick({k: v for k, v in {**SRC, **entry}.items() if v is not None}, payload)
    assert got == kind and said in why and "Asha" not in why and (value == "pt-self") is (kind == "")


def test_a_value_nobody_has_placed_stops_before_any_login_and_a_saved_entry_settles_it(tmp_path):
    sources = user_values.load("Home Page", tmp_path)
    with pytest.raises(prepare_users.UnknownValue, match=r"abha_id \(test user P2\).*home-page.json"):
        prepare_users.unknown_values({"P2": {"abha_id", "name"}}, sources, "Home Page", tmp_path)
    (tmp_path / "values").mkdir()
    (tmp_path / "values" / "home-page.json").write_text(json.dumps({"abha_id": {"get": "/a", "pick": "id"}}))
    sources = user_values.load("Home Page", tmp_path)
    prepare_users.unknown_values({"P2": {"abha_id", "name"}}, sources, "Home Page", tmp_path)
    (tmp_path / "values" / "home-page.json").write_text(json.dumps({"abha_id": {"pick": "id"}}))
    with pytest.raises(ValueError, match="needs `get`"):
        user_values.load("Home Page", tmp_path)


def test_only_the_values_the_cases_and_checks_use_are_asked_for():
    assert prepare_users.needs([("P2", "PUT {{P2.gender}}"), ("P38", "GET"), ("", "x {{S1.id}}")], USERS) == {
        "P2": {"gender", "patient_id"}, "P38": set()}


# ---- a whole run -----------------------------------------------------------------------------------------------
def _case(cid, persona, steps):
    return {"id": cid, "scenario_id": "TS-1", "title": cid, "module": "M", "type": "functional", "priority": "P0",
            "surface": "backend", "precondition": "x", "steps": steps, "test_data": "x", "expected": "x",
            "execution": "http", "persona": persona, "post_condition": "", "requirement": "REQ-1"}


READ = '1. Send GET /v5/user/self_patient\n2. Assert status == 200\n3. Assert body.patient.id == "{{P2.patient_id}}"'
CASES = [_case("TC-A-01", "P2", READ),
         _case("TC-A-02", "P2", '1. Send PUT /p with body {"gender": "m"}\n2. Assert status == 200\n'
                                '3. Assert body.patient.id == "pt-new"\n'
                                '4. Cleanup: Send PUT /p with body {"gender": "{{P2.gender}}"}'),
         _case("TC-A-03", "P19", '1. Send PUT /p with body {"name": "QA"}\n2. Assert status == 200\n'
                                 '3. Assert body.patient.id == "pt-new"'),
         _case("TC-A-04", "P18", "1. Send GET /v5/user/self_patient\n2. Assert status == 200\n"
                                 '3. Assert body.candidate.id == "{{P18.candidate_patient_id}}"'),
         _case("TC-A-05", "P1", "1. Send GET /v5/user/self_patient\n2. Assert status == 200\n"
                                "3. Assert body.patient == null")]


@pytest.fixture
def run(tmp_path, ctx_factory, approve, write_book):
    def start(rows=None, cases=CASES, **flags):
        write_book(rows)
        ctx = ctx_factory(tmp_path / "run", inputs={"feature": "F", "env": "mars", "build": "b1"},
                          flags={"testing.qsphere_service": "Home Page", "testing.timeout_s": 5, **flags})
        write_json(ctx.path("qa/cases.json"), cases)
        write_json(ctx.path("qa/personas.json"), USERS)
        store_cases.STAGE.engine(store_cases.STAGE, ctx)
        approve(ctx.run_dir / "store", feature="F")
        return ctx
    return start


def _go(ctx):
    for stage in (derive_spec.STAGE, execute_be.STAGE):
        stage.engine(stage, ctx)
        assert stage.gate(ctx) == []
    return {r["extid"]: r for r in json.loads(ctx.path("qa/results.json").read_text())["results"]}


def _files(folder):
    return "".join(p.read_text(errors="replace") for p in folder.rglob("*") if p.is_file())


def test_a_run_logs_in_fills_the_ids_and_leaves_no_secret_in_its_folder(run, site):
    ctx = run()
    rows = _go(ctx)
    assert {k: v["status"] for k, v in rows.items()} == dict.fromkeys(rows, "PASS") and len(rows) == 5
    assert logins(site) == 3  # one per account, although two stages needed them
    assert not re.search(f"{OTP}|{'|'.join(PEOPLE)}|authToken", _files(ctx.run_dir))
    used = json.loads((accounts.root() / ".state" / "mars.used.json").read_text())
    assert [(u["account"], u["case"]) for u in used.values()] == [("new_user", "TC-A-03")]


def test_a_user_that_is_not_ready_blocks_only_its_own_cases(run):
    rows = _go(run({**ACCOUNTS, "family": {"phone": "", "personas": {"F": ["P18"]}}}))
    assert rows["TC-A-04"]["status"] == "BLOCKED" and rows["TC-A-01"]["status"] == "PASS"
    assert "account family) is not ready — not filled in: no number is typed" in rows["TC-A-04"]["detail"]


def test_a_failed_cleanup_blocks_every_persona_on_that_account(run, site):
    late = _case("TC-A-09", "P38", '1. Send PUT /p with body {"name": "x"}\n2. Assert status == 500\n'
                                   '3. Assert body.patient.id == "pt-new"')
    site.put_status = 500
    rows = _go(run(cases=[CASES[1], late, CASES[3]]))
    assert rows["TC-A-09"]["status"] == "BLOCKED" and "it runs on that account" in rows["TC-A-09"]["detail"]
    assert rows["TC-A-04"]["status"] == "PASS"


def test_a_value_with_no_entry_stops_the_run_before_any_request(run, site):
    ctx = run(cases=[_case("TC-A-01", "P2", READ.replace("P2.patient_id", "P2.user_id"))])
    with pytest.raises(EngineFailure, match=r"user_id \(test user P2\)"):
        _go(ctx)
    assert site.seen == []


def test_offline_or_switched_off_nobody_is_logged_in(run, site):
    from harness.contracts import EngineFailure as Stop

    derive_spec.STAGE.engine(derive_spec.STAGE, run(**{"testing.offline": True}))
    ctx = run(**{"testing.accounts": "off"})
    write_json(ctx.path("qa/spec.json"), [{"extid": "TC-A-05", "path": "/x", "expect_status": 200}])
    with pytest.raises(Stop, match="needs a captured curl"):
        execute_be.STAGE.engine(execute_be.STAGE, ctx)
    assert site.seen == []


# ---- the check command -----------------------------------------------------------------------------------------
def _check(run_dir, capsys, monkeypatch, *args):
    from workflows.testing import preflight

    values = {"testing.qsphere_service": "Home Page"}
    monkeypatch.setattr(preflight, "load_config", lambda: None)
    monkeypatch.setattr(preflight, "resolved_flags", lambda cfg=None: values)
    code = prepare_users.main(["check", "--env", "mars", "--run-dir", str(run_dir), *args])
    out = capsys.readouterr().out
    assert not re.search(f"{OTP}|{'|'.join(PEOPLE)}|Asha|Meena|pt-", out)
    return code, out


def test_check_says_who_is_ready_and_logs_nobody_in_unless_asked(run, site, capsys, monkeypatch):
    ctx = run({**ACCOUNTS, "family": {"phone": NORMAL[:-1], "personas": {"F": ["P18"]}}})
    write_json(ctx.path("qa/sources.json"), {"feature": "F"})
    code, out = _check(ctx.run_dir, capsys, monkeypatch)
    assert code == 1 and site.seen == [] and "does not have 10 digits" in out and "4 of 5 cases" in out
    code, out = _check(ctx.run_dir, capsys, monkeypatch, "--account", "normal_user", "--login")
    assert code == 0 and "ready" in out and logins(site) == 1 and "2 of 2 cases have a ready user" in out


def test_check_tells_a_wrong_state_from_a_failed_login(run, site, capsys, monkeypatch):
    ctx = run({**ACCOUNTS, "normal_user": {"phone": FAMILY, "personas": {"F": ["P2"]}},
               "family": {"phone": "9000000009", "personas": {"F": ["P18"]}}})
    write_json(ctx.path("qa/sources.json"), {"feature": "F"})
    code, out = _check(ctx.run_dir, capsys, monkeypatch, "--login", "--json")
    status = {u["persona"]: u["status"] for u in json.loads(out)["users"]}
    assert code == 1 and status == {"P1": "ready", "P2": "wrong state", "P18": "login failed", "P19": "ready"}


def test_the_login_module_keeps_secrets_out_of_its_errors(site):
    origin = f"http://127.0.0.1:{site.server_port}"
    with pytest.raises(user_login.LoginError) as exc:
        user_login.log_in(origin, NORMAL, "999999", timeout=5)
    assert "999999" not in str(exc.value) and NORMAL not in str(exc.value)


def test_execute_backend_needs_no_curl_when_the_environment_has_an_accounts_file(tmp_path, write_book):
    from workflows.testing import execute

    write_json(tmp_path / "qa/sources.json", {"feature": "F", "sources": []})
    with pytest.raises(SystemExit, match="test-users/mars.json"):
        execute.command("backend", tmp_path, env="mars", build="b1")
    write_book()
    assert "--curl" not in execute.command("backend", tmp_path, env="mars", build="b1")
    with pytest.raises(SystemExit, match="--curl or --personas"):
        execute.command("backend", tmp_path, env="mars", build="b1", sets=["testing.accounts=off"])


@pytest.fixture
def suite(tmp_path):
    run = tmp_path / "run"
    rows = [{"id": f"TC-{n}", "execution": "http", "persona": p, "steps": ""}
            for n, p in enumerate(["P2", "P2", "P38", "P1", "P19", "P20", "P18"])]
    write_json(run / "qa/cases.json", [*rows, {"id": "TC-W", "execution": "ui", "persona": "P77"}])
    write_json(run / "qa/personas.json", USERS)
    write_json(run / "qa/sources.json", {"feature": "NEW", "sources": []})
    return run


def _init(suite, capsys, monkeypatch, *args):
    from workflows.testing import preflight

    monkeypatch.setattr(preflight, "load_config", lambda: {})
    monkeypatch.setattr(preflight, "resolved_flags", lambda cfg=None: {"testing.production_base_url": "https://www.1mg.com"})
    code = prepare_users.main(["init", "--env", "mars", "--run-dir", str(suite), "--json", *args])
    return code, json.loads(capsys.readouterr().out)


def test_init_makes_a_private_file_for_a_person_to_fill(suite, capsys, monkeypatch):
    path = accounts.root() / "mars.json"
    group = ("--group", "normal_user=P2,P38", "--group", "new_user=P19,P20")
    code, out = _init(suite, capsys, monkeypatch, *group)
    assert code == 2 and "--origin" in out["error"]
    code, out = _init(suite, capsys, monkeypatch, *group, "--origin", "https://www.1mg.com")
    assert code == 2 and "live site" in out["error"]
    code, out = _init(suite, capsys, monkeypatch, *group, "--origin", "https://mars.1mg.com")
    assert code == 0 and not path.exists() and out["would_add"]["normal_user"] == ["P2", "P38"]
    assert {u["persona"] for u in out["unserved"]} == {"P1", "P2", "P18", "P19", "P20", "P38"}
    code, out = _init(suite, capsys, monkeypatch, *group, "--origin", "https://mars.1mg.com", "--write")
    rows = json.loads(path.read_text())["accounts"]
    assert out["written"] and path.stat().st_mode & 0o777 == 0o600
    assert rows["normal_user"]["phone"] == "" and rows["new_user"]["phones"] == ["", ""]
    assert rows["guest_p1"]["login"] == "none" and rows["family_p18"]["personas"] == {"NEW": ["P18"]}
    code, out = _init(suite, capsys, monkeypatch, "--write")
    assert code == 0 and out["added"] == {} and not out["written"]


def test_init_adds_a_suite_and_changes_nothing_that_was_typed(suite, write_book, capsys, monkeypatch):
    rows = {**ACCOUNTS, "normal_user": {**ACCOUNTS["normal_user"], "_who": f"ordinary, {NORMAL}"}}
    path = write_book(rows)
    before = json.loads(path.read_text())
    code, out = _init(suite, capsys, monkeypatch, "--group", "normal_user=P2,P38", "--write")
    assert code == 0 and not any(x in json.dumps(out) for x in (OTP, *PEOPLE))
    after = json.loads(path.read_text())
    assert after["accounts"]["normal_user"]["personas"] == {"F": ["P2", "P38"], "NEW": ["P2", "P38"]}
    for name in before["accounts"]:
        after["accounts"][name]["personas"].pop("NEW", None)
    assert {**after, "accounts": {n: after["accounts"][n] for n in before["accounts"]}} == before


@pytest.mark.parametrize("group, said", [
    ("mixed=P2,P19", "cannot share"), ("mixed=P2,P1", "cannot share"), ("new_user=P2", "another kind"),
    ("x=P99", "P99 has an account already, or"), ("P2,P9", "account_name=P2,P9")])
def test_init_refuses_a_grouping_that_cannot_work(suite, write_book, capsys, monkeypatch, group, said):
    path = write_book()
    before = path.read_text()
    code, out = _init(suite, capsys, monkeypatch, "--group", group, "--write")
    assert code == 2 and said in out["error"] and path.read_text() == before
