"""rfc_agent.run_metrics: numbers read from a run folder — input size, tokens, coverage counts, context layer."""

from __future__ import annotations

import json
from pathlib import Path

from rfc_agent import run_facts, run_metrics

RFC = """# RFC
## 3. Options

| Option | Idea | Pros | Cons |
|---|---|---|---|
| A | extend the API | small | coupling |
| B | new service | clean | cost |

## Recommendation: A
## 4. Design
"""


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stream(path: Path, *events: dict) -> None:
    _w(path, "\n".join(json.dumps(e) for e in events) + "\n")


def _tool(i: str, name: str) -> dict:
    return {"type": "tool_use", "id": i, "name": name, "input": {}}


def _result(i: str, content, error: bool = False) -> dict:
    return {"type": "tool_result", "tool_use_id": i, "content": content, "is_error": error}


def _run(tmp_path: Path) -> Path:
    _w(tmp_path / "raw" / "prd.md", "word " * 400)
    _w(
        tmp_path / "scope.json",
        json.dumps(
            {
                "timings_s": {"confirm_wait": 30.0, "total": 90.0},
                "repos": [{"repo": "api", "commit_date": "2020-01-01T00:00:00+00:00"}],
                "figma": [
                    {
                        "sections": [
                            {"name": "a", "frames": 5, "include": True},
                            {"name": "b", "frames": 3, "include": False},
                        ]
                    }
                ],
            }
        ),
    )
    _w(
        tmp_path / "work" / "flows.json",
        json.dumps(
            {"flows": [{"id": "F1", "trigger": {"screens": ["Home"]}}, {"id": "F2", "trigger": {"screens": []}}]}
        ),
    )
    _w(
        tmp_path / "work" / "reqs.json",
        json.dumps({"requirements": [{"id": "REQ-1"}, {"id": "REQ-2"}, {"id": "REQ-3"}]}),
    )
    _w(tmp_path / "work" / "open_questions.json", json.dumps({"questions": [{"id": "Q1"}]}))
    _w(
        tmp_path / "logs" / "draft.json",
        json.dumps({"statuses": {"covered": 2, "assumes": 1, "deferred": 0, "open": 0}}),
    )
    _w(
        tmp_path / "logs" / "investigate.json",
        json.dumps({"pause_wait_s": {"pause1_wait_s": 20.0, "pause2_wait_s": None}}),
    )
    _w(tmp_path / "logs" / "review.json", json.dumps({"triage_wait_s": 12.5}))
    _w(tmp_path / "out" / "rfc.md", RFC)
    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50}
    _stream(
        tmp_path / "logs" / "investigate.lead.1a.stream.jsonl",
        {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
        {
            "type": "assistant",
            "message": {
                "usage": usage,
                "content": [
                    _tool("t1", "mcp__fleetlens__find_symbol"),
                    _tool("t2", "mcp__fleetlens__get_source"),
                    _tool("t3", "mcp__fleetlens__get_callers"),
                    _tool("t4", "Read"),
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    _result("t1", [{"type": "text", "text": "found"}]),
                    _result("t2", "boom", error=True),
                    _result("t3", "[]"),
                    _result("t4", "[]"),  # not the context layer: ignored
                ]
            },
        },
        {"type": "system", "subtype": "compact_boundary"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},  # informational: not a hit
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}},
        {
            "type": "result",
            "usage": {
                "input_tokens": 20,
                "output_tokens": 30,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 50,
            },
            "num_turns": 4,
        },
    )
    _stream(
        tmp_path / "logs" / "draft.lead.write.stream.jsonl",
        {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
        {
            "type": "assistant",
            "message": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 3000}, "content": []},
        },
        {
            "type": "result",
            "usage": {"input_tokens": 5, "output_tokens": 10, "cache_read_input_tokens": 3000},
            "num_turns": 2,
        },
    )
    return tmp_path


def test_collect_reads_every_source(tmp_path):
    m = run_metrics.collect(_run(tmp_path))
    assert m["prd_words"] == 400 and m["prd_tokens_est"] == len("word " * 400) // 4
    assert (m["figma_sections"], m["figma_frames"]) == (2, 8)
    assert (m["figma_sections_skipped"], m["figma_frames_in_scope"]) == (1, 5)
    assert m["snapshot_age_days"] > 365
    assert (m["flows"], m["flows_without_screens"], m["reqs"], m["open_questions"]) == (2, 1, 3, 1)
    assert (m["req_covered"], m["req_assumes"], m["req_deferred"], m["req_open"]) == (2, 1, 0, 0)
    assert m["alternatives"] == 2
    assert m["operator_wait_s"] == 62.5 and m["triage_wait_s"] == 12.5  # confirm 30 + pause1 20 + triage 12.5


def test_collect_sums_agent_streams(tmp_path):
    m = run_metrics.collect(_run(tmp_path))
    assert m["agent_runs"] == 2 and m["agent_turns"] == 6
    assert (m["tokens_input"], m["tokens_output"]) == (25, 40)
    assert (m["tokens_cache_read"], m["tokens_cache_write"]) == (4000, 50)
    assert m["tokens_total"] == 25 + 40 + 4000 + 50
    assert m["cache_hit_ratio"] == round(4000 / (25 + 4000 + 50), 3)
    assert m["compactions"] == 1 and m["peak_context_tokens"] == 3005
    assert m["rate_limit_rejections"] == 1
    assert (m["context_calls"], m["context_errors"], m["context_empty"]) == (3, 1, 1)
    assert m["models"] == ["claude-opus-5-5", "claude-sonnet-5-5"]


def test_collect_drops_what_is_missing_and_never_raises(tmp_path):
    assert run_metrics.collect(tmp_path) == {}
    assert run_metrics.collect(tmp_path / "nope") == {}
    _w(tmp_path / "scope.json", "{not json")
    _w(tmp_path / "logs" / "bad.stream.jsonl", "garbage\n[1]\n")
    assert (
        run_metrics.collect(tmp_path)["agent_runs"] == 1
    )  # an unreadable stream still counts as a run, with no tokens


def test_run_facts_include_the_metrics(tmp_path):
    facts = run_facts.collect(_run(tmp_path))
    assert facts["tokens_total"] and facts["prd_words"] == 400 and facts["req_covered"] == 2


def test_one_bad_source_does_not_drop_the_rest(tmp_path):
    _w(tmp_path / "raw" / "prd.md", "word " * 10)
    # an index-only repo has no commit_date, and a figma entry is not a dict: neither may hide the PRD size
    _w(
        tmp_path / "scope.json",
        json.dumps({"repos": [{"repo": "api", "source": "context-index-only"}], "figma": ["x", None]}),
    )
    _w(tmp_path / "work" / "flows.json", "{not json")
    m = run_metrics.collect(tmp_path)
    assert m["prd_words"] == 10 and "snapshot_age_days" not in m


def test_scope_proposals_against_what_was_kept(tmp_path):
    items = (
        [{"kind": "repo", "include": True}] * 5
        + [{"kind": "repo", "include": False}] * 2
        + [{"kind": "page", "include": True}]
    )
    _w(tmp_path / "confirm" / "proposal.json", json.dumps({"items": items}))
    _w(
        tmp_path / "scope.json",
        json.dumps(
            {
                "repos": [{"repo": "a"}],
                "pages_included": ["p1"],
                "figma": [
                    {
                        "sections": [
                            {"name": "s", "frames": 4, "include": True},
                            {"name": "t", "frames": 1, "include": False},
                        ]
                    }
                ],
            }
        ),
    )
    m = run_metrics.collect(tmp_path)
    assert (m["repos_proposed"], m["repos_preticked"], m["repos_kept"]) == (7, 5, 1)
    assert (m["pages_proposed"], m["pages_kept"]) == (1, 1)
    assert (m["figma_sections"], m["figma_sections_kept"], m["figma_sections_skipped"]) == (2, 1, 1)
    assert "repos_kept" not in run_metrics.collect(_empty(tmp_path / "no-proposal"))  # no proposal: nothing to compare


def _empty(p):
    p.mkdir()
    _w(p / "scope.json", json.dumps({"repos": [{"repo": "a"}]}))
    return p


def test_readable_copy_length_against_the_full_rfc(tmp_path):
    _w(tmp_path / "out" / "rfc.md", "x" * 1000)
    _w(tmp_path / "out" / "rfc.readable.md", "y" * 250)
    m = run_metrics.collect(tmp_path)
    assert (m["readable_chars"], m["readable_ratio"]) == (250, 0.25)


def test_review_and_revise_from_the_findings_final_state(tmp_path):
    status = {
        "R-X.1": {"status": "fixed", "severity": "BLOCKER", "round": 1},
        "R-F1.1": {"status": "fixed", "severity": "MAJOR", "round": 2},
        "R-F1.2": {"status": "ignored", "severity": "MAJOR", "round": None},
        "R-F1.3": {"status": "minor_noted", "severity": "MINOR"},
        "R-F2": {"status": "not_reviewed", "severity": "—"},
    }
    _w(tmp_path / "review" / "status.json", json.dumps(status))
    _w(tmp_path / "review" / "rfc.round1.diff", "--- a\n+++ b\n@@\n-old\n+new\n+more\n context\n")
    _w(tmp_path / "review" / "rfc.round2.diff", "--- a\n+++ b\n-gone\n")
    m = run_metrics.collect(tmp_path)
    assert (m["review_blockers"], m["review_majors"], m["review_minors"]) == (1, 2, 1)
    assert (m["review_fixed"], m["review_ignored"], m["revise_rounds"]) == (2, 1, 2)
    assert m["revise_lines_changed"] == 4  # -old +new +more -gone; headers and context are not changes


def test_a_scope_json_that_is_not_an_object_does_not_drop_the_run_numbers(tmp_path):
    from rfc_agent import run_facts

    (tmp_path / "scope.json").write_text("[1, 2]")  # valid JSON, but no scope
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "prd.md").write_text("one two three")
    facts = run_facts.collect(tmp_path)
    assert facts["prd_words"] == 3


def test_active_time_is_run_time_without_the_time_a_person_kept_it_waiting(tmp_path):
    from rfc_agent import run_facts

    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "run.json").write_text(json.dumps({"seconds_all_attempts": 3000}))
    (tmp_path / "logs" / "investigate.json").write_text(json.dumps({"pause_wait_s": {"repos": 700, "design": 300}}))
    facts = run_facts.collect(tmp_path)
    assert (facts["duration_s"], facts["operator_wait_s"], facts["active_s"]) == (3000, 1000.0, 2000.0)


def test_active_time_equals_run_time_when_nobody_waited_and_is_never_negative(tmp_path):
    from rfc_agent import run_facts

    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "run.json").write_text(json.dumps({"seconds_all_attempts": 90}))
    assert run_facts.collect(tmp_path)["active_s"] == 90.0
    (tmp_path / "logs" / "investigate.json").write_text(json.dumps({"pause_wait_s": {"repos": 500}}))
    assert run_facts.collect(tmp_path)["active_s"] == 0.0  # a wait longer than the run: clamp at 0


def test_each_stage_gets_an_active_time_without_the_waits_inside_it(tmp_path):
    from rfc_agent import run_facts

    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "run.json").write_text(
        json.dumps(
            {"stage_seconds_all_attempts": {"scope": 1200.0, "investigate": 900.0, "draft": 600.0, "review": 400.0}}
        )
    )
    (tmp_path / "scope.json").write_text(json.dumps({"timings_s": {"confirm_wait": 1000}}))
    (tmp_path / "logs" / "investigate.json").write_text(json.dumps({"pause_wait_s": {"a": 100, "b": 50}}))
    (tmp_path / "logs" / "review.json").write_text(json.dumps({"triage_wait_s": 500}))  # more than the stage: clamp
    facts = run_facts.collect(tmp_path)
    assert (facts["active_scope_min"], facts["active_investigate_min"]) == (3.33, 12.5)  # 200 s, 750 s
    assert (facts["active_draft_min"], facts["active_review_min"]) == (10.0, 0.0)  # 600 s, clamped


def _events_file(tmp_path, events):
    p = tmp_path / "x.stream.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events))
    return p


def test_turns_count_model_responses_not_tool_calls_for_a_claude_stream(tmp_path):
    from rfc_agent.run_metrics import scan_stream

    def block(msg_id, kind):  # the CLI streams one event per content block; they share the response's message id
        return {"type": "assistant", "message": {"id": msg_id, "content": [{"type": kind, "id": "t", "name": "Bash"}]}}

    events = [
        block("m1", "text"),
        block("m1", "tool_use"),
        block("m1", "tool_use"),
        block("m1", "tool_use"),
        block("m2", "tool_use"),
        block("m2", "tool_use"),
        block("m3", "text"),
        {"type": "result", "num_turns": 6, "usage": {}},
    ]  # the CLI says 6: five tool calls + 1
    assert scan_stream(_events_file(tmp_path, events))["turns"] == 3  # three model responses


def test_turns_fall_back_to_the_result_count_when_the_stream_has_no_message_ids(tmp_path):
    from rfc_agent.run_metrics import scan_stream

    events = [
        {"type": "assistant", "message": {"content": []}},
        {"type": "assistant", "message": {"content": []}},
        {"type": "result", "num_turns": 2, "engine": "axon", "usage": {}},
    ]  # Axon: one event per response
    assert scan_stream(_events_file(tmp_path, events))["turns"] == 2


def test_manifest_facts_for_a_workflow_run():
    from rfc_agent import run_facts

    manifest = {
        "sources": {"status": "ok", "duration_s": 60.0, "cost_usd": 0.5, "num_turns_total": 3},
        "generate_cases": {"status": "ok", "duration_s": 600.0, "duration_s_total": 1800.0,
                           "cost_usd": 2.0, "cost_usd_total": 5.0, "num_turns_total": 40},
        "operator_wait": {"total_s": 300.0, "by": {"generate_cases": 300.0}},
    }
    f = run_facts.manifest_facts(manifest)
    assert f["duration_s"] == 1860.0
    assert f["active_s"] == 1560.0
    assert f["active_sources_min"] == 1.0
    assert f["active_generate_cases_min"] == 25.0
    assert f["cost_usd"] == 5.5
    assert f["agent_turns"] == 43.0


def test_manifest_facts_without_turns_or_wait():
    from rfc_agent import run_facts

    f = run_facts.manifest_facts({"sources": {"status": "ok", "duration_s": 30.0}})
    assert f["active_s"] == f["duration_s"] == 30.0
    assert "agent_turns" not in f
    assert run_facts.manifest_facts({}) == {"duration_s": 0.0, "active_s": 0.0, "cost_usd": 0.0}
