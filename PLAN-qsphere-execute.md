# Way 1 with QSphere: generate, execute and evidence from the terminal

Date: 2026-12-18. O1 branch `feat/o1-qsphere-phase1`. QSphere read at `origin/master` `3747ad3`. Staging probed
without a token (OPTIONS and POST) on 2026-12-18. This plan was reviewed independently against both codebases,
and the review's findings are folded in (marked *R<n>*).

Way 1 = the user runs the test agent in their terminal (Claude Code `/test-agent:*` or Axon `/test`) and sees the
results in QSphere:

1. **Generate**: the suite goes to QSphere as drafts. People review and approve the cases there.
2. **Execute**: the **approved** cases run (API, web, Android). QSphere gets one execution with a verdict per case.
3. **Evidence**: next to each verdict, the files O1 makes today:
   - the failure screenshot (JPEG) of web and Android agent cases;
   - the full response body (JSON) of each API case;
   - Maestro's logs and commands file.

   O1 uploads no video today. The web trace stays in the run folder and is named in the comment. Everything also
   stays in the run folder.

## 1. Where it stands

| Part | O1 | QSphere | Runs today? |
|---|---|---|---|
| Generate → drafts | Built and pushed: store, preflight, setup (Claude and Axon), `/test-agent:test`, Axon `/test` | `/worker/import/cases` is live on staging (OPTIONS 405, POST 401 without a token) | **Yes**, once G1–G2 are done |
| Read approved cases | Mapper built (`case_from_qsphere`); client not built | No route for the agent token. `/services/…` needs a person's login. MCP `list_test_cases` has no `external_id`, no review status (drafts and approved cases are mixed), no expected result or preconditions | No |
| Execution + verdicts | Close hook built (`finish_run`); client not built | No route (`/worker/executions`: OPTIONS 404) | No |
| Evidence | Per-store upload limit built (`upload_limit`); client not built | Only inside a job QSphere's worker claimed. `run-artifacts` serves png/webm/mp4/zip only, to a logged-in person | No |

## 2. Pending before way 1 can start

### Generate

| # | What | Who |
|---|---|---|
| G1 | A new staging agent token with **write** access, saved in `~/.config/rfc-agent/qsphere.token` (chmod 600). The last one got **401**, so QSphere doesn't know it: revoked, expired, or made on another server. A read-only token would get 403 (*R3*) | User |
| G2 | The QSphere service to file the cases under (it must exist), then `preflight setup-qsphere --url https://stagqsphere.1mg.com/api/v1 --service "<service>"` | User / QSphere team |
| G3 | First real upload: 5 TEST-DEMO1 cases, checked in QSphere, with the user's go-ahead | User + O1 |
| G4 | Axon: merge the branch to `main`, or install O1 `@feat/o1-qsphere-phase1` | O1 team |
| G5 | Agree the scoping with the QSphere team (*R4*, *R15*):<br>• Cases are keyed by **service + source + case id**, not by requirement. An import updates a case where it is and never moves it, so a renamed feature makes a new requirement while the cases stay under the old one.<br>• QSphere's own generator writes source `test-agent` too, so O1 and QSphere can update each other's drafts.<br>• QSphere's regenerate deletes untouched, flow-less, manual drafts of the same platform that the new suite lacks, unless the new suite has fewer than half as many cases | QSphere team + O1 |

### Execute and evidence

QX-1 to QX-9 below are agreed and built. Then O1's part B.

## 3. Needed from the QSphere team

New routes under `/worker/`: the agent token, write access, recorded as the token's creator. The `/services/…`
routes need a person's login, and the MCP tools return too little, so neither works.

| # | Route | Request → answer | Why O1 needs it as stated |
|---|---|---|---|
| QX-1 | `GET /worker/cases?service=&source=test-agent&requirement=` or `&external_ids=` | `{service, requirement: {id, title}, cases:[{id, external_id, review_status, edited_at, title, steps, step_expected_results, expected_result, preconditions, test_data, priority, category, platform, tags, group_name, requirement_id}]}`. The requirement is matched by **id or exact title** (that is how `find_requirement` works, not by feature; *R1*). Selecting by `external_ids` within service + source finds cases wherever they sit (*R15*) | Reading the approved cases back |
| QX-2 | `POST /worker/executions` | `{service, requirement, source, build, environment, external_ids, require_tag?}` → `{execution_id, url, attached, skipped_unconfirmed, skipped_wrong_execution}`.<br>**It reuses the open execution for the same requirement + build + environment and adds the cases (*R6*):** a stage attaches its `exec:ui` cases, then its `exec:manual` ones, and records both under the first id, as Kiwi does. The two skipped lists are separate (*R7*).<br>`TestExecution` has no columns for build, environment or requirement: name where they go, an `ExecutionConfiguration` or a migration (*R14*) | Runs |
| QX-3 | `POST /worker/executions/{id}/results` | `{external_id, status, reason, output, duration_ms, finished_at, props, steps?}` → `{result_id}`.<br>• Status is passed, failed or blocked. O1 sends ERROR as blocked with "harness error:" in the reason, as QSphere's own `VERDICT` does (*R16*, settles QX-6a).<br>• `props` goes to `validation_output` and `steps` to `step_results` (*R11*). Say where `finished_at` is kept (*R12*).<br>• It sets the case's Execution column as `apply_verdicts` does. A post that is older than the one recorded must not overwrite it.<br>• A second post for the same case replaces the first | Verdicts |
| QX-4 | `POST /worker/executions/{id}/results/{result_id}/evidence?kind=&name=` (raw body) and `GET …/evidence` | `{url}` and the list of files. **The same name replaces the file**, so the answer says whether it was new (*R9*). Kinds: `screenshot` (png **and jpeg**), `json`, `log` (text), with a size limit each (O1 needs up to 8 MB for Maestro logs).<br>**Serving (*R10*):** today `run-artifacts` serves only png/webm/mp4/zip, needs a person's login, and gives an API-relative path. The answer must be a URL QSphere's UI can show and link (O1 puts it in the comment as a link and an image) | Evidence |
| QX-5 | `POST /worker/executions/{id}/finish` | → `{status}`. Cases attached but not reported become `not_run`, and the status is failed if anything failed or was blocked, as `save_results` does (*R16*). It can be called again: a later stage on the same build re-opens it and adds results (*R17*) | Closing the run |
| QX-6 | `POST /worker/executions/{id}/results/{result_id}/comments` | `{text}`. It **appends**, skips text already posted, and is **accepted after finish** (*R8*). `convert_flows` comments later, from another process, on an execution id saved in `results.json` | Comments |
| QX-7 | Decisions | (b) the size limits per kind. (e) Whether QSphere's UI lists executions created through the API that have no suite or configuration (*R21*) | Contract |
| QX-8 | `/worker/import/cases` answer | Also return `requirement_id`, its link, and the ids it kept (now required: O1 keeps the requirement id for QX-1/QX-2; *R1*) | Scoping |
| QX-9 | QSphere's own Run button (`ta_run`) | Upload the evidence an O1 run leaves (`qa/results.json` and `qa/app/results.json` name the files) through the job's `/screenshot` and `/media` | Way 2, same gap |

## 4. O1 changes

### Done in this round (no dependence on QSphere's answers)

| # | Change |
|---|---|
| D1 | `case_from_qsphere`: QSphere case → O1 `Case`. Approved → CONFIRMED, draft → PROPOSED, rejected → DISABLED. Steps come back numbered, and "None." becomes n/a. A case whose `exec:` tag a person removed **fails closed** as `exec:manual`, so it never runs automatically (*R18*). `store_id` stays empty: the stages read it as Kiwi's number for Maestro `KIWI-<n>` flows (*R13*) |
| D2 | **Upload fix (Flow 1):** a pretty-printed JSON request body stays inside its step, so `be_spec` parses it after a round trip. Before, every line became its own step (*R19*) |
| D3 | `upload_limit(store, default)`: a store may declare `max_attachment`. Kiwi and JSON keep 700 KB and 8 MB. The QSphere value waits on QX-7b |
| D4 | `finish_run(store, run_id)` at the end of `execute_be`, `execute_web`, `execute_ui_agent`, `execute_app` and `publish_app`. It does nothing for Kiwi and JSON, never raises, and records a failure. Per stage, which works if QX-5 can be called again |
| D5 | Preflight row `qsphere_execute`: OPTIONS on `/worker/cases` and `/worker/executions` (405 = there, 404 = not), with no token. It says whether running from the terminal is available on that QSphere |
| D6 | **JSON store bug (existed before):** a second `create_run` with another tag replaced the run's cases, so with `--include-manual` the UI cases could no longer be recorded. It now adds, as Kiwi does. A rerun narrowed to fewer cases still drops the rest (*R6*) |
| D7 | `/test-agent:execute`'s plan listing no longer crashes with `storage=qsphere`; it says why (*R20*). The preflight usage line says `--source test-agent` |

### B. After QX-1 to QX-8 are agreed and on staging

| # | Change | Size |
|---|---|---|
| B1 | `QSphereCaseStore`: `list_cases` (QX-1), `create_run` (QX-2), `record_execution` (QX-3), `attach`/`attachment_url` (QX-4), `finish_run` (QX-5), `comment_execution` (QX-6). The execution id O1 keeps is `<execution>:<result>`, so it works across processes. It keeps QSphere's case ids itself | M |
| B2 | Status and entry points (*R20*):<br>• `status --qsphere` returns the same shape as `kiwi_counts` (`by_status`, `confirmed_http`, `confirmed_web_ui`, `confirmed_app_ui`), so `/test-agent:test` and Axon's `kindRows`/`readyQuestion` work unchanged.<br>• `/test-agent:execute --feature F` reads requirement F (the counterpart of `--kiwi-plan`), and the plan listing uses MCP `list_requirements`.<br>• `execute.md` lines 3, 22, 71, 111 and Axon `test-command.js` lines 176–178 are updated. The handoffs offer `I've approved — execute` when the `qsphere_execute` row is ok | M |
| B3 | Stand-in tests: QX-1 to QX-6 with QSphere's rules (reuse, two tags, idempotent evidence, comments after finish, 404), then a replay `execute_be` and a recorded `ui-agent` run end to end | M |
| B4 | On staging, with the user's go-ahead and a named approver for the cases (*R21*): 3–5 approved API cases, then 2 web cases | S |
| B5 | Docs (README, CHANGELOG, setup), then push. Axon needs its reinstall | S |

## 5. Order

1. G1–G3: the first real upload on staging (unblocked now).
2. Send sections 2 (G5) and 3 to the QSphere team, and agree QX-1 to QX-8.
3. When they are on staging: B1–B5.
4. QX-9 on QSphere's side, separately.

## Not in scope

Defects raised from O1 (QSphere's defect route needs a person's login), saving Maestro flows as QSphere
automation, uploading video (O1 makes none today), and production runs.
