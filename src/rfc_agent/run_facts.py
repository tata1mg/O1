"""Flat, JSON-safe facts about a run folder — which PRD, which repos, how big the RFC, how the review ended.

Stamped on the `rfc-run` observation when a traced run closes (observe._close_root) and on every feedback score
(feedback.py), so a rating can be filtered by what the run was about. Read from files the pipeline already
wrote; every field is optional and a missing or unreadable file just drops that field. Never raises.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from . import run_metrics


def _json(path: Path):
    with contextlib.suppress(OSError, json.JSONDecodeError):
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def _num(v) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _active_by_stage(run_dir: Path) -> dict:
    """`active_<stage>_min`: each stage's minutes, across attempts, minus the seconds a person kept that stage waiting
    (Scope's confirm screen, Investigate's pauses, Review's triage). A dashboard cannot subtract, so it is a number."""
    run = _json(run_dir / "logs" / "run.json") or {}
    by_stage = run.get("stage_seconds_all_attempts")
    if not isinstance(by_stage, dict):
        return {}
    scope = _json(run_dir / "scope.json") or {}
    pauses = (_json(run_dir / "logs" / "investigate.json") or {}).get("pause_wait_s") or {}
    waits = {
        "scope": _num((scope.get("timings_s") or {}).get("confirm_wait")),
        "investigate": sum(_num(v) for v in pauses.values()),
        "review": _num((_json(run_dir / "logs" / "review.json") or {}).get("triage_wait_s")),
    }
    return {f"active_{s}_min": round(max(0.0, _num(sec) - waits.get(s, 0.0)) / 60, 2) for s, sec in by_stage.items()}


def _names(items, key: str) -> list[str]:
    return [str(i[key]) for i in items if isinstance(i, dict) and i.get(key)] if isinstance(items, list) else []


def collect(run_dir: Path, prd_ref: str | None = None) -> dict:
    """`prd_ref` is the original --prd argument (scope.json only keeps the local copy's path)."""
    out: dict = {}
    with contextlib.suppress(Exception):
        scope = _json(run_dir / "scope.json")
        scope = scope if isinstance(scope, dict) else {}  # valid JSON that is not an object is no scope
        out["prd"] = prd_ref or scope.get("prd")
        out["jira"] = scope.get("jira")
        out["repos"] = _names(scope.get("repos"), "repo") or None
        figma = scope.get("figma")
        out["figma_count"] = len(figma) if isinstance(figma, list) else None
        out["context_layer_ok"] = (scope.get("context_layer") or {}).get("ok")
        with contextlib.suppress(OSError):
            out["rfc_chars"] = len((run_dir / "out" / "rfc.md").read_text(encoding="utf-8"))
        status = _json(run_dir / "review" / "status.json")
        if isinstance(status, dict):
            recs = [r for r in status.values() if isinstance(r, dict)]
            out["review_findings"] = len(recs)
            out["review_unresolved"] = sum(1 for r in recs if r.get("status") in ("unresolved", "not_reviewed"))
        run = _json(run_dir / "logs" / "run.json") or {}
        out["cost_usd"] = run.get("cost_usd_total")
        # every attempt's time when the run records it; before that, only the stages of the last attempt
        out["duration_s"] = run.get("seconds_all_attempts") or (
            sum(s.get("seconds") or 0 for s in run.get("stages") or [] if isinstance(s, dict)) or None
        )
        out["attempts"], out["resumes"], out["status"] = run.get("attempts"), run.get("resumes"), run.get("status")
    with contextlib.suppress(Exception):  # its own failure boundary: one unreadable file above must not drop these
        out |= run_metrics.collect(run_dir)  # input size, tokens, coverage counts, context layer, waits
    with contextlib.suppress(Exception):
        out |= _active_by_stage(run_dir)
    total, waited = out.get("duration_s"), out.get("operator_wait_s") or 0
    if isinstance(total, int | float) and isinstance(waited, int | float):  # run time without a person's waiting
        out["active_s"] = round(max(0.0, float(total) - float(waited)), 1)  # a dashboard cannot subtract two measures
    return {k: v for k, v in out.items() if v is not None}
