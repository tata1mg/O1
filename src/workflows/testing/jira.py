"""`--jira KEY[,KEY]` — the tickets a suite is generated from, fetched byte-exact the way rfc-agent's Scope does.

The fetch is Scope's own (`rfc_agent.scope.atlassian`): one connector session (Claude's Atlassian connector, or
Axon's own sign-in on Axon, chosen the way Scope chooses it), `getJiraIssue` per key, and the connector's reply
written verbatim under a provenance header. Nothing summarises the ticket. Reused rather than re-implemented so a
ticket reads the same here as in an RFC run's `raw/jira.md`.

Each ticket lands in `<run>/inputs/jira-<KEY>.md`, and the `sources` stage copies it into `qa/sources/` like any
other source. Not `qa/sources/` directly: copying a file onto itself raises. A ticket already fetched into the run
is not fetched again, so a resumed run spends nothing and reads the same text.
"""

from __future__ import annotations

import contextlib
import re
from datetime import UTC, datetime
from pathlib import Path

INPUTS_DIR = "inputs"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")


def keys(raw: str | list | tuple | None) -> list[str]:
    """`"cwb-1831, CWB-2"` -> `["CWB-1831", "CWB-2"]`: upper-cased, de-duplicated, in the order given."""
    if not raw:
        return []
    parts = raw if isinstance(raw, (list, tuple)) else re.split(r"[,\s]+", str(raw))
    out: list[str] = []
    for p in parts:
        k = str(p).strip().upper()
        if not k:
            continue
        if not KEY_RE.match(k):
            raise ValueError(f"--jira: {p!r} is not a Jira key (like CWB-1831)")
        if k not in out:
            out.append(k)
    return out


def ticket_path(run_dir: Path, key: str) -> Path:
    return Path(run_dir) / INPUTS_DIR / f"jira-{key}.md"


def _connect(stack, run_dir: Path, cfg):
    """A connected Atlassian session, exactly as Scope opens one."""
    from rfc_agent.scope import atlassian as at
    from rfc_agent.scope.cli import _axon_atlassian

    site = cfg.get("ATLASSIAN.SITE") if cfg is not None else None
    if not site:
        raise at.AtlassianError("ATLASSIAN.SITE is not set — add your team's site to "
                                "~/.config/rfc-agent/config.json (or run /rfc-agent:setup)")
    model = at.DEFAULT_MODEL
    log = Path(run_dir) / "logs" / "sources.atlassian.stream.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    session, _ = at.open_session(stack, log, site, claude_bin=cfg.get("AGENT.CLAUDE_BIN", "claude"), model=model,
                                 cwd=Path(run_dir), make=_axon_atlassian(cfg, model, Path(run_dir)))
    return session


def fetch(run_dir: Path, wanted: list[str], cfg, *, connect=None) -> list[Path]:
    """Fetch each ticket not already in the run into `inputs/jira-<KEY>.md`. -> every ticket's path, in order.

    Raises `AtlassianError` (from Scope) when the session cannot be opened or a ticket comes back as an error or
    not at all — the `sources` stage turns that into a stop that names the fix. `connect` is the seam tests use.
    """
    from rfc_agent.scope import atlassian as at

    paths = [ticket_path(run_dir, k) for k in wanted]
    todo = [k for k, p in zip(wanted, paths, strict=True) if not (p.is_file() and p.stat().st_size)]
    if not todo:
        return paths
    with contextlib.ExitStack() as stack:
        session = (connect or _connect)(stack, Path(run_dir), cfg)
        res = session.fetch(jira=todo)
    got = {c.target.upper(): c for c in res.calls if c.name == "getJiraIssue" and c.target}
    for key in todo:
        call = got.get(key)
        if call is None or call.is_error or not call.text.strip():
            why = (call.text[:200] if call is not None and call.text else "no answer")
            raise at.AtlassianError(f"Jira {key} could not be read ({why}) — check the key and that your "
                                    f"Atlassian account can see it")
        path = ticket_path(run_dir, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        path.write_text(at.provenance(f"jira {key}", key, now) + call.text, encoding="utf-8")
    return paths
