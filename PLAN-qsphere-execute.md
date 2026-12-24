# Way 1 with QSphere: generate, execute and evidence from the terminal

Date: 2026-12-18 (second revision). O1 branch `feat/o1-qsphere-phase1`. Read against QSphere `origin/master`
`0c46c03`; the MCP execution code is unchanged since `c3ddded`.

**What changed since the first revision.** QSphere shipped five MCP tools for an agent that runs cases itself:
`get_requirement_cases`, `create_execution`, `post_case_result`, `upload_evidence` and `finish_execution`, plus
a raw upload route, `POST /api/v1/mcp/evidence/{execution_id}`, for large files. The QSphere team says they are
live on staging (`https://stagqsphere.1mg.com/api/v1/mcp`, 2026-12-18). Staging also answers OPTIONS 405 on the
evidence route.

They replace most of the `/worker/executions` routes (QX-1 to QX-5) the first revision asked for. The plan below
uses them, says what O1 does around what they don't cover, and keeps only the remaining asks for QSphere.

Way 1 = the user runs the test agent in their terminal (Claude Code `/test-agent:*` or Axon `/test`) and sees the
results in QSphere:

1. **Generate**: the suite goes to QSphere as drafts. People review and approve the cases there.
2. **Execute**: the **approved** cases run (API, web, Android). QSphere gets one execution with a result per case.
3. **Evidence**: next to each result, the files O1 makes today:
   - the failure screenshot (JPEG) of web and Android agent cases;
   - the full response body (JSON) of each API case;
   - Maestro's logs and commands file.

## 1. How O1 talks to QSphere

| Part | Route | Why this one |
|---|---|---|
| Generate (built) | `POST /worker/import/cases` | Keeps the O1 case id (`external_id`), the type (negative and boundary stay), up to 15 tags (O1 sends 8 today), and the case's own steps. It never runs QSphere's reusable-step extraction (`save_imported_cases` doesn't call `flow_discovery`) |
| Read, run, record, evidence (new) | MCP `tools/call` over HTTP: `get_requirement_cases`, `create_execution`, `post_case_result`, `upload_evidence`, `finish_execution` | What QSphere built for this. Stateless JSON-RPC POST, which O1's `health()` already makes |
| Evidence over 20 MB | `POST /api/v1/mcp/evidence/{execution_id}?kind=&case=&filename=`, raw body | `upload_evidence` takes base64 up to 20 MB |

There is one token for all of it: the agent token in `O1_QSPHERE_TOKEN` or `~/.config/rfc-agent/qsphere.token`.
It needs write access. Everything it writes is recorded as the token's creator, and since `24c8a1a`, edits made
through a token name the token.

**Why not the MCP for generate as well.** `import_test_cases` drops the O1 id (it only goes into the title),
reduces the type to smoke, sanity, regression or functional, and replaces the tags. It also runs reusable-step
extraction, which moved two of FUNC-03's steps into a reusable step during the TEST-DEMO1 trial.

## 2. O1's store calls against the new tools

| O1 call (used by) | With the new tools | What O1 does around it |
|---|---|---|
| `list_cases(feature, status, tags)` (derive_spec, derive_ui, agents, status) | `get_requirement_cases(service, requirement=feature)`: every field, including `review_status`, `external_id`, tags, preconditions, test data, `flow_refs` | **Maps** with `case_from_qsphere` (built). It keeps only cases with an `external_id`, because the stages need an O1-shaped id. It keeps a map from O1 id to QSphere id. **Gap A1:** steps that were moved into a reusable step come back only as a `flow_refs` reference, not as text |
| `create_run(feature, build, env, extids, require_tag)` (5 executing stages) | `create_execution(service, name, environment, build_version, device)` | Computes `attached`, `skipped_unconfirmed` and `skipped_wrong_execution` itself, from `list_cases`. **Reuses the open execution in the same process** for the same feature + env + build: `execute_ui_agent` and `execute_app` call this twice, once for `exec:ui` and once for `exec:manual`. Execution id = QSphere's. **Gap A4:** the execution belongs to the service, not to the requirement |
| `record_execution(run, extid, status, actual, duration_s, props, finished_at)` | `post_case_result(execution_id, case=<QSphere id>, status, reason, output, duration_ms, step_results)` | PASS → passed, FAIL → failed, BLOCKED → blocked. **ERROR → blocked**, with "harness error:" at the start of the reason (QSphere has no error status). `props` go into `output` as `key: value` lines. The case is named by QSphere id, never by external id or title, because those are looked up across the whole service. Returns `<execution>:<case id>`. `finished_at` is not sent (gap A6) |
| `attach("execution", id, name, bytes, replace)` (execute_be, ui_record, publish_app) | `upload_evidence(execution_id, case, kind, filename, content_base64)`, or the raw route above 20 MB | Kind from the extension: png/jpg → screenshot, json → json, log/txt/yaml → log, webm/mp4 → video, zip → trace. Sizes up to QSphere's limits (10 MB for screenshot, json and log; 100 MB for video and trace) through `max_attachment`. The result must be posted first, and every stage already does that. **Same name twice:** the store remembers what it uploaded in this execution, returns False for `replace=False`, and uploads again for `replace=True`. QSphere keeps both copies (gap A5) |
| `attachment_url(scope, id, name)` (ui_record, publish_app comments) | `upload_evidence` returns `/services/{service}/execution-evidence/{id}` | That is an API path that needs a person signed in. **Gap A3:** until QSphere gives a URL the UI can open, the store returns "" and the comment says "(attached)" |
| `comment_execution(id, text)` (ui_record, publish_app; convert_flows later, from another process) | No tool | **While the execution is open:** post the case's result again with the same status and reason, and `output` = the earlier output + the comment (posting again replaces the result). **After finish** (convert_flows): QSphere refuses a post, so the comment stays in the run folder and the log says so. **Gap A2** |
| `finish_run(run_id)` (5 executing stages, built) | `finish_execution(execution_id)` | One execution per stage run. Cases attached but never reported are left as they are (QSphere doesn't mark them "not run") |

## 3. Needed from the QSphere team (what is still missing)

| # | Ask | Why | Priority |
|---|---|---|---|
| A1 | `get_requirement_cases` returns **each case's steps with its reusable steps expanded** (and their values filled in), or the reusable steps' content next to `flow_refs` | Today a case whose steps were moved into a reusable step (QSphere's import, or "Find repeated steps" in the UI) comes back with only part of its steps. O1 would then run an incomplete case. `get_system_knowledge` lists reusable steps by name and key, but `flow_refs` names them by id, and their steps are cut at 140 characters | **Blocker** for cases touched by extraction. Cases O1 uploads are safe until someone presses "Find repeated steps" |
| A2 | A comment (note) on a case result that **adds to it** and is **accepted after `finish_execution`** | `convert_flows` comments later, from another process, on an execution that is already closed. Re-posting a result replaces its output, and isn't allowed after finish | Should |
| A3 | A **link the QSphere UI can open** for evidence, an execution and a requirement (or the UI's URL patterns) | O1's comments link the screenshot and show it inline. The handoff should link the requirement. Today only API paths and ids come back | Should |
| A4 | `create_execution` takes an optional **requirement**, so the run shows under the PRD | Results grouped by PRD; reports | Should |
| A5 | `upload_evidence` **replaces a file with the same name** in the same result (or a delete) | A stage re-records a case's evidence on a retry | Nice to have |
| A6 | `post_case_result` takes an optional **`finished_at`** | A Maestro run is recorded after the device run; today the time is "now" | Nice to have |
| A7 | An **`error`** result status, or confirmation that "blocked" + "harness error:" is the way | QSphere can't tell a product failure from a harness one | Nice to have |
| A8 | A **requirement id and link** in the `/worker/import/cases` answer | A link in O1's handoff; a stable reference for A4 | Nice to have |
| A9 | QSphere's own Run button (`ta_run`) uploads the evidence an O1 run leaves | Way 2, same gap | Separate |

The first revision's QX-1 to QX-6 are closed by the five tools, apart from the parts listed as A1–A7.

## 4. O1 changes

### Already built (commit `6802e54`)

| # | What | Still right? |
|---|---|---|
| D1 | `case_from_qsphere`: QSphere case → O1 `Case`. Approved → CONFIRMED. A case missing its `exec:` tag falls back to manual. `store_id` stays empty | Yes. It reads exactly the fields `get_requirement_cases` returns (all case columns) |
| D2 | The upload keeps a multi-line request body inside its step | Yes |
| D3 | `upload_limit(store, default)` | Yes. The QSphere store sets 10 MB |
| D4 | `finish_run(store, run_id)` in the 5 executing stages | Yes. It becomes `finish_execution` |
| D5 | Preflight `qsphere_execute`: OPTIONS on `/worker/cases` and `/worker/executions` | **No: wrong now.** Those routes will never exist. Change it to look for the five tool names in the MCP `tools/list` (with the token preflight already holds) |
| D6 | The JSON store adds to a run it reuses | Yes |
| D7 | The plan listing says why instead of crashing | Update the message once B2 lands |

### Built: B0–B4 (the commit after `a91208e`)

B5 (README, CHANGELOG, push, Axon reinstall) is still to do.


| # | Change | Size |
|---|---|---|
| B0 | Fix D5 as above. Also raise the store's tag cap from 8 to 15 (QSphere now keeps 15, `workers.py:237`) | S |
| B1 | `QSphereCaseStore` flow 2 over MCP:<br>• `_mcp(tool, args)`: JSON-RPC `tools/call`; `content[0].text` parsed; `isError` and HTTP 401/403 become plain messages.<br>• `list_cases`, `create_run` (with in-process reuse), `record_execution`, `attach` (base64, or the raw route above 20 MB), `attachment_url` (A3: ""), `comment_execution` (re-post while open; kept locally after finish), `finish_run`.<br>• Section 2 has the details | M |
| B2 | A1 guard, until QSphere answers: an approved case with `flow_refs` reads back INCOMPLETE, is **never run**, and every run of its kind lists it among the skipped ("its steps are partly in a reusable step that QSphere does not return"); `status` counts it. (Posting it blocked was dropped in review: a stage only sees CONFIRMED cases, and the store cannot tell which surface a stage runs) | S |
| B3 | Status and entry points:<br>• `status --qsphere` returns the same shape as `kiwi_counts` (`by_status`, `confirmed_http`, `confirmed_web_ui`, `confirmed_app_ui`).<br>• `/test-agent:execute --feature F` reads requirement F.<br>• The plan listing uses MCP `list_requirements`.<br>• `execute.md` (lines 3, 22, 71, 111) and Axon `test-command.js` offer `I've approved — execute` and `Check QSphere status` when D5 says the tools are there | M |
| B4 | Tests: a stand-in MCP with QSphere's rules:<br>• rejected cases left out;<br>• `case` resolved by id;<br>• failed and blocked need a reason;<br>• nothing posted after finish;<br>• evidence only after a result, with the per-kind limits and the 20 MB base64 cap leading to the raw route.<br>Then a replay `execute_be` and a recorded `ui-agent` run end to end | M |
| B5 | Docs (README, CHANGELOG, setup), then push. Axon needs its reinstall | S |

## 5. First run on staging (after B0–B4)

1. Upload a small suite through O1's store, **not** the MCP import. Use a new requirement, for example
   `TEST-DEMO1-O1`. The 5 TEST-DEMO1 cases imported through the MCP have no external id and FUNC-03 is missing
   steps, so they aren't a good first target.
2. A person approves 3–5 API cases in QSphere. O1 could approve its own cases with `set_review_status`, but that
   is the reviewer's decision.
3. `/test-agent:execute backend --feature TEST-DEMO1-O1 --env <env> --build <build>`. In QSphere, check the
   execution, a result per case, the response JSON on each, the screenshot and log fields, and the tally from
   `finish_execution`.
4. Then 2 web cases with `ui-agent`: screenshots on failures.

Each step needs the user's go-ahead: it writes to shared staging.

## 6. Order

1. B0–B2 and B4 now. Send A1–A8 to the QSphere team (A1 first).
2. B3 and B5, then the first staging run (section 5).
3. Switch the A2/A3/A5/A6 workarounds off as QSphere ships each one.

## Not in scope

Defects raised from O1 (no MCP tool creates one), saving Maestro flows as QSphere automation, uploading video
(O1 makes none today), and production runs.
