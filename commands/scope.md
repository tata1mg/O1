---
description: The scope stage — fetch the PRD, pick repos / pages / Figma sections with selection questions, snapshot the repos
argument-hint: --prd <confluence-url | page-id | file> [--figma LINK] [--instructions TEXT|FILE] [--jira KEY] [--repos a,b] [--no-figma] [--fresh-clone] [--engine claude-code|axon] [--stage-engine STAGE=ENGINE]
---

Run rfc-agent's Scope for: `$ARGUMENTS`

Prep runs in the background and pauses once for the human's selection. YOU are the selection UI: when it
pauses, show its proposal as AskUserQuestion multi-selects and write the answers back. Never type the
selection yourself and never pick on the user's behalf.

## 1. Set up

```
PROJ="${CLAUDE_PLUGIN_ROOT}"
RUN="$(uv run --project "$PROJ" python -m rfc_agent.scope run-dir $ARGUMENTS)"
mkdir -p "$RUN/logs" && rm -f "$RUN/confirm/answers.json"
```

Preflight (seconds): `claude mcp list | grep -iE "^atlassian"` — a user-scope server named `atlassian` at
`https://mcp.atlassian.com/v2/mcp` must show ✔ Connected (the `claude.ai Atlassian` connector is v1 and does not
count). If it is not, stop and tell the user to add it
(`claude mcp add --scope user --transport http atlassian https://mcp.atlassian.com/v2/mcp`), then `/mcp` to sign in. The context layer and Bitbucket
need the VPN; if scope later reports the context layer unavailable, say "VPN off?" in one line.

## 2. Start scope in the background

```
TASK="scope · <run folder name>" O1_LAUNCHER=claude-code uv run --project "$PROJ" python -m rfc_agent.scope $ARGUMENTS --run-dir "$RUN" --confirm-file > "$RUN/logs/scope.out" 2>&1
```

The terminal's task list (`/tasks`) names a background shell by the **start of its command**, so send it as
one command that begins with the `TASK="…"` label: write `$PROJ` and `$RUN` out as literal paths, and put
no `cd`, `PROJ=` or other assignment in front of it.

If it exits 2 with `Langfuse tracing is required but the Langfuse keys are missing`, nothing ran: relay the message (add the keys to the config; `/rfc-agent:setup` fills them in).

Run it with `run_in_background`. Don't poll its output — the background shell only notifies you when scope
exits, and the selection happens mid-run. Right after the launch (same turn), start a **Monitor**
(`timeout_ms` 1800000, description `scope events`):

```
touch "$RUN/logs/scope.out" && tail -n +1 -F "$RUN/logs/scope.out" | grep --line-buffered -E 'WAITING FOR|press ⌥⌘P|ONE-TIME SETUP|OLD rfc-agent plugin|STOP:|Langfuse observability'
```

and act on each event the moment it arrives. On `WAITING FOR SELECTION`, ask the selection first — nothing
else in that turn. If the Monitor expires while scope still runs, re-arm it with `tail -n 0 -F` and read the
last ~20 lines of `scope.out` yourself in the same turn. Stop it (TaskStop) when scope exits. The events:

- **`press ⌥⌘P`** — tell the user in one line: *"Figma is open at the linked design — press ⌥⌘P in Figma
  (Plugins → Development → rfc-agent Figma snapshot) and keep the plugin window open."* The plugin only
  LISTS the screens now; it exports after the selection.
- **`ONE-TIME SETUP`** — relay the import step verbatim (Figma → Plugins → Development → Import plugin from
  manifest… → the path printed).
- **`WAITING FOR DESIGN`** — no Figma link came with the run (none with `--figma`, none in the instructions, none
  in the PRD). Ask this before anything else: read `$RUN/confirm/design.proposal.json` (`{"no_design": "why"}`), ask
  one single-select, header `Design`, *"No design is available (<no_design>). What now?"* with options
  `Proceed without design` / `Stop` / `Add your design`. On `Add your design` the user pastes the link through
  Other (ask for it with a second question if they chose the option without pasting). Write
  `$RUN/confirm/design.answers.json`: `{"choice": "proceed"}`, `{"choice": "stop"}` or
  `{"choice": "add", "figma_url": "<link>"}`. Never answer it for the user. Scope then goes on (Figma runs first when a link was added).
- **`WAITING FOR FIGMA LINKS`** — the PRD links the SAME Figma file more than once (say the whole page and one
  wireframe of it); each link opens Figma again and needs its own plugin run. Ask before anything opens: read
  `$RUN/confirm/figma-links.proposal.json` (`{"links": [{"n", "url", "what", "label"}]}`), ask one single-select,
  header `Figma links`, *"The PRD links the same Figma file N times. Each link opens Figma again and needs its own
  plugin run. Which to use?"* with an option `Use all N links` first, then one per link: label = `Only <what>` (add
  ` — <label>` only when the PRD gave a non-empty label, never an empty `""`), description = the node id or the whole
  file. No `1.` / `2.` in the labels: the dialog numbers the options itself, and a bare number would read as "use all".
  Write `$RUN/confirm/figma-links.answers.json`: `{"use": [1, 2]}` (the chosen `n`s). Never answer it for the user.
- **`WAITING FOR CONFLICTS`** — the operator's instructions contradict the PRD in places a model found. Ask before
  anything else: read `$RUN/confirm/conflicts.proposal.json` (`{"conflicts": [{"id", "instruction", "prd_quote",
  "prd_section", "why"}]}`). For each conflict ask one single-select, header `Conflict <id>`, *"The PRD (<section>)
  says "<prd_quote>" but you wrote "<instruction>". <why> Which wins?"* with options `Use my instruction`
  (default, first) / `The PRD stands` / `Write my own ruling` (the user types the ruling through Other). Ask them
  together in one AskUserQuestion call when there are up to four. Write `$RUN/confirm/conflicts.answers.json`:
  `{"decisions": [{"id": 1, "choice": "instruction" | "prd" | "custom", "text": "<ruling, for custom>"}]}`.
  Never answer it for the user.
- **`WAITING FOR PRD CONFLICTS`** — the PRD contradicts itself in places a model found. Ask before anything else:
  read `$RUN/confirm/prd-conflicts.proposal.json` (`{"issues": [{"id", "quote_a", "section_a", "quote_b",
  "section_b", "why", "question"}]}`). For each issue ask one single-select, header `PRD issue <id>`, *"The PRD
  says "<quote_a>" (<section_a>) but also "<quote_b>" (<section_b>). <why> Which holds?"* with options `Let the code
  decide` (default, first; description: Investigate checks it and the RFC says what it found) / `The first line
  holds` / `The second line holds` / `Write my own ruling` (the user types it through Other). Ask them together in
  one AskUserQuestion call (there are at most four). Write `$RUN/confirm/prd-conflicts.answers.json`:
  `{"decisions": [{"id": 1, "choice": "code" | "a" | "b" | "custom", "text": "<ruling, for custom>"}]}`.
  Never answer it for the user.
- **`WAITING FOR SELECTION`** — go to step 3.
- **`an OLD rfc-agent plugin window is still exporting`** — tell the user to close the plugin panel (✕) and
  press ⌥⌘P again.
- **`STOP:`** or the process exiting before step 3 — report the line and stop.

## 3. Ask the selection (AskUserQuestion)

Read `$RUN/confirm/proposal.json`: `{"header", "items": [{n, kind, key, label, note, include, branch?}], "no_design"?}`.
`kind` is `repo` | `page` | `jira` | `figma`; `include` is scope's proposal. `no_design` is present only when
no Figma design is available (the PRD links none, or no screens could be read) — its value says why.

Show the header's context line first (one sentence, e.g. "Context layer ok — 5 repos proposed").
Then ask, in this order, skipping a kind with no items:

1. **Repos** — multi-select, one option per repo: label = repo name, description = its `note` (branch,
   local/cached/not cloned, why it was proposed; a ⚠ in the note must stay visible). Question text names
   which ones are proposed: *"Which repos are in scope? Proposed: a, b, c. Optional: if the suggestions missed a repo,
   choose Other and type its name, comma-separated: `web_app_vite`. To change the branch of a repo (ticked or added)
   write `repo=branch`: `orders_service=release/2.1`; both together: `web_app_vite, orders_service=release/2.1`. Added
   repos are traced like the ticked ones. Say each ticked repo's branch (the item's `branch`) in the question text.
   Leave Other empty and the run continues with the repos you ticked."* After the
   answers are written, tell the user what happened to each typed name (scope prints `added repo …` or
   `NOT on Bitbucket … dropped` in `scope.out`).
2. **Confluence pages / Jira** — multi-select; question text says they are NOT included unless picked.
3. **Figma sections** — label = section name, description = screen count + PRD overlap. If there are
   more than 8 sections, first ask one single-select: *Keep the proposed N sections (list them)* /
   *Pick sections myself* / *Skip Figma* — and only chunk the sections out on "Pick sections myself".

4. **No design** — only when the proposal has `no_design` (a link was given but no screens could be read): one
   single-select, header `Design`, *"No design is available (<no_design>). Do you want to proceed as it is?"* with
   options `Proceed without design` / `Stop`. Never answer it for the user. (When no link came with the run at all,
   `WAITING FOR DESIGN` above asks it earlier, with the extra `Add your design` choice.)

AskUserQuestion limits: 2-4 options per question, 4 questions per call, header ≤ 12 chars. Chunk a kind
into questions of up to 4 options (headers like `Repos 1/2`) and use several calls when needed. A chunk
with a single item becomes a single-select `Include <label>?` with options `Yes` / `No`.

## 4. Write the answers

Map every picked label back to its item `n` and write `$RUN/confirm/answers.json` with the Write tool:

```json
{"selected": [1, 2, 4, 9], "add_repos": ["web_app_vite"], "branches": {"svc_a": "feature/x"}}
```

- `selected` = the `n` of EVERY item to keep, across all kinds. An item the user did not pick is dropped.
- "Keep the proposed sections" → add the `n` of every figma item whose `include` is true. "Skip Figma" →
  no figma items.
- From "Other" text: bare names → `add_repos`; `repo=branch` → `branches`.
- At least one repo must be selected or added; if none, ask again instead of writing the file.
- With `no_design`: "Proceed without design" → add `"proceed_without_design": true`. "Stop" → write
  `"proceed_without_design": false`; scope exits with `STOP: no design available …` — relay it (add the Figma
  link to the PRD and rerun, or rerun with `--no-figma`) and stop.

## 5. Finish

Keep watching `scope.out` — relay Figma export progress (`Figma: x/y screens exported`) at most every
~30 s. When the process exits, read `$RUN/scope.json` and report:

- per repo: `source` (snapshot / snapshot-of-last-fetch / context-index-only), branch@sha, via (your
  checkout / repo cache), and any error;
- Figma: screens exported of screens found, per link; extra pages / Jira included;
- `timings_s` total and the slowest step;
- the run dir `$RUN`, and the cleanup command
  `uv run --project "$PROJ" python -m rfc_agent.scope cleanup "$RUN"` (removes the repo snapshots).
