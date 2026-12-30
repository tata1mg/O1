Now write the RFC. You have everything: work/reqs.json, work/flows.json, facts/, work/understanding.md,
work/open_questions.json{{ANSWERS}}{{APPROVED}}. Read code yourself only to settle a doubt (about {{CODE_READS}}
reads at most). Do not start new investigations: a gap is an open question.

Write out/rfc.md — plain words, numbered steps, tables; every sentence tells the reader what to build or why.
Aim for {{SIZE_TARGET_KB}} KB.
  # RFC: <feature>
  header table (Jira · Status: Draft · Repos · PRD) · TL;DR (≤ 3 sentences: the problem, the chosen mechanism,
  the one number that matters)
  ## 1. Context & problem — why now; no solutioning
  ## 2. Requirements coverage — heading only; the table is generated from out/coverage.json
  {{OPTIONS}}
  ## 4. Design — first "### Shared definitions": every bullet of work/understanding.md's "Shared definitions",
     each rule stated once (with its citation); flow subsections refer to a definition by its term and never
     restate it differently. Then one subsection per flow, numbered "### 4.<n> <flow id> <name>":
     a Mermaid sequenceDiagram (participants = the repos/services on the flow) ·
     **Current state** (≤ 5 bullets, each ending with its citation repo/path:line) ·
     **Change** (numbered steps: which repo does what, with which data) ·
     **Edge cases & failure behaviour**
  ## 5. API contract — every new or changed endpoint (internal ones too): request · response per outcome ·
     errors table (status · code · when) · callers today and whether they are affected. JSON examples. Shapes
     must match the facts — nesting matters; say what each existing caller reads.
  ## 6. Implementation plan — "### CHANGE-<n> <repo>: <title> [REQ-…]" blocks in build order, each with:
     repo · files (existing files as repo/path:line (modify); new files without a line number (new)) · what
     (numbered steps) · depends on (earlier CHANGE ids or —) · verify (the test/check that proves it)
  ## 7. Rollout, monitoring, risks
  ## 8. Open questions — table: id · question · blocks (REQ ids) · suggested answer · owner. Start from
     open_questions.json; add new ones, remove ones the design settled; answered ones are facts, not questions.
  Do not write a References section — it is generated.

Write out/coverage.json — one entry per REQ id in work/reqs.json:
  {"REQ-1": {"status": "covered", "sections": ["4.1"], "changes": ["CHANGE-2"],
             "how": "CHANGE-2 returns the widget for every eligible patient, so the entry shows on the page"},
   "REQ-4": {"status": "assumes", "sections": ["4.1"], "changes": ["CHANGE-3"], "how": "...", "question": "Q2",
             "note": "what is assumed"},
   "REQ-9": {"status": "deferred", "note": "why"},
   "REQ-12": {"status": "open", "question": "Q1"}}
  status: covered | assumes | deferred | open. "assumes" and "open" name a question id that appears in §8;
  "sections" are design/contract/plan section numbers that exist as headings (e.g. "4.1", "5", "6").
  For every "must" REQ that is covered or assumes: "changes" = the CHANGE ids that deliver it, and "how" = one
  sentence on how they meet the REQ's PRD quote as written. Before you write "covered", re-read that quote: if
  the design delivers less (one entry point of three, current data where it asks for history), it is not
  covered — fix the design, or mark it "assumes" / "open" with a question.

Precedents (work/touchpoints.json, kind "precedent", and the tracers' "pattern" lines): when the design does
something the codebase already does — share, PDF, download, feedback, a new widget type — follow that pattern
and cite it; where you don't, say why in one line.
For every new table, column, field, tag type, config list or mapping, add a line in the flow's **Change**:
"Existing source: <each one found, cited> — reused / extended / can't be used because …", or "none found —
searched: …" from the tracers' lines. If one can be reused or extended, do that. If the approved approach says
otherwise, keep to it, but add an open question that names the source and what keeps the two in agreement.
PRD contradictions (raw/prd.md, "## PRD contradictions"): §1 says in one line each which PRD line holds and what
decided it (the operator, or the code with its citation); one the code could not settle is an open question.

Cite code as repo/path:line (repo name first, never _snap/…). Citations are checked as you write out/rfc.md; fix
anything the check reports straight away.
Every constraint in work/understanding.md (seams, shared callers, settled conflicts) must be visibly handled in
the design. A flow marked UNTRACED: say so in its section; its REQs are "assumes" or "open".
Reply: done.
