"""Which engine and launcher a run is labelled with (rfc_agent.engine_label), and the completed-run trace link."""

from __future__ import annotations

import json

import pytest

from harness import trace_link
from rfc_agent import engine_label


class Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RFC_AGENT_ENGINE", "RFC_AGENT_STAGE_ENGINES", engine_label.LAUNCHER_ENV):
        monkeypatch.delenv(k, raising=False)


def test_a_run_with_no_engine_flag_starts_on_claude_code():
    engines = engine_label.from_argv(["--prd", "x"], Cfg(), "rfc")
    assert set(engines.values()) == {"claude-code"}
    assert engine_label.tags(engines.values()) == ["engine:claude-code"]


def test_engine_flag_sets_every_stage():
    engines = engine_label.from_argv(["--prd", "x", "--engine", "axon"], Cfg(), "rfc")
    assert set(engines.values()) == {"axon"}
    assert engine_label.compact(engines) == "axon"


def test_a_stage_override_makes_the_run_mixed_and_is_named_in_the_metadata():
    engines = engine_label.from_argv(["--engine=axon", "--stage-engine", "review=claude-code"], Cfg(), "rfc")
    assert engines["review"] == "claude-code" and engines["scope"] == "axon"
    assert engine_label.tags(engines.values()) == ["engine:axon", "engine:claude-code", "engine:mixed"]
    assert "review=claude-code" in engine_label.compact(engines)


def test_a_stage_cli_names_only_its_own_stage():
    assert engine_label.from_argv(["--engine", "axon"], Cfg(), "review") == {"review": "axon"}


def test_config_engine_is_the_default_when_no_flag_is_given():
    engines = engine_label.from_argv([], Cfg({"AGENT.ENGINE": "axon"}), "rfc")
    assert set(engines.values()) == {"axon"}


def test_an_unreadable_command_line_gives_no_engines_instead_of_failing():
    assert engine_label.from_argv(["--engine", "nonsense"], Cfg(), "rfc") == {}


def test_launcher_defaults_to_cli_and_reads_the_environment(monkeypatch):
    assert engine_label.launcher() == "cli"
    monkeypatch.setenv(engine_label.LAUNCHER_ENV, "axon-ext")
    assert engine_label.launcher() == "axon-ext"
    monkeypatch.setenv(engine_label.LAUNCHER_ENV, "something else")
    assert engine_label.launcher() == "cli"


class FakeRoot:
    def __init__(self):
        self.scores = []

    def score(self, **kw):
        self.scores.append(kw)


class FakeClient:
    def __init__(self):
        self.scores = []

    def create_score(self, **kw):
        self.scores.append(kw)


def _scored(attempts):
    root, client = FakeRoot(), FakeClient()
    engine_label.score_lineage(root, client, "sess-1", attempts)
    return root, client


def test_a_run_on_one_engine_through_all_attempts_is_pure():
    root, client = _scored([{"engines": {"scope": "axon", "review": "axon"}}, {"engines": {"revise": "axon"}}])
    by = {s["name"]: s for s in root.scores}
    assert by["engines_used"]["value"] == "axon"
    assert by["engine_pure"]["value"] == 1.0
    assert {s["name"] for s in client.scores} == {"engines_used", "engine_pure"}
    assert all(s["session_id"] == "sess-1" for s in client.scores)


def test_a_resume_that_switched_engine_is_not_pure():
    root, _ = _scored([{"engines": {"scope": "axon"}}, {"engines": {"review": "claude-code"}}])
    by = {s["name"]: s for s in root.scores}
    assert by["engines_used"]["value"] == "axon+claude-code"
    assert by["engine_pure"]["value"] == 0.0


def test_an_attempt_that_did_not_record_engines_leaves_purity_unknown():
    root, client = _scored([{"exit": 1}, {"engines": {"review": "axon"}}])
    names = {s["name"] for s in root.scores}
    assert "engines_used" in names and "engine_pure" not in names
    assert "engine_pure" not in {s["name"] for s in client.scores}


def test_two_engines_are_mixed_even_when_another_attempt_did_not_record_engines():
    root, client = _scored([{"engines": {"scope": "axon"}}, {"exit": None}, {"engines": {"scope": "claude-code"}}])
    by = {s["name"]: s for s in root.scores}
    assert by["engines_used"]["value"] == "axon+claude-code" and by["engine_pure"]["value"] == 0.0
    assert {s["name"]: s["value"] for s in client.scores}["engine_pure"] == 0.0  # replaces an older True


def test_session_scores_have_a_stable_id_so_a_later_attempt_replaces_them():
    _, first = _scored([{"engines": {"scope": "axon"}}])
    _, second = _scored([{"engines": {"scope": "axon"}}, {"engines": {"review": "claude-code"}}])
    ids = lambda c: {s["name"]: s["score_id"] for s in c.scores}  # noqa: E731
    assert ids(first) == ids(second)


def test_manifest_engines_come_from_each_stages_engine_desc():
    manifest = {"derive": {"engine": "claude:claude-opus-5-5"}, "execute": {"engine": "axon:anthropic/x"},
                "cached": {"engine": "cache"}, "other": "not a dict"}  # fmt: skip
    assert engine_label.from_manifest(manifest) == {"derive": "claude-code", "execute": "axon"}


def test_trace_line_names_the_latest_whole_run_trace_and_a_link(tmp_path, monkeypatch):
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    monkeypatch.delenv("LANGFUSE_BASE_URL", raising=False)
    (tmp_path / "logs").mkdir()
    rows = [{"trace_id": "t-old", "entry": "rfc"}, {"trace_id": "t-stage", "entry": "review"},
            {"trace_id": "t-new", "entry": "rfc"}]  # fmt: skip
    (tmp_path / "logs" / "traces.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    cfg = Cfg({"LANGFUSE.HOST": "https://jp.cloud.langfuse.com/"})
    assert trace_link.line(tmp_path, cfg) == "trace: t-new · https://jp.cloud.langfuse.com/trace/t-new"
    assert "2 attempts share one Langfuse session" in trace_link.line(tmp_path, cfg, resumes=1)


def test_trace_line_falls_back_to_the_harness_marker_and_is_none_without_a_trace(tmp_path):
    assert trace_link.line(tmp_path) is None
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / ".last_trace_id").write_text("abc123\n")
    assert trace_link.line(tmp_path, Cfg()).startswith("trace: abc123 · ")


def test_a_run_whose_stages_recorded_no_engine_uses_the_one_it_started_with():
    class Ctx:
        def flag(self, name, default=None):
            return {"engine": "axon", "stage_engines": {}}.get(name, default)

    crashed = {"generate_cases": {"engine": "crashed (no stream recovered)"}, "sources": {"engine": "python"}}
    assert engine_label.for_run(crashed, Ctx()) == {"default": "axon"}
    assert engine_label.for_run({"derive": {"engine": "claude:x"}}, Ctx()) == {"derive": "claude-code"}
