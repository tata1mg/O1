"""Probe Mind1 through a real Axon session, without resolving any Axon credential in Python."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from harness.engines.pi import GUARD_JS, HERMETIC_FLAGS, _kill_group, policy_cmd

from .context_backend import MIND1, Binding

PROBE_JS = Path(__file__).resolve().parent / "axon_ext" / "mind1-probe.js"
PROBE_TOOL = MIND1.tool("get_index_info")
TIMEOUT_S = 60
_EXPOSURES = {"direct", "codemode", "deferred", "codemode-deferred"}


def _index_data(result: dict) -> dict | None:
    """Extract facts from the MCP result, never from an assistant summary or a path in the result."""
    fields = ("indexed_at", "build_id", "repositories")
    structured = result.get("structuredContent") or {}
    # Pi's structuredContent often wraps the entire MCP response, including its text blocks.
    candidates = [structured, structured.get("structuredContent")] if isinstance(structured, dict) else []
    for wrapper in (structured, result):
        if not isinstance(wrapper, dict):
            continue
        for block in wrapper.get("content") or []:
            try:
                candidates.append(json.loads(block.get("text") or ""))
            except (AttributeError, ValueError):
                continue
    for data in candidates:
        if isinstance(data, dict) and any(k in data for k in fields):
            return {k: data[k] for k in fields if k in data}
    return None


def _binding(inventory: dict, stdout: str, stderr: str, returncode: int) -> Binding:
    if "Extension error" in stderr:
        return Binding(None, "Mind1: a required Axon extension errored; verify your Axon/Pi version and extensions",
                       fatal=True)
    if not inventory:
        return Binding(None, "Mind1: Axon did not report its MCP inventory — check Axon sign-in and runtime")
    if not inventory.get("registered"):
        return Binding(None, "Mind1: the Axon gateway MCP server is not registered — check gateway MCP settings")
    if not inventory.get("managed"):
        return Binding(None, "Mind1: 'litellm' is not owned by Axon's LiteLLM provider", fatal=True)
    if not inventory.get("enabled"):
        return Binding(None, "Mind1: Axon disabled gateway MCP — check MCP grants, allowed network and budget")
    seen = inventory.get("tools") or {}
    exposed = {name: seen[name] for name in MIND1.tools if seen.get(name) in _EXPOSURES}
    if not seen and inventory.get("exposure") == "hidden":
        return Binding(None, "Mind1: gateway MCP exposure is hidden in Axon")
    if not seen:
        return Binding(None, "Mind1 isn't available in the Axon gateway tool list — check Mind1 grants, exposure "
                       "and connectivity, or configure direct Mind1")
    if len(exposed) != len(MIND1.tools):
        missing = ", ".join(name.removeprefix(MIND1.prefix) for name in MIND1.tools if name not in exposed)
        return Binding(None, f"Mind1: {len(exposed)}/{len(MIND1.tools)} required tools usable; "
                             f"missing/hidden: {missing}")
    if any(mode != "direct" for mode in exposed.values()) and not inventory.get("codemode"):
        return Binding(None, "Mind1: required tools need codemode, but it is unavailable", fatal=True)

    settled = False
    answered = False
    index = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "agent_settled" and not event.get("aborted"):
            settled = True
        if event.get("type") != "tool_execution_end":
            continue
        name = event.get("toolName")
        if name not in {PROBE_TOOL, "codemode"} and not event.get("isError"):
            return Binding(None, "Mind1: probe ran a tool outside its allowlist", fatal=True)
        if (name == PROBE_TOOL and not event.get("isError")
                and bool(event.get("parentToolCallId")) == (exposed[PROBE_TOOL] != "direct")):
            result = event.get("result") or {}
            details = result.get("details") or {}
            if (details.get("server") not in (None, MIND1.server)
                    or details.get("tool") not in (None, "mind1-get_index_info")):
                return Binding(None, "Mind1: the probe used an unexpected upstream tool", fatal=True)
            if not result.get("isError") and (result.get("content") or result.get("structuredContent")):
                answered = True
                index = _index_data(result)
    if returncode or not settled or not answered:
        return Binding(None, "Mind1: Axon listed the tools, but get_index_info did not answer the probe")
    mode = "codemode" if all(v != "direct" for v in exposed.values()) else (
        "direct" if all(v == "direct" for v in exposed.values()) else "direct + codemode")
    return Binding(MIND1, f"{MIND1.label} · {len(exposed)}/{len(MIND1.tools)} tools · get_index_info answered · "
                          f"agent access: {mode}", exposures=exposed, index=index)


def probe(*, bin: str, provider: str, model: str | None) -> Binding:
    """One bounded no-session turn; use only sanitized inventory and the actual tool execution event."""
    with tempfile.TemporaryDirectory(prefix="rfc-mind1-") as folder:
        inventory = Path(folder) / "inventory.json"
        env = {**os.environ, "RFC_MIND1_INVENTORY": str(inventory), "RFC_MIND1_TOOLS": json.dumps(MIND1.tools),
               "HARNESS_POLICY_CMD": json.dumps(policy_cmd()), "HARNESS_POLICY_JSON": json.dumps({
                   "cwd": folder, "writable_roots": [folder], "readable_roots": [], "readonly_shell": True,
                   "granted_tools": [PROBE_TOOL, "codemode"],
               }), "HARNESS_DENIALS_PATH": str(Path(folder) / "denials.jsonl")}
        for key in ("PI_OFFLINE", "PI_CODING_AGENT_DIR", "RFC_TOOLS_CONFIG"):
            env.pop(key, None)
        argv = [bin, "pi", "--mode", "json", "-p", "--no-session", *HERMETIC_FLAGS,
                "-e", str(GUARD_JS), "-e", str(PROBE_JS), "--provider", provider, "--thinking", "off",
                "--tools", ",".join((*MIND1.tools, "codemode")),
                "--exclude-tools", "tool_search,list_mcp_resources,list_mcp_resource_templates,read_mcp_resource"]
        if model:
            argv += ["--model", model]
        prompt = (f"Call get_index_info exactly once. If declared directly call {PROBE_TOOL} with {{}}. "
                  "Otherwise use codemode with `await tools.mcp__litellm__mind1_get_index_info({}); "
                  "return 'checked';`. "
                  "Then reply 'done' without repeating any data. Call no other tools.")
        try:
            with subprocess.Popen(argv, env=env, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
                try:
                    stdout, stderr = proc.communicate(prompt, timeout=TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    _kill_group(proc, proc.pid)
                    return Binding(None, f"Mind1: Axon probe timed out after {TIMEOUT_S}s")
        except OSError:
            return Binding(None, f"Mind1: could not start {bin} — check AGENT.AXON.BIN")
        try:
            data = json.loads(inventory.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return _binding(data, stdout, stderr, proc.returncode)
