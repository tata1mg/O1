"""Who each web case runs as: persona -> account of the environment's accounts file -> a browser session.

    assign(ctx, book, cases)   no request: the groups that share a login, the cases that cannot run and why
    prepare(ctx, book, plan)   one login per account (a saved one while it works) -> each group's session file

Shared by the scripted run (`derive_ui`, `execute_web`) and the agent-driven one (`execute_ui_agent`). An account that
is not ready blocks only its own cases. Guests run logged out. A case that names no test user runs as it did before
there was an accounts file. `--ui-login` and `--ui-auth` on the command line win over the file; `--ui-account` limits
a run to one account.

What a session needs was read from the site's source (1mg_web/mweb, 2026-12): being signed in is cookies only
(`custom_proxy/auth/auth.controller.js` sets authToken, userId and loggedIn, `server.js` the `session` one), and pages
read them on the server. Nothing of the login is in local storage. Not tried on a real environment yet.

A session file holds cookies: it is private, lives beside the saved logins (never in a run folder), and only its path is
handed on, to the browser and never to an agent.
"""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from harness.contracts import EngineFailure

from . import accounts, be_execute, be_spec, route_map
from .accounts import Account, Book
from .masking import mask_text

ACCOUNT, GUEST, AS_BEFORE = "account", "guest", "as before"
#: Cookies a browser gets for itself on its first page: Cloudflare's, and what the server set for this client's kind.
_NOT_CARRIED = re.compile(r"^(__cf|cf_|_cf)|^(x-platform|synapse-.*|hasAssetManifestHashChanged)$", re.I)
#: The ones the server keeps from page scripts (auth.controller.js, server.js).
_HTTP_ONLY = ("authToken", "session", "isLoyalUser")
#: A case that goes through the login itself. Starting it signed in would skip what it tests.
RE_OWN_LOGIN = re.compile(
    r"\bfresh login\b|\blogin overlay\b|\blogging in (?:fresh|via|through|with)\b|\blog back in\b"
    r"|\b(?:complete|trigger|finish|start)\w*\s+(?:[\w-]+\s+){0,3}(?:log[- ]?in|sign[- ]?up)\b"
    r"|\bon the CompleteProfile step\b", re.I)
RE_FIRST_LOGIN = re.compile(r"\bnot yet (?:logged in|registered|signed up)\b", re.I)
OWN_LOGIN = "it tests the login itself, so starting it signed in would change what it tests — run it by hand"
_NOT_TEXT = ("evidence", "folder", "confirm_folder", "extid", "_trace")


@dataclass
class Group:
    """Cases that share one login."""

    name: str
    kind: str
    extids: list[str] = field(default_factory=list)
    persona: str = ""
    account: Account | None = field(default=None, repr=False)
    state: str = ""
    phone: str = field(default="", repr=False)
    #: the session's own cookie values, to take out of whatever a run writes
    secrets: list[str] = field(default_factory=list, repr=False)

    @property
    def single_use(self) -> bool:
        return bool(self.account and self.account.pool)

    @property
    def login(self) -> str:
        return f"account {self.name}" if self.kind == ACCOUNT else "none (guest)"


@dataclass
class Plan:
    groups: list[Group] = field(default_factory=list)
    #: selected cases that cannot run -> why
    blocked: dict[str, str] = field(default_factory=dict)
    #: cases `--ui-account` leaves for another account's run -> whose they are
    left_out: dict[str, str] = field(default_factory=dict)

    def group_of(self, extid: str) -> Group | None:
        return next((g for g in self.groups if extid in g.extids), None)


def name_of(ctx) -> str:
    return str(ctx.flag("testing.ui_account", "") or "").strip()


def _env(ctx) -> str:
    return str(ctx.inputs.get("env") or ctx.flag("testing.env", "") or "")


def active(ctx) -> Book | None:
    """The accounts file this web run takes its users from, or None when it logs in as it did before."""
    from .prepare_users import book_for

    name = name_of(ctx)
    if not name and (ctx.inputs.get("ui_login") or ctx.inputs.get("ui_auth")):
        return None  # said on the command line for this run; one kept in config does not win over the file
    env = _env(ctx)
    try:
        book = book_for(ctx.flag, env)
    except ValueError as exc:
        raise EngineFailure(f"the web run's test users: {exc}") from None
    if book is None:
        if name:
            raise EngineFailure(f"--ui-account {name}: there is no accounts file for {env or 'this environment'} "
                                f"(~/.config/test-users/{env or '<env>'}.json)")
        return None
    if name and name not in book.accounts:
        raise EngineFailure(f"--ui-account {name}: {book.path} has {', '.join(book.accounts)}")
    return book


def check_origin(book: Book, base_url: str) -> None:
    """A login of one site is never carried to another."""
    at = urlsplit(base_url)
    if f"{at.scheme}://{at.netloc}" != book.origin:
        raise EngineFailure(f"the accounts file is for {book.origin}, but the browser would open {at.scheme}://"
                            f"{at.netloc} — correct --base-url, or pass --set testing.accounts=off")


def own_login(text: str, user: dict) -> bool:
    return bool(any(RE_FIRST_LOGIN.search(str(s)) for s in user.get("states") or []) or RE_OWN_LOGIN.search(text or ""))


def _untyped(book: Book, account: Account) -> str:
    """What a person still has to type, or ""."""
    if account.curl:
        return ""
    typed = [p for p in account.phones if p]
    if not typed:
        return "no number is typed for it"
    if account.pool and all(accounts.is_used(book, p) for p in typed):
        return f"all {len(typed)} of its single-use numbers are used — type a new one"
    return "" if book.otp else "the OTP at the top of the accounts file is empty"


def assign(ctx, book: Book, cases: list) -> Plan:
    """The cases (`extid`, `tags`, `text`) by the login they need. Nothing is requested."""
    from .prepare_users import is_guest
    from .stages import read_json

    feature = str(ctx.inputs.get("feature") or ctx.flag("testing.feature", "") or "")
    known = {c.get("id"): str(c.get("persona") or "") for c in read_json(ctx.path("qa/cases.json"), []) or []}
    users = read_json(ctx.path("qa/personas.json"), {}) or {}
    only, out, groups = name_of(ctx), Plan(), {}
    for c in cases:
        pid = be_spec.persona_of(c.tags) or known.get(c.extid, "")
        user = users.get(pid) or {}
        account, why = accounts.account_of(book, feature, pid, user) if pid else (None, "")
        guest = bool(pid) and (account.guest if account else is_guest(user))
        if only and (account.name if account else "guest" if guest else "") != only:
            whose = "names no test user" if not pid else f"runs as {pid} (" + \
                ("a guest" if guest else account.name if account else "no account serves it yet") + ")"
            out.left_out[c.extid] = f"{whose}, not {only}"
            continue
        if not pid:
            key, group = (AS_BEFORE, ""), Group("", AS_BEFORE)
        elif guest:
            key, group = (GUEST, ""), Group("guest", GUEST, persona=pid)
        else:
            who = f"test user {pid}" + (f" (account {account.name})" if account else "")
            if own_login(c.text, user):
                out.blocked[c.extid] = f"{who}: {OWN_LOGIN}"
                continue
            if account is not None and bool(user.get("single_use")) != account.pool:
                why = "a user its case uses up needs an account with `phones`, any other one with `phone`"
            elif account is not None:
                why = _untyped(book, account)
            if why:
                out.blocked[c.extid] = f"{who} is not ready — {why}"
                continue
            # a single-use number is one case's; every other account is one login for all its cases
            key = (account.name, c.extid if account.pool else "")
            group = Group(account.name, ACCOUNT, persona=pid, account=account)
        groups.setdefault(key, group).extids.append(c.extid)
    out.groups = list(groups.values())
    return out


def prepare(ctx, book: Book, plan: Plan) -> Plan:
    """Log each account in and write its session file. An account that is not ready moves its cases to `blocked`."""
    from . import prepare_users
    from .stages import read_json

    # a curl captured by hand for the backend cases is not what a browser logs in with: the account is
    users = {pid: {k: v for k, v in user.items() if k != "curl"}
             for pid, user in (read_json(ctx.path("qa/personas.json"), {}) or {}).items()}
    feature = str(ctx.inputs.get("feature") or ctx.flag("testing.feature", "") or "")
    try:
        routes = route_map.load_map(ctx.inputs.get("route_map") or ctx.flag("testing.route_map", "") or book.route_map)
    except (ValueError, OSError) as exc:
        raise EngineFailure(f"the web run's test users: {exc}") from exc
    todo, before, stopped, ready = [g for g in plan.groups if g.kind == ACCOUNT], {}, "", []
    while todo:
        # one round per single-use number a test user needs; an ordinary account has one group, so one round
        now = list({g.persona: g for g in reversed(todo)}.values())[::-1]
        todo = [g for g in todo if g not in now]
        done = prepare_users.prepare(book, feature, {g.persona: set() for g in now}, users, {}, routes,
                                     timeout=int(ctx.flag("testing.timeout_s", be_execute.DEFAULT_TIMEOUT_S)),
                                     curl_path=str(ctx.flag("testing.curl_path", be_execute.DEFAULT_CURL)),
                                     before=before, stopped=stopped)
        stopped = done.stopped
        for g in now:
            row = done.rows[g.persona]
            before[f"{g.persona}#{len(before)}"] = row
            if row["status"] != prepare_users.READY:
                plan.blocked |= dict.fromkeys(g.extids, row["why"])
                continue
            g.phone = g.account.phones[row["slot"]] if 0 <= row["slot"] < len(g.account.phones) else ""
            state = browser_state(Path(done.users[g.persona]["curl"]).expanduser().read_text(), book.origin)
            g.secrets = [c["value"] for c in state["cookies"] if c["httpOnly"] and len(c["value"]) > 5]
            path = accounts.session_file(book, g.account, g.phone).with_suffix(".state.json")
            g.state = str(accounts.save_session(path, json.dumps(state)))
            ready.append(id(g))
    plan.groups = [g for g in plan.groups if g.kind != ACCOUNT or id(g) in ready]
    return plan


def browser_state(curl: str, origin: str) -> dict:
    """A signed-in curl as a Playwright storage state."""
    at = urlsplit(origin)
    cookies = []
    for part in (be_execute.parse_curl(curl).get("cookie") or "").split("; "):
        name, eq, value = part.partition("=")
        if eq and name.strip() and not _NOT_CARRIED.search(name.strip()):
            cookies.append({"name": name.strip(), "value": value, "domain": at.hostname, "path": "/", "expires": -1,
                            "httpOnly": name.strip() in _HTTP_ONLY, "secure": at.scheme == "https", "sameSite": "Lax"})
    return {"cookies": cookies, "origins": []}


def start(ctx, book: Book, group: Group, extid: str) -> None:
    """A case is about to run: a single-use number is spent from here on, whatever the case then does."""
    if group.single_use and group.phone:
        accounts.mark_used(book, group.name, group.phone, ctx.run_dir.name, extid)


def _number(phone: str) -> re.Pattern | None:
    """The number as a page may write it: in groups, with spaces or dashes."""
    return re.compile(r"[\s-]?".join(phone)) if phone else None


def masked(value, phone: str = "", key: str = ""):
    """What an agent wrote about a page, without the number or the email the page shows."""
    if isinstance(value, dict):
        return {k: masked(v, phone, k) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(v, phone, key) for v in value]
    if not isinstance(value, str) or key in _NOT_TEXT:
        return value
    return mask_text(_number(phone).sub("[masked]", value) if phone else value)


#: Headers of a request or an answer that carry a login, as a Playwright trace writes them.
_RE_LOGIN_HEADER = re.compile(
    rb'("name":\s*"(?:cookie|set-cookie|authorization|x-authorization|auth-token)",\s*"value":\s*")(?:[^"\\]|\\.)*"',
    re.I)
_RE_COOKIES = re.compile(rb'"cookies":\s*\[(?:[^\]"]|"(?:[^"\\]|\\.)*")*\]')
_RE_COOKIE_VALUE = re.compile(rb'("value":\s*")(?:[^"\\]|\\.)*"')
_TEXT = (".json", ".jsonl", ".yml", ".yaml", ".md", ".txt", ".log")


#: Playwright's HTML report keeps its data as an archive inside the page.
_RE_INLINE_ZIP = re.compile(rb"(data:application/zip;base64,)([A-Za-z0-9+/=]+)")


def _clean_zip(data: bytes, clean) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
        for item in old.infolist():
            new.writestr(item, clean(old.read(item)))
    return out.getvalue()


def scrub(group: Group, *paths: Path) -> None:
    """Take the session and the number out of what a run left in its folder. A failed test keeps a trace (a zip) with
    every request's cookies, and page snapshots show the number: both stay on disk after the run."""
    values = {v.encode() for s in group.secrets for v in (s, unquote(s), quote(s, safe=""))}
    number = re.compile(_number(group.phone).pattern.encode()) if group.phone else None

    def clean(data: bytes) -> bytes:
        for value in sorted(values, key=len, reverse=True):
            data = data.replace(value, b"[masked]")
        data = _RE_LOGIN_HEADER.sub(rb'\1[masked]"', data)
        data = _RE_COOKIES.sub(lambda m: _RE_COOKIE_VALUE.sub(rb'\1[masked]"', m.group(0)), data)
        return number.sub(b"[masked]", data) if number else data

    def inline(m: re.Match) -> bytes:
        return m.group(1) + base64.b64encode(_clean_zip(base64.b64decode(m.group(2)), clean))

    for file in [f for p in paths for f in ([p] if p.is_file() else p.rglob("*") if p.is_dir() else ())]:
        if file.is_symlink() or not file.is_file() or file.suffix not in (".zip", ".html", *_TEXT):
            continue
        before = file.read_bytes()
        try:
            after = _clean_zip(before, clean) if file.suffix == ".zip" else \
                _RE_INLINE_ZIP.sub(inline, before) if file.suffix == ".html" else clean(before)
        except (zipfile.BadZipFile, ValueError):  # one that cannot be cleaned is not kept
            file.unlink()
            continue
        if after != before:
            file.write_bytes(after)


def record_plan(ctx, stage_name: str, plan: Plan) -> None:
    from rfc_agent import decisions

    for extid, why in {**plan.blocked, **plan.left_out}.items():
        decisions.record(ctx, stage_name, "web_case_not_run", why=why, extid=extid)
    for g in plan.groups:
        decisions.record(ctx, stage_name, "web_users_grouped", why="these cases share one login",
                         account=g.name or "as before", cases=len(g.extids))


class _Preview:
    """What `assign` reads of a run context, for a command that only lists."""

    def __init__(self, run_dir: Path, env: str, flags, feature: str, account: str) -> None:
        self.run_dir, self.inputs = Path(run_dir), {"env": env, "feature": feature}
        self._flags, self._account = flags, account

    def flag(self, name: str, default=None):
        return self._account if name == "testing.ui_account" and self._account else self._flags.get(name, default)

    def path(self, rel: str) -> Path:
        return self.run_dir / rel


def preview(run_dir: Path, env: str, flags, feature: str, cases: list, account: str = "") -> dict | None:
    """{accounts: {name: [ids]}, blocked: {id: why}, left_out} without a request; None with no accounts file."""
    ctx = _Preview(run_dir, env, flags, feature, account)
    book = active(ctx)
    if book is None:
        return None
    plan, by = assign(ctx, book, cases), {}
    for g in plan.groups:
        by.setdefault(g.name or "no test user named", []).extend(g.extids)
    return {"file": str(book.path), "accounts": by, "blocked": plan.blocked, "left_out": plan.left_out}
