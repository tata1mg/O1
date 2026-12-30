"""Draft: coverage check and rendering, references, and an end-to-end run with a fake `claude`."""

from __future__ import annotations

import json
from pathlib import Path

from rfc_agent.draft import coverage

REQS = {"granularity": "fine", "requirements": [
    {"id": "REQ-1", "priority": "must", "text": "nudge on similar name", "parent": None},
    {"id": "REQ-2", "priority": "must", "text": "show matches", "parent": "REQ-1"},
    {"id": "REQ-3", "priority": "nice", "text": "analytics", "parent": None}]}

RFC = """# RFC: Patients
## 1. Context & problem
x
## 2. Requirements coverage
(placeholder the lead wrote)
## 4. Design
### 4.1 F1 Create patient
```mermaid
sequenceDiagram
  A->>B: hi
```
## 6. Implementation plan
### CHANGE-1 svc: gate
## 8. Open questions
| Q1 | who owns the BFF? |
"""


def test_coverage_check_rules():
    good = {"REQ-1": {"status": "covered", "sections": ["4.1"], "changes": ["CHANGE-1"], "how": "gate nudges"},
            "REQ-2": {"status": "assumes", "sections": ["4.1", "CHANGE-1"], "question": "Q1",
                      "changes": ["CHANGE-1"], "how": "lists matches"},
            "REQ-3": {"status": "deferred", "note": "phase 2"}}
    assert coverage.check(good, REQS, RFC) == []
    # a must-have marked covered names the CHANGEs that deliver it and how; a nice-to-have doesn't need to
    thin = {**good, "REQ-1": {"status": "covered", "sections": ["4.1"], "changes": ["CHANGE-7"]}}
    errs = "\n".join(coverage.check(thin, REQS, RFC))
    assert "CHANGE-7 are not CHANGE blocks" in errs and "REQ-1 (must): 'covered' needs 'how'" in errs
    assert "REQ-2" not in errs
    nice = {**good, "REQ-3": {"status": "covered", "sections": ["4.1"]}}
    assert coverage.check(nice, REQS, RFC) == []
    bad = {"REQ-1": {"status": "covered", "sections": ["9.9"]}, "REQ-2": {"status": "open", "question": "Q7"},
           "REQ-9": {"status": "maybe"}}
    errs = "\n".join(coverage.check(bad, REQS, RFC))
    for needle in ("no entry for: REQ-3", "unknown REQ ids: REQ-9", "9.9", "Q7", "status must be"):
        assert needle in errs


def test_render_and_insert_are_idempotent():
    cov = {"REQ-1": {"status": "covered", "sections": ["4.1"]},
           "REQ-2": {"status": "assumes", "sections": ["4.1"], "question": "Q1", "note": "BFF passes through"},
           "REQ-3": {"status": "open", "question": "Q1"}}
    table = coverage.render_table(cov, REQS)
    assert "| ↳ REQ-2 |" in table and "🟡 Covered, assumes Q1 (§4.1) — BFF passes through" in table
    assert "❓ Open — Q1" in table and "3 requirements (fine)" in table
    once = coverage.insert_table(RFC, table)
    assert "(placeholder the lead wrote)" not in once and "## 4. Design" in once
    assert coverage.insert_table(once, table) == once
    scope = {"prd": "https://x/pages/1", "repos": [{"repo": "svc", "branch": "master", "sha": "abcdef1234567",
                                                    "source": "snapshot"}]}
    refs = coverage.references(scope)
    doc = coverage.insert_references(once, refs)
    assert "| svc | master | abcdef123456 | snapshot |" in doc
    assert coverage.insert_references(doc, refs) == doc
    st = coverage.stats(doc, cov)
    assert st["design_sections"] == 1 and st["changes"] == 1 and st["mermaid_blocks"] == 1


FAKE = r'''#!/usr/bin/env python3
import json, os, re, sys, uuid
prompt = sys.stdin.read(); args = sys.argv[1:]; cwd = os.getcwd()
sid = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
open(os.environ["FAKE_LOG"], "a").write(prompt[:40].replace("\n", " ") + " | resume=" + str("--resume" in args) + "\n")
def w(rel, text):
    p = os.path.join(cwd, rel); os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "w").write(text)
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid, "mcp_servers": []}))
if "Now write the RFC" in prompt:
    open(os.path.join(cwd, "prompt.txt"), "w").write(prompt)
    w("out/rfc.md", %RFC%)
    w("out/coverage.json", json.dumps({"REQ-1": {"status": "covered", "sections": ["4.1"], "changes": ["CHANGE-1"],
                                                 "how": "the gate nudges"}}))
elif "The gate found these problems" in prompt:
    w("out/coverage.json", json.dumps({"REQ-1": {"status": "covered", "sections": ["4.1"], "changes": ["CHANGE-1"],
                                                 "how": "the gate nudges"},
                                       "REQ-2": {"status": "assumes", "sections": ["4.1"], "question": "Q1",
                                                 "changes": ["CHANGE-1"], "how": "lists matches"},
                                       "REQ-3": {"status": "deferred", "note": "phase 2"}}))
elif "You check those files now" in prompt:
    out = re.search(r"WRITE (facts/D\d+\.md)", prompt).group(1)
    w(out, "## Draft checks\n- svc/app/other.py breaks — the parser drops the new type (svc/app/other.py:2)\n")
elif "Checkers just read code" in prompt:
    open(os.path.join(cwd, "postfix.txt"), "w").write(prompt)
# like real `claude -p --resume`: total_cost_usd is the session's running total, $0.02 per call here
calls = len(open(os.environ["FAKE_LOG"]).read().splitlines())
print(json.dumps({"type": "result", "subtype": "success", "session_id": sid, "total_cost_usd": 0.02 * calls,
                  "num_turns": 3}))
'''


def test_draft_end_to_end_with_fake_claude(tmp_path, monkeypatch):
    run = tmp_path / "run"
    for d in ("work", "logs", "raw"):
        (run / d).mkdir(parents=True)
    (run / "work" / "reqs.json").write_text(json.dumps(REQS))
    (run / "work" / "understanding.md").write_text("## Cross-flow constraints\n")
    (run / "logs" / "lead.session").write_text("lead-session-from-investigate")
    (run / "scope.json").write_text(json.dumps({"prd": "https://x/pages/1", "repos": []}))
    fake = tmp_path / "claude"
    fake.write_text(FAKE.replace("%RFC%", repr(RFC)))
    fake.chmod(0o755)
    log = tmp_path / "calls.log"

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setattr("rfc_agent.draft.cli.get_config", lambda: Cfg())
    from rfc_agent.draft import cli

    assert cli.main(["--run-dir", str(run)]) == 0
    calls = log.read_text().splitlines()
    assert len(calls) == 2 and all("resume=True" in c for c in calls)  # warm lead, then one gate fix round
    rfc = (run / "out" / "rfc.md").read_text()
    assert "(placeholder the lead wrote)" not in rfc and "⏸ Deferred — phase 2" in rfc and "## References" in rfc
    summary = json.loads((run / "logs" / "draft.json").read_text())
    assert summary["statuses"]["covered"] == 1
    assert [r["step"] for r in summary["runs"]] == ["write", "gate-fix"]
    assert summary["cost_usd"] == 0.04  # both agent runs
    check = json.loads((run / "out" / "check.json").read_text())
    assert "coverage" in check["must_fix_before_fix"] and "coverage" not in check["known_issues"]
    assert check["status"] == "known_issues"  # the minimal test RFC lacks §3/§5/§7 → structure stays known
    kinds = [json.loads(x)["kind"] for x in (run / "logs" / "progress.jsonl").read_text().splitlines()]
    assert kinds == ["start", "gate", "written", "done"]
    # rerun: nothing to write again; the gate's fix round already ran for this content → no agent call
    assert cli.main(["--run-dir", str(run)]) == 0
    assert len(log.read_text().splitlines()) == 2
    # that rerun is what Revise does after every round: it must not wipe the stage's cost or its agent time
    again = json.loads((run / "logs" / "draft.json").read_text())
    assert again["cost_usd"] == 0.04
    assert again["agent_seconds"] == summary["agent_seconds"]
    assert [r["step"] for r in again["runs"]] == ["write", "gate-fix"]


RFC_APPROVED = """# RFC: Patients
## 1. Context & problem
x
## 2. Requirements coverage
## 3. Options
the lead's own table, which is replaced
## 4. Design
### 4.1 F1 Create patient
## 6. Implementation plan
### CHANGE-1 svc: gate
- repo: svc
- files: app/patient.py:1 (modify) · app/other.py:3 (modify)
## 8. Open questions
"""


def test_draft_writes_the_approved_approach_and_generates_section_3(tmp_path, monkeypatch):
    run = tmp_path / "run"
    for d in ("work", "logs", "raw"):
        (run / d).mkdir(parents=True)
    snap = run / "_snap" / "svc" / "app"
    snap.mkdir(parents=True)
    (snap / "patient.py").write_text("def create(p):\n    return p\n")
    (snap / "other.py").write_text("a\nb\nc\n")
    (run / "work" / "reqs.json").write_text(json.dumps(REQS))
    (run / "work" / "understanding.md").write_text("## Approved approach\n")
    (run / "logs" / "lead.session").write_text("s")
    (run / "scope.json").write_text(json.dumps({"repos": [{"repo": "svc", "path": str(run / "_snap" / "svc")}]}))
    tp = {"id": "A2-TP1", "repo": "svc", "path": "app/patient.py", "symbol": "create", "change": "x"}
    (run / "work" / "approaches.json").write_text(json.dumps({"approaches": [
        {"id": "A1", "name": "Client flag", "shape": "direct", "idea": "client", "touch_points": []},
        {"id": "A2", "name": "Service owns it", "shape": "restructure", "idea": "svc", "touch_points": [tp]}]}))
    (run / "work" / "comparison.json").write_text(json.dumps({
        "approaches": [{"id": "A1", "verdict": "viable", "merit": {"ownership": "client"}, "cost": {"changes": 1}},
                       {"id": "A2", "verdict": "viable", "merit": {"ownership": "svc"}, "cost": {"changes": 4}}],
        "recommendation": {"id": "A2", "reasons": ["svc owns the rule"]}}))
    (run / "work" / "decision.json").write_text(json.dumps(
        {"approach": "A2", "name": "Service owns it", "recommended": "A2", "chosen_by": "human", "feedback": ""}))
    fake = tmp_path / "claude"
    fake.write_text(FAKE.replace("%RFC%", repr(RFC_APPROVED)))
    fake.chmod(0o755)

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setattr("rfc_agent.draft.cli.get_config", lambda: Cfg())
    from rfc_agent.draft import cli

    assert cli.main(["--run-dir", str(run)]) == 0
    prompt = (run / "prompt.txt").read_text()
    assert "design A2 only" in prompt and "work/decision.json" in prompt
    rfc = (run / "out" / "rfc.md").read_text()
    assert "the lead's own table" not in rfc and "## Recommendation: A2 Service owns it" in rfc
    assert "| A1 Client flag (direct) |" in rfc and "1. svc owns the rule" in rfc
    check = json.loads((run / "out" / "check.json").read_text())
    flags = "\n".join(check["flags"])
    assert "app/other.py, which is not a checked touch point" in flags and "app/patient.py" not in flags
    assert "missing '## Recommendation" not in json.dumps(check)


def test_draft_needs_investigate(tmp_path):
    from rfc_agent.draft import cli

    assert cli.main(["--run-dir", str(tmp_path)]) == 1


_ = Path


RFC_UNREAD = RFC_APPROVED.replace("app/other.py:3 (modify)", "svc/app/other.py:3 (modify)")


def test_files_no_tracer_read_are_checked_after_draft_and_breaks_go_back_to_the_lead(tmp_path, monkeypatch):
    from rfc_agent.draft import postcheck

    run = tmp_path / "run"
    for d in ("work", "logs", "raw", "facts"):
        (run / d).mkdir(parents=True)
    snap = run / "_snap" / "svc" / "app"
    snap.mkdir(parents=True)
    (snap / "patient.py").write_text("def create(p):\n    return p\n")
    (snap / "other.py").write_text("a\nb\nc\n")
    (run / "facts" / "T1.md").write_text("## F1\n- creates it (svc/app/patient.py:1)\n")  # read by a tracer
    (run / "work" / "reqs.json").write_text(json.dumps(REQS))
    (run / "work" / "understanding.md").write_text("## Cross-flow constraints\n")
    (run / "logs" / "lead.session").write_text("s")
    scope = {"repos": [{"repo": "svc", "path": str(run / "_snap" / "svc")}]}
    (run / "scope.json").write_text(json.dumps(scope))
    rfc = RFC_UNREAD + "\nsee svc/app/patient.py:1 and svc/app/new_file.py (new)\n"
    # unread and existing: other.py; patient.py was traced; new_file.py doesn't exist yet
    assert postcheck.unchecked(rfc, run, scope) == [("svc", "app/other.py")]
    assert postcheck.groups([("a", "x"), ("a", "y"), ("a", "z"), ("b", "w")], 2, 3) == [("a", ["x", "y"]), ("a", ["z"])]
    fake = tmp_path / "claude"
    fake.write_text(FAKE.replace("%RFC%", repr(rfc)))
    fake.chmod(0o755)

    class Cfg:
        def get(self, k, d=None):
            return {"AGENT.CLAUDE_BIN": str(fake)}.get(k, d)

    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setattr("rfc_agent.draft.cli.get_config", lambda: Cfg())
    from rfc_agent.draft import cli

    assert cli.main(["--run-dir", str(run)]) == 0
    dc = json.loads((run / "out" / "check.json").read_text())["draft_checks"]
    assert dc["files"] == 1 and dc["checked"] == ["svc/app/other.py"]
    assert dc["breaks"] == ["svc/app/other.py breaks — the parser drops the new type (svc/app/other.py:2)"]
    assert "the parser drops the new type" in (run / "postfix.txt").read_text()  # the lead got it
    steps = [r["step"] for r in json.loads((run / "logs" / "draft.json").read_text())["runs"]]
    assert "postcheck-D1" in steps and "postcheck-fix" in steps
    n = len((tmp_path / "calls.log").read_text().splitlines())
    assert cli.main(["--run-dir", str(run)]) == 0  # a rerun doesn't check again
    assert len((tmp_path / "calls.log").read_text().splitlines()) == n


def test_shared_definitions_must_be_stated_once_and_unused_precedents_are_flagged(tmp_path):
    from rfc_agent.draft import gate

    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "understanding.md").write_text(
        "## Shared definitions\n- **latest report** — newest booking with params (svc/a.py:1) — used by F1, F2\n"
        "- **abnormal** — inference != Normal — used by F1, F3\n## Cross-flow constraints\n")
    assert "no '### Shared definitions' block" in gate.shared_definitions("## 4. Design\n", tmp_path)[0]
    part = "## 4. Design\n### Shared definitions\n- latest report: …\n### 4.1 F1 x\n"
    assert gate.shared_definitions(part, tmp_path) == ["'### Shared definitions' does not define: abnormal"]
    full = part.replace("- latest report: …", "- latest report: …\n- abnormal: …")
    assert gate.shared_definitions(full, tmp_path) == []
    (tmp_path / "work" / "understanding.md").write_text("## Shared definitions\n- none\n")
    assert gate.shared_definitions("## 4. Design\n", tmp_path) == []
    # a precedent the tracers found a pattern for, which the RFC never cites
    (tmp_path / "facts").mkdir()
    (tmp_path / "facts" / "T1.md").write_text("## Approach checks\n- TP1 pattern — capture early, share on tap "
                                               "(web/src/Share.js:10)\n")
    (tmp_path / "work" / "touchpoints.json").write_text(json.dumps({"touch_points": [
        {"key": "TP1", "repo": "web", "path": "src/Share.js", "symbol": "", "kind": "precedent", "owner": "T1",
         "used_by": ["P1"], "changes": {"P1": "how the codebase already does: share a file"}}]}))
    flags = gate.unused_precedents("## 4. Design\nshare after building the PDF\n", tmp_path)
    assert flags and "P1" in flags[0] and "web/src/Share.js" in flags[0]
    assert gate.unused_precedents("follows web/src/Share.js:10", tmp_path) == []
    facts = next((tmp_path / "facts").glob("T1.md"))  # a source that covers only part of it is still a source
    facts.write_text(facts.read_text().replace(" pattern ", " partly "))
    assert gate.unused_precedents("adds a new table", tmp_path)
