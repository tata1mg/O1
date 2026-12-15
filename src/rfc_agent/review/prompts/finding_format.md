## Review — {{TITLE}}

### BLOCKER: <one-line claim>
- Evidence: <repo/path:line — what the code does> ; <where the RFC says otherwise (§ / CHANGE / endpoint)>
- Failure scenario: <concrete: input / user action → what happens → visible result>
- Fix: <what to change in the RFC, where>
- Cause: <code-claim | pattern | requirement | consistency | other>

### MAJOR: <one-line claim>
- Evidence: …
- Failure scenario: …
- Fix: …

### MINOR: <one-line claim>
- Evidence: …
- Fix: …

Verdict: <n> blocker, <n> major, <n> minor

Severity: BLOCKER = building it as written breaks something, loses data, or fails a must-have REQ ·
MAJOR = will cause rework (a gap, an inconsistency, an unhandled caller or state) ·
MINOR = clarity or completeness that doesn't change what gets built.

Cause (why the RFC got it wrong — used to improve the earlier stages): code-claim = the RFC says something about
existing code that isn't true, or misses a caller / step that handles the data · pattern = the codebase already
does this another way (and the RFC didn't follow it) · requirement = a REQ is marked covered but the design
delivers less than the PRD's words · consistency = two parts of the RFC disagree, or one rule is applied
differently in different places · other.
