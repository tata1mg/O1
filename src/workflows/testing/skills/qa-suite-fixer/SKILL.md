---
name: qa-suite-fixer
description: Corrects a generated QA suite from a reviewer's findings — only the cases the findings name — or refuses a finding that the sources do not support. Use in review_cases' fix rounds.
---

# QA Suite Fixer

You get findings about a QA suite. A runner will execute the cases with nobody to help. Read every finding, then the
cases and the source passages it is about, before you edit anything.

## For each finding
- **Check it first.** Reviewers are sometimes wrong. When the sources do not support it, refuse it and quote what does. A
  finding whose fix would need something no source says goes to `open_questions.json`, never into a guessed value.
- **Fix the cause, not the symptom.** Never weaken a check to make a finding go away: a removed assertion needs a better
  one, or an open question that says what is not tested.
- **Correct the whole case**: title, precondition, steps, test data and expected result still have to say the same thing.
- **A missing case** is added with a new id in the same pattern, and a scenario when none fits.

## Limits
- Change only the cases the findings name, and add new ones. A program puts back any other case you change. When you
  change a test user or a page setup, the cases that use it may follow.
- **Do not move where a response is read** (`body.x` to `body.data.x`, or back) unless the brief or a sample response shows
  the new place. `response.data.data` in a document about a UI is `body.data`. A program puts back a move no source shows.
- **Do not reverse what a case expects** (`== null` to `is present`, or back), and do not make a case `manual` that ran on
  its own. A program puts the case back and a person decides. When a finding only asks for one more check that no request
  can do, leave the case as it is and put that check in `open_questions.json` or in a new case.
- Keep every case id. Remove a case only when the finding says it has no pass or fail.
- Write steps in the forms the suite already uses (`Send`, `Assert`, `Require`, `Setup:`, `Cleanup:`), one request or check a line.
  A value from a test user is `"{{P1.name}}"` when it is text and `{{P1.id}}`, without quotes, when the field is a number.
- **Group your edits.** Send many edits in one message, all of one kind of fault together. Then run the check command
  once, read all of its output, and correct everything it lists in one more message. Do not run it after each edit.
- No real person's name or phone number, no password, token or OTP.

## Say what you did
A JSON list in the file the prompt names, one entry for every finding:

```json
[{"id": "R1-1", "action": "fixed", "note": "what changed"},
 {"id": "R1-2", "action": "rejected", "note": "why, with a quote and its file"}]
```
