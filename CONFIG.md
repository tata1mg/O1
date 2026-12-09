# CONFIG — settings and troubleshooting for rfc-agent and test-agent

A reference, not an install guide. To install, start at [INSTALL.md](INSTALL.md): it picks the guide for Claude
Code or Axon, and the agent checks every prerequisite for you. Come here to look up what a setting means, or what
a failure message points to. `/rfc-agent:doctor` (Claude Code) and `/rfc doctor` (Axon) check the whole setup at
any time.

## 1. The config files

Two files are merged (later wins), then environment variables:

| File | Holds | Who edits it |
|---|---|---|
| `config.harness.json` (plugin root) | the harness's own working values: models, timeouts, tracing behaviour, each with a note | nobody; read-only, an update replaces it |
| `~/.config/rfc-agent/config.json` | everything you supply: team values, your folders, keys and tokens | you (`chmod 600`) |

Dicts merge key by key, so you only write what you want different from `config.harness.json`. Nothing
org-specific ships in the plugin, and nothing you edit lives inside it. [config.example.json](config.example.json)
is the template; the install guides create your file from it and ask for what is missing. An unknown top-level key
(a typo like `REPO_ROOT`, or one left from an older version) is reported once and ignored.

**Never put a password in it.** The Kiwi password stays in `~/.tcms.conf` (`chmod 600`).

## 2. RFC settings

**Team values** (the same for everyone on your team; ask a teammate):

| Key | What it is |
|---|---|
| `ATLASSIAN.SITE` | Your Atlassian site. Scope fetches Confluence and Jira from it |
| `MCP.mcpServers.mind1.url` | Direct Mind1 URL for Claude Code or Axon fallback; defaults to `https://mind1.1mg.com/mcp` when the entry exists |
| `SERVICES_MAP.REPO` / `PATH` | Where your repo-to-deployed-service inventory lives |
| `GIT_REPOS_REMOTE` | The team's clone address with `{repo}` where the repo name goes, for example `git@bitbucket.org:<workspace>/{repo}.git` (copy it from any repo's Clone button). Scope clones the repos a PRD touches from it, and the Android setup clones `maestro-automation` from it. Leave empty to take it from the first git checkout in `REPOS_ROOT`. Env `RFC_AGENT_GIT_REPOS_REMOTE` wins |
| `REPOS_EXCLUDE` | Repos Scope never offers (for example an evals repo holding model answers) |
| `LANGFUSE.HOST` | Your team's Langfuse |

**Yours:**

| Key | What it is |
|---|---|
| `REPOS_ROOT` | Parent folder of your repo checkouts. A partial set is fine: Scope clones the repos you pick |
| `RUNS_ROOT` | Where run folders land (default `~/rfc-runs`). Keep it **outside** `REPOS_ROOT`: anything searchable there can be cited as if it were source |
| `LANGFUSE.PUBLIC_KEY` / `SECRET_KEY` | Your keys, from the team vault |
| `MCP.mcpServers.mind1.headers` | Your Mind1 token (`"Authorization": "Bearer <token>"`) |
| `OBS.USER_ID` | Trace identity. Order: `OBS.USER_ID`, then `git config user.email`, then `$USER`. Set it on CI or shared machines |

## 3. Engine settings (`AGENT`)

All optional. The pipeline runs on Claude Code by default; Axon is opt-in, per run or per stage.

| Key | What it is |
|---|---|
| `AGENT.ENGINE` | `claude-code` (default) or `axon` |
| `AGENT.STAGE_ENGINES` | Pin single stages, for example `{"review": "axon"}`. `--engine` and `--stage-engine` on a run beat both |
| `AGENT.DEFAULT_MODEL` | Keep the **`[1m]` suffix**, or the first request fails with `Prompt is too long` |
| `AGENT.CLAUDE_BIN` | The `claude` binary (default `claude`) |
| `AGENT.CLAUDE_CONFIG_DIR`, `AGENT.CLAUDE_CODE_OAUTH_TOKEN_FILE` | A separate Claude login for the agents. Empty means your normal login (a subscription or an API key both work) |
| `AGENT.EXTRA_DISALLOWED_TOOLS` | Comma-separated tool or server patterns denied in every stage (for example a claude.ai connector you keep away from the agents) |
| `AGENT.AXON.BIN` | The `axon` binary (default `axon`) |
| `AGENT.AXON.ATLASSIAN_SERVER` | The Atlassian server's name in Axon's `mcp.json`, used by Scope (default `atlassian`) |
| `AGENT.AXON.MODELS` | Maps the stages' Claude models to gateway models, by tier or exact id. `python -m rfc_agent.axon_agent models` prints the mapping |
| `AGENT.AXON.THRESHOLD_COMPACTION` | Allow Axon's early compaction (default `false`: it summarises evidence away) |
| `AGENT.AXON.RECONNECTS` | Resumes after a lost gateway connection (default 2) |
| `SCOPE.DISCOVERY_MODEL` | The model of the agent that finds the repos a PRD touches (default `claude-opus-5-5`) |

Precedence for the engine: `--stage-engine` > `--engine` > `AGENT.STAGE_ENGINES` > `AGENT.ENGINE` > `claude-code`.
`logs/run.json` records which engine each stage used. The model mapping and what differs on Axon are in
[AXON_INSTALL.md](AXON_INSTALL.md#beyond-rfc-and-test).

## 4. Testing settings (`TESTING`)

test-agent's settings, one per `testing.*` flag. The install guides fill them by asking; you rarely edit them by
hand. Every flag: [src/workflows/testing/README.md](src/workflows/testing/README.md).

| Key | Written by | What it is |
|---|---|---|
| `storage` | `preflight setup-kiwi` | `kiwi` for the team's Kiwi, `json` for offline trials (default `json`, which never opens a socket) |
| `kiwi_web` | `preflight setup-kiwi` | The Kiwi web URL (team value) |
| `product_prefix` | `preflight setup-kiwi` | The Kiwi product prefix, for example `Sandbox / ` (team value) |
| `kiwi_user` | `preflight setup-kiwi` | The Kiwi account the agent records as. It must be the agent's own: a case saved by any other account counts as touched by a human and is never overwritten |
| `kiwi_url`, `insecure_tls` | `preflight setup-kiwi` | The XML-RPC address if it differs from the web URL, and whether to skip TLS verification |
| `environments` | `preflight setup-web` | Comma-separated environment names a run may target |
| `base_url_template` | `preflight setup-web` | The web address with `{env}`, for example `https://{env}.example.com` |
| `production_base_url` | `preflight setup-web` | The live site's address, so "on prod" needs no typing. It only names the address: running there still needs `--production` |
| `sessions_dir` | `preflight setup-web` | Folder of recorded login sessions (default `~/.secrets/playwright`). Files are passed to the browser, never read |
| `ui_login`, `curl` | `preflight setup-web` | The **path** of a test-account login file, and of a captured curl (the path is stored, never the contents) |
| `maestro_repo` | `preflight setup-android` | Your `maestro-automation` checkout. Android runs stop with a how-to-set-up message when it is empty |

Secrets for testing stay out of this file: the Kiwi password in `~/.tcms.conf`, logins and curls under
`~/.secrets/`.

## 5. Connections

**Atlassian** (needed for Confluence and Jira PRDs; a local `--prd file.md` needs none).
- *Claude Code:* Scope fetches through your own signed-in Atlassian server, because Python cannot ride the OAuth
  itself. It needs a user-scope server on **Atlassian MCP v2** (v1 is deprecated and its tools are gone):

  ```bash
  claude mcp add --scope user --transport http atlassian https://mcp.atlassian.com/v2/mcp
  claude mcp list
  ```

  Authenticate with `/mcp` inside a `claude` session; `claude mcp list` must show `✔ Connected`. The server must be
  named `atlassian` and added with `--scope user` (the run's headless `claude` starts from the run folder, so a
  project-scoped server is not seen). **Already on v1?** Run `claude mcp remove atlassian` first, then the add above.
  The `claude.ai Atlassian` connector is still v1: it does not work here.
- *Axon:* `axon pi mcp login atlassian` (the install guide does it). `AGENT.AXON.ATLASSIAN_SERVER` names the server.
  **Already on v1?** `axon pi mcp remove atlassian`, `axon pi mcp add atlassian --url https://mcp.atlassian.com/v2/mcp`,
  `axon pi mcp login atlassian`.

**RFC context.** `AGENT.AXON.CONTEXT` applies only to Axon stages:

- `auto` (default): prefer Mind1 through Axon's gateway. If the gateway is unavailable and the direct
  connection verifies successfully, announce and use it. A user-level entry that only Pi can resolve is
  not selected automatically, since checking the O1 entry would not verify the server the agent uses.
- `mind1`: require the gateway; never fall back. Axon sign-in is enough once your key has Mind1 access.
- `mind1-direct`: use direct HTTP on Axon without probing the gateway. Claude Code always uses direct HTTP.

**Direct setup:** connect to VPN and configure `MCP.mcpServers.mind1` in O1's user config with a bearer
header from the team vault. The URL defaults to `https://mind1.1mg.com/mcp` if left out of that entry.
On Axon, a user-level server named `mind1` overrides O1's direct entry; set the same endpoint there if
you use that override. Gateway-only users can leave these entries out.

**Updating an existing setup:** rename the previous context server entry to `mind1` and update its URL.
If you explicitly selected the previous direct backend in `AGENT.AXON.CONTEXT`, change it to `mind1-direct`.
Start a new run rather than resuming a run that used the old direct tool names.

With neither connection usable in `auto`, Scope can use manually supplied repos (`--repos a,b`). A run pins
its selected Axon connection and exposure across resumes. `/rfc doctor` reports the selected connection and
effective access. The gateway probe uses a small model, so it can incur a small charge.

**bitbucket** (optional, Scope's fallback). When your service-inventory repo is not checked out and the 7-day
cache is stale, Scope reads the file through this local stdio server from a `bitbucket-mcp` checkout (workspace is
the team's; `BITBUCKET_USERNAME` and `BITBUCKET_APP_PASSWORD` are yours, read scopes only). Without it the run
still works and the mapping falls back to `STEERING.REPO_ALIASES`.

**Langfuse.** Tracing is required, and a run without keys refuses to start. Set `LANGFUSE.PUBLIC_KEY`,
`SECRET_KEY` and `HOST` (or the standard environment variables, which win). There is no setting or flag to turn it
off. On a shared Claude subscription the Claude account email is meaningless, so each person's
`git config user.email` should be their own.

**Figma** (RFCs, only when a PRD links designs). Scope exports the linked frames through the Figma **desktop app**
and the rfc-agent snapshot plugin; no Figma MCP server is involved. Import the plugin once from its fixed folder:
Figma, Plugins, Development, Import plugin from manifest, then
`~/.rfc-agent/figma_snapshot_plugin/manifest.json`. Every run refreshes that folder from the installed plugin, so
Figma always runs the latest version. Scope then asks you to press one shortcut per link.

## 6. Failure signature, cause, fix

| You see | Root cause | Fix |
|---|---|---|
| `Prompt is too long`, $0-1, first request | A bare model id (200K window) plus a fat startup manifest | Keep `[1m]` in `DEFAULT_MODEL`; prune connectors with `EXTRA_DISALLOWED_TOOLS` |
| `unknown key(s) [...] are ignored` | A typo, or a key left from an older version | Fix or delete it |
| Scope stops: `ATLASSIAN.SITE is not set` | Team values missing | Add them to your `config.json` (ask a teammate), or re-run the install guide |
| Scope says Atlassian is not connected | No signed-in Atlassian server | Section 5, then re-run |
| `context layer unavailable: … did not answer` | mind1 unreachable | VPN on; check `url` in `config.json` |
| `context layer unavailable: … refused the token (HTTP 401/403)` | The token is wrong or expired | Check `headers` in `config.json` (or in your own Axon `mind1` entry, which wins on Axon) |
| `context layer unavailable: … a get_index_info call failed: <error>` | The server answered but the probe call did not work: the tool, a permission, the server, or authentication | Read the error after the colon; check the server, that it offers `get_index_info`, the URL and the headers |
| `context layer unavailable: … TLS failed` / `bad URL` | A certificate problem, or a malformed `url` | Fix the URL or the server's certificate; the VPN is not the cause |
| `Mind1 direct: your Axon entry for mind1 could not be checked` (doctor) | Your own Axon entry's headers use `!command`, or a `${VAR}` that isn't set | Set the variable, or check that entry yourself; Scope still runs and fails discovery if it can't reach mind1 |
| `context layer unavailable: your Axon entry for mind1 …` | Your own `mind1` in `~/.axon/pi/mcp.json` is disabled, hidden, or has an exposure O1 doesn't support. It replaces O1's on Axon | Use `direct` or `codemode` exposure, or remove the entry |
| `Mind1 isn't available in the Axon gateway tool list` | Mind1 is missing from the gateway catalog for this session | Check Mind1 access and exposure in Axon's `/mcp`; ask for a grant, or configure direct Mind1 |
| `Axon disabled gateway MCP` | A gateway-wide refusal (e.g. no allowed MCP grants, IP restriction, budget) or disabled server | Check gateway access, network and budget in Axon |
| `repo discovery failed (0 successful … lookups …)` | The discovery agent did not ground its suggestions in context results | Add repos on the confirm screen (`+name`); run `/rfc doctor` to see why |
| Run refuses to start: Langfuse keys missing | Tracing is required | Add the keys from the vault |
| `~/.tcms.conf is missing` / `testing.storage is 'json'` | Kiwi is not set up on this machine | Re-run the install guide for testing. You write `~/.tcms.conf` yourself |
| `Kiwi … is unreachable` | VPN off, a wrong Kiwi URL or login, or Kiwi itself is down (a 502 or 503) | Check your Kiwi setup: the VPN is on, `kiwi_web` and `kiwi_user` in `TESTING` are right, and `~/.tcms.conf` has your url, username and password. Run `python -m workflows.testing.preflight testing` to see which check fails, then retry |
| `Playwright is not installed` / `needs Chromium build …` | The web runner's browser is missing | Run the command the message names, in the plugin's `tools/ui-runner` |
| `no Android device is ready` / `no maestro-automation checkout` | No booted emulator with the app, or `maestro_repo` is empty | Boot the emulator; run `preflight setup-android --clone`, or re-run the install guide and say yes to Android |
