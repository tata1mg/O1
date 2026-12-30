"""What the rfc runs on this machine are doing, as one table: which are alive and what each is working on.

    python -m rfc_agent.status                  a table of the runs that are running (the latest run when none is)
    python -m rfc_agent.status <run dir>        the same table for one run folder, running or not

Read-only, and it reads files only (`logs/run.pid`, `status.json`, `run.out`, `attempts.jsonl`, `run.json`), so it
works for a run started from Claude Code or from Axon. Both `/rfc-agent:rfc status` and the Axon `/rfc status` print
this output as it is. It never asks anything and never offers to stop a run.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

PID_FILE = "run.pid"
# `uv run … rfc --prd …`, the venv's `rfc --run-dir …`, or `python -m rfc_agent.run`: not just "rfc" in a path
_RFC_COMMAND = re.compile(r"(\brfc\s+.*--(prd|run-dir)\b|\brfc_agent\.run\b)")
_WAITING = re.compile(
    r"WAITING FOR (SELECTION|DESIGN|FIGMA LINKS|CONFLICTS|PRD CONFLICTS|APPROACH|PAUSE (\d))[^:]*: "
    r"proposal at (.+?) — answers expected at (.+?)\s*$"
)
_BANNER = re.compile(r"\[rfc\] ── (.+?) ──")
_FOLDER_TIME = re.compile(r"(\d{8})-(\d{6})$")
_WAIT_WORDS = {
    "SELECTION": "the Scope selection", "DESIGN": "the design question",
    "FIGMA LINKS": "the Figma links question", "CONFLICTS": "the instruction-conflicts question",
    "PRD CONFLICTS": "the PRD-contradictions question", "APPROACH": "the approach choice",
}  # fmt: skip
HEADERS = ("Run (folder · PRD)", "Engine", "Status", "Stage", "Doing now", "Elapsed", "Started")


def prd_label(prd: str | None) -> str:
    """A PRD argument as a short label: a Confluence page's title (from its URL), a file's name, or the page id."""
    if not prd:
        return "(PRD not recorded)"
    m = re.search(r"/pages/(\d+)(?:/([^/?#]+))?", prd)
    if m:
        title = unquote(m.group(2).replace("+", " ")) if m.group(2) else ""
        return f"{title} ({m.group(1)})" if title else f"page {m.group(1)}"
    return prd if re.match(r"https?:", prd) else Path(prd).name


def pid_is_rfc(pid: int) -> bool:
    """Whether the pid is an rfc process now, not a pid the system gave to something else after a crash."""
    try:
        os.kill(pid, 0)
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(_RFC_COMMAND.search(out.stdout))


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_run_pid(run_dir: Path) -> dict | None:
    """`logs/run.pid` as the run wrote it; an older Axon run only has `axon-rfc.pid` (a bare number)."""
    logs = run_dir / "logs"
    rec = _json(logs / PID_FILE)
    if isinstance(rec, dict) and rec.get("pid"):
        return rec
    with contextlib.suppress(OSError, ValueError):
        pid = int((logs / "axon-rfc.pid").read_text(encoding="utf-8").strip())
        if pid:
            return {"pid": pid, "launcher": "axon-ext", "engines": "axon",
                    "prd": (_json(logs / "run_args.json") or {}).get("prd")}  # fmt: skip
    return None


def runs_root() -> Path:
    from .config import get_config

    return Path(str(get_config().get("RUNS_ROOT") or "~/rfc-runs")).expanduser()


def live_runs(root: Path, *, alive=None) -> list[Path]:
    """The run folders under `root` whose process is alive, newest first."""
    alive = alive or pid_is_rfc  # looked up now, so a caller (or a test) can replace pid_is_rfc
    found: list[tuple[float, Path]] = []
    try:
        dirs = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []
    for d in dirs:
        rec = read_run_pid(d)
        if rec and alive(int(rec["pid"])):
            with contextlib.suppress(OSError):
                found.append(((d / "logs").stat().st_mtime, d))
    return [d for _, d in sorted(found, reverse=True)]


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m"


def _tail(path: Path, n: int) -> list[str]:
    try:
        return [x for x in path.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()][-n:]
    except OSError:
        return []


def _started(run_dir: Path, rec: dict | None) -> datetime.datetime | None:
    """When the run began: the pid file's time, else the folder name's (`…-20261130-204033`, local time)."""
    if rec and rec.get("started_at"):
        with contextlib.suppress(ValueError):
            return datetime.datetime.fromisoformat(rec["started_at"]).astimezone()
    if m := _FOLDER_TIME.search(run_dir.name):
        with contextlib.suppress(ValueError):
            return datetime.datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S").astimezone()
    return None


def _state(run_dir: Path, running: bool, waiting) -> tuple[str, str]:
    """(status, extra) — in progress / paused for user input / done / failed / stopped / killed."""
    from . import run_end

    if running:
        if waiting:
            return "paused for user input", _WAIT_WORDS.get(waiting.group(1), f"pause {waiting.group(2)}")
        return "in progress", ""
    if (run_dir / "logs" / run_end.OPEN_FILE).exists():  # an attempt began and never closed: it was killed hard,
        return "killed", "no stop recorded"  # whatever an earlier attempt's last line says
    last = (run_end.read_attempts(run_dir) or [{}])[-1]
    if last.get("exit") == 0:
        return "done", ""
    if last.get("stop_kind") == "failure":
        return "failed", str(last.get("failure_cause") or "")
    if last.get("stop_kind") in ("user_stop", "killed"):
        reason = _json(run_dir / "logs" / "stop-reason.json") or {}
        kind = "stopped" if last["stop_kind"] == "user_stop" else "killed"
        return kind, str(reason.get("stopped_by") or "")
    return "not running", ""


def run_row(run_dir: Path, *, now: datetime.datetime | None = None, alive=None) -> dict:
    alive = alive or pid_is_rfc
    logs = run_dir / "logs"
    if not logs.is_dir():
        raise ValueError(f"{run_dir} is not an rfc-agent run folder (no logs/)")
    now = now or datetime.datetime.now().astimezone()
    rec = read_run_pid(run_dir)
    args = _json(logs / "run_args.json") or {}
    run = _json(logs / "run.json") or {}
    st = _json(logs / "status.json") or {}
    running = bool(rec and alive(int(rec["pid"])))
    out = _tail(logs / "run.out", 400)
    stage = st.get("stage") or ""
    waiting = None
    for line in out:
        if m := _BANNER.search(line):
            stage = m.group(1).split(" — ")[0]
        if (m := _WAITING.search(line)) and not Path(m.group(4)).exists():
            waiting = m
    status, extra = _state(run_dir, running, waiting)
    doing = ""
    if running and waiting:
        doing = f"waiting for you: {extra}"
    elif running and st.get("agents"):
        doing = "; ".join(
            f"{a.get('id')} ({a.get('tool_calls', 0)} calls){': ' + str(a['last'])[:70] if a.get('last') else ''}"
            for a in st["agents"][:3]
        )  # fmt: skip
    elif running:
        doing = "starting"
    elif extra:
        doing = extra
    ran = run.get("engines")
    ran_text = " + ".join(dict.fromkeys(ran.values())) if isinstance(ran, dict) else ""
    started = _started(run_dir, rec)
    if running and started:
        elapsed = (now - started).total_seconds()
    else:
        elapsed = run.get("seconds_all_attempts")
    return {
        "folder": run_dir.name, "dir": str(run_dir), "prd": prd_label((rec or {}).get("prd") or args.get("prd")),
        "engine": (rec or {}).get("engines") or ran_text or "unknown", "status": status, "stage": stage or "—",
        "doing": doing or "—", "elapsed": _dur(elapsed),
        "started": started.strftime("%b %d %H:%M") if started else "—",
    }  # fmt: skip


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def table(rows: list[dict]) -> str:
    """A markdown table, one row per run."""
    lines = ["| " + " | ".join(HEADERS) + " |", "|" + "|".join("---" for _ in HEADERS) + "|"]
    for r in rows:
        prd = r["prd"] if len(r["prd"]) <= 48 else r["prd"][:47] + "…"
        cells = (f"{r['folder']} · {prd}", r["engine"], r["status"], r["stage"], r["doing"], r["elapsed"], r["started"])
        lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    return "\n".join(lines)


def status_text(run_dir: Path, **kw) -> str:
    return table([run_row(run_dir, **kw)])


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if any(a.startswith("--") for a in argv) or len(argv) > 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if argv:
            print(status_text(Path(argv[0]).expanduser().resolve()))
            return 0
        root = runs_root()
        live = live_runs(root)
        if live:
            print(table([run_row(d) for d in live]))
            return 0
        folders = [p for p in (root.iterdir() if root.is_dir() else []) if (p / "logs").is_dir()]
        latest = max(folders, key=lambda p: p.stat().st_mtime, default=None)
        if latest is None:
            print("no rfc run is running, and no run folder was found")
            return 0
        print("No rfc run is running. The latest run:\n\n" + status_text(latest))
        return 0
    except (ValueError, OSError) as e:
        print(f"rfc status: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
