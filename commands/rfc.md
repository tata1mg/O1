---
description: Generate a tech RFC from a PRD — the whole pipeline (Scope → Summarize) in one command; progress and every pause shown here
argument-hint: status [run folder]  |  --prd <confluence-url | page-id | file> [--figma LINK] [--instructions TEXT|FILE] [--jira KEY] [--repos a,b] [--no-figma] [--preset balanced|fast] [--no-ask] [--ask-review] [--langfuse-verbose true|false] [--engine claude-code|axon] [--stage-engine STAGE=ENGINE]  |  --run-dir <run folder> (continue a stopped run)  |  or plain words with the PRD link, e.g. Build an rfc from <PRD link> and use the latest flows
---

Run the whole rfc-agent pipeline for: `$ARGUMENTS`

Every `--prd` starts a NEW run in its own folder (`<name>-<timestamp>`), even for a PRD that was run before. A run
that stopped, paused or failed is continued with `--run-dir <that folder>` and no `--prd`: same folder, same
options, finished stages skipped. Say which of the two this is in your first line, with the folder name.

It runs in the background (typically 30–60 min — say so once at the start). YOU are its progress view and its pause
UI: relay milestones in short lines, open one task card per agent (section 2), and at each pause show the
proposal as AskUserQuestion selections and write the answers back. Never answer a pause yourself. No browser pane.

## Status (`$ARGUMENTS` starts with the word `status`)

Nothing starts and no run folder is created. This is read-only: it works for runs started from Claude Code or from
Axon, because each run writes `logs/run.pid` itself.

Run exactly this, with the folder after `status` appended if one was given, and print its output as it is:

```
uv run --project "${CLAUDE_PLUGIN_ROOT}" python -m rfc_agent.status [<run folder>]
```

It prints one table, a row per run that is running (or the latest run when none is): folder and PRD, engine, status
(in progress / paused for user input / done / failed / stopped / killed), stage, what it is doing now, time elapsed
and start time. Then stop. **Do not ask the user anything, do not offer to stop, keep or kill a run, and do not
comment on several runs sharing a PRD.** The user asked only to see the state.

## 0. Read the request

`$ARGUMENTS` is either flags (`--prd …`) or plain words ("Build an rfc referring this PRD <link> and pick the
latest flows"). Turn it into flags first, in its own command:

```
uv run --project "${CLAUDE_PLUGIN_ROOT}" python -m rfc_agent.intake --shell <<'RFC_REQUEST'
$ARGUMENTS
RFC_REQUEST
```

It prints one shell-quoted line. **Use that line wherever `$ARGUMENTS` appears below**, pasted literally (flags given
as flags come back unchanged). Plain words become `--prd`, `--figma`, `--instructions <file>`, `--input-mode prompt`
and `--prompt-text <file>`; the run's Langfuse trace is tagged `input:prompt` and carries the prompt (300 words at
most). If it exits 2 there was no Confluence PRD link in the words: relay its message and stop — nothing starts.
Say in one line how you read it (PRD, Figma links, whether instructions were taken).

`--figma <link>` (repeatable) and `--instructions <text | file>` also work as flags. A Figma link given either way
replaces the PRD's own links; the instructions win over the PRD where they conflict (the untouched PRD is kept as
`raw/prd.source.md`, the instructions as `raw/instructions.md`).

## 1. Start

```
PROJ="${CLAUDE_PLUGIN_ROOT}"
RUN="$(uv run --project "$PROJ" python -m rfc_agent.scope run-dir $ARGUMENTS)"     # a new folder for --prd; the --run-dir given when continuing
mkdir -p "$RUN/logs"
TASK="rfc pipeline · <run folder name>" O1_LAUNCHER=claude-code uv run --project "$PROJ" rfc $ARGUMENTS --run-dir "$RUN" --confirm-file > "$RUN/logs/run.out" 2>&1
```

Run the last line with `run_in_background`. The terminal's task list (`/tasks`) names a background shell by the
**start of its command**, so send it as one command that begins with the `TASK="…"` label: write `$PROJ` and
`$RUN` out as literal paths, and put no `cd`, `PROJ=` or other assignment in front of it.

Preflight first (seconds). Which engine each stage runs on comes from the flags in `$ARGUMENTS` and from config
(`AGENT.ENGINE`, `AGENT.STAGE_ENGINES`), so ask the pipeline rather than reading the flags:
`uv run --project "$PROJ" python -m rfc_agent.axon_agent engines $ARGUMENTS` prints `{"scope": "claude-code", …}`.

When `scope` is `claude-code`: `claude mcp list | grep -iE "^atlassian"` —
a user-scope server named `atlassian` at `https://mcp.atlassian.com/v2/mcp` must show ✔ Connected (the
`claude.ai Atlassian` connector is v1 and does not count). If it is not, stop and tell the user to add it
(`claude mcp add --scope user --transport http atlassian https://mcp.atlassian.com/v2/mcp`), then `/mcp` to sign in. VPN is needed for the
context layer and Bitbucket. Then Langfuse: `uv run --project "$PROJ" python -c "from rfc_agent import observe; raise SystemExit(observe.preflight())"`
— exit 2 means the keys are missing (tracing is required): stop and relay its message (add the keys to the config;
`/rfc-agent:setup` fills them in). There is no way to run untraced.

**Axon** (when any stage in that map is `axon`): those agents run on the org's managed Pi instead of
`claude -p`; progress, pauses and outputs look the same. Preflight
`uv run --project "$PROJ" python -m rfc_agent.axon_agent doctor` — anything but `axon: READY` stops the run; relay
its FAIL lines (each names its fix). When `scope` is `axon`, Scope fetches a Confluence/Jira PRD through Axon's own
Atlassian MCP sign-in, which the doctor checks, so the Claude Atlassian check above is skipped. Pass the doctor
`--no-atlassian` when `scope` isn't `axon`, or for a local `--prd <file>` with no `--jira`.

## 2. Relay progress

Don't poll. The background shell only notifies you when the whole run exits, and a pause happens mid-run — if
you wait to "check again in 20 s", nothing wakes you and the user sits at a pause. Right after the launch (in
the same turn), start a **Monitor** (`timeout_ms` 1800000, description `rfc run events`):

```
cd "$RUN/logs" && touch run.out progress.jsonl activity.log && tail -n +1 -F run.out progress.jsonl activity.log | grep --line-buffered -E 'WAITING FOR|press ⌥⌘P|ONE-TIME SETUP|OLD rfc-agent plugin|STOPPED|Langfuse observability|\[rfc\] ── |"text"|▶ started'
```

Each event is one of:

- a `WAITING FOR …` line — **a pause. Ask the question first (section 3), before anything else in that turn**:
  no status post, no card, no file reads beyond the proposal. Relay the rest after the answers are written.
- another line from section 3's table — act on it at once.
- a `[rfc] ── <Stage> — … ──` banner or a `progress.jsonl` line (`text` field: plan, tracers done, gate,
  reviewers done, fix rounds, readable copy) — post what's new, one short line per milestone (group several).
- a `▶ started · … · card <name>` line from `activity.log` — open that agent's card (below).

A Monitor lives at most 30 min and the run takes 30–60, so when it expires and the run is still going, re-arm it
with `tail -n 0 -F` (not `+1`, which replays everything) — and in the same turn read the last ~20 lines of
`run.out` yourself, so a pause that landed between the two monitors isn't missed. Stop it (TaskStop) when the
run exits.

Don't quote agents' reasoning in chat — the cards below carry it. If the user asks what an agent is doing, read
`$RUN/logs/status.json` (each agent's `last` action) or the end of its card log.

**One card per agent.** Every agent (Scope's repo discovery, lead, tracers, UI readers, reviewers, the summarizer)
writes its own log,
`$RUN/logs/agents/<stage>.<agent>.<step>.log`: its tool calls, its messages, and a final `■` line with the
`claude --resume … --fork-session` command that opens the full session. For each `▶ started · … · card <name>`
event the Monitor delivers, start (once, never twice for the same name):

```
TASK="<stage> · <agent>" uv run --project "$PROJ" python -m rfc_agent.watch "$RUN" <name>
```

with `run_in_background`, e.g. `TASK="investigate · T1" uv run --project /path/to/plugin python -m rfc_agent.watch
/path/to/run investigate.T1.run`. Same rule as the launch: the label first, literal paths, nothing in front. It shows as a task
card that runs while the agent works and finishes with it; clicking it shows the agent's output. Don't read
these cards' output yourself and don't post about them — they are for the user. Say once, at the first card:
*"Each agent has its own card — click one to see what it's doing."* `$RUN/logs/activity.log` is the one-line
feed across all agents (`tail -f` it in a terminal if you'd rather watch everything in one place).

**The rfc agents pane.** The plugin also draws a pane (hooks/register.tsx) that opens by itself when the
launch command above runs (it reads `--run-dir`, so that path must be literal): every agent with its state
and call count, and the newest running agent's log under it. The person picks another agent with its number
key once the pane has the keyboard (ctrl+x tab, or a click), `0` goes back to following the newest, Esc
returns to the prompt. `/rfc-agents <absolute run folder>` opens it on any run. Mention it once, with the
first card: *"The rfc agents pane beside the chat shows every agent — ctrl+x tab, then a number, to read
one."* It is drawn in the terminal; nothing is served or opened in a browser.

## 3. Things that need the user — these arrive as Monitor events from `run.out`

| Line | What to do |
|---|---|
| `press ⌥⌘P` (Scope, Figma) | One line: *"Figma is open at the linked design — press ⌥⌘P in Figma (Plugins → Development → rfc-agent Figma snapshot) and keep the plugin window open."* |
| `ONE-TIME SETUP` / `Figma plugin: import it from the repo` | Relay the import step and the manifest path verbatim |
| `an OLD rfc-agent plugin window is still exporting` | Tell the user to close the plugin panel (✕) and press ⌥⌘P again |
| `WAITING FOR DESIGN` (Scope) | No Figma link came with the run: ask the design question — section 3 of `${CLAUDE_PLUGIN_ROOT}/commands/scope.md` (proposal `$RUN/confirm/design.proposal.json` → answers `$RUN/confirm/design.answers.json`) |
| `WAITING FOR FIGMA LINKS` (Scope) | The PRD links the same Figma file more than once: ask which links to use — the `WAITING FOR FIGMA LINKS` bullet in `${CLAUDE_PLUGIN_ROOT}/commands/scope.md` (proposal `$RUN/confirm/figma-links.proposal.json` → answers `$RUN/confirm/figma-links.answers.json`) |
| `WAITING FOR CONFLICTS` (Scope) | The instructions contradict the PRD: ask each conflict — the `WAITING FOR CONFLICTS` bullet in `${CLAUDE_PLUGIN_ROOT}/commands/scope.md` (proposal `$RUN/confirm/conflicts.proposal.json` → answers `$RUN/confirm/conflicts.answers.json`) |
| `WAITING FOR PRD CONFLICTS` (Scope) | The PRD contradicts itself: ask which line holds — the `WAITING FOR PRD CONFLICTS` bullet in `${CLAUDE_PLUGIN_ROOT}/commands/scope.md` (proposal `$RUN/confirm/prd-conflicts.proposal.json` → answers `$RUN/confirm/prd-conflicts.answers.json`) |
| `WAITING FOR SELECTION` (Scope) | Scope's selection: follow sections 3–4 of `${CLAUDE_PLUGIN_ROOT}/commands/scope.md` (proposal `$RUN/confirm/proposal.json` → answers `$RUN/confirm/answers.json`) |
| `WAITING FOR PAUSE 1` / `WAITING FOR PAUSE 2` (Investigate) | Follow section 3 of `${CLAUDE_PLUGIN_ROOT}/commands/investigate.md` (`$RUN/confirm/investigate-pause<n>.proposal.json` → `.answers.json`) |
| `WAITING FOR APPROACH` (Investigate) | Approve the approach the RFC is written for: "The approach pause" in section 3 of `${CLAUDE_PLUGIN_ROOT}/commands/investigate.md` (`$RUN/confirm/investigate-approach.proposal.json` → `.answers.json`) |
| `WAITING FOR PAUSE 3` (Review, only with `--ask-review`) | Follow section 3 of `${CLAUDE_PLUGIN_ROOT}/commands/review.md` (triage) |
| `Langfuse tracing is required but the Langfuse keys are missing` (exit 2) | Nothing ran. Relay the message: add `LANGFUSE.PUBLIC_KEY`/`SECRET_KEY` to the config (`/rfc-agent:setup` does it) |
| `[rfc] STOPPED at …` | Report the stage and the lines just before it (the cause), and that `/rfc-agent:rfc --run-dir <that folder>` continues it |

Read the referenced section only when that pause arrives.

## 4. Finish

When the process exits, read `$RUN/logs/run.json` and report in a few lines:
- time and cost (total, and the biggest stage);
- the review outcome from `$RUN/review/status.json` — counts by status, and every `unresolved` / `not_reviewed`
  finding (id, severity, claim): those are in the RFC's "⚠ Unresolved review findings" section;
- the files: **`$RUN/out/rfc.readable.md`** (read this first), `$RUN/out/rfc.md` (the full RFC with citations),
  `$RUN/review/review.md`.
- Every agent's full Claude Code session is listed in `$RUN/logs/sessions.json` (`<stage>.<agent>.<step>` →
  session id). Offer once: `cd "$RUN" && claude --resume <id> --fork-session` opens one (`--fork-session` keeps
  the run's own session untouched — the lead's is resumed by later stages).
- **Ask for a rating, once.** After the report, follow `${CLAUDE_PLUGIN_ROOT}/commands/feedback.md` from section 2.
  For a finished run it opens with *"How was this RFC overall?"* (`👍 Good`, `👍 Good, with notes`, `👎 Needs work`, `Later`): a plain
  👍 is one tap, and the other two ask what was wrong in each area; the rating lands in the run's Langfuse trace. On
  `Later`, say they can run `/rfc-agent:feedback` any time after reading the RFC, and drop it.
  If the run STOPPED or FAILED, still offer it once: the form opens on the stopped or failed path (why you stopped
  it, or is the recorded cause right, then would you run it again) because the run's own record already says how it
  ended; do not ask that again.
- The repo snapshots under `$RUN/_snap/` can be removed with
  `uv run --project "$PROJ" python -m rfc_agent.scope cleanup "$RUN"` once nobody needs to re-run a stage.
