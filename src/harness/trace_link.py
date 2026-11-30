"""The Langfuse trace of a finished run, as a line to print: its id and a link.

Printed only when a run completed. Someone who rates another person's run needs the trace id, and a run that
stopped or failed is rated from its own folder (`--run-dir`).
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path


def host(cfg=None) -> str:
    return str(
        (cfg.get("LANGFUSE.HOST") if cfg else None)
        or os.environ.get("LANGFUSE_BASE_URL")
        or os.environ.get("LANGFUSE_HOST")
        or "https://cloud.langfuse.com"
    ).rstrip("/")


def url(trace_id: str, cfg=None) -> str:
    return f"{host(cfg)}/trace/{trace_id}"


def run_trace_id(run_dir: Path) -> str | None:
    """The trace the last invocation in this run folder produced: the latest whole-run (`rfc`) trace in
    logs/traces.jsonl, else its latest trace of any kind, else the id the harness left in logs/.last_trace_id."""
    recs: list[dict] = []
    with contextlib.suppress(OSError):
        for raw in (run_dir / "logs" / "traces.jsonl").read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                d = json.loads(raw)
                if isinstance(d, dict) and d.get("trace_id"):
                    recs.append(d)
    pool = [r for r in recs if r.get("entry") == "rfc"] or recs
    if pool:
        return str(pool[-1]["trace_id"])
    with contextlib.suppress(OSError):
        return (run_dir / "logs" / ".last_trace_id").read_text(encoding="utf-8").strip() or None
    return None


def line(run_dir: Path, cfg=None, *, resumes: int = 0) -> str | None:
    """`trace: <id> · <link>` for a completed run, or None when there is no trace (tracing off)."""
    tid = run_trace_id(run_dir)
    if not tid:
        return None
    note = f" (this attempt only; {resumes + 1} attempts share one Langfuse session)" if resumes else ""
    return f"trace: {tid} · {url(tid, cfg)}{note}"
