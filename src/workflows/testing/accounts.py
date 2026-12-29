"""The accounts file: which real test user serves which persona, on one environment.

A suite says who it needs (`qa/personas.json`), never who that is. The numbers are typed once by a person into
`~/.config/test-users/<env>.json` (mode 600, outside every repository) and stay there: no value of this file is printed,
logged, put on a command line, or given to a model, a report or a store. Every message here names an account, never its
number.

    {"kind": "prestag", "origin": "https://mars.1mg.com", "otp": "",
     "route_map": "mars.routes.json", "header_map": "mars.headers.json",
     "accounts": {"normal_user": {"phone": "", "personas": {"<feature>": ["P2", "P9"]}},
                  "new_user": {"phones": ["", ""], "personas": {"<feature>": ["P19"]}},
                  "guest": {"login": "none", "personas": {"<feature>": ["P1"]}}}}

`personas` is per feature, because P2 of one suite is not P2 of another; a persona's own `account` field (in the
personas file) wins over it. `phones` is a pool of single-use numbers: a case that changes its user for good takes one,
and it is not handed out again. `curl` on an account is a login captured by hand, used instead of number and OTP. Keys
starting with '_' are notes. Account names follow maestro-automation's profiles where they mean the same user.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from ._io import atomic_write_text

#: Where the files live; the variable is for tests and for a machine that keeps them elsewhere.
DIR_VAR, DEFAULT_DIR = "O1_TEST_USERS_DIR", "~/.config/test-users"
#: Only environments with a fixed OTP. Production logins are a person's to make.
KINDS = ("prestag",)
_LIVE_HOSTS = ("1mg.com", "www.1mg.com", "m.1mg.com", "api.1mg.com")
_LOCAL_HOSTS = ("localhost", "127.0.0.1")


@dataclass(frozen=True)
class Account:
    name: str
    phones: tuple[str, ...] = ()
    pool: bool = False
    guest: bool = False
    curl: str = ""
    personas: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Book:
    path: Path
    env: str
    origin: str
    otp: str = field(repr=False)
    accounts: dict[str, Account] = field(repr=False)
    route_map: str = ""
    header_map: str = ""
    login: dict = field(default_factory=dict)


def root() -> Path:
    return Path(os.environ.get(DIR_VAR) or DEFAULT_DIR).expanduser()


def file_for(env: str, setting: str = "auto") -> Path | None:
    """The accounts file a run uses: `off` none, `auto` the environment's own when there is one, else a path."""
    setting = str(setting or "auto").strip()
    if setting == "off":
        return None
    if setting != "auto":
        path = Path(setting).expanduser()
        if not path.is_file():
            raise ValueError(f"testing.accounts {setting}: no such file")
        return path
    path = root() / f"{env}.json"
    return path if re.fullmatch(r"[\w-]+", env or "") and path.is_file() else None


def _digits(value) -> str:
    """The ten digits of a number typed with spaces, dashes or +91."""
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[2:] if len(digits) == 12 and digits.startswith("91") else digits


def _origin(text: str, live_host: str) -> str:
    parts = urlsplit(str(text or ""))
    host = (parts.hostname or "").lower()
    if not host or parts.scheme not in ("https", "http") or (parts.scheme == "http" and host not in _LOCAL_HOSTS):
        raise ValueError("`origin` must be the environment's https address")
    if host in _LIVE_HOSTS or (live_host and host == live_host):
        raise ValueError(f"`origin` is the live site ({host}) — test users never log in there from this file")
    return f"{parts.scheme}://{parts.netloc}"


def checked_origin(text: str, live_host: str = "") -> str:
    if not text:
        raise ValueError("the environment's address is not known — pass --origin https://…")
    return _origin(text, live_host)


def _account(name: str, row) -> Account:
    if not isinstance(row, dict):
        raise ValueError(f"account {name}: not an object")
    personas = row.get("personas") or {}
    if not isinstance(personas, dict) or not all(isinstance(v, list) for v in personas.values()):
        raise ValueError(f"account {name}: `personas` is {{\"<feature>\": [\"P2\", …]}}")
    pool = "phones" in row
    phones = row.get("phones") if pool else [row.get("phone")]
    if not isinstance(phones, list):
        raise ValueError(f"account {name}: `phones` is a list of numbers")
    if any(k.lower() in ("otp", "password", "token", "cookie") for k in row):
        raise ValueError(f"account {name}: the OTP is set once, at the top of the file; no other secret belongs here")
    return Account(name, tuple(_digits(p) for p in phones), pool, str(row.get("login") or "") == "none",
                   str(row.get("curl") or ""), personas)


def load(path: Path, env: str, live_host: str = "") -> Book:
    """The file as a `Book`. ValueError says what to correct, naming accounts and fields, never a value."""
    path = Path(path).expanduser()
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError(f"{path} can be read by other users of this machine — run: chmod 600 {path}")
    if any((up / ".git").exists() for up in path.resolve().parents):
        raise ValueError(f"{path} is inside a git repository — keep the accounts file outside every repository")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON (line {exc.lineno}): {exc.msg}") from None
    rows = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        raise ValueError(f"{path}: `accounts` is missing")
    try:
        if data.get("kind") not in KINDS:
            raise ValueError("`kind` must be \"prestag\": only an environment with a fixed OTP is logged in to")
        accounts = {n: _account(n, r) for n, r in rows.items() if not n.startswith("_")}
        origin = _origin(data.get("origin"), live_host)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None
    owner: dict[str, str] = {}
    for a in accounts.values():
        for phone in filter(None, a.phones):
            if owner.setdefault(phone, a.name) != a.name or a.phones.count(phone) > 1:
                raise ValueError(f"{path}: the same number is typed twice ({owner[phone]} and {a.name}) — one "
                                 f"number is one user, in one state")

    def beside(key: str) -> str:
        value = str(data.get(key) or "")
        return str(path.parent / Path(value).expanduser()) if value else ""

    return Book(path, env, origin, str(data.get("otp") or "").strip(), accounts, beside("route_map"),
                beside("header_map"), data.get("login") if isinstance(data.get("login"), dict) else {})


def account_of(book: Book, feature: str, pid: str, user: dict) -> tuple[Account | None, str]:
    """The account that serves a persona -> (account, "") or (None, why there is none)."""
    named = str(user.get("account") or "")
    if named:
        found = book.accounts.get(named)
        return found, "" if found else f"its account {named!r} is not in {book.path}"
    hits = [a for a in book.accounts.values() if pid in (a.personas.get(feature) or [])]
    if len(hits) == 1:
        return hits[0], ""
    if hits:
        return None, f"{' and '.join(a.name for a in hits)} both list it in {book.path} — keep it under one"
    return None, f"no account in {book.path} lists it under `personas` for {feature}"


# ---- numbers that are used up, and saved logins ---------------------------------------------------------------
def _key(book: Book, phone: str) -> str:
    return hashlib.sha256(f"{book.env}:{phone}".encode()).hexdigest()[:16]


def _private(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    old = os.umask(0o077)  # so the temporary file is private from its first byte
    try:
        return atomic_write_text(path, text)
    finally:
        os.umask(old)


def save(path: Path, data: dict) -> Path:
    """Write the accounts file itself, readable by its owner only."""
    if any((up / ".git").exists() for up in path.expanduser().resolve().parents):
        raise ValueError(f"{path} is inside a git repository — keep the accounts file outside every repository")
    return _private(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _used_file(book: Book) -> Path:
    return book.path.parent / ".state" / f"{book.env}.used.json"


def used(book: Book) -> dict:
    try:
        data = json.loads(_used_file(book).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mark_used(book: Book, account: str, phone: str, run: str, case: str) -> None:
    """A single-use number is about to be changed for good."""
    rows = {**used(book), _key(book, phone): {"account": account, "run": run, "case": case,
                                              "at": datetime.now(UTC).isoformat(timespec="seconds")}}
    _private(_used_file(book), json.dumps(rows, indent=2) + "\n")


def is_used(book: Book, phone: str) -> bool:
    return _key(book, phone) in used(book)


def session_file(book: Book, account: Account, phone: str) -> Path:
    """The saved login of one number: another number typed for the same account is another file."""
    who = _key(book, phone)[:8] if phone else "guest"
    return book.path.parent / ".sessions" / book.env / f"{re.sub(r'[^A-Za-z0-9_-]', '_', account.name)}-{who}.curl"


def save_session(path: Path, curl: str) -> Path:
    return _private(path, curl)
