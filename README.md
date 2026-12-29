# O1

Tata 1mg's agent toolkit for the software lifecycle: from a PRD to a grounded tech RFC, test cases and code,
with every claim about existing code cited to a file and line.

| Component | What it does | Status |
|---|---|---|
| **rfc-agent** | PRD → grounded tech RFC (Scope → Summarize). A Claude Code plugin | Pilot (0.1.0) |
| **Harness** | Agent-agnostic run loop, engines, contracts and policy that the agents share (`src/harness`) | In progress |
| **Testing agent** | Tech RFC → QA test cases (`src/workflows/testing`) | In progress |
| **Context layer** | Finds and traces code across repos, to ground every agent | Planned |
| **Coding agent** | Tech RFC → implementation | Planned |

Today the repo ships **rfc-agent**. The rest of this README covers it.

## rfc-agent

> **Pipeline (Scope → Summarize, `uv run rfc`)** — architecture and flow diagrams: **[docs/HLD.md](docs/HLD.md)**.
>
> **New user?** In Claude Code, say "Set up rfc-agent by following [CLAUDE_INSTALL.md](CLAUDE_INSTALL.md)". Claude does the rest.

RFC-generation pipeline: **PRD → grounded Tech RFC**. Each stage runs headless Claude Code agents with a
tightly scoped tool set; deterministic Python gates check the output between stages.

## One command

```
/rfc-agent:rfc --prd <confluence url>                  # in Claude Code: progress and every pause shown there
uv run rfc --prd <confluence url> [--jira KEY]         # in a terminal
```

Runs Scope → Summarize in order (scope · plan, trace, integrate · write + gate · review · fix · readable copy). Every
`--prd` starts a new run in its own folder, even for a PRD you ran before. A run that stopped is continued with
`uv run rfc --run-dir <that folder>` (no `--prd`); `--from <stage>` restarts at a stage. Read **`out/rfc.readable.md`** first; `out/rfc.md` is the
full RFC with citations. Options: `uv run rfc --help`. The stages, one by one:

## How it works

You give it a PRD. It reads the code of the repos the PRD touches and writes a tech RFC in which every statement
about today's code points to a file and line. Six stages run in order; each one hands files to the next, and a
deterministic Python gate checks the output before the next stage starts.

```mermaid
flowchart LR
    PRD["PRD<br/>(Confluence / Jira)"] --> S["<b>Scope</b><br/>pick repos, pages, Figma;<br/>snapshot the code"]
    S -->|"raw/prd.md<br/>repo snapshots"| I["<b>Investigate</b><br/>lead plans flows,<br/>tracers read the code in parallel"]
    I -->|"work/flows.json<br/>work/understanding.md"| D["<b>Draft</b><br/>lead writes the RFC,<br/>gate checks it"]
    D -->|"out/rfc.md"| R["<b>Review</b><br/>fresh reviewers, one per flow<br/>plus one cross-cutting"]
    R -->|findings| V["<b>Revise</b><br/>lead fixes or rebuts,<br/>reviewers confirm (max 2 rounds)"]
    V -->|"final out/rfc.md"| M["<b>Summarize</b><br/>short readable copy"]
    M --> OUT["out/rfc.readable.md<br/>out/rfc.md"]
    I <-. "missing snapshot or open question?<br/>asks you" .-> Q(("you"))
```

| Stage | What happens | Main output |
|---|---|---|
| Scope | Fetches the PRD, you confirm repos / pages / Figma sections, repos are snapshotted read-only | `raw/prd.md`, repo snapshots |
| Investigate | A lead agent splits the PRD into flows; tracer agents follow each flow through the code in parallel; the lead integrates the facts | `work/flows.json`, `work/understanding.md` |
| Draft | The same lead writes the RFC; gates check coverage, structure, citations, secrets and Mermaid | `out/rfc.md` |
| Review | Independent reviewers (one per flow plus one cross-cutting) check the RFC | review findings |
| Revise | The lead fixes the findings (or disagrees with evidence), the gate re-runs, reviewers confirm | updated `out/rfc.md` |
| Summarize | A concise copy of the final RFC | `out/rfc.readable.md` |

Pipeline diagrams in more detail: [docs/HLD.md](docs/HLD.md).

## Installing

Follow **[INSTALL.md](INSTALL.md)**. It picks the guide for the tool you run in: [CLAUDE_INSTALL.md](CLAUDE_INSTALL.md)
for Claude Code, [AXON_INSTALL.md](AXON_INSTALL.md) for Axon (`/rfc` and `/test`). They cover the prerequisites (access to
your Confluence / Jira and code host), installing the plugin, and first-time setup. Every setting is in
[CONFIG.md](CONFIG.md). The shorter "Setup" section further down is for
people working from a checkout.

## The stages

**Scope** (`python -m rfc_agent.scope`, or `/rfc-agent:scope` in Claude Code)
fetches the PRD, settles repos / pages / Figma sections in one confirm step, and snapshots the repos.
Everything it does, every decision rule and every edge case: **[docs/SCOPE.md](docs/SCOPE.md)**.
**Investigate** (`python -m rfc_agent.investigate --run-dir <run>`, or `/rfc-agent:investigate`) plans the flows, traces them
through the code with parallel agents and integrates the facts: **[docs/INVESTIGATE.md](docs/INVESTIGATE.md)**.
**Draft** (`python -m rfc_agent.draft --run-dir <run>`, or `/rfc-agent:draft`) has the same lead write the RFC
(`out/rfc.md`), then gates it (coverage, structure, CHANGE blocks, secrets, Mermaid lint; citations are checked as
it writes): **[docs/DRAFT.md](docs/DRAFT.md)**.
**Review** (`python -m rfc_agent.review --run-dir <run>`, or `/rfc-agent:review`) reviews the RFC with one fresh
reviewer per flow plus a cross-cutting one, in parallel: **[docs/REVIEW.md](docs/REVIEW.md)**.
**Revise** (`python -m rfc_agent.revise --run-dir <run>`, or `/rfc-agent:revise`) has the lead fix the findings, re-runs
the gate and has reviewers confirm, up to two rounds: **[docs/REVISE.md](docs/REVISE.md)**.
**Summarize** runs right after Revise (or `python -m rfc_agent.summarize --run-dir <run>`): a concise, human-readable copy of
the final RFC, `out/rfc.readable.md` — not reviewed: **[docs/SUMMARIZE.md](docs/SUMMARIZE.md)**.

## Harness

The repo also holds an agent-agnostic, workflow-agnostic harness. Its one workflow today is QA testing
(`harness run testing`). The kernel (`src/harness/`) owns the stage lifecycle, engine adapters, containment
policy, feature flags and observability; a workflow (`src/workflows/<name>/`) owns only its stages, gates and
vocabulary. The RFC pipeline above does not run on it.

```
$ uv run harness --help
usage: harness [-h] {run,flags,engines,workflows,doctor,record} ...

Run agent workflows on the agnostic harness kernel.

positional arguments:
  {run,flags,engines,workflows,doctor,record}
    run                 run a workflow
    flags               list/explain feature flags
    engines             list engine adapters with their doctor status
    workflows           list discovered workflows
    doctor              preflight: config, engines, MCP servers stages
                        reference
    record              build a replay recording from a finished run dir

options:
  -h, --help            show this help message and exit
```

One workflow is discovered today:

```
$ uv run harness workflows
WORKFLOW  PIPELINE                                                                  DESCRIPTION
--------  ------------------------------------------------------------------------  ------------------------------------------------------------
testing   sources -> generate_cases -> review_cases -> render_xlsx -> store_cases -> prerequisites  QA suite generation, evaluation, storage, and backend / web
```

That is the default: generate the suite, have a second agent review and correct it, upload it to Kiwi as PROPOSED for review, and list what prestag needs.
The rest is opt-in and runs on the same run dir: `evaluate` scores the suite on demand, and after review
`derive_spec -> execute_be` (backend), `derive_ui -> execute_web` (web UI, Playwright) and `publish_app`
(app UI, a Maestro report) run the CONFIRMED cases. See src/workflows/testing/README.md.

### Worked examples

Swapping the engine, globally or per stage — an argument, never a code edit:

```bash
# every stage on Pi; generate_cases stays on Claude Code
uv run harness run testing --feature TASK-29354 --rfc-run-dir ~/rfc-runs/TASK-29354 --engine pi --stage-engine generate_cases=claude-code
```

Turning a stage off and choosing a storage backend, for the testing workflow:

```bash
# skip the xlsx render (the JSON artifact is canonical), and upsert into Kiwi instead of local JSON
uv run harness run testing --feature TASK-29354 --rfc-run-dir ~/rfc-runs/TASK-29354     --disable-stage render_xlsx --set testing.storage=kiwi
```

Running an opt-in stage on an existing run — score the suite, then, after review, the confirmed backend cases:

```bash
uv run harness run testing --feature TASK-29354 --run-dir ~/rfc-runs/2026-11-03-testing-TASK-29354 --stages evaluate --enable testing.evaluate
uv run harness run testing --feature TASK-29354 --run-dir ~/rfc-runs/2026-11-03-testing-TASK-29354 --stages derive_spec,execute_be --enable testing.execute --curl ~/.secrets/curls/prestag.txt --env prestag --build <sha>
```

Asking the harness what it can be told to do — the surface an agent drives:

```bash
uv run harness flags --json          # every flag with type, default, scope, owner, env var and help
uv run harness flags --explain engine
uv run harness engines               # adapters + their doctor verdict
uv run harness doctor                # config, engines, and the MCP servers each stage references
```

Every toggle is a registered flag with help text, resolved `CLI > env > config > workflow > default`, and
every run writes the resolved set to `<run_dir>/flags.json`. `--json` is available wherever an agent
consumes the output. Exit codes are unchanged and remain the contract: **0** ok or operator quit,
**1** pipeline/config error, **2** gate failure, **3** engine failure.

### Engines

`claude-code` (default) is the existing `claude -p` primitive wrapped as an adapter — the path that months
of A/B numbers and the pre-existing test suite validate. `pi` drives
[`@earendil-works/pi-coding-agent`](https://github.com/earendil-works/pi) as a `pi --mode json` subprocess.
`replay` re-emits a recorded trace for parity runs and benchmarks. Selection is by name through the `engine`
and `stage_engines` flags. Pi has no MCP support, so a stage that names MCP servers is refused **before any
spend**, with the `--stage-engine` override that fixes it in the error message.

### Documentation

Start at **[docs/harness/README.md](docs/harness/README.md)**, which has a reading order for operators,
for agents driving the harness, and for contributors adding a workflow or an engine. The set:
[ARCHITECTURE](docs/harness/ARCHITECTURE.md) ·
[ENGINES](docs/harness/ENGINES.md) ·
[BENCHMARKS](docs/harness/BENCHMARKS.md).

## Setup

> Settings and failure signatures: **[CONFIG.md](CONFIG.md)**.

```bash
uv sync
mkdir -p ~/.config/rfc-agent
cp config.example.json ~/.config/rfc-agent/config.json && chmod 600 ~/.config/rfc-agent/config.json   # fill it in
```

**Contributing from a checkout?** Run `bash scripts/security/setup.sh` once. It installs the scanners the security
gate uses and turns on the pre-push hook (`make install-hooks`), so a push is scanned for secrets and internal names
before it leaves your machine. See [scripts/security/SECURITY.md](scripts/security/SECURITY.md).

**Config lives OUTSIDE the plugin**, in `~/.config/rfc-agent/config.json`: an installed plugin is replaced on every
update, and a config inside it once leaked credentials into plugin cache copies. It holds everything you supply —
team values (Atlassian site, service inventory, Langfuse host) and your own
(`REPOS_ROOT`, `RUNS_ROOT`, Langfuse keys, tokens). The harness's own working values ship read-only in
`config.harness.json`; any key you set in your config.json wins, and env vars win over both. Nothing org-specific
ships in the plugin. Details: CONFIG.md §1–§4.

## Install as a Claude Code plugin

The repo root is also a plugin (`.claude-plugin/` + `commands/`). From a **local checkout** (recommended —
config.json survives updates; a git-installed plugin cache is wiped on update):

```
/plugin marketplace add /path/to/rfc_agent
/plugin install rfc-agent@rfc-agent-marketplace
```

The same marketplace also lists **test-agent** (`plugins/test-agent/`): `/plugin install
test-agent@rfc-agent-marketplace`. Four commands (src/workflows/testing/README.md, "From chat"):

- `/test-agent:test` turns a finished RFC run into a QA suite in Kiwi, tells you what prestag needs, and once
  you have confirmed the cases runs them: backend cases over HTTP, web UI cases in Playwright, app UI cases
  from a Maestro run.
- `/test-agent:execute [web|backend|ui-agent|android|all]` runs the CONFIRMED cases of an existing run or Kiwi plan,
  on any environment: web in Playwright or by an agent in a browser, Android by its Maestro flow or an agent on the
  emulator; `--only-existing` starts the web tests already written at once, without the model.
- `/test-agent:evaluate` scores a suite against the rubric and the 14 compliance checks, on demand.
- `/test-agent:convert-flows` turns Android agent passes into validated Maestro flows (Claude Code only).

The case store is Kiwi or QSphere (`testing.storage=qsphere`, set up with `preflight setup-qsphere`). With
QSphere the suite goes up as drafts, people approve cases there, and the same commands run the approved ones and
record each result and its evidence (response JSON, screenshots, logs) in one QSphere execution, over QSphere's
MCP execution tools. `execute --feature <requirement>` runs a QSphere requirement with no earlier run. What
QSphere does not do yet, and how O1 works around it, is in `PLAN-qsphere-execute.md`.

Then `/rfc-agent:setup` once, and `/rfc-agent:rfc --prd <url>` per RFC (deliverables land in
`$RUNS_ROOT/<jira-key-or-slug>-<timestamp>/`, default `~/rfc-runs/`; continue a stopped run with
`/rfc-agent:rfc --run-dir <folder>`). `/rfc-agent:doctor` preflights
config/binaries/MCP/repos. Installed from a **directory** source, the plugin serves the checkout live — but
Claude Code caches the manifest, so after a version bump reload the session (or re-add the marketplace).

## Tests

`uv run pytest` — stages, gates, the harness kernel and the testing workflow (fake engines, no model calls).
