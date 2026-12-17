"""What QSphere's worker does with O1 — its command lines, its store seeding and its readers — as data.

Copied from QSphere `origin/master` @ d2f790f (`worker/qsworker/testagent.py`, `backend/app/services/testagent_run.py`),
the commit whose worker pins O1 at `PINNED_COMMIT = "ca93036"`. Nothing here is O1 code: it is the CONSUMER, kept
verbatim (only trimmed to the parts that touch O1) so `test_qsphere_contract.py` can hold O1's commands, files and
fields to exactly what that consumer builds and reads. When QSphere changes how it drives O1, update this file from
its source and let the contract tests say what O1 must change.

Not a test module (no `test_` prefix): pytest does not collect it; the contract tests import it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

PINNED_COMMIT = "ca93036"
BLOCKED_ENV = ("QSPHERE", "WORKER_")  # the worker strips every variable with these prefixes before starting O1
RESULT_FILES = {"android": "qa/android/results.json", "web": "qa/agent/results.json"}
VARIANTS = {"android": "debug"}
MEMORY_BEGIN, MEMORY_END = "<!-- qsphere:begin -->", "<!-- qsphere:end -->"
MEMORY_STAGES = ("generate_cases", "evaluate")

# The seeding script the worker runs with
# `uv run --project <O1> python -c SEED <rows> <run>/store <feature> [<accounts>]`.
SEED = """import json, sys
from pathlib import Path
from workflows.testing.store.json_store import JsonCaseStore
rows = json.load(open(sys.argv[1]))
store = JsonCaseStore(Path(sys.argv[2]), upload_status="CONFIRMED")
summary = store.upsert_cases(sys.argv[3], rows)
accounts = json.load(open(sys.argv[4])) if len(sys.argv) > 4 else {}
if accounts:  # the account a case's own test data names becomes the tag the harness signs the app in with
    path = Path(summary["path"])
    data = json.loads(path.read_text())
    for extid, profile in accounts.items():
        if extid in data and f"account:{profile}" not in data[extid]["tags"]:
            data[extid]["tags"].append(f"account:{profile}")
    path.write_text(json.dumps(data, indent=2, sort_keys=True))
print(json.dumps(summary))
"""


def generate_command(home: Path, run: Path, feature: str, prd: Path, engine: str = "axon") -> list[str]:
    """testagent.command — the generate job. The PRD is passed as the RFC too."""
    return ["uv", "run", "--project", str(home), "harness", "run", "testing", "--feature", feature, "--prd", str(prd),
            "--rfc", str(prd), "--run-dir", str(run), "--no-interactive", "--engine", engine, "--set",
            "testing.storage=json", "--disable", "testing.store", "--disable", "testing.prerequisites"]


def run_command(home: Path, run: Path, platform: str, environment: str, maestro_repo: Path | None = None,
                variant: str = "", production: bool = False) -> list[str]:
    """testagent.run_command — the Android execute job."""
    return ["uv", "run", "--project", str(home), "python", "-m", "workflows.testing.execute", platform, "--run-dir",
            str(run), "--env", environment, "--android-mode", "agent", "--app-variant",
            "prod" if production else (variant if variant in ("debug", "dev-release") else VARIANTS[platform]),
            "--engine", "axon", *(["--maestro-repo", str(maestro_repo)] if maestro_repo else []),
            *(["--production", "--test-account"] if production else [])]


def web_command(home: Path, run: Path, environment: str, build: str, base_url: str, mobile: bool,
                session: str = "") -> list[str]:
    """testagent.web_command — the web execute job."""
    host = base_url.split("://", 1)[1].split(":", 1)[0]
    return ["uv", "run", "--project", str(home), "python", "-m", "workflows.testing.execute", "ui-agent", "--platform",
            "web", "--run-dir", str(run), "--env", environment, "--build", build, "--base-url", base_url, "--hosts",
            host, "--set", f"testing.ui_device={'Pixel 7' if mobile else ''}", "--engine", "axon",
            *(["--ui-auth", session] if session else [])]


def convert_command(home: Path, run: Path, variant: str, maestro_repo: Path | None = None) -> list[str]:
    """testagent.convert_drafts — the flow validation job."""
    return ["uv", "run", "--project", str(home), "python", "-m", "workflows.testing.execute", "convert", "--run-dir",
            str(run), "--engine", "axon", "--app-variant",
            variant if variant in ("debug", "dev-release") else VARIANTS["android"],
            *(["--maestro-repo", str(maestro_repo)] if maestro_repo else [])]


def review_command(home: Path, run: Path) -> list[str]:
    """testagent.review_cases — the review job."""
    return ["uv", "run", "--project", str(home), "python", "-m", "workflows.testing.evaluation", "--run-dir", str(run),
            "--engine", "axon"]


def execute_sources(feature: str) -> dict:
    """The qa/sources.json the worker writes into an execute run folder."""
    return {"feature": feature, "rfc_run_dir": "", "sources": [], "origin": "qsphere"}


def review_sources(feature: str, prd_file: Path) -> dict:
    """The qa/sources.json the worker writes into a review run folder: one PRD source, origin qsphere."""
    return {"feature": feature, "rfc_run_dir": "", "origin": "qsphere",
            "sources": [{"label": "PRD", "key": "prd", "path": str(prd_file), "status": "present",
                         "bytes": prd_file.stat().st_size, "note": "", "local": str(prd_file)}]}


def case_row(extid: str, title: str, *, surface: str, module: str = "Cases", priority: str = "medium",
             steps: tuple[str, ...] = ("Open the screen.",), preconditions: tuple[str, ...] = (),
             test_data: tuple[str, ...] = (), expected: str = "", code: str = "FUNC", qsphere_id: str = "1") -> dict:
    """testagent_run.case_row — one approved QSphere case rebuilt as an O1 row (the backend's mapping)."""
    default_step = ("Carry out the scenario described by the title.",)
    return {"id": extid, "scenario_id": "TS-" + extid[3:], "module": (module or "Cases")[:80], "title": title[:240],
            "priority": (priority or "medium").capitalize(), "execution": "ui", "surface": surface,
            "precondition": "; ".join(preconditions) or "n/a",
            "steps": "\n".join(f"{n}. {s}" for n, s in enumerate(steps or default_step, 1)),
            "test_data": "; ".join(test_data) or "n/a", "expected": expected or "The behaviour matches the case title.",
            "type": code, "status": "Not Tested", "qa_comment": qsphere_id}


# ---- readers -------------------------------------------------------------------------------------------------------

#: The row keys QSphere's backend maps from qa/cases.json (testagent_cases.py) plus the linkage it relies on.
GENERATE_ROW_KEYS = ("id", "title", "priority", "surface", "precondition", "steps", "test_data", "expected",
                     "execution", "module", "scenario_id")
#: The keys run_cases / run_web_cases read from each results row.
RESULT_ROW_KEYS = ("extid", "status", "reason", "cause")


def run_cost(run: Path) -> float | None:
    """testagent.run_cost."""
    try:
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    total, seen = 0.0, False
    for entry in manifest.values() if isinstance(manifest, dict) else []:
        if isinstance(entry, dict) and "status" in entry:
            value = entry.get("cost_usd_total") if entry.get("cost_usd_total") is not None else entry.get("cost_usd")
            if isinstance(value, (int, float)):
                total, seen = total + float(value), True
    return round(total, 4) if seen else None


def last_activity(run: Path) -> str:
    """testagent._last_activity."""
    try:
        lines = (run / "logs" / "activity.log").read_text(errors="replace").strip().splitlines()
    except OSError:
        return ""
    return re.sub(r"^(?:\[[^\]]*\]\s*)+", "", lines[-1])[:160] if lines else ""


def verdict_word(path: Path) -> str:
    """testagent._verdict_word."""
    try:
        text = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    value = str((text.get("status") or text.get("verdict") or text.get("result") or "")
                if isinstance(text, dict) else "").upper()
    return {"PASS": "passed", "FAIL": "failed", "BLOCKED": "blocked", "ERROR": "blocked"}.get(value, "")


def conversions(run: Path) -> dict[str, dict[str, str]]:
    """The reading half of testagent.convert_drafts."""
    try:
        data = json.loads((run / RESULT_FILES["android"]).with_name("conversions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(item.get("extid")): {"state": str(item.get("state") or ""), "flow": str(item.get("flow") or ""),
                                     "why": str(item.get("why") or "")[:300]}
            for item in data.get("results") or [] if isinstance(item, dict)}


def tracing_configured(env: dict, config_file: Path) -> bool:
    """testagent.tracing_configured, with the environment and the config path passed in."""
    if env.get("LANGFUSE_PUBLIC_KEY") and env.get("LANGFUSE_SECRET_KEY"):
        return True
    try:
        data = json.loads(config_file.read_text())
    except (OSError, ValueError):
        return False
    langfuse = data.get("LANGFUSE") if isinstance(data, dict) else None
    flat = isinstance(data, dict) and data.get("LANGFUSE.PUBLIC_KEY") and data.get("LANGFUSE.SECRET_KEY")
    return bool(flat or (isinstance(langfuse, dict) and langfuse.get("PUBLIC_KEY") and langfuse.get("SECRET_KEY")))


def write_memory_block(memory_dir: Path, notes: list[str], stages: tuple[str, ...] = MEMORY_STAGES) -> None:
    """testagent._write_memory_block, with the memory folder passed in (never the real one in tests)."""
    block_re = re.compile(re.escape(MEMORY_BEGIN) + r".*?" + re.escape(MEMORY_END) + r"\n?", re.S)
    lines = ["- " + " ".join(str(n).split())[:500] for n in notes]
    for stage in stages:
        path = memory_dir / f"{stage}.md"
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        text = block_re.sub("", text).rstrip("\n")
        if lines:
            text += ("\n" if text else "") + (f"{MEMORY_BEGIN}\nNotes QSphere keeps for this PRD (from the people who "
                                              f"reviewed its test cases; follow them):\n" + "\n".join(reversed(lines))
                                              + f"\n{MEMORY_END}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n" if text else "", encoding="utf-8")


def strip_uv(argv: list[str]) -> tuple[str, list[str]]:
    """`uv run --project <O1> <program> args…` -> (program, args). `python -m mod` -> ("mod", args)."""
    assert argv[:3] == ["uv", "run", "--project"], argv
    rest = argv[4:]
    if rest[:2] == ["python", "-m"]:
        return rest[2], rest[3:]
    return rest[0], rest[1:]
