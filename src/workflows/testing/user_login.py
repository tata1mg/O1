"""Log a test user in on mobile web and keep the result as a curl, the envelope every backend case already runs on.

The same requests the site's own login screen makes (1mg_web/mweb: flows/Auth/SignIn, server/middleware/
api_proxy_middleware): open the page for its CSRF token, ask for an OTP, send it back, open the page again signed in.
Python's own HTTP client is used and not curl, so the number and the OTP are never on a command line. One attempt per
number: OTPs are rate limited.

What it refuses to do: verify a number the service does not call an existing user (verifying would CREATE an account),
get around a browser check, or leave the environment it was given.
"""

from __future__ import annotations

import json
import re
import shlex
import urllib.error
import urllib.request
import uuid
from html import unescape
from http.cookiejar import CookieJar
from urllib.parse import urlsplit

from .masking import mask_text

LOGIN_DEFAULTS = {"page": "/", "create": "/pwa-api/auth/create_token", "verify": "/pwa-api/auth/verify_token"}
#: What mobile web sends with every API call (mweb src/js/lib/api.js). The user agent is a phone's, so the site answers
#: with its mobile web page, and says who is really asking.
HEADERS = {
    "user-agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 "
                  "Mobile Safari/537.36 O1-test-agent",
    "accept": "application/vnd.healthkartplus.v4+json", "hkp-platform": "Healthkartplus-0.0.1-mobileweb",
    "x-platform": "mobileweb-0.0.1", "x-1mglabs-platform": "mWeb", "x-access-key": "1mg_client_access_key",
    "locale": "en",
}
#: cookie -> the header mobile web copies it to
_FROM_COOKIE = {"NODE-VISITOR-ID": "node_visitor_id", "city": "x-city", "latitude": "x-geodata-latitude",
                "longitude": "x-geodata-longitude", "polygonIDs": "x-polygon-ids",
                "diagnoPolygonIDs": "x-diagno-polygon-ids"}
_RE_CSRF = re.compile(r"<input\b[^>]*\b(?:id|name)=[\"']_csrf[\"'][^>]*>", re.I)
_RE_VALUE = re.compile(r"\bvalue=[\"']([^\"']+)[\"']", re.I)


class LoginError(Exception):
    """Why there is no login, in words that name no number. `stop`: no other number should be tried either."""

    def __init__(self, why: str, stop: bool = False) -> None:
        super().__init__(why)
        self.stop = stop


class _Browser:
    def __init__(self, origin: str, timeout: int) -> None:
        self.origin, self.timeout, self.jar = origin, timeout, CookieJar()
        self._open = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar)).open
        self.visitor, self.csrf = str(uuid.uuid4()), ""

    def cookies(self) -> dict[str, str]:
        return {c.name: c.value or "" for c in self.jar}

    def headers(self) -> dict[str, str]:
        jar = self.cookies()
        visitor = jar.get("VISITOR-ID") or self.visitor
        out = {**HEADERS, "referer": f"{self.origin}/", "visitor-id": visitor, "x-visitor-id": visitor}
        out |= {header: jar[name] for name, header in _FROM_COOKIE.items() if jar.get(name)}
        return out | ({"x-csrf-token": self.csrf} if self.csrf else {})

    def send(self, path: str, body: dict | None = None) -> tuple[int, str, str]:
        """-> (status, text, the origin that answered)"""
        host = urlsplit(self.origin).hostname
        headers = self.headers() | ({"accept": "text/html"} if body is None else {"content-type": "application/json"})
        req = urllib.request.Request(self.origin + path, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            r = self._open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            r = exc
        except (urllib.error.URLError, OSError) as exc:
            raise LoginError(f"{host} could not be reached ({getattr(exc, 'reason', None) or type(exc).__name__})",
                             stop=True) from None
        with r:
            text = r.read().decode("utf-8", "replace")
        # `challenge-platform` alone proves nothing: Cloudflare puts that script into ordinary pages and 503s too
        # (mars, 2026-12-26).
        if r.headers.get("cf-mitigated") or (r.status in (403, 503) and "_cf_chl_opt" in text):
            raise LoginError(f"{host} asks for a browser check, which this step does not get around — capture this "
                             f"user's login by hand and set the account's `curl` to that file", stop=True)
        at = urlsplit(r.url or self.origin)
        return r.status, text, f"{at.scheme}://{at.netloc}"

    def open_page(self, path: str) -> None:
        status, text, at = self.send(path)
        host = urlsplit(self.origin).hostname
        if at != self.origin:
            raise LoginError(f"{host} sent the page to another site, so nothing was sent to it", stop=True)
        if status >= 400:
            raise LoginError(f"{host} answered HTTP {status} for its own page", stop=True)
        field = _RE_CSRF.search(text)
        value = _RE_VALUE.search(field.group(0)) if field else None
        self.csrf = unescape(value.group(1)) if value else ""

    def curl(self) -> str:
        parts = ["curl", self.origin + "/"]
        for name, value in self.headers().items():
            parts += ["-H", f"{name}: {value}"]
        jar = self.cookies()
        jar.setdefault("VISITOR-ID", self.visitor)
        return shlex.join([*parts, "-b", "; ".join(f"{k}={v}" for k, v in jar.items())]) + "\n"


def _answer(status: int, text: str, secrets: tuple[str, ...], step: str) -> dict:
    """The `data` of a login answer, or a LoginError with the service's own words, cleaned."""
    if status == 429:
        raise LoginError("too many OTPs were asked for (HTTP 429) — wait before logging in again", stop=True)
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        down = " — the environment is not answering right now, try again later" if status in (502, 503, 504) else ""
        raise LoginError(f"{step} answered HTTP {status} with no JSON{down}", stop=status >= 500)
    error = body.get("error") or body.get("errors")
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    error = error or data.get("error") or data.get("errors")
    if status >= 400 or error:
        said = error.get("message") if isinstance(error, dict) else ""
        said = mask_text(str(said or ""))
        for secret in filter(None, secrets):
            said = said.replace(secret, "[masked]")
        raise LoginError(f"{step} was refused (HTTP {status}){': ' + said[:160] if said else ''}", stop=status >= 500)
    return data


def guest(origin: str, login: dict | None = None, timeout: int = 30) -> str:
    """A visitor's session as a curl: the page opened, nobody signed in."""
    b = _Browser(origin, timeout)
    b.open_page({**LOGIN_DEFAULTS, **(login or {})}["page"])
    return b.curl()


def log_in(origin: str, phone: str, otp: str, login: dict | None = None, timeout: int = 30) -> str:
    """One login -> the signed-in session as a curl. LoginError says why there is none."""
    at = {**LOGIN_DEFAULTS, **(login or {})}
    b = _Browser(origin, timeout)
    b.open_page(at["page"])
    hidden = (phone, otp)
    sent = _answer(*b.send(at["create"], {"referral_code": None, "number": phone, "is_d2c_cart": False})[:2],
                   hidden, "asking for the OTP")
    kind = str((sent.get("user_flags") or {}).get("user_type") or "")
    if kind.lower() != "existing":
        raise LoginError(f"the number is not an existing user here (the service says {mask_text(kind) or 'nothing'!r})."
                         f" Nothing was verified, because that would create an account — sign it up by hand first")
    done = _answer(*b.send(at["verify"], {"verification_token": otp, "is_d2c_cart": False, "number": phone})[:2],
                   hidden, "sending the OTP")
    if not b.cookies().get("authToken"):
        more = done.get("user_flags") if isinstance(done.get("user_flags"), dict) else {}
        asks = "an email address" if more.get("is_email_required") else \
            "a conflict between two accounts to be settled" if more.get("conflict") else "something else"
        raise LoginError(f"the OTP was accepted but the service asks for {asks} — finish this login by hand once")
    try:
        b.open_page(at["page"])  # the token of a signed-in page
    except LoginError:
        pass  # the login itself is done and is checked before use; the visitor page's token stays
    return b.curl()
