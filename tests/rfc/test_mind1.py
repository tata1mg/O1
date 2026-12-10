"""Issue #24: selection, discovery, grants, mixed engines and headless probe result handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rfc_agent import axon_agent as ax
from rfc_agent import mind1, run_metrics
from rfc_agent.context_backend import MIND1, MIND1_DIRECT, Binding
from rfc_agent.investigate import agent, repo_info
from rfc_agent.scope import context

FAKE = Path(__file__).parents[1] / "fixtures" / "axon" / "fake_axon.py"


class Cfg(dict):
    pass


@pytest.fixture(autouse=True)
def fresh_axon(monkeypatch, tmp_path):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "axon-home"))
    monkeypatch.delenv(ax.ENGINE_ENV, raising=False)
    monkeypatch.delenv(ax.STAGE_ENGINES_ENV, raising=False)


def _inventory(mode="codemode", **extra):
    return {"registered": True, "enabled": True, "managed": True, "codemode": mode != "direct",
            "tools": dict.fromkeys(MIND1.tools, mode), **extra}


def _jsonlines(*events):
    return "\n".join(json.dumps(ev) for ev in events)


def _result_event(name, *, nested=True, error=False, content=None):
    return {"type": "tool_execution_end", "toolName": name, "toolCallId": "cm/1", "isError": error,
            "result": {"content": [{"type": "text", "text": json.dumps(content or {"build_id": "build"})}]},
            **({"parentToolCallId": "cm"} if nested else {})}


def _probe_stream(*events):
    return _jsonlines(*events, {"type": "agent_settled"})


@pytest.mark.parametrize("mode", ["direct", "codemode", "deferred"])
def test_probe_requires_the_tool_result_in_the_effective_exposure(mode):
    event = _result_event(mind1.PROBE_TOOL, nested=mode != "direct")
    binding = mind1._binding(_inventory(mode), _probe_stream(event), "", 0)
    assert binding.backend == MIND1 and binding.index == {"build_id": "build"}
    assert binding.codemode == (mode != "direct")
    assert "15/15 tools" in binding.why
    event["parentToolCallId"] = None if mode != "direct" else "cm"
    assert not mind1._binding(_inventory(mode), _probe_stream(event), "", 0).backend


def test_probe_does_not_trust_the_model_or_accept_failed_or_wrong_calls():
    okay = {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "OK"}]}}
    assert not mind1._binding(_inventory(), _probe_stream(okay), "", 0).backend
    assert not mind1._binding(_inventory(), _probe_stream(_result_event(mind1.PROBE_TOOL, error=True)), "", 0).backend
    other = _result_event("mcp__litellm__other-example")
    assert mind1._binding(_inventory(), _probe_stream(other), "", 0).fatal
    assert mind1._binding(_inventory(), "", "Extension error", 1).fatal


@pytest.mark.parametrize("extra, message", [
    ({"enabled": False}, "disabled gateway MCP"),
    ({"tools": {}}, "isn't available in the Axon gateway tool list"),
    ({"tools": {}, "exposure": "hidden"}, "gateway MCP exposure is hidden"),
    ({"codemode": False}, "codemode, but it is unavailable"),
    ({"tools": {mind1.PROBE_TOOL: "codemode"}}, "1/15 required tools usable"),
    ({"registered": False}, "is not registered"),
])
def test_probe_failure_messages(extra, message):
    assert message in mind1._binding(_inventory(**extra), "", "", 0).why


def test_auto_fallback_is_verified_and_pinned_across_resume(monkeypatch, tmp_path):
    cfg = Cfg({"MCP": {"mcpServers": {"mind1": {"url": "https://mind1.example/mcp"}}}})
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: Binding(None, "Mind1 missing"))
    checked = []
    monkeypatch.setattr(context, "health", lambda spec: (checked.append(spec["url"]) is None, "checked"))
    first = ax.resolve_context(cfg, tmp_path)
    assert first.backend == MIND1_DIRECT and "fallback: Mind1 missing" in first.why
    saved = json.loads((tmp_path / "logs" / "context-axon.json").read_text())
    assert saved["backend"] == "mind1-direct"
    assert set(saved["exposures"]) == set(MIND1_DIRECT.tools)
    assert len(checked) == 1
    assert ax.resolve_context(cfg, tmp_path) is first  # one check for the entire invocation
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: pytest.fail("resume tried preferred backend"))
    monkeypatch.setattr(ax, "_BINDINGS", {})
    assert ax.resolve_context(cfg, tmp_path).backend == MIND1_DIRECT
    assert len(checked) == 2
    monkeypatch.setattr(ax, "_BINDINGS", {})
    cfg["AGENT.AXON"] = {"CONTEXT": "mind1"}
    assert ax.resolve_context(cfg, tmp_path).fatal


def test_explicit_mind1_direct_skips_the_gateway(monkeypatch):
    spec = {"url": "https://mind1.1mg.com/mcp"}
    cfg = Cfg({"AGENT.AXON": {"CONTEXT": "mind1-direct"}, "MCP": {"mcpServers": {"mind1": spec}}})
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: pytest.fail("explicit direct probed the gateway"))
    monkeypatch.setattr(context, "health", lambda checked: (checked == spec, "checked"))
    binding = ax.resolve_context(cfg)
    assert binding.backend == MIND1_DIRECT
    assert binding.direct_registration == spec
    assert "mcp__mind1__get_index_info" in binding.exposures
    assert "mcp__litellm__mind1_get_index_info" not in binding.exposures


def test_auto_does_not_verify_a_different_mind1_server(monkeypatch):
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: Binding(None, "no Mind1 grant"))
    monkeypatch.setattr(ax, "context_access", lambda _: {"mode": "direct", "source": "axon", "spec": None})
    monkeypatch.setattr(ax, "context_health", lambda *a, **k: pytest.fail("wrong server health check"))
    binding = ax.resolve_context(Cfg())
    assert not binding.backend and "cannot verify the Axon entry for automatic fallback" in binding.why


def test_explicit_mind1_and_containment_failures_do_not_fall_back(monkeypatch):
    monkeypatch.setattr(ax, "_direct_mind1_binding", lambda _: pytest.fail("unexpected fallback"))
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: Binding(None, "no grant"))
    assert ax.resolve_context(Cfg({"AGENT.AXON": {"CONTEXT": "mind1"}})).fatal
    monkeypatch.setattr(ax, "_mind1_binding", lambda _: Binding(None, "containment failed", fatal=True))
    assert ax.resolve_context(Cfg()).fatal


def _fake_axon(monkeypatch, tmp_path, mode="codemode"):
    monkeypatch.setenv("FAKE_AXON_MIND1", json.dumps(_inventory(mode)))
    event = _result_event(mind1.PROBE_TOOL, nested=mode != "direct")
    monkeypatch.setenv("FAKE_AXON_MIND1_STREAM", _probe_stream(event))
    monkeypatch.setenv("FAKE_AXON_ARGV", str(tmp_path / "argv.json"))
    return Cfg({"AGENT.ENGINE": "axon", "AGENT.AXON": {"BIN": str(FAKE)}})


def test_scope_discovers_repos_with_gateway_and_no_direct_entry(tmp_path, monkeypatch):
    cfg = _fake_axon(monkeypatch, tmp_path)
    tool = MIND1.tool("get_service_graph")
    text = json.dumps({"services": [{"service": "inventory", "tier": "changes", "why": "uses its API"}]})
    source = _jsonlines(
        {"type": "tool_execution_start", "toolName": tool, "toolCallId": "cm/1", "parentToolCallId": "cm"},
        _result_event(tool), {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                               "content": [{"type": "text", "text": text}]}},
        {"type": "agent_settled"})
    fixture = tmp_path / "native.jsonl"
    fixture.write_text(source + "\n")
    monkeypatch.setenv("FAKE_AXON_STREAM", str(fixture))
    monkeypatch.setattr(context, "prd_mentioned", lambda *a: [])
    monkeypatch.setattr(context, "_repo_for", lambda root, svc, aliases, cfg: svc)
    binding = ax.resolve_context(cfg, tmp_path)
    assert binding.backend == MIND1
    meta = {}
    repos = context.gather(cfg, None, True, "scenario", tmp_path, [], meta=meta, log_dir=tmp_path / "logs")
    assert [r["repo"] for r in repos] == ["inventory"]
    assert meta["discovery"]["lookups"] == 1
    logs = tmp_path / "logs"
    assert not (logs / "scope.discovery.mcp.json").exists()
    native = logs / "scope.discovery.run.pi.jsonl"
    stream = logs / "scope.discovery.run.stream.jsonl"
    assert native.read_text() == fixture.read_text()
    assert tool in stream.read_text() and '"context_backend": "mind1"' in stream.read_text()
    assert run_metrics.scan_stream(stream)["context_calls"] == 1
    args = json.loads((tmp_path / "argv.json").read_text())
    argv = args["argv"]
    allowed = set(MIND1.tools) | {"codemode"}
    assert set(argv[argv.index("--tools") + 1].split(",")) == allowed
    assert set(json.loads(args["env"]["HARNESS_POLICY_JSON"])["granted_tools"]) == allowed
    assert json.loads(Path(args["env"]["RFC_TOOLS_CONFIG"]).read_text())["mcp"] == {}
    assert "tools.mcp__litellm__mind1_find_symbol" in args["prompt"]


@pytest.mark.parametrize("use_context", [False, True])
def test_axons_direct_mode_and_no_context_stage(use_context, monkeypatch, tmp_path):
    cfg = _fake_axon(monkeypatch, tmp_path, "direct")
    spec = agent.AgentSpec("stage", "sonnet", None, ("Read",), (), use_context=use_context)
    assert agent.run(spec, "prompt", tmp_path, cfg, stage="review").ok
    args = json.loads((tmp_path / "argv.json").read_text())
    argv = args["argv"]
    allowed = set(argv[argv.index("--tools") + 1].split(","))
    assert "codemode" not in allowed
    assert allowed == ({"read", "ls"} | (set(MIND1.tools) if use_context else set()))
    if not use_context:
        assert {"codemode", "mcp__*"} <= set(argv[argv.index("--exclude-tools") + 1].split(","))
        assert not (tmp_path / "logs" / "context-axon.json").exists()


def test_mixed_engines_and_index_facts(monkeypatch):
    monkeypatch.setenv(ax.ENGINE_ENV, "axon")
    monkeypatch.setenv(ax.STAGE_ENGINES_ENV, '{"investigate":"claude-code"}')
    assert context._on_axon(Cfg()) and ax.engine_for("investigate", Cfg()) == "claude-code"
    monkeypatch.setenv(ax.STAGE_ENGINES_ENV, '{"scope":"claude-code"}')
    assert not context._on_axon(Cfg()) and ax.engine_for("investigate", Cfg()) == "axon"
    scope = {"repos": [{"repo": "svc", "sha": "sha1"}, {"repo": "other"}]}
    assert repo_info.mind1_index_info(None, scope)["svc"] == {"code_index": None, "age_note": "unknown"}
    info = repo_info.mind1_index_info({"repositories": {"Svc": "sha1"}, "indexed_at": "2026-11-25 04:32:10"}, scope)
    assert info["svc"]["age_note"] == "index matches the snapshot commit"
    assert info["other"]["age_note"] == "unknown"


@pytest.mark.parametrize("engine", ["axon", "claude-code"])
def test_investigate_reads_index_facts_from_the_stage_engine(engine, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from rfc_agent.investigate import cli

    cfg = _fake_axon(monkeypatch, tmp_path)
    cfg["AGENT.STAGE_ENGINES"] = {"investigate": engine}
    (tmp_path / "scope.json").write_text(json.dumps({"repos": [{"repo": "svc"}]}))
    run = cli.Run(tmp_path, cfg, {"SCREENS_PER_READER": 1}, SimpleNamespace(fresh=False))
    monkeypatch.setattr(run, "_render", lambda *_: None)
    monkeypatch.setattr(cli.ui, "plan_readers", lambda *_: [])
    used = []
    if engine == "axon":
        monkeypatch.setattr(repo_info, "index_info", lambda *_: pytest.fail("gateway ran the direct HTTP probe"))
    else:
        monkeypatch.setattr(ax, "_mind1_binding", lambda *_: pytest.fail("Claude tried the Axon gateway"))
        monkeypatch.setattr(repo_info, "index_info", lambda *a: (used.append(a[0]) or {
            "svc": {"code_index": False, "age_note": "unknown"}}))
    run.step_1b({}, {})
    facts = json.loads((run.work / "index_age.json").read_text())
    assert facts["svc"]["code_index"] is (None if engine == "axon" else False)
    assert used == ([] if engine == "axon" else [None])


def test_doctor_reports_fallback_and_can_skip_rfc_context(monkeypatch):
    from harness.engines.axon import AxonEngine

    monkeypatch.setattr(AxonEngine, "doctor", lambda _: [])
    monkeypatch.setattr(ax, "list_models", lambda _: {ax.gateway_model(m, Cfg()) for m in ax._STAGE_MODELS})
    monkeypatch.setattr(
        ax, "resolve_context", lambda _, *, strict: Binding(MIND1_DIRECT, "Mind1 direct (fallback: no gateway grant)"),
    )
    reports = []
    assert ax.doctor(Cfg(), atlassian=False, report=reports.append) == []
    assert reports == ["context layer: Mind1 direct (fallback: no gateway grant)"]
    monkeypatch.setattr(ax, "resolve_context", lambda _, *, strict: Binding(None, "Axon disabled gateway MCP"))
    assert ax.doctor(Cfg(), atlassian=False) == ["context layer: Axon disabled gateway MCP"]
    assert ax.doctor(Cfg(), atlassian=False, context=False) == []


def test_health_only_is_not_discovery_evidence():
    calls = {k: {"name": name, "output": "ok"} for k, name in enumerate((
        mind1.PROBE_TOOL, "mcp__litellm__mind1_unapproved", "mcp__litellm__other-new", "codemode"))}
    assert context.successful_lookups(calls) == 0
