"""Case header -> the headers the deployed edge reads.

A contract names the header the service reads (`X-CLIENT: android`). The edge in front of it may choose the client by
another one: measured on mars 2026-12-25, `/pwa-api` ignores `X-CLIENT` and goes by `x-platform`, which the captured
curl carries as `mobileweb-0.0.1`. A case written for Android got the mobile web page, and passed. Like the route map
this is per environment, explicit and reviewed, never inferred:

    {"x-client": {"android": {"x-platform": "android-99.0.0"}, "ios": {"x-platform": "ios-99.0.0"}}}

The case's own header still goes out; the mapped ones are added, and one the case states itself wins. Keys starting
with '_' are notes.
"""

from __future__ import annotations

import json
from pathlib import Path

from .suite_rules import CLIENTS

CLIENT, PLATFORM = "x-client", "x-platform"


def load_map(path: str | Path | None) -> dict[str, dict[str, dict[str, str]]]:
    """{header: {value: {header to add: value}}}, names in lower case. FileNotFoundError / ValueError when the file is
    not there or not a map."""
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"--header-map {path}: no such file")
    data = json.loads(p.read_text())
    wrong = ValueError(f"--header-map {path}: expected {{header: {{value: {{header to add: value}}}}}}")
    if not isinstance(data, dict):
        raise wrong
    out: dict[str, dict[str, dict[str, str]]] = {}
    for header, values in data.items():
        if header.startswith("_"):
            continue
        if not isinstance(values, dict) or not all(
                isinstance(add, dict) and all(isinstance(v, str) for v in add.values())
                for value, add in values.items() if not value.startswith("_")):
            raise wrong
        out[header.lower()] = {value.lower(): {k.lower(): v for k, v in add.items()}
                               for value, add in values.items() if not value.startswith("_")}
    return out


def _requests(entry: dict) -> list[dict]:
    return [r for r in (entry, entry.get("setup"), entry.get("cleanup")) if r]


def apply_header_map(spec: list[dict], mapping: dict) -> list[tuple[str, str, str]]:
    """Add the mapped headers to every request in place. -> [(extid, "x-client: android", "x-platform: …")]."""
    done: list[tuple[str, str, str]] = []
    for entry in spec if mapping else ():
        for req in _requests(entry):
            stated = {k.lower(): str(v) for k, v in (req.get("headers") or {}).items()}
            for header, value in stated.items():
                for name, add in mapping.get(header, {}).get(value.lower(), {}).items():
                    if name not in stated:
                        req["headers"][name] = add
                        done.append((entry["extid"], f"{header}: {value}", f"{name}: {add}"))
    return done


def client_of(value) -> str:
    """The client a header value names (`android-17.0.0` -> android, `mWeb` -> mobileweb), "" when it names none."""
    text = str(value or "").lower()
    return next((name for name, spellings in CLIENTS.items() if any(s in text for s in spellings)), "")


def client_conflict(entry: dict, env: dict) -> str:
    """Why this case would be answered as another client than the one it asks for, else "". Only when `x-platform` goes
    out at all: without it nothing contradicts the case's `X-CLIENT`."""
    for req in _requests(entry):
        stated = {k.lower(): v for k, v in (req.get("headers") or {}).items()}
        asked = client_of(stated.get(CLIENT))
        sent = stated.get(PLATFORM) or env["headers"].get(PLATFORM)
        if asked and client_of(sent) not in ("", asked):
            return (f"the case asks for {asked}, but the request would go out with {PLATFORM}: {sent} from the "
                    f"captured curl — name the header this environment reads in a header map (--header-map)")
    return ""
