"""Which engine ran a run, and what launched it, as Langfuse tags, metadata and end-of-run scores.

Engines are what runs the agents (`claude-code` or `axon`); a run can mix them per stage (`--stage-engine`), and a
resume can switch. So three things are recorded:

  tags       `engine:<name>` for every engine a run STARTS with (+ `engine:mixed` when there are two), so the
             traces list can be filtered. Tags are fixed when the trace opens.
  metadata   `engines` (stage=engine, flat and short) and `launcher`: who started the run. `claude-code` is the
             /rfc-agent:rfc command, `axon-ext` is /rfc inside Axon, `cli` is anything else (set O1_LAUNCHER).
  scores     at the end of a run, from every attempt that ran: `engines_used` and `engine_pure`, on the trace and
             on the session (the run's whole lineage), because a resume can change the engine after the tags were set.

Cost, tokens and time per engine come from each generation's own `metadata.engine`, not from here.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable

LAUNCHER_ENV = "O1_LAUNCHER"
LAUNCHERS = ("claude-code", "axon-ext", "cli")
RFC_STAGES = ("scope", "investigate", "draft", "review", "revise", "summarize")
MAX_META = 190  # propagate_attributes drops a value over 200 characters


def launcher() -> str:
    v = (os.environ.get(LAUNCHER_ENV) or "").strip()
    return v if v in LAUNCHERS else "cli"


def tags(engines: Iterable[str]) -> list[str]:
    """`engine:<name>` per distinct engine, sorted, and `engine:mixed` when a run starts on more than one."""
    names = sorted({e for e in engines if e})
    out = [f"engine:{n}" for n in names]
    return out + ["engine:mixed"] if len(names) > 1 else out


def compact(by_stage: dict[str, str]) -> str:
    """`claude-code` when every stage uses one engine, else `scope=claude-code,review=axon` (within the cap)."""
    values = set(by_stage.values())
    if len(values) == 1:
        return next(iter(values))
    return ",".join(f"{s}={e}" for s, e in by_stage.items())[:MAX_META]


def _all_values(argv: list[str], flag: str) -> list[str]:
    out: list[str] = []
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            out.append(argv[i + 1])
        elif a.startswith(flag + "="):
            out.append(a.split("=", 1)[1])
    return out


def from_argv(argv: list[str], cfg, entry: str | None = None) -> dict[str, str]:
    """{stage: engine} for an RFC run as its command line, the environment and the config say it starts.
    Read from argv because the trace opens before the CLI applies `--engine` to the environment.
    A stage CLI run on its own (`entry` = review, …) names only that stage."""
    from .axon_agent import DEFAULT_ENGINE, ENGINE_ENV, ENGINES, parse_stage_engines, stage_engines

    stages = (entry,) if entry in RFC_STAGES else RFC_STAGES
    out: dict[str, str] = {}
    with contextlib.suppress(Exception):
        flag = (_all_values(argv, "--engine") or [None])[-1]
        overrides = {**stage_engines(cfg), **parse_stage_engines(_all_values(argv, "--stage-engine"))}
        run_engine = flag or os.environ.get(ENGINE_ENV) or (cfg.get("AGENT.ENGINE") if cfg else None) or DEFAULT_ENGINE
        out = {s: overrides.get(s) or run_engine for s in stages}
        if any(e not in ENGINES for e in out.values()):  # the CLI will refuse it; the trace must not tag it
            out = {}
    return out


def from_ctx(ctx) -> dict[str, str]:
    """{stage: engine} for a harness run (the testing workflow), from the run's flags: `engine`, `stage_engines`."""
    out: dict[str, str] = {}
    with contextlib.suppress(Exception):
        default = str(ctx.flag("engine", "claude-code") or "claude-code")
        # the default counts even if every named stage were overridden: the workflow's stages are not listed here
        out = {"default": default, **{str(s): str(e) for s, e in (ctx.flag("stage_engines", {}) or {}).items()}}
    return out


def from_manifest(manifest: dict) -> dict[str, str]:
    """{stage: engine} from a harness run's manifest, where each stage keeps its generation's `engine_desc`
    (`claude:<model>`, `axon:<model>`). Entries with no engine (a cached stage, a crash with no stream) are left out."""
    out: dict[str, str] = {}
    for name, entry in (manifest or {}).items():
        desc = entry.get("engine") if isinstance(entry, dict) else None
        kind = str(desc).partition(":")[0].strip() if desc and ":" in str(desc) else ""
        if kind:
            out[name] = "claude-code" if kind == "claude" else kind
    return out


def for_run(manifest: dict, ctx) -> dict[str, str]:
    """The engines a harness run used: what its stages recorded, else (a crashed or all-Python run records none)
    the engine the run was started with."""
    return from_manifest(manifest) or from_ctx(ctx)


class CurrentTrace:
    """`score_lineage` scores a root observation; a harness run scores whatever trace is current."""

    def __init__(self, client):
        self.client = client

    def score(self, **kw) -> None:
        self.client.score_current_trace(**kw)


def used(attempts: list[dict]) -> tuple[list[str], bool]:
    """(engines every attempt ran on, whether all attempts said). `pure` is only meaningful when they all said."""
    engines: set[str] = set()
    complete = bool(attempts)
    for a in attempts:
        e = a.get("engines")
        if isinstance(e, dict) and e:
            engines.update(str(v) for v in e.values())
        else:
            complete = False
    return sorted(engines), complete


def score_lineage(root, client, session_id: str | None, attempts: list[dict]) -> None:
    """`engines_used` (e.g. `axon`, `axon+claude-code`) and `engine_pure` on the trace and the run's session.
    An attempt recorded before engines were written leaves the lineage unknown, so `engine_pure` is skipped."""
    import uuid

    engines, complete = used(attempts)
    if not engines:
        return
    label = "+".join(engines)
    pure = len(engines) == 1
    with contextlib.suppress(Exception):
        root.score(name="engines_used", value=label, data_type="CATEGORICAL")
    known = complete or not pure  # two engines seen is mixed whatever an attempt without engines did
    if known:
        with contextlib.suppress(Exception):
            root.score(name="engine_pure", value=1.0 if pure else 0.0, data_type="BOOLEAN")
    if client is not None and session_id:
        for name, value, kind in (("engines_used", label, "CATEGORICAL"),
                                  *((("engine_pure", 1.0 if pure else 0.0, "BOOLEAN"),) if known else ())):
            with contextlib.suppress(Exception):
                client.create_score(
                    name=name, value=value, data_type=kind, session_id=str(session_id),
                    score_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{name}:{session_id}")))  # one per run, updated
