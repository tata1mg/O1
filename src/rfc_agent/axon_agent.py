"""The Axon backend for rfc-agent's agents: one headless `axon pi --mode json -p` per AgentSpec.

`investigate.agent.run` is the one place every stage starts an agent (lead, tracers, UI reader, drafter,
reviewers, fixers, summarizer). On the default engine it runs `claude -p` exactly as before; when the stage's
engine is `axon` it hands the same AgentSpec here and gets the same AgentResult back.

The trick that keeps the rest of the pipeline untouched: Pi's event stream is converted, line by line, into
the Claude stream-json shape (`PiToClaude`) and written to the SAME `logs/<stage>.<label>.<step>.stream.jsonl`
the Claude path writes. Every downstream reader — the live progress ticks (`agent._consume`), Langfuse tool
spans, `_code_reads`, the ledger — keeps reading Claude-shaped events and never learns an engine changed.
Pi's own stream is kept beside it as `<...>.pi.jsonl` for evidence.

Parity with the Claude invocation, piece by piece:
- built-in tools: `--tools` with the Pi spellings of spec.builtin_tools (no bash, no web);
- context layer: Axon's gateway-managed Mind1 or FleetLens (registered per session if necessary), with
  exact read-only grants and codemode only when the resolved exposure needs it;
- the Investigate hook: the SAME hook.py, run by rfc-tools.js on tool_call (write allow-list) and tool_result
  (citation check + call budget, appended to the result the model reads);
- containment: pi_ext/harness-guard.js → `python -m harness.policy` (writes confined to the run dir);
- hermetic: no AGENTS.md/CLAUDE.md, skills, prompt templates or project trust from the analysed repos;
- resume: a session id minted here (`--session-id`), continued with `--session <file>`;
- the prompt goes on stdin, as with Claude (Pi prepends piped stdin to the first prompt).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

from harness.cli_errors import FriendlyParser
from harness.engines.axon import (
    RECONNECT_PROMPT,
    RFC_TOOLS_JS,
    disconnected,
    map_model,
    thinking_for,
    write_tools_config,
)
from harness.engines.pi import (
    CLAUDE_TO_PI_TOOLS,
    GUARD_JS,
    HERMETIC_FLAGS,
    _assert_known_flags,
    _kill_group,
    _pgid_of,
    _read_lines,
    _session_file,
    policy_cmd,
)
from harness.engines.pi_translate import BAD_STOP_REASONS, session_usage_cost

from .context_backend import FLEETLENS, MIND1, MIND1_MCP, Binding, tool_metadata

ENGINES = ("claude-code", "axon")
DEFAULT_ENGINE = "claude-code"
ENGINE_ENV = "RFC_AGENT_ENGINE"  # set by `rfc --engine` (and each stage CLI); beats config AGENT.ENGINE
STAGE_ENGINES_ENV = "RFC_AGENT_STAGE_ENGINES"  # JSON {stage: engine}, set by --stage-engine
EXIT_GRACE_S = 15  # how long a settled Pi gets to exit by itself (Axon backs the session up on the way out)
STAGE_NAMES = ("scope", "investigate", "draft", "review", "revise", "summarize")
_SRC = Path(__file__).resolve().parents[1]  # src/ — absolute, for the guard's python


# ---- engine selection ------------------------------------------------------------------------------


def check_stage_map(value, where: str) -> dict[str, str]:
    """A {stage: engine} map with known stages and engines, or ValueError naming `where`. A typo'd stage would
    otherwise be ignored and that stage would quietly run on the run's engine."""
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a {{stage: engine}} map, got {type(value).__name__}")
    for stage, engine in value.items():
        if stage not in STAGE_NAMES:
            raise ValueError(f"{where}: unknown stage {stage!r}; stages: {', '.join(STAGE_NAMES)}")
        if engine not in ENGINES:
            raise ValueError(f"{where}: unknown engine {engine!r} for {stage}; known: {', '.join(ENGINES)}")
    return {str(k): str(v) for k, v in value.items()}


def _env_stage_engines() -> dict[str, str]:
    raw = os.environ.get(STAGE_ENGINES_ENV, "")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValueError(f"{STAGE_ENGINES_ENV} is not JSON: {raw[:120]!r}") from None
    return check_stage_map(value, STAGE_ENGINES_ENV)


def stage_engines(cfg) -> dict[str, str]:
    """{stage: engine}: config AGENT.STAGE_ENGINES, with --stage-engine (env) on top."""
    out = check_stage_map((cfg.get("AGENT.STAGE_ENGINES", {}) if cfg else {}) or {}, "AGENT.STAGE_ENGINES")
    out.update(_env_stage_engines())
    return out


def engine_for(stage: str, cfg) -> str:
    """The engine a stage's agents run on: per-stage override > run engine > claude-code."""
    name = stage_engines(cfg).get(stage) or os.environ.get(ENGINE_ENV) or (
        cfg.get("AGENT.ENGINE") if cfg else None) or DEFAULT_ENGINE
    if name not in ENGINES:
        raise ValueError(f"unknown engine {name!r} for stage {stage!r}; known: {', '.join(ENGINES)}")
    return name


def parse_stage_engines(items: list[str] | None) -> dict[str, str]:
    """`--stage-engine review=axon` (repeatable, or comma lists) -> {"review": "axon"}."""
    out: dict[str, str] = {}
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            stage, sep, engine = part.partition("=")
            if not sep or stage.strip() not in STAGE_NAMES or engine.strip() not in ENGINES:
                raise ValueError(f"--stage-engine wants <{'|'.join(STAGE_NAMES)}>=<{'|'.join(ENGINES)}>, "
                                 f"got {part!r}")
            out[stage.strip()] = engine.strip()
    return out


def apply_engine_args(engine: str | None, stage_items: list[str] | None) -> None:
    """Export the CLI choice for every agent this process starts (the stages run in-process)."""
    if engine:
        if engine not in ENGINES:
            raise ValueError(f"--engine must be one of {', '.join(ENGINES)}, got {engine!r}")
        os.environ[ENGINE_ENV] = engine
    extra = parse_stage_engines(stage_items)
    if extra:
        os.environ[STAGE_ENGINES_ENV] = json.dumps({**_env_stage_engines(), **extra})


def settings(cfg) -> dict:
    """AGENT.AXON from config: BIN, PROVIDER, MODELS (tier/id -> gateway id), THRESHOLD_COMPACTION,
    ATLASSIAN_SERVER (the name of the Atlassian MCP server in Axon's mcp.json)."""
    s = (cfg.get("AGENT.AXON", {}) if cfg else {}) or {}
    return {
        "bin": str(s.get("BIN") or os.environ.get("AXON_BIN") or "axon"),
        "provider": str(s.get("PROVIDER") or "litellm"),
        "models": dict(s.get("MODELS") or {}),
        "threshold_compaction": bool(s.get("THRESHOLD_COMPACTION", False)),
        "atlassian_server": str(s.get("ATLASSIAN_SERVER") or "atlassian"),
        "reconnects": int(s.get("RECONNECTS", 2)),
    }


def gateway_model(model: str | None, cfg) -> str | None:
    return map_model(model, settings(cfg)["models"])


def context_choice(cfg) -> str:
    section = (cfg.get("AGENT.AXON", {}) if cfg else {}) or {}
    choice = section.get("CONTEXT", "auto")
    if choice not in ("auto", "mind1", "fleetlens"):
        raise ValueError("AGENT.AXON.CONTEXT must be auto, mind1 or fleetlens")
    return choice


# ---- Pi stream -> Claude stream-json ---------------------------------------------------------------

# Pi built-in tool -> the Claude name downstream readers key on (e.g. `_code_reads` counts Read/Grep/Glob)
PI_TO_CLAUDE_TOOL = {"read": "Read", "write": "Write", "edit": "Edit", "multiedit": "MultiEdit",
                     "grep": "Grep", "find": "Glob", "ls": "LS", "bash": "Bash"}


def claude_tool_input(tool: str, args, cwd: Path | None) -> dict:
    """Pi tool arguments -> Claude's input keys (`path` -> absolute `file_path` for file tools)."""
    if not isinstance(args, dict):
        return {}
    out = dict(args)
    t = tool.lower()
    if t in ("read", "write", "edit", "multiedit") and "path" in out:
        p = str(out.pop("path"))
        out["file_path"] = str((cwd / p) if cwd and not os.path.isabs(p) else Path(p))
    elif t in ("grep", "find", "ls") and out.get("path") and cwd and not os.path.isabs(str(out["path"])):
        out["path"] = str(cwd / str(out["path"]))
    return out


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


class PiToClaude:
    """Feed Pi `--mode json` events, get Claude stream-json events back (a list per input event)."""

    def __init__(self, *, session_id: str, model: str | None, cwd: Path | None = None, mcp: list[str] | None = None):
        self.session_id = session_id
        self.model = model
        self.cwd = cwd
        self.mcp = list(mcp or [])
        self.cost = 0.0
        self.turns = 0
        self.final_text = ""
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}
        self.settled = False
        self._assistant_error = ""
        self._terminal_error = ""
        self._init_sent = False

    @property
    def error(self) -> str:
        return self._terminal_error or self._assistant_error

    def _init(self) -> dict:
        self._init_sent = True
        return {"type": "system", "subtype": "init", "session_id": self.session_id, "model": self.model,
                "engine": "axon", "mcp_servers": [{"name": n, "status": "registered"} for n in self.mcp]}

    def feed(self, ev: dict) -> list[dict]:
        t = ev.get("type")
        out: list[dict] = []
        if t == "session":
            self.session_id = ev.get("id") or self.session_id
            return [self._init()]
        if not self._init_sent and t in ("agent_start", "message_end"):
            out.append(self._init())
        if t == "message_end":
            msg = ev.get("message") or {}
            role = msg.get("role")
            if role == "assistant":
                out.extend(self._assistant(msg))
            elif role == "toolResult":
                out.append({"type": "user", "message": {"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": msg.get("toolCallId"),
                    "content": _text_of(msg.get("content")), "is_error": bool(msg.get("isError"))}]}})
        elif t in ("tool_execution_start", "tool_execution_end") and ev.get("parentToolCallId"):
            out.extend(self._nested(ev))
        elif t == "auto_retry_end" and ev.get("success") is False:
            self._terminal_error = f"provider retries exhausted: {str(ev.get('finalError') or '')[:300]}"
        elif t == "agent_settled":
            self.settled = True
            if ev.get("aborted"):
                self._terminal_error = self._terminal_error or "the agent was aborted"
        return out

    def _nested(self, ev: dict) -> list[dict]:
        """A tool a codemode script called. Pi's json stream has it only as tool_execution_start/end with a
        parentToolCallId (no message of its own: the model saw the script's output, not this call). Written
        out as its own tool_use / tool_result pair, marked with the parent, so every reader that counts
        `mcp__fleetlens__*` calls — the discovery check, run_metrics, the trace — sees it as on Claude."""
        name = str(ev.get("toolName") or "")
        parent = ev.get("parentToolCallId")
        if ev.get("type") == "tool_execution_start":
            return [{"type": "assistant", "parent_tool_use_id": parent, "message": {
                "model": self.model, "content": [{
                    "type": "tool_use", "id": ev.get("toolCallId"), "name": PI_TO_CLAUDE_TOOL.get(name, name),
                    "input": claude_tool_input(name, ev.get("args"), self.cwd), **tool_metadata(name)}]}}]
        result = ev.get("result")
        content = result.get("content") if isinstance(result, dict) else result
        return [{"type": "user", "parent_tool_use_id": parent, "message": {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": ev.get("toolCallId"), "content": _text_of(content),
            "is_error": bool(ev.get("isError"))}]}}]

    def _assistant(self, msg: dict) -> list[dict]:
        self.turns += 1
        self.model = msg.get("model") or self.model
        u = msg.get("usage") or {}
        self.cost += float(((u.get("cost") or {}).get("total")) or 0)
        self.usage["input_tokens"] += int(u.get("input") or 0)
        self.usage["output_tokens"] += int(u.get("output") or 0)
        self.usage["cache_read_input_tokens"] += int(u.get("cacheRead") or 0)
        self.usage["cache_creation_input_tokens"] += int(u.get("cacheWrite") or 0)
        stop = str(msg.get("stopReason") or "")
        if stop in BAD_STOP_REASONS:
            detail = str(msg.get("errorMessage") or "")[:300]
            self._assistant_error = f"assistant stopReason={stop}: {detail}".rstrip(": ")
        elif stop in {"stop", "toolUse"}:
            # Pi retains failed attempts in the stream before retry/overflow recovery. Only an
            # authoritative successful assistant message clears that attempt's error, not the
            # retry-success notification (Pi also emits that after length/aborted responses).
            # Exhausted retries and a terminal abort remain failures regardless of later messages.
            self._assistant_error = ""
        content = []
        for b in msg.get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and str(b.get("text") or "").strip():
                content.append({"type": "text", "text": b["text"]})
                self.final_text = b["text"]
            elif b.get("type") == "toolCall":
                name = str(b.get("name") or "")
                content.append({"type": "tool_use", "id": b.get("id"), "name": PI_TO_CLAUDE_TOOL.get(name, name),
                                "input": claude_tool_input(name, b.get("arguments"), self.cwd), **tool_metadata(name)})
        if not content:
            return []
        return [{"type": "assistant", "message": {"model": self.model, "content": content}}]

    def result(self, cost: float | None = None, error: str = "") -> dict:
        """The terminal Claude `result` event. A stream without `agent_settled` did not finish."""
        err = error or self.error or ("" if self.settled else "the Pi stream ended without agent_settled "
                                                             "(crashed, killed or truncated)")
        return {"type": "result", "subtype": "success" if not err else "error_during_execution",
                "is_error": bool(err), "session_id": self.session_id, "engine": "axon", "model": self.model,
                "total_cost_usd": round(self.cost if cost is None else cost, 6), "num_turns": self.turns,
                "result": err or self.final_text, "usage": dict(self.usage)}


# ---- the context layer as the agent will see it ---------------------------------------------------------

#: exposures whose tools the model reaches only through a codemode script (`deferred` too: codemode scripts
#: call deferred tools as well, mcp.md "Control tool exposure"). Pi accepts `codemode-deferred` as an alias.
_CODEMODE_EXPOSURES = {"codemode", "codemode-deferred", "deferred"}

CODEMODE_NOTE = (
    "\n\nHow to call {server}: its tools are reached through the `codemode` tool, not called by name. Write a "
    "short script that calls them as `await tools.mcp__{server}__<tool>({{...}})` (for example "
    "`tools.mcp__{server}__find_symbol({{query: \"...\"}})`) and `return` only what you need from the results. "
    "Several calls may go in one script. Everything above that names an `mcp__{server}__*` tool means this."
)


def _user_mcp_entry(server: str) -> dict | None:
    """The operator's own `server` entry in Axon's user-level mcp.json, or None. Read-only: never written."""
    path = axon_agent_dir() / "mcp.json"
    try:
        entry = (json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}).get(server)
    except (OSError, ValueError, AttributeError):
        return None
    return entry if isinstance(entry, dict) else None


_RE_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _resolve_headers(headers) -> tuple[dict | None, str]:
    """(headers as Pi will send them, "") — or (None, why) when Python cannot know them.

    Pi resolves `${NAME}` from the environment, and a value that is wholly `!command` by running it (mcp.md,
    "MCP servers"). The first is resolved here the same way; a command is not run: O1 does not execute what
    an operator's config names, so that server is reported as not verified rather than guessed at."""
    if headers is None:
        return {}, ""
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        return None, "its headers are not plain strings"
    out = {}
    for key, value in headers.items():
        if value.startswith("!"):
            return None, f"its {key} header runs a command (`!…`), which O1 does not run"
        missing = [n for n in _RE_ENV.findall(value) if n not in os.environ]
        if missing:
            return None, f"its {key} header needs ${{{missing[0]}}}, which is not set here"
        out[key] = _RE_ENV.sub(lambda m: os.environ[m.group(1)], value)
    return out, ""


def _tool_exposures(entry: dict, tools) -> dict[str, str]:
    """Each tool's exposure under an mcp.json entry, as Pi decides it: an exact `toolExposure` key, else the
    first matching pattern (`*` = any characters), else the server's `exposure` (default `codemode`)."""
    server = str(entry.get("exposure") or "codemode")
    rules = entry.get("toolExposure") if isinstance(entry.get("toolExposure"), dict) else {}
    patterns = [(re.compile("^" + ".*".join(map(re.escape, str(k).split("*"))) + "$"), str(v))
                for k, v in rules.items() if "*" in str(k)]
    out = {}
    for t in tools:
        if t in rules:
            out[t] = str(rules[t])
        else:
            out[t] = next((v for rx, v in patterns if rx.match(t)), server)
    return out


def context_access(cfg) -> dict:
    """How the stage's agents will reach the context layer (fleetlens) on Axon, before one is started.

    O1 registers fleetlens for each session with `direct` exposure (rfc-tools.js), but Pi lets a
    file-configured server of the same name win over an extension's registration (mcp.md "Register MCP
    servers from extensions"). So an operator who added fleetlens to Axon for their own use gets THEIR entry,
    with its exposure — `codemode` when unset — and its URL and token (issue #16).

    `tools` and `exposures` list only visible, approved operations; `exposures` also retains their individual modes.
    `mode` summarizes access as direct, codemode or off. `source` is o1 or axon. `spec` is the
    server the agent will talk to, for the health check; None with `unverified` saying why when Python cannot
    know its headers (or it is not an HTTP server).
    """
    from .investigate.agent import CONTEXT_TOOLS
    from .scope.context import SERVER, spec_of

    o1 = spec_of(cfg)
    entry = _user_mcp_entry(SERVER)
    where = str(axon_agent_dir() / "mcp.json")
    if entry is None:
        return {"mode": "direct" if o1 else "off", "source": "o1", "tools": list(CONTEXT_TOOLS) if o1 else [],
                "spec": o1, "unverified": "", "exposures": dict.fromkeys(CONTEXT_TOOLS, "direct") if o1 else {},
                "note": "" if o1 else f"not configured (config.json MCP.mcpServers.{SERVER})"}
    headers, why = _resolve_headers(entry.get("headers"))
    if not entry.get("url"):
        why = why or "it is not an HTTP server"
    spec = {"url": entry["url"], "headers": headers} if entry.get("url") and headers is not None else None
    base = {"source": "axon", "spec": spec, "unverified": "" if spec else why, "tools": [], "exposures": {}}
    if entry.get("enabled") is False:
        return {**base, "mode": "off", "note": f"your Axon entry for {SERVER} ({where}) is disabled, and it "
                                               f"replaces O1's — enable it, or remove it so O1's is used"}
    exposures = _tool_exposures(entry, CONTEXT_TOOLS)
    shown = {t: e for t, e in exposures.items() if e != "hidden"}
    if not shown:
        return {**base, "mode": "off", "note": f"your Axon entry for {SERVER} ({where}) hides every tool, and "
                                               f"it replaces O1's — change its exposure, or remove it"}
    odd = sorted({e for e in shown.values() if e != "direct" and e not in _CODEMODE_EXPOSURES})
    if odd:
        return {**base, "mode": "off", "note": f"your Axon entry for {SERVER} has exposure {odd[0]!r}, which O1 "
                                               f"does not support — use direct or codemode"}
    mode = "codemode" if any(e in _CODEMODE_EXPOSURES for e in shown.values()) else "direct"
    some = "" if len(shown) == len(exposures) else f", {len(shown)} of {len(exposures)} tools"
    how = "through codemode" if mode == "codemode" else "direct"
    return {**base, "mode": mode, "tools": list(shown), "exposures": shown, "note": f"{how} (your {where} entry{some})"}


def context_health(
    cfg, health=None, spec_of=None, *, strict: bool = False, access: dict | None = None,
) -> tuple[bool, str]:
    """The Scope/doctor health check on Axon: the server the agents will ACTUALLY talk to (the operator's own
    entry when it wins over O1's), plus whether they can reach its tools at all, in one line.

    When Python cannot know that entry's headers it never checks O1's server in its place (that would vouch
    for a server the agents do not use). `strict` (doctor) reports it as a problem to look at; Scope goes on,
    saying it is not verified — the discovery agent's zero-lookup check still catches a layer that is down."""
    if health is None or spec_of is None:
        from .scope.context import health, spec_of
    access = context_access(cfg) if access is None else access
    if access["mode"] == "off":
        return False, access["note"]
    if access["spec"] is None:
        why = f"your Axon entry for fleetlens could not be checked: {access['unverified']}"
        return (False, why) if strict else (True, f"not verified ({why}) · agent access: {access['note']}")
    ok, why = health(access["spec"])
    return ok, f"{why} · agent access: {access['note'] or 'direct'}" if ok else why


_BINDINGS: dict[Path, Binding] = {}
_BINDINGS_LOCK = threading.Lock()


def _fleetlens_binding(cfg, *, auto: bool = False, strict: bool = False) -> Binding:
    from .scope.context import spec_of

    access = context_access(cfg)
    if access["mode"] == "off":
        return Binding(None, f"{FLEETLENS.label}: {access['note']}")
    if auto and access["spec"] is None:
        return Binding(None, "FleetLens: cannot verify the Axon entry for automatic fallback — it overrides O1's "
                             "config but requires Pi to resolve its connection settings")
    ok, why = context_health(cfg, access=access, strict=strict)
    if not ok:
        return Binding(None, f"{FLEETLENS.label}: {why}")
    return Binding(FLEETLENS, f"{FLEETLENS.label} · {why}",
                   exposures={FLEETLENS.tool(op): mode for op, mode in access["exposures"].items()},
                   fleetlens_http=access["spec"],
                   fleetlens_registration=spec_of(cfg) if access["source"] == "o1" else None)


def _mind1_binding(cfg) -> Binding:
    from .mind1 import probe

    if _user_mcp_entry(MIND1.server) is not None:
        return Binding(None, "Mind1: your Axon mcp.json shadows the managed 'litellm' server — remove that "
                             "entry or select fleetlens explicitly", fatal=True)
    s = settings(cfg)
    if os.environ.get("RFC_AGENT_NO_REAL_CLAUDE") and Path(s["bin"]).name == "axon" and not Path(s["bin"]).is_file():
        return Binding(None, "Mind1: test guard — not launching Axon")
    return probe(bin=s["bin"], provider=s["provider"], model=gateway_model(_STAGE_MODELS[-1], cfg))


def _select_context(cfg, choice: str, *, strict: bool = False) -> Binding:
    if choice == FLEETLENS.name:
        return _fleetlens_binding(cfg, strict=strict)
    mind1 = _mind1_binding(cfg)
    if mind1.backend or mind1.fatal:
        return mind1
    if choice == MIND1.name:
        return replace(mind1, fatal=True)
    fallback = _fleetlens_binding(cfg, auto=True)
    if fallback.backend:
        return replace(fallback, why=f"{fallback.why} (fallback: {mind1.why})")
    return Binding(None, f"{mind1.why}; {fallback.why}")


def resolve_context(cfg, run_dir: Path | None = None, *, strict: bool = False) -> Binding:
    """Share one Axon resolution across Scope and later Axon stages, including worker threads.

    On resume recheck the selected backend, not whichever backend is currently preferred. Persist only
    non-secret names and exposures; the current invocation reconstructs the binding using Axon/config.
    """
    try:
        choice = context_choice(cfg)
    except ValueError as exc:
        return Binding(None, str(exc), fatal=True)
    if run_dir is None:
        return _select_context(cfg, choice, strict=strict)
    key = run_dir.resolve()
    with _BINDINGS_LOCK:
        if key in _BINDINGS:
            return _BINDINGS[key]
        path = key / "logs" / "context-axon.json"
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = None
        except (ValueError, OSError):
            return Binding(None, "cannot read the saved Axon context selection; start a new run", fatal=True)
        if saved is not None and (not isinstance(saved, dict) or saved.get("backend") not in ("mind1", "fleetlens")):
            return Binding(None, "invalid saved Axon context selection; start a new run", fatal=True)
        if saved and choice not in ("auto", saved["backend"]):
            return Binding(None, f"this run selected {saved['backend']}; restart with a new run to select {choice}",
                           fatal=True)
        selected = _select_context(cfg, saved["backend"] if saved else choice)
        if saved and selected.resume_key() != saved:
            return Binding(None, f"saved Axon context ({saved['backend']}) is no longer available with the same "
                                 f"exposure: {selected.why}. Restore it or start a new run", fatal=True)
        if selected.backend and not saved:
            path.parent.mkdir(parents=True, exist_ok=True)
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(selected.resume_key()), encoding="utf-8")
            pending.replace(path)
        _BINDINGS[key] = selected
        return selected


# ---- one agent ---------------------------------------------------------------------------------------


def pi_tools(spec_tools, mcp_tools: list[str]) -> list[str]:
    out: list[str] = []
    for t in spec_tools or ():
        name = CLAUDE_TO_PI_TOOLS.get(t, t.lower())
        if name not in out:
            out.append(name)
    if any(t in out for t in ("read", "grep", "find")) and "ls" not in out:
        out.append("ls")  # Claude's Read lists directories; Pi splits that into its own tool
    return out + [t for t in mcp_tools if t not in out]


def build_argv(*, bin: str, provider: str, model: str | None, thinking: str | None, tools: list[str],
               session_dir: Path, session_id: str, resume_file: Path | None, name: str) -> list[str]:
    argv = [bin, "pi", "--mode", "json", "-p", *HERMETIC_FLAGS, "-e", str(GUARD_JS), "-e", str(RFC_TOOLS_JS)]
    if provider:
        argv += ["--provider", provider]
    if model:
        argv += ["--model", model]
    if thinking:
        argv += ["--thinking", thinking]
    argv += ["--tools", ",".join(tools)] if tools else ["--no-tools"]
    excluded = ["tool_search", "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"]
    if not any(t.startswith("mcp__") for t in tools):
        # Pi preserves MCP access if --tools contains only builtins; explicitly exclude it for these agents.
        excluded.extend(("mcp__*", "codemode"))
    argv += ["--exclude-tools", ",".join(excluded)]
    argv += ["--session-dir", str(session_dir)]
    argv += ["--session", str(resume_file)] if resume_file else ["--session-id", session_id]
    argv += ["--name", name]
    _assert_known_flags(argv[1:])  # argv[0] is the launcher; Pi ignores unknown flags silently
    return argv


def build_env(*, run_dir: Path, spec, counter: Path, tools_cfg: Path, denials: Path, granted: list[str],
              hook_env: dict[str, str]) -> dict[str, str]:
    env = {**os.environ, **hook_env}
    env["RFC_TOOLS_CONFIG"] = str(tools_cfg)
    env["HARNESS_POLICY_CMD"] = json.dumps(policy_cmd())
    env["HARNESS_POLICY_JSON"] = json.dumps({
        "cwd": str(run_dir), "writable_roots": [str(run_dir)], "readable_roots": [], "readonly_shell": True,
        "disabled_tools": [], "granted_tools": granted,
    })
    env["HARNESS_DENIALS_PATH"] = str(denials)
    env["HARNESS_DENIALS_ECHO"] = "0"
    # the guard and hook run `python -m harness.policy` / hook.py from the run dir: the package must import there
    parts = [str(_SRC)] + [p for p in (env.get("PYTHONPATH") or "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join(str(Path(p).resolve()) for p in parts)
    for k in ("CLAUDE_CODE_EFFORT_LEVEL", "PI_OFFLINE", "PI_CODING_AGENT_DIR"):
        env.pop(k, None)
    return env


def run(spec, prompt: str, run_dir: Path, cfg, *, resume: str | None = None, on_event=None,
        stage: str = "investigate", step: str | None = None, trace_step: str | None = None):
    """`investigate.agent.run` on Axon. Same arguments, same AgentResult, same log files.

    A gateway disconnect that outlasts Pi's own retries resumes the same Pi session (AGENT.AXON.RECONNECTS
    times, default 2) and the result covers every attempt: cost, time and tool calls add up."""
    res = _run_once(spec, prompt, run_dir, cfg, resume=resume, on_event=on_event, stage=stage, step=step,
                    trace_step=trace_step)
    tries = settings(cfg)["reconnects"]
    while tries > 0 and not res.ok and disconnected(res.error) and res.session_id:
        tries -= 1
        if on_event:
            on_event(spec.label, "text", {"text": f"gateway disconnected — resuming session {res.session_id}"})
        nxt = _run_once(spec, RECONNECT_PROMPT, run_dir, cfg, resume=res.session_id, on_event=on_event, stage=stage,
                        step=f"{step or ('fix' if resume else 'run')}-reconnect", trace_step=trace_step)
        if nxt.error.startswith("axon: no saved Pi session"):
            break  # nothing to resume: the caller's own fallback (a cold rerun) is all that is left
        nxt.cost_usd += res.cost_usd
        nxt.seconds = round(nxt.seconds + res.seconds, 1)
        nxt.tool_calls += res.tool_calls
        nxt.rate_limited += res.rate_limited
        nxt.extra["reconnects"] = res.extra.get("reconnects", 0) + 1
        res = nxt
    return res


def _run_once(spec, prompt: str, run_dir: Path, cfg, *, resume: str | None = None, on_event=None,
              stage: str = "investigate", step: str | None = None, trace_step: str | None = None):
    from . import observe
    from .investigate import agent as ag

    run_dir = run_dir.resolve()
    s = settings(cfg)
    if os.environ.get("RFC_AGENT_NO_REAL_CLAUDE") and Path(s["bin"]).name == "axon" and not Path(s["bin"]).is_file():
        raise RuntimeError("test guard: refusing to start the real `axon` (RFC_AGENT_NO_REAL_CLAUDE is set) — "
                           "set AGENT.AXON.BIN to a fake")
    logs = run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    attempt = step or ("fix" if resume else "run")
    stream_path = logs / f"{stage}.{spec.label}.{attempt}.stream.jsonl"
    n = 2
    while stream_path.exists():
        stream_path = logs / f"{stage}.{spec.label}.{attempt}.{n}.stream.jsonl"
        n += 1
    base = stream_path.name.removesuffix(".stream.jsonl")
    counter = logs / f"investigate.{spec.label}.calls"
    if not resume:
        counter.write_text("0")

    session_dir = logs / "pi-sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    session_id = resume or str(uuid.uuid4())
    resume_file = None
    res = ag.AgentResult(label=spec.label, ok=False, stream=str(stream_path))
    if resume:
        found = _session_file(session_dir, resume)
        if not found.exists():
            # the Claude path fails the same way when a session is gone; every caller then reruns cold
            res.error = f"axon: no saved Pi session {resume} under {session_dir} — cannot resume"
            stream_path.write_text("", encoding="utf-8")
            return res
        resume_file = found

    binding = resolve_context(cfg, run_dir) if spec.use_context else Binding(None, "")
    if binding.fatal:
        res.error = f"context layer unavailable: {binding.why}"
        stream_path.write_text(json.dumps({"type": "result", "is_error": True, "result": res.error}) + "\n",
                               encoding="utf-8")
        return res
    backend = binding.backend
    if backend == MIND1:
        # Pre-#24 Pi sessions have FleetLens instructions. Send those through the caller's cold-rerun path.
        marker = logs / "mind1-sessions" / Path(session_id).name
        if resume and not marker.is_file():
            res.error = "axon: saved lead was not started with Mind1 — restart the agent with the current tools"
            stream_path.write_text("", encoding="utf-8")
            return res
        if not resume:
            marker.parent.mkdir(exist_ok=True)
            marker.touch()
    granted = list(binding.exposures)
    if binding.codemode:
        # The script runner is bounded by the same tool allowlist.
        granted.append("codemode")
    if not resume and backend:
        # The prompts name Mind1's own tools (mcp__mind1__*); the note maps them to this backend's names.
        if backend == MIND1 or MIND1_MCP.prefix in prompt:
            prompt = binding.prompt_note().strip() + "\n\n" + prompt
        if backend != MIND1 and binding.codemode:
            prompt += CODEMODE_NOTE.format(server=backend.server)
    tools_cfg = write_tools_config(
        logs / f"{base}.rfc-tools.json",
        mcp={FLEETLENS.server: binding.fleetlens_registration} if binding.fleetlens_registration else {},
        hook_cmd=[sys.executable, str(ag.HOOK)],
        threshold_compaction=s["threshold_compaction"],
    )
    model = gateway_model(spec.model, cfg)
    argv = build_argv(bin=s["bin"], provider=s["provider"], model=model, thinking=thinking_for(spec.effort),
                      tools=pi_tools(spec.builtin_tools, granted), session_dir=session_dir,
                      session_id=session_id, resume_file=resume_file, name=f"{stage}.{spec.label}.{attempt}")
    env = build_env(run_dir=run_dir, spec=spec, counter=counter, tools_cfg=tools_cfg,
                    denials=logs / f"{base}.denials.jsonl", granted=granted, hook_env={
                        "INVESTIGATE_RUN_DIR": str(run_dir),
                        "INVESTIGATE_WRITE_ALLOW": ",".join(spec.write_allow),
                        "INVESTIGATE_CHECK_FILES": ",".join(spec.check_files),
                        "INVESTIGATE_COUNTER": str(counter),
                        "INVESTIGATE_CALL_BUDGET": str(spec.call_budget),
                    })

    trace = observe.agent_started(spec.label, stage=stage, step=trace_step or attempt, model=model, prompt=prompt)
    shim = PiToClaude(session_id=session_id, model=model, cwd=run_dir, mcp=[backend.server] if backend else [])
    try:
        _run_proc(argv, prompt, run_dir, env, spec, stream_path, res, shim, session_dir, on_event, trace,
                  fresh=resume_file is None)
    finally:
        if on_event:
            on_event(spec.label, "end", {"ok": res.ok, "error": res.error, "session_id": res.session_id,
                                         "tool_calls": res.tool_calls, "seconds": res.seconds,
                                         "stage": stage, "step": attempt})
        if trace is not None:
            trace.finish(
                ok=res.ok,
                error=res.error or ("" if res.ok else "the agent did not finish"),
                model=res.extra.get("model") or model,
                output=res.final_text,
                cost_usd=res.cost_usd,
                usage=res.extra.get("usage"),
                metadata={"session_id": res.session_id, "seconds": res.seconds, "turns": res.turns,
                          "tool_calls": res.tool_calls, "rate_limited": res.rate_limited, "resumed": bool(resume),
                          "effort": spec.effort, "stream": res.stream, "engine": "axon",
                          "requested_model": spec.model, "context_backend": backend.name if backend else None},
            )
    return res


def _run_proc(argv, prompt, run_dir, env, spec, stream_path, res, shim: PiToClaude, session_dir, on_event,
              trace, *, fresh: bool = True) -> None:
    import subprocess

    from .investigate import agent as ag

    t0 = time.monotonic()
    raw_path = stream_path.with_name(stream_path.name.replace(".stream.jsonl", ".pi.jsonl"))
    err_path = stream_path.with_name(stream_path.name.replace(".stream.jsonl", ".stderr"))
    deadline = t0 + spec.timeout_s
    timed_out = False
    proc = None
    pgid = None

    def emit(out, ev: dict) -> None:
        line = json.dumps(ev, ensure_ascii=False)
        out.write(line + "\n")
        out.flush()
        ag._consume(line, res, on_event, trace, run_dir)

    with open(err_path, "w", encoding="utf-8") as err, open(stream_path, "w", encoding="utf-8") as out, \
            open(raw_path, "w", encoding="utf-8") as raw:
        try:
            proc = subprocess.Popen(argv, cwd=run_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                    env=env, start_new_session=True)
        except FileNotFoundError:
            res.error = (f"`{argv[0]}` not found — install Axon (curl --proto '=https' --tlsv1.2 -fsSL "
                         f"https://deputydev.ai/axon/install.sh | sh) or set AGENT.AXON.BIN")
            emit(out, shim.result(error=res.error))
            res.seconds = round(time.monotonic() - t0, 1)
            return
        pgid = _pgid_of(proc)
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()  # Pi reads piped stdin to EOF before it starts: it must be closed
        except BrokenPipeError:
            pass
        try:
            for line in _read_lines(proc, deadline):
                if line is None:
                    timed_out = True
                    break
                raw.write(line)
                raw.flush()
                text = line.strip()
                if not text:
                    continue
                try:
                    ev = json.loads(text)
                except ValueError:
                    continue
                for cev in shim.feed(ev):
                    emit(out, cev)
        finally:
            exit_code = None  # Pi's own exit status, when it exits by itself after its output ends
            if not timed_out:
                try:
                    exit_code = proc.wait(timeout=EXIT_GRACE_S)
                except subprocess.TimeoutExpired:
                    pass
            _kill_group(proc, pgid)
        stderr_tail = ""
        try:
            stderr_tail = err_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            pass
        error = ""
        if timed_out:
            error = f"timed out after {spec.timeout_s}s"
        elif "Extension error" in stderr_tail:
            error = ("a harness extension errored under Pi (tools fail safe to BLOCKED) — see "
                     f"{err_path.name}: {stderr_tail.strip().splitlines()[-1][:300]}")
        elif not shim.settled and not shim.error:
            last = stderr_tail.strip().splitlines()[-1][:300] if stderr_tail.strip() else "no stderr"
            error = f"axon exited {proc.returncode} without finishing: {last}"
        elif exit_code and not shim.error:
            # a finished turn, but the process failed afterwards (Pi exits 0 in --mode json even when the agent
            # errored, so a non-zero code here is the launcher or Pi itself); as the Claude path does, it fails
            last = stderr_tail.strip().splitlines()[-1][:300] if stderr_tail.strip() else "no stderr"
            error = f"axon exited {exit_code} after the turn finished: {last}"
        # the session file is authoritative (survives a torn pipe, includes compaction spend) but holds EVERY
        # turn of the session: on a resume it would re-bill the earlier invocations, so there the stream sum
        # of this invocation's messages is the honest number
        cost = session_usage_cost(_session_file(session_dir, shim.session_id)) if fresh else None
        total = float(cost.get("total")) if isinstance(cost, dict) and cost.get("total") is not None else None
        emit(out, shim.result(cost=total, error=error))
    res.seconds = round(time.monotonic() - t0, 1)
    res.session_id = shim.session_id
    res.extra["engine"] = "axon"
    if not res.error and res.extra.get("result_is_error"):
        res.error = str(res.final_text or "the agent failed")[:400]
    res.ok = not res.error


def add_engine_args(p) -> None:
    """`--engine` / `--stage-engine` on the pipeline and on every stage CLI."""
    p.add_argument("--engine", choices=ENGINES,
                   help="agent engine for every stage (default: config AGENT.ENGINE, else claude-code)")
    p.add_argument("--stage-engine", action="append", metavar="STAGE=ENGINE",
                   help="engine for one stage, e.g. review=axon (repeatable; beats --engine)")


# ---- doctor ----------------------------------------------------------------------------------------

# every model the pipeline's stages name by default (investigate/config.py, review, summarize, scope)
_STAGE_MODELS = ("claude-opus-5-5[1m]", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5-20251001")


def list_models(bin: str, timeout: int = 120) -> set[str] | None:
    """Gateway model ids `axon pi --list-models` reports, or None when it cannot be read."""
    import subprocess

    try:
        out = subprocess.run([bin, "pi", "--list-models"], capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    ids = set()
    for line in (out.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] != "provider":
            ids.add(parts[1])
    return ids or None


def doctor(cfg, *, atlassian: bool = True, context: bool = True, report=None) -> list[str]:
    """Check launcher, mapped models and optionally the RFC context layer and Atlassian. [] = ready."""
    from harness.engines.axon import AxonEngine

    s = settings(cfg)
    problems = AxonEngine(bin=s["bin"]).doctor()
    if problems and "not found" in problems[0]:
        return problems
    models = list_models(s["bin"])
    if models is None:
        problems.append("could not list gateway models (`axon pi --list-models`) — check `axon auth status`, "
                        "the VPN/Zscaler notes in the Axon user guide, then `axon doctor`")
    else:
        for m in sorted({gateway_model(x, cfg) for x in _STAGE_MODELS}):
            if m not in models:
                problems.append(f"model {m!r} is not on the gateway (available: {', '.join(sorted(models))}) — "
                                f"set config AGENT.AXON.MODELS to one of those")
    if context:
        binding = resolve_context(cfg, strict=True)
        if not binding.backend:
            problems.append(f"context layer: {binding.why}")
        elif report is not None:
            report(f"context layer: {binding.why}")
    if atlassian:
        from .scope.atlassian_axon import AxonConnectorSession

        name = s["atlassian_server"]
        state, url = AxonConnectorSession(Path("."), axon_bin=s["bin"], server=name).server_info()
        if state == "missing":
            problems.append(f"Axon has no Atlassian MCP server '{name}' (needed for a Confluence/Jira PRD) — "
                            f"`axon pi mcp add {name} --url https://mcp.atlassian.com/v2/mcp`, then "
                            f"`axon pi mcp login {name}`. A local --prd file doesn't need it")
        elif "/v1/" in url:
            problems.append(f"Axon's Atlassian MCP server '{name}' is on the deprecated v1 endpoint ({url}); rfc-agent "
                            f"needs v2 — `axon pi mcp remove {name}`, `axon pi mcp add {name} --url "
                            f"https://mcp.atlassian.com/v2/mcp`, `axon pi mcp login {name}`")
        elif state != "connected":
            problems.append(f"Axon's Atlassian MCP server '{name}' is '{state}' (needed for a Confluence/Jira PRD)"
                            f" — `axon pi mcp login {name}`. A local --prd file doesn't need it")
    return problems


RFC_COMMAND_JS = Path(__file__).resolve().parent / "axon_ext" / "rfc-command.js"
TEST_COMMAND_JS = Path(__file__).resolve().parent / "axon_ext" / "test-command.js"
EXTENSION_NAME = "rfc-agent.js"
TEST_EXTENSION_NAME = "test-agent.js"


def axon_agent_dir() -> Path:
    """Axon's user-level Pi config dir (extensions/, skills/, mcp.json): PI_CODING_AGENT_DIR, else ~/.axon/pi."""
    home = Path(os.environ.get("AXON_HOME") or Path.home() / ".axon").expanduser()
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or home / "pi").expanduser()


def extension_stub(project: Path, uv: str) -> str:
    """The file Axon loads: imports /rfc from this checkout, so a `git pull` updates it without reinstalling."""
    return (
        "// rfc-agent's /rfc command for Axon. Written by `python -m rfc_agent.axon_agent install`;\n"
        "// rerun that after moving the project. Remove this file (or run `… uninstall`) to drop /rfc.\n"
        f"import make from {json.dumps(str(RFC_COMMAND_JS))};\n"
        f"export default (pi) => make(pi, {{ project: {json.dumps(str(project))}, uv: {json.dumps(uv)} }});\n"
    )


def test_extension_stub(project: Path, uv: str) -> str:
    """The second file Axon loads: /test (the harness testing workflow) from this checkout."""
    return (
        "// test-agent's /test command for Axon. Written by `python -m rfc_agent.axon_agent install`;\n"
        "// rerun that after moving the project. Remove this file (or run `… uninstall`) to drop /test.\n"
        f"import make from {json.dumps(str(TEST_COMMAND_JS))};\n"
        f"export default (pi) => make(pi, {{ project: {json.dumps(str(project))}, uv: {json.dumps(uv)} }});\n"
    )


def install(agent_dir: Path | None = None) -> Path:
    import shutil

    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("install: uv is not on PATH (rfc-agent runs through `uv run`)")
    target = (agent_dir or axon_agent_dir()) / "extensions" / EXTENSION_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(extension_stub(_SRC.parent, uv), encoding="utf-8")
    (target.parent / TEST_EXTENSION_NAME).write_text(test_extension_stub(_SRC.parent, uv), encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:

    from .config import get_config

    p = FriendlyParser(prog="python -m rfc_agent.axon_agent")
    p.add_argument("command", choices=("doctor", "models", "engines", "install", "uninstall"))
    p.add_argument("--no-atlassian", action="store_true", help="doctor: skip the Atlassian check (local --prd file)")
    p.add_argument("--table", action="store_true", help="doctor: every check as a table row (what, PASS/FAIL, fix)")
    p.add_argument("--no-context", action="store_true", help="doctor: skip the RFC context layer check")
    args, rest = p.parse_known_args(argv)
    if args.command == "engines":
        # the engine each stage of a run with these rfc arguments will use: flags, then config, then the default
        ep = FriendlyParser(prog="python -m rfc_agent.axon_agent engines")
        add_engine_args(ep)
        eargs, _ = ep.parse_known_args(rest)
        apply_engine_args(eargs.engine, eargs.stage_engine)
        print(json.dumps({stage: engine_for(stage, get_config()) for stage in STAGE_NAMES}))
        return 0
    if rest:
        p.error(f"unrecognized arguments: {' '.join(rest)}")
    if args.command == "install":
        path = install()
        print(f"installed {path}")
        print(f"installed {path.parent / TEST_EXTENSION_NAME}")
        print("In Axon: /reload (or start a new session), then /rfc --prd <confluence url | page id | file.md>, "
              "or /test for QA cases from an RFC run")
        return 0
    if args.command == "uninstall":
        for name in (EXTENSION_NAME, TEST_EXTENSION_NAME):
            path = axon_agent_dir() / "extensions" / name
            path.unlink(missing_ok=True)
            print(f"removed {path}")
        return 0
    cfg = get_config()
    if args.command == "models":
        for m in _STAGE_MODELS:
            print(f"{m:32} -> {gateway_model(m, cfg)}")
        return 0
    if args.table:
        from . import doctor_table

        rows = doctor_table.checks(cfg, atlassian=not args.no_atlassian, context=not args.no_context)
        print(doctor_table.render(rows))
        return 1 if doctor_table.blocked(rows) else 0
    problems = doctor(cfg, atlassian=not args.no_atlassian, context=not args.no_context, report=print)
    for line in problems:
        print(f"FAIL  {line}")
    print("axon: READY" if not problems else f"axon: BLOCKED ({len(problems)} problem(s))")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
