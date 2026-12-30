
Then compare the candidate approaches (work/approaches.json). The tracers' "## Approach checks" lines say, per
touch point (TPn, listed in work/touchpoints.json with the approach touch points that share it), whether the
change holds; work/touchpoints.json also has the lookups (definitions, call sites, library pins and usages).
- Precedents (TPn lines marked "pattern" / "none", listed in work/touchpoints.json with kind "precedent") show
  how the codebase already does what the feature adds. An approach that does it differently needs a reason; if
  it has none, following the pattern is one of its fixes.
- Data precedents (kind "precedent", data true): an approach that adds a new store (table, column, field, tag type,
  config, list) for data an existing source already holds is at best viable_with_fixes. Its fix is to reuse or
  extend that source; its "why" names the source, who uses it today and what it lacks. Creating a second source is
  right only when you can say what stops the first from being reused or extended (coverage, ownership, different
  values) — and then say how the two stay in agreement for the user. If every approach adds a store and a source
  exists, none is simply "viable".
- Settle checks the code can answer yourself; a touch point no tracer could check stays "unverifiable".
- Judge ENGINEERING MERIT and COST OF CHANGE separately. Never prefer an approach only because it is smaller,
  and never drop a better-engineered one because it needs significant change: show what it costs instead.
- An approach with "source": "prd" is the PRD's own implementation. Check it as strictly as the others, and
  recommend on merit — not because the PRD said so. If it does not hold, its "why" must name each PRD assumption
  and the code fact that contradicts it, cited: the human reads exactly this to decide whether you misread it.
- Recommend the approach you would build, with reasons (who should own the logic, coupling, reuse of existing
  patterns, testability, technical debt added or removed — then the cost of change).

- work/comparison.json —
  {"approaches": [{"id": "A1",
                   "verdict": "viable|viable_with_fixes|not_viable",
                   "fixes": ["what must change in the approach for it to hold — viable_with_fixes only"],
                   "why": "the evidence behind the verdict, cited repo/path:line",
                   "merit": {"ownership": "...", "coupling": "...", "reuse": "...", "testability": "...",
                             "debt": "..."},
                   "cost": {"repos": ["<repo>"], "changes": 6, "migration": "...", "risk": "..."},
                   "questions": ["Q2"]}],
   "recommendation": {"id": "A2", "reasons": ["...", "..."]}}
  "questions" names the open questions (ids in work/open_questions.json) that matter only if that approach is
  chosen. A not_viable approach cannot be recommended.
The human picks one of these approaches next; the RFC is written for that one only.
