"""After Draft: check the code files the RFC cites or changes that no tracer read in Investigate.

Python lists them (cited in out/rfc.md, existing in a snapshot, cited in no facts file and no touch point),
groups them by repo, and gives each group to one Sonnet checker (prompts/draft_check.md) → facts/D<n>.md with a
"## Draft checks" line per file. Breaks go back to the lead once, before the review sees the RFC.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

PROMPT = Path(__file__).with_name("prompts") / "draft_check.md"
LINE_RE = re.compile(
    r"^\s*[-*]\s*([\w.-]+/[\w./-]+?)\s*[:—-]?\s+(holds|breaks|partly|unverifiable)\b(.*)$", re.I | re.M
)
_FILE = re.compile(r"\b([\w.-]+)/((?:[\w.-]+/)*[\w.-]+\.[A-Za-z]\w*)(?::\d+(?:-\d+)?)?")


def _files(text: str, repos: set[str]) -> set[tuple[str, str]]:
    return {(r, p) for r, p in _FILE.findall(text) if r in repos}


def unchecked(rfc: str, run_dir: Path, scope: dict) -> list[tuple[str, str]]:
    """(repo, path) the RFC cites that exist in a snapshot and that no tracer or touch point covered."""
    repos = {r["repo"] for r in scope.get("repos") or [] if r.get("path")}
    seen: set[tuple[str, str]] = set()
    for f in sorted((run_dir / "facts").glob("*.md")):
        seen |= _files(f.read_text(encoding="utf-8", errors="replace"), repos)
    try:
        reg = json.loads((run_dir / "work" / "touchpoints.json").read_text(encoding="utf-8")).get("touch_points") or []
    except (OSError, ValueError):
        reg = []
    seen |= {(t.get("repo"), str(t.get("path") or "").lstrip("/")) for t in reg if t.get("path")}
    return sorted(
        (repo, path) for repo, path in _files(rfc, repos) - seen if (run_dir / "_snap" / repo / path).is_file()
    )


def excerpt(rfc: str, repo: str, path: str, cap: int = 6) -> list[str]:
    """The RFC lines that mention the file — what the checker must verify."""
    needle = f"{repo}/{path}"
    out = []
    for line in rfc.splitlines():
        if needle in line:
            out.append(line.strip()[:400])
            if len(out) >= cap:
                break
    return out


def groups(files: list[tuple[str, str]], per_agent: int, max_files: int) -> list[tuple[str, list[str]]]:
    """[(repo, [path, …])] — one group per checker, at most per_agent files each, max_files in all."""
    out: list[tuple[str, list[str]]] = []
    for repo, path in files[:max_files]:
        if out and out[-1][0] == repo and len(out[-1][1]) < per_agent:
            out[-1][1].append(path)
        else:
            out.append((repo, [path]))
    return out


def prompt(rfc: str, repo: str, paths: list[str], out_file: str, call_budget: int) -> str:
    lines = []
    for p in paths:
        lines.append(f"- {repo}/{p} — the RFC says:")
        lines += [f"    > {x}" for x in excerpt(rfc, repo, p)]
    return (
        PROMPT.read_text(encoding="utf-8")
        .replace("{{REPO}}", repo)
        .replace("{{FILES}}", "\n".join(lines))
        .replace("{{OUT_FILE}}", out_file)
        .replace("{{CALL_BUDGET}}", str(call_budget))
    )


def results(text: str) -> list[dict]:
    m = re.search(r"^##\s+Draft checks\b(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    if not m:
        return []
    return [
        {"file": f, "verdict": v.lower(), "text": (f + " " + v + rest).strip()}
        for f, v, rest in LINE_RE.findall(m.group(1))
    ]
