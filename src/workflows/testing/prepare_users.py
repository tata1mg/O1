"""Prepare the test users of a run: from an account's number to a persona's curl and ids. No model is involved.

    needs(...)    which personas the selected cases run as, and which of their values the steps and checks really use
    prepare(...)  persona -> account -> a login (a saved one while it works, else one new login) -> its values

A user that is not ready blocks only its own cases, with the reason. What the team filled in by hand (`--personas`)
always wins. The one thing that stops the run is a value nobody has said where to find: guessing it would make a case
prove the wrong thing.

    python -m workflows.testing.prepare_users check --env mars --run-dir R [--cases …] [--account A] [--login] [--json]

    python -m workflows.testing.prepare_users init --env mars --run-dir R [--group user=P2,P9 …] [--write] [--json]

`init` lists the suite's test users that no account serves yet; with `--write` it adds an empty account for them to the
environment's file (made when there is none) for a person to fill. What is already in the file is never changed.

`check` reads the file and says what is still to be typed, without any request. With `--login` it logs the users in,
reads their values, runs each persona's check, and says per user: ready, login failed, missing value or wrong state. It
never prints a number, an OTP or a value.
"""

from __future__ import annotations

import html
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

if __package__ in (None, ""):  # run as a script: make `workflows.testing` importable from src/
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.cli_errors import FriendlyParser
from workflows.testing import accounts, be_execute, header_map, personas, route_map, user_login, user_values
from workflows.testing.accounts import Account, Book

READY, TO_TYPE, LOGIN_FAILED, NOT_CHECKED = "ready", "not filled in", "login failed", "not checked"
MISSING, STATE, SHAPE = user_values.MISSING, user_values.STATE, user_values.SHAPE
NO_ACCOUNT, NOT_TRIED, NO_LOGIN = "no account", "filled in, not tried", "no login needed"
#: A number typed into a note by mistake.
RE_NUMBER = re.compile(r"\d[\d\s-]{6,}\d")
_ENV_FLAGS = ("testing.environments", "testing.base_url_template")
HOW = ("Type numbers between the quotes of `phone` / `phones`, and the environment's OTP in `otp`. Leave the rest. "
       "Accounts left empty only block their own cases. Use only numbers that have been signed in with before, each in "
       "one account. This file stays on this machine: never commit, mail or paste it.")
FINE = (READY, NOT_TRIED, NO_LOGIN)
#: The page that shows who is signed in, and where. An accounts file can name another one under `login`.
WHO = {"get": "/v5/profile", "phone": ["data.widgets[type=user_details].data.phone_number",
                                       "widgets[type=user_details].data.phone_number"]}


class UnknownValue(ValueError):
    """A value the cases need that no reviewed list says where to find."""


@dataclass
class Prepared:
    users: dict[str, dict]
    #: persona -> {"account", "slot", "status", "why"}; it holds no number and no value, so a run folder can keep it
    rows: dict[str, dict] = field(default_factory=dict)
    #: why nobody else should be logged in any more (too many OTPs, the environment is down), or ""
    stopped: str = ""

    def problems(self) -> dict[str, str]:
        return {pid: r["why"] for pid, r in self.rows.items() if r["status"] != READY}


def needs(cases: list[tuple[str, str]], users: dict[str, dict]) -> dict[str, set[str]]:
    """[(persona, case text)] -> {persona: the values its cases and its check use that are not filled in yet}."""
    out: dict[str, set[str]] = {}
    texts = [t for _, t in cases]
    for pid in {p for p, _ in cases if p}:
        out[pid] = set()
        texts.append(str(users.get(pid, {}).get("check") or ""))
    for text in texts:
        for pid, name in personas.RE_REF.findall(html.unescape(text or "")):
            if pid.startswith("P") and (users.get(pid, {}).get("ids") or {}).get(name) in (None, ""):
                out.setdefault(pid, set()).add(name)
    return out


def _order(pid: str) -> tuple[int, str]:
    return int(re.sub(r"\D", "", pid) or 0), pid


def _slot(book: Book, account: Account, taken: set[str], wanted: int | None) -> tuple[int, str]:
    """The number a persona runs on -> (its place in the file, "") or (-1, why there is none)."""
    if not account.pool:
        return (0, "") if account.phones[0] or account.curl else (-1, "no number is typed for it")
    if wanted is not None and 0 <= wanted < len(account.phones):
        return (-1, "its single-use number was used by an earlier run — start the run again from derive_spec") \
            if accounts.is_used(book, account.phones[wanted]) else (wanted, "")
    typed = [i for i, p in enumerate(account.phones) if p]
    if not typed:
        return -1, "no number is typed for it"
    free = [i for i in typed if account.phones[i] not in taken and not accounts.is_used(book, account.phones[i])]
    return (free[0], "") if free else (-1, f"all {len(typed)} of its single-use numbers are used — type a new one")


class _Session:
    """One number's login and what was read with it."""

    def __init__(self, book: Book, routes: dict, timeout: int, curl_path: str) -> None:
        self.book, self.routes, self.timeout, self.curl_path = book, routes, timeout, curl_path
        self.curl, self.env, self.answers, self.stop = "", {}, {}, ""

    def use(self, path: str | Path) -> None:
        self.curl, self.env, self.answers = str(path), be_execute.parse_curl(Path(path).read_text()), {}

    def get(self, path: str) -> tuple[object, str]:
        """A GET as this user -> (the JSON, "") or (None, why). Each route is asked once."""
        if path not in self.answers:
            entry = {"extid": "", "path": path, "method": "GET"}
            route_map.apply_route_map([entry], mapping=self.routes)
            r = be_execute._send(entry, self.env, self.timeout, self.curl_path)
            code = str(r.get("code") or "0")
            why = r.get("error") or ("no response" if code == "0" else "" if code.startswith("2") else f"HTTP {code}")
            if not why and r["payload"] is None:
                mapped = path.partition("?")[0] in self.routes
                why = "a page, not JSON" + ("" if mapped else f" — is {path} in the route map?")
            self.answers[path] = (r.get("payload"), why)
        return self.answers[path]

    def whose(self, phone: str) -> tuple[str, str]:
        """Whether this login is alive and the right one -> ("", "") / (LOGIN_FAILED | NOT_CHECKED, why)."""
        asked = {**WHO, **self.book.login.get("who", {})}
        body, why = self.get(asked["get"])
        if why in ("HTTP 401", "HTTP 403"):
            return LOGIN_FAILED, f"the login was refused ({why})"
        if why:
            return NOT_CHECKED, f"{asked['get']} answered {why}, so nobody can say who is signed in"
        shown = [v for p in user_values.as_list(asked["phone"])
                 if not be_execute.is_missing(v := be_execute.dig(body, p))]
        text = str(shown[0] or "") if shown else ""
        if not text:
            return LOGIN_FAILED, f"{asked['get']} shows nobody signed in"
        tail = re.sub(r"\D", "", text)[-10:] if not re.search(r"[*xX•]", text) else ""
        if phone and len(tail) == 10 and tail != phone:
            return LOGIN_FAILED, "somebody else is signed in"
        return "", ""


def _sign_in(s: _Session, account: Account, phone: str) -> tuple[str, str, bool]:
    """A working login for one number -> (status, why, whether to stop logging anybody in)."""
    if account.curl:
        path = Path(account.curl).expanduser()
        if not path.is_file():
            return LOGIN_FAILED, "its `curl` file does not exist", False
        s.use(path)
        if s.env.get("origin") != s.book.origin:
            return LOGIN_FAILED, "its `curl` was captured on another environment", False
        status, why = s.whose(phone)
        return status or READY, why and f"{why} — capture its `curl` again", False
    path = accounts.session_file(s.book, account, phone)
    if path.is_file():
        s.use(path)
        status, why = s.whose(phone)
        if status != LOGIN_FAILED:
            return status or READY, why, False
    try:
        text = user_login.log_in(s.book.origin, phone, s.book.otp, s.book.login, s.timeout)
    except user_login.LoginError as exc:
        return LOGIN_FAILED, str(exc), exc.stop
    s.use(accounts.save_session(path, text))
    status, why = s.whose(phone)
    return status or READY, why and f"the login went through, but {why}", False


def unknown_values(wanted: dict[str, set[str]], sources: dict, service: str, folder: Path) -> None:
    """UnknownValue naming every value and persona that has no entry, before anybody is logged in."""
    lost = [f"{name} (test user {pid})" for pid in sorted(wanted, key=_order) for name in sorted(wanted[pid])
            if name not in sources]
    if lost:
        raise UnknownValue(
            f"nobody has said where these values come from: {', '.join(lost)}. Add each to "
            f"{Path(folder) / 'values' / (user_values.slug(service) or '<service>')}.json as "
            f'{{"<value>": {{"get": "<GET route>", "list": "<path>", "where": {{…}}, "pick": "<field>"}}}}, '
            f"or fill it in the personas file")


def prepare(book: Book, feature: str, wanted: dict[str, set[str]], users: dict[str, dict], sources: dict, routes: dict,
            timeout: int = be_execute.DEFAULT_TIMEOUT_S, curl_path: str = be_execute.DEFAULT_CURL,
            before: dict[str, dict] | None = None, stopped: str = "") -> Prepared:
    """Log in whoever is needed and fill in what is missing. `before`: the rows of the stage that ran first, so that
    this one uses the same single-use numbers and does not try a failed login again."""
    out = Prepared({k: {**v, "ids": dict(v.get("ids") or {})} for k, v in users.items()})
    taken = {book.accounts[r["account"]].phones[r["slot"]] for r in (before or {}).values()
             if r.get("account") in book.accounts and 0 <= r.get("slot", -1) < len(book.accounts[r["account"]].phones)}
    sessions: dict[tuple[str, int], tuple[_Session, str, str]] = {}
    for pid in sorted(wanted, key=_order):
        user = out.users.setdefault(pid, {"ids": {}})
        row = out.rows[pid] = {"account": "", "slot": -1, "status": READY, "why": ""}

        def fail(status: str, why: str, row: dict = row, pid: str = pid) -> None:
            who = f"test user {pid}" + (f" (account {row['account']})" if row["account"] else "")
            row.update(status=status, why=f"{who} is not ready — {status}: {why}")

        s = _Session(book, routes, timeout, curl_path)
        if user.get("curl"):  # captured by hand: it wins, and only its missing ids are read
            if not wanted[pid]:
                continue
            if not Path(str(user["curl"])).expanduser().is_file():
                fail(LOGIN_FAILED, "its curl file does not exist")
                continue
            s.use(Path(str(user["curl"])).expanduser())
        else:
            account, why = accounts.account_of(book, feature, pid, user)
            if account is None:
                fail(NO_ACCOUNT, why)
                continue
            row["account"] = account.name
            old = (before or {}).get(pid) or {}
            if old.get("status") == LOGIN_FAILED:
                row.update(old)
                continue
            if bool(user.get("single_use")) != account.pool and not account.guest:
                fail(NO_ACCOUNT, "it is used up by its case, so its account needs a `phones` list of single-use numbers"
                     if user.get("single_use") else "its account is a list of single-use numbers, for users a case "
                                                    "changes for good")
                continue
            slot, why = (0, "") if account.guest else _slot(book, account, taken, old.get("slot") if
                                                            old.get("account") == account.name else None)
            if slot < 0:
                fail(TO_TYPE, why)
                continue
            row["slot"] = slot
            phone = "" if account.guest else account.phones[slot]
            if account.pool:
                taken.add(phone)
            if (account.name, slot) not in sessions:
                sessions[account.name, slot] = (s, *_open(s, account, phone, stopped))
                stopped = stopped or s.stop
            s, status, why = sessions[account.name, slot]
            if status != READY:
                fail(status, why)
                continue
            user["curl"] = s.curl
        for name in sorted(wanted[pid]):
            entry = sources[name]
            body, why = s.get(entry["get"])
            if why:
                fail(NOT_CHECKED, f"{name} could not be read, {entry['get']} answered {why}")
                break
            value, status, why = user_values.pick(entry, body)
            if status:
                fail(status, f"{name}: {why}")
                break
            user["ids"][name] = value
    out.stopped = stopped
    return out


def _open(s: _Session, account: Account, phone: str, stopped: str) -> tuple[str, str]:
    s.stop = ""
    if account.guest:
        try:
            s.use(accounts.save_session(accounts.session_file(s.book, account, ""),
                                        user_login.guest(s.book.origin, s.book.login, s.timeout)))
        except user_login.LoginError as exc:
            s.stop = str(exc) if exc.stop else ""
            return LOGIN_FAILED, str(exc)
        return READY, ""
    if len(phone) != 10 and not account.curl:
        return TO_TYPE, "its number does not have 10 digits"
    if not account.curl and not s.book.otp:
        return TO_TYPE, "the OTP at the top of the accounts file is empty"
    if stopped and not account.curl:
        return LOGIN_FAILED, f"not tried, because an earlier login ended with: {stopped}"
    status, why, stop = _sign_in(s, account, phone)
    s.stop = why if stop else ""
    return status, why


# ---- what the stages share ------------------------------------------------------------------------------------
def service_of(flag, run_dir: Path) -> str:
    """The service whose value list applies: the one the run's cases were uploaded to, else the configured one."""
    try:
        stored = json.loads((Path(run_dir) / "qa" / "store.json").read_text())
    except (OSError, ValueError):
        stored = {}
    return str((stored.get("service") if isinstance(stored, dict) else "") or flag("testing.qsphere_service", "") or "")


def book_for(flag, env: str) -> Book | None:
    path = accounts.file_for(env, flag("testing.accounts", "auto"))
    if path is None:
        return None
    from urllib.parse import urlsplit

    live = urlsplit(str(flag("testing.production_base_url", "") or "")).hostname or ""
    return accounts.load(path, env, live)


def for_run(ctx, cases: list[tuple[str, str]], users: dict[str, dict], before: dict | None = None,
            ) -> tuple[Prepared, Book | None]:
    """`prepare` for a stage: the environment's accounts file, its route map and the service's value list. With no
    accounts file, or offline, the users come back as they are."""
    from harness.contracts import EngineFailure

    env = str(ctx.inputs.get("env") or ctx.flag("testing.env", "") or "")
    try:
        book = book_for(ctx.flag, env)
        if book is None or ctx.flag("testing.offline", False):
            return Prepared(users), book
        wanted = needs(cases, users)
        service = service_of(ctx.flag, ctx.run_dir)
        sources = user_values.load(service, book.path.parent)
        unknown_values(wanted, sources, service, book.path.parent)
        routes = route_map.load_map(ctx.inputs.get("route_map") or ctx.flag("testing.route_map", "") or book.route_map)
        feature = str(ctx.inputs.get("feature") or ctx.flag("testing.feature", "") or "")
        return prepare(book, feature, wanted, users, sources, routes,
                       timeout=int(ctx.flag("testing.timeout_s", be_execute.DEFAULT_TIMEOUT_S)),
                       curl_path=str(ctx.flag("testing.curl_path", be_execute.DEFAULT_CURL)), before=before), book
    except (ValueError, FileNotFoundError) as exc:
        raise EngineFailure(f"the test users cannot be prepared: {exc}") from exc


def record(ctx, stage_name: str, done: Prepared) -> None:
    from rfc_agent import decisions

    for pid, row in done.rows.items():
        ready = row["status"] == READY
        decisions.record(ctx, stage_name, "test_user_prepared" if ready else "test_user_not_ready",
                         why=f"test user {pid} runs as account {row['account'] or 'of its own curl'}" if ready
                         else row["why"], persona=pid, account=row["account"], status=row["status"])


def anonymous(book: Book, timeout: int, offline: bool = False) -> dict:
    """The envelope of a case that names no test user: a visitor's session, or bare headers when there is none."""
    if not offline:
        try:
            return be_execute.parse_curl(user_login.guest(book.origin, book.login, timeout))
        except user_login.LoginError:
            pass
    return {"url": book.origin + "/", "method": "GET", "headers": dict(user_login.HEADERS), "cookie": None,
            "body": None, "origin": book.origin}


# ---- the check command ----------------------------------------------------------------------------------------
def check(run_dir: Path, env: str, flag, cases: set[str], only: str = "", login: bool = False) -> dict:
    """What `check` prints: per account, the personas it serves here, how many cases, and how it stands."""
    from workflows.testing.stages import read_json

    suite = [c for c in read_json(run_dir / "qa" / "cases.json", []) or [] if c.get("execution") == "http"]
    suite = [c for c in suite if not cases or c.get("id") in cases]
    feature = str((read_json(run_dir / "qa" / "sources.json", {}) or {}).get("feature") or "")
    if not suite:
        raise ValueError(f"{run_dir} has no backend case to check users for")
    book = book_for(flag, env)
    if book is None:
        raise ValueError(f"there is no accounts file for {env}: {accounts.root() / (env + '.json')}")
    if only and only not in book.accounts:
        raise ValueError(f"no account {only!r} in {book.path} — it has {', '.join(book.accounts)}")
    users = personas.load(run_dir / "qa" / "personas.json")
    wanted = needs([(str(c.get("persona") or ""), str(c.get("steps") or "")) for c in suite], users)
    if only:
        wanted = {p: v for p, v in wanted.items()
                  if (a := accounts.account_of(book, feature, p, users.get(p, {}))[0]) and a.name == only}
    service = service_of(flag, run_dir)
    sources = user_values.load(service, book.path.parent)
    unknown_values(wanted, sources, service, book.path.parent)
    routes, headers = route_map.load_map(book.route_map), header_map.load_map(book.header_map)
    if login:
        done = prepare(book, feature, wanted, users, sources, routes)
        _states(done, book, routes, headers)
    else:
        done = _typed(book, feature, wanted, users)
    count = {p: sum(c.get("persona") == p for c in suite) for p in wanted}
    return {"file": str(book.path), "env": env, "feature": feature, "logged_in": login, "users": [
        {"persona": p, "cases": count[p], "account": r["account"], "status": r["status"],
         "why": r["why"].partition(f"{r['status']}: ")[2]} for p, r in done.rows.items()]}


def _user_cases(run_dir: Path, users: dict[str, dict]) -> tuple[list[dict], str]:
    """The backend and web cases that run as an account. A web case that tests the login itself never does."""
    from workflows.testing.stages import read_json
    from workflows.testing.web_users import own_login

    def web(c: dict) -> bool:
        text = f"{c.get('precondition') or ''}\n{c.get('steps') or ''}"
        return c.get("execution") == "ui" and c.get("surface") == "web" and \
            not own_login(text, users.get(str(c.get("persona") or ""), {}))

    rows = [c for c in read_json(run_dir / "qa" / "cases.json", []) or [] if c.get("execution") == "http" or web(c)]
    return rows, str((read_json(run_dir / "qa" / "sources.json", {}) or {}).get("feature") or "")


def is_guest(user: dict) -> bool:
    return any(re.search(r"\bnot logged in\b|\blogged out\b", str(s), re.I) for s in user.get("states") or [])


def _groups(texts: list[str], unserved: dict[str, dict]) -> dict[str, list[str]]:
    """`name=P2,P9` … -> {account: personas}; a persona left out gets an account of its own."""
    out: dict[str, list[str]] = {}
    for text in texts:
        name, _, pids = text.partition("=")
        name, listed = name.strip(), [p.strip() for p in pids.split(",") if p.strip()]
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or not listed:
            raise ValueError(f"--group {text!r}: write it as account_name=P2,P9")
        if wrong := [p for p in listed if p not in unserved]:
            raise ValueError(f"--group {name}: {', '.join(wrong)} has an account already, or no backend or web case "
                             "needs it")
        out.setdefault(name, []).extend(listed)
    seen = [p for pids in out.values() for p in pids]
    if twice := sorted({p for p in seen if seen.count(p) > 1}):
        raise ValueError(f"--group: {', '.join(twice)} is listed twice")
    for pid in (p for p in unserved if p not in seen):
        words = re.findall(r"[a-z0-9]+", str(unserved[pid].get("label") or "").lower())[:3]
        out["_".join([*words, pid.lower()]) if words and words[0][0].isalpha() else pid.lower()] = [pid]
    return out


def init(run_dir: Path, env: str, flag, groups: list[str], origin: str = "", write: bool = False) -> dict:
    """Give every test user of the suite's backend and web cases an account to fill in. Holds and returns no number."""
    from workflows.testing.preflight import environments

    if not re.fullmatch(r"[\w-]+", env):
        raise ValueError(f"{env!r} is not an environment's name")
    users = personas.load(run_dir / "qa" / "personas.json")
    cases, feature = _user_cases(run_dir, users)
    if not cases or not feature:
        raise ValueError(f"{run_dir} has no backend or web case to add test users for")
    setting = str(flag("testing.accounts", "auto") or "auto")
    path = accounts.root() / f"{env}.json" if setting in ("auto", "off") else Path(setting).expanduser()
    live = str(flag("testing.production_base_url", "") or "")
    if path.is_file():
        book = accounts.load(path, env, urlsplit(live).hostname or "")
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        known = {e["env"]: e["base_url"] for e in environments({k: flag(k, "") for k in _ENV_FLAGS})}
        origin = accounts.checked_origin(origin or known.get(env, ""), urlsplit(live).hostname or "")
        book, data = None, {"_how": HOW, "kind": "prestag", "origin": origin, "otp": "", "accounts": {}}
    count = {p: sum(c.get("persona") == p for c in cases) for p in {str(c.get("persona") or "") for c in cases} - {""}}
    unserved = {}
    for pid in sorted(count, key=_order):
        if book is not None:
            account, why = accounts.account_of(book, feature, pid, users.get(pid, {}))
            if account is None and "both list it" in why:
                raise ValueError(f"test user {pid}: {why}")
            if account is not None:
                continue
        unserved[pid] = users.get(pid, {})
    rows, added = data["accounts"], {}
    for name, pids in _groups(groups, unserved).items():
        kinds = {"none" if is_guest(unserved[p]) else "phones" if unserved[p].get("single_use") else "phone"
                 for p in pids}
        if len(kinds) > 1:
            raise ValueError(f"account {name}: {', '.join(pids)} cannot share it — a guest, a user its case uses up "
                             f"and an ordinary user are different accounts")
        kind = kinds.pop()
        old = rows.get(name)
        if old is None:
            who = "; ".join(str(unserved[p].get("label") or p) for p in pids)
            rows[name] = {"_who": who, **({"login": "none"} if kind == "none" else {kind: ""}), "personas": {}}
            if kind == "phones":
                rows[name]["phones"] = [""] * len(pids)
        else:
            had = "none" if old.get("login") == "none" else "phones" if "phones" in old else "phone"
            if had != kind:
                raise ValueError(f"account {name} is of another kind than {', '.join(pids)} needs (`{had}`, `{kind}`)")
        served = rows[name].setdefault("personas", {})
        served[feature] = [*(served.get(feature) or []), *pids]
        added[name] = pids
    if write and added:
        accounts.save(path, data)
        accounts.load(path, env, urlsplit(live).hostname or "")
    old = book.accounts if book else {}
    return {"file": str(path), "exists": path.is_file(), "written": bool(write and added), "feature": feature,
            "added" if write else "would_add": added,
            "unserved": [{"persona": p, "who": u.get("label") or "", "states": u.get("states") or [], "cases": count[p],
                          "single_use": bool(u.get("single_use")), "guest": is_guest(u)} for p, u in unserved.items()],
            "accounts": [{"account": n, "who": RE_NUMBER.sub("[masked]", str(rows[n].get("_who") or "")),
                          "kind": "guest" if a.guest else "single use" if a.pool else "ordinary"}
                         for n, a in old.items()]}


def _init_table(report: dict) -> str:
    new = report.get("added", report.get("would_add"))
    lines = [f"accounts file: {report['file']}", f"suite: {report['feature']}", ""]
    if not new:
        return "\n".join([*lines, "every test user of the backend and web cases has an account"])
    lines += [f"  {n:<32} {', '.join(p)}" for n, p in new.items()]
    return "\n".join([*lines, "", f"added {len(new)} accounts: type their numbers in the file" if report["written"]
                      else f"{len(new)} accounts to add; nothing was written (--write adds them)"])


def _typed(book: Book, feature: str, wanted: dict, users: dict) -> Prepared:
    """The file alone: what is typed and what is not."""
    out, taken = Prepared(users), set()
    for pid in sorted(wanted, key=_order):
        account, why = accounts.account_of(book, feature, pid, users.get(pid, {}))
        status = NO_ACCOUNT
        if account is not None and account.guest:
            status, why = NO_LOGIN, ""
        elif account is not None and bool(users.get(pid, {}).get("single_use")) != account.pool:
            why = "a user its case uses up needs `phones`, any other needs `phone`"
        elif account is not None:
            slot, why = _slot(book, account, taken, None)
            if slot >= 0:
                taken |= {account.phones[slot]} if account.pool else set()
                if not account.curl and len(account.phones[slot]) != 10:
                    why = "its number does not have 10 digits"
                elif not account.curl and not book.otp:
                    why = "the OTP at the top of the file is empty"
            status = TO_TYPE if why else NOT_TRIED
        out.rows[pid] = {"account": account.name if account else "", "slot": -1, "status": status,
                         "why": f"{status}: {why}" if why else ""}
    return out


def _states(done: Prepared, book: Book, routes: dict, headers: dict) -> None:
    """Hold each ready persona's own check, the same one a run makes before its cases."""
    from workflows.testing.stages.execute_be import user_problem

    for pid, row in done.rows.items():
        if row["status"] != READY:
            continue
        env = be_execute.parse_curl(Path(done.users[pid]["curl"]).expanduser().read_text())
        kind, why = user_problem(pid, done.users[pid], done.users, env, routes, headers,
                                 be_execute.DEFAULT_TIMEOUT_S, be_execute.DEFAULT_CURL)
        if why:
            status = {be_execute.OTHER_STATE: STATE, be_execute.REFUSED: LOGIN_FAILED}.get(kind, NOT_CHECKED)
            row.update(status=status, why=f"{status}: {why}")


def _table(report: dict) -> str:
    lines = [f"accounts file: {report['file']}", f"suite: {report['feature']} on {report['env']}", ""]
    for u in sorted(report["users"], key=lambda u: (u["account"], _order(u["persona"]))):
        cases = f"{u['cases']:>2} case{'s' if u['cases'] != 1 else ' '}"
        lines.append(f"  {u['account'] or '-':<28} {u['persona']:<4} {cases}  {u['status']}"
                     f"{': ' + u['why'] if u['why'] else ''}")
    have = "a ready user" if report["logged_in"] else "a user that is filled in"
    ready = sum(u["cases"] for u in report["users"] if u["status"] in FINE)
    lines += ["", f"{ready} of {sum(u['cases'] for u in report['users'])} cases have "
                  f"{have}"]
    if not report["logged_in"]:
        lines.append("nobody was logged in; add --login to try the users")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = FriendlyParser(tag="test", prog="prepare_users")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="which test users are ready, without printing a number or a value")
    c.add_argument("--env", required=True)
    c.add_argument("--run-dir", required=True)
    c.add_argument("--cases", default="", help="only the users these cases need, comma-separated")
    c.add_argument("--account", default="", help="only this account")
    c.add_argument("--login", action="store_true", help="log the users in and run their checks (real requests)")
    c.add_argument("--json", action="store_true")
    i = sub.add_parser("init", help="add an empty account for each test user the file does not know yet")
    i.add_argument("--env", required=True)
    i.add_argument("--run-dir", required=True)
    i.add_argument("--group", action="append", default=[], help="account=P2,P9: users one number can be at once")
    i.add_argument("--origin", default="", help="the environment's https address, for a new file")
    i.add_argument("--write", action="store_true", help="write the file; without it, only say what would be added")
    i.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from workflows.testing.preflight import load_config, resolved_flags

    flags = resolved_flags(load_config())
    if args.cmd == "init":
        try:
            report = init(Path(args.run_dir).expanduser(), args.env, lambda n, d=None: flags.get(n, d), args.group,
                          args.origin, args.write)
        except (ValueError, FileNotFoundError) as exc:
            print(json.dumps({"error": str(exc)}) if args.json else f"prepare_users: {exc}")
            return 2
        print(json.dumps(report, indent=2) if args.json else _init_table(report))
        return 0
    try:
        report = check(Path(args.run_dir).expanduser(), args.env, lambda n, d=None: flags.get(n, d),
                       {x.strip() for x in args.cases.split(",") if x.strip()}, args.account, args.login)
    except (ValueError, FileNotFoundError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"prepare_users: {exc}")
        return 2
    print(json.dumps(report, indent=2) if args.json else _table(report))
    return 0 if all(u["status"] in FINE for u in report["users"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
