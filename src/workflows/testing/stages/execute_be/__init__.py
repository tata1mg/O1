"""`execute_be` — the run loop, with a results file.

Ported from test_agent tools/be_execute.py:235-335. Behaviour preserved, including the order of gates and
the exit semantics, which are mapped onto the harness's typed failures:

  * exit 3, preflight ERROR -> `EngineFailure` ("no run created and nothing recorded")
  * exit 4, nothing runnable -> `GateFailure` (the suite is wrong, not the machine)

Two additions. `qa/results.json` records every case's outcome locally — test_agent wrote results only into
Kiwi and printed them to stdout, so a run whose terminal scrolled away left no local evidence at all
(survey §9). And `testing.offline` refuses to make any request: test_agent's `--dry-run` still derived
from Kiwi and still fired a live preflight (be_execute.py:256-284), so there was no parse-and-validate
mode.

OFF by default (`testing.execute`): this stage issues real requests against a live service with a captured
identity. Opt in with `--enable testing.execute` or `--stages execute_be`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from harness.contracts import EngineFailure, GateFailure, RunContext, Stage

from ... import accounts, be_execute, be_spec, header_map, personas, route_map
from ...masking import mask, mask_text
from ...store import Case, close_run, get_store
from .. import feature_of, python_stage, read_json, read_json_gated, write_json
from ..derive_spec import USERS_OUT, suite_personas

RESULTS_OUT = "qa/results.json"


def _persona_envelopes(users: dict[str, dict]) -> dict[str, dict]:
    """persona id -> its request envelope, for every persona the team gave a captured curl."""
    out: dict[str, dict] = {}
    for pid, row in users.items():
        if not row.get("curl"):
            continue
        path = Path(str(row["curl"])).expanduser()
        if not path.is_file():
            raise EngineFailure(f"persona {pid}: no such curl file: {path}")
        env = be_execute.parse_curl(path.read_text())
        if not env.get("origin"):
            raise EngineFailure(f"persona {pid}: no http(s) URL found in {path} — is it a captured curl command?")
        out[pid] = env
    return out


def _wants_evidence(ctx: RunContext) -> bool:
    """`testing.attach_responses`: `auto` is on for QSphere, where a result without its response cannot be reviewed."""
    asked = str(ctx.flag("testing.attach_responses", "auto")).strip().lower()
    if asked in ("", "auto"):
        return str(ctx.flag("testing.storage", "json")) == "qsphere"
    if asked in ("true", "1", "yes", "on"):
        return True
    if asked in ("false", "0", "no", "off"):
        return False
    raise EngineFailure(f"testing.attach_responses is auto, true or false, not {asked!r}")


def _is_guest(user: dict) -> bool:
    """Whether a persona is somebody who is not signed in, by its own label and states."""
    from ...ui_agent import GUEST, case_auth

    told = "; ".join([str(user.get("label") or ""), *map(str, user.get("states") or [])])
    return case_auth(Case(extid="", text=f"**Precondition**\n\n{told}", status="")) == GUEST


def user_problem(pid: str, user: dict, users: dict, env: dict, routes: dict, headers: dict, timeout: int,
                 curl_path: str) -> tuple[str, str]:
    """Why nothing can run as this test user -> (`state_problem`'s kind, why), ("", "") when it can. Each cause has its
    own words: what a person does about a missing id, a service that is down, an expired login and the wrong account are
    four different things."""
    if _is_guest(user) and be_execute.signed_in(env, headers_too=False):
        return be_execute.OTHER_STATE, (f"test user {pid} is a guest, but its curl carries a login — capture it again "
                                        f"without signing in")
    text = str(user.get("check") or "")
    if not text:
        return "", ""
    text, missing = personas.fill(text, users)
    if missing:
        return be_execute.UNCHECKED, (f"test user {pid} needs {', '.join(missing)} — fill it in the personas file and "
                                      f"pass --personas")
    check, why = be_spec.parse_check(text)
    if check is None:
        return be_execute.UNCHECKED, f"the check of test user {pid} cannot be read: {why}"
    routed, _ = route_map.apply_route_map([{"extid": pid, **check}], mapping=routes)
    header_map.apply_header_map(routed, headers)
    kind, why = be_execute.state_problem(routed[0], env, timeout, curl_path)
    return kind, {
            "": "",
            be_execute.UNCHECKED: f"test user {pid} could not be checked: {why}",
            be_execute.REFUSED: f"the login of test user {pid} was refused, it has probably expired — capture its "
                                f"curl again ({why})",
            be_execute.OTHER_STATE: f"test user {pid} is not the expected user, or not in the expected state: {why}",
            }[kind]


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    from rfc_agent import decisions

    from ... import prepare_users

    feature = feature_of(ctx)
    exec_tag = str(ctx.flag("testing.exec_tag", "exec:http"))
    dry_run = bool(ctx.flag("testing.dry_run", False))
    offline = bool(ctx.flag("testing.offline", False))
    timeout = int(ctx.flag("testing.timeout_s", be_execute.DEFAULT_TIMEOUT_S))
    curl_path = str(ctx.flag("testing.curl_path", be_execute.DEFAULT_CURL))
    cohort_path = str(ctx.flag("testing.cohort_path", "") or "")
    attach_responses = _wants_evidence(ctx)

    spec = read_json(ctx.path("qa/spec.json"), []) or []
    if not spec:
        raise GateFailure("qa/spec.json is empty — run derive_spec first, or fix the cases it dropped.")

    curl_file = ctx.inputs.get("curl") or ctx.flag("testing.curl", "")
    # A number that an earlier stage could not log in is not tried again, and a single-use number stays the same one.
    prepared, book = prepare_users.for_run(ctx, [(str(c.get("persona") or ""), "") for c in spec], suite_personas(ctx),
                                           before=read_json(ctx.path(USERS_OUT), {}) or {})
    users = prepared.users
    if book is not None and not offline:
        prepare_users.record(ctx, stage.name, prepared)
    envs = _persona_envelopes(users)
    nobody = book is not None and not curl_file  # a case that names no test user then runs as a visitor, or not at all
    if not curl_file and not envs and not nobody:
        raise EngineFailure(
            "execute_be needs a captured curl for the request envelope (host, auth, headers): "
            "pass --curl <file>, or --personas <file> with a curl per persona, or keep the environment's test users "
            "in an accounts file (testing.accounts). "
            "Capture it from the browser's network tab against the target host."
        )
    env = be_execute.parse_curl(Path(str(curl_file)).expanduser().read_text()) if curl_file \
        else prepare_users.anonymous(book, timeout, offline) if nobody else next(iter(envs.values()))
    if not env.get("origin"):
        raise EngineFailure(f"no http(s) URL found in {curl_file} — is it a captured curl command?")

    # Route rewriting: contract path -> deployed path.
    route_path = ctx.inputs.get("route_map") or ctx.flag("testing.route_map", "") or (book.route_map if book else "") \
        or None
    try:
        routes = route_map.load_map(route_path)
    except FileNotFoundError as exc:
        raise EngineFailure(str(exc)) from exc
    except ValueError as exc:
        raise EngineFailure(f"the route map cannot be read: {exc}") from exc
    spec, rewrites = route_map.apply_route_map(spec, mapping=routes)
    for extid, frm, to in rewrites:
        decisions.record(ctx, stage.name, "route_rewritten",
                         why="the contract states the in-service path; the edge exposes another. The map "
                             "is explicit and reviewed, never inferred.",
                         extid=extid, **{"from": frm, "to": to})

    # Header mapping: the header the contract names -> the one this environment's edge reads.
    try:
        headers = header_map.load_map(ctx.inputs.get("header_map") or ctx.flag("testing.header_map", "")
                                      or (book.header_map if book else "") or None)
    except FileNotFoundError as exc:
        raise EngineFailure(str(exc)) from exc
    except ValueError as exc:
        raise EngineFailure(f"the header map cannot be read: {exc}") from exc
    for extid, stated, added in header_map.apply_header_map(spec, headers):
        decisions.record(ctx, stage.name, "header_added",
                         why="the contract's header is not the one this environment reads. The map is explicit "
                             "and reviewed, never inferred.", extid=extid, **{"for": stated, "added": added})

    # Selected and CONFIRMED, but derive_spec could not make a request of them. They are part of this run's answer.
    derived = read_json(ctx.path("qa/spec.report.json"), {}) or {}
    in_spec = {c["extid"] for c in spec}
    left_out = {d["extid"]: str(d.get("why") or "") for d in derived.get("dropped") or [] if d["extid"] not in in_spec}

    env_name = str(ctx.inputs.get("env") or ctx.flag("testing.env", "") or "")
    build = str(ctx.inputs.get("build") or ctx.flag("testing.build", "") or "")
    header = {
        "feature": feature, "environment": env_name, "build": build, "origin": env["origin"],
        "headers": len(env["headers"]), "cookie": bool(env["cookie"]),
        "cases": len(spec), "dry_run": dry_run, "offline": offline,
        "rewrites": [{"extid": e, "from": f, "to": t} for e, f, t in rewrites],
        **({"not_confirmed": derived["not_confirmed"]} if derived.get("not_confirmed") else {}),
        **({"test_users": {p: {"account": r["account"], "status": r["status"]} for p, r in prepared.rows.items()}}
           if prepared.rows else {}),
    }
    if offline:
        # Parse-and-validate only: the spec was read, the envelope parsed, the routes rewritten, and no
        # socket was opened.
        write_json(ctx.path(RESULTS_OUT),
                   {**header, "results": [], "tally": {},
                    "note": "testing.offline — validated the spec and the envelope, issued no requests"})
        return f"offline: validated {len(spec)} entries, issued no requests"

    if not env_name or not build:
        raise EngineFailure("execute_be needs --env and --build: they name the run and are recorded on "
                            "every execution property.")

    spec = be_execute.in_order(spec)
    # Preflight: one real request against the first entry. BLOCKED and 404 pass — the question is
    # "can we reach anything at all", not "is this route right".
    probe = be_execute.preflight(spec, envs.get(spec[0].get("persona"), env), timeout=timeout, curl_path=curl_path)
    if probe["status"] == "ERROR":
        raise EngineFailure(
            f"preflight failed: {probe['detail']}. No run was created and nothing was recorded. "
            f"Fix the environment (VPN, host reachability, a fresh curl), then re-run the same command."
        )

    store = None if dry_run else get_store(ctx)
    run = None
    to_run = spec
    if store is not None:
        run = store.create_run(feature, build, env_name, [*(c["extid"] for c in spec), *left_out],
                               require_tag=exec_tag)
        header["run_id"] = run.run_id
        header["run_url"] = run.url
        header["skipped_unconfirmed"] = list(run.skipped_unconfirmed)
        header["skipped_wrong_execution"] = list(run.skipped_wrong_execution)
        # An unattached case has nowhere to record its outcome, so executing it would produce a result
        # nobody ever sees. Skip it loudly instead.
        attached = set(run.attached)
        to_run = [c for c in spec if c["extid"] in attached]
        left_out = {e: why for e, why in left_out.items() if e in attached}
        for orphan in [c["extid"] for c in spec if c["extid"] not in attached]:
            decisions.record(ctx, stage.name, "case_not_attached",
                             why="a spec entry with no runnable case in the store: either it was never "
                                 f"CONFIRMED, or it is not tagged {exec_tag}",
                             extid=orphan)
        if not to_run:
            write_json(ctx.path(RESULTS_OUT), {**header, "results": [], "tally": {}})
            raise GateFailure(
                f"nothing to run: no spec entry maps to a CONFIRMED {exec_tag} case. Either the cases "
                f"were never classified (the generator did not set `execution`), or they are tagged "
                f"ui/manual and are not the executor's to run."
            )

    # Whose session is it? Asked once per persona, before any of its cases: an expired curl would otherwise turn
    # every one of them into a wrong verdict.
    blocked_users = {pid: f"persona {pid} not supplied: no captured curl for it in the personas file"
                     for pid in {c.get("persona") for c in to_run} if pid and pid not in envs}
    blocked_users |= prepared.problems()
    checked: set[str] = set()
    for pid in sorted(({c.get("persona") for c in to_run} & set(envs)) - set(blocked_users)):
        if why := user_problem(pid, users[pid], users, envs[pid], routes, headers, timeout, curl_path)[1]:
            blocked_users[pid] = why
        elif users[pid].get("check"):
            checked.add(pid)

    results, tally, not_uploaded = [], {}, {}
    outcome: dict[str, str] = {}
    # The ones with no request go last: they are answers already, and never stop a case that can run.
    for c in [*to_run, *({"extid": e, "path": "", "left_out": why} for e, why in left_out.items())]:
        pid = c.get("persona")
        own_env = envs.get(pid, env)
        unmet = [d for d in c.get("depends_on", []) if outcome.get(d) != "PASS"]
        blocked = ""
        if c.get("left_out"):
            blocked = c["left_out"]
        elif pid in blocked_users:
            blocked = blocked_users[pid]
        elif nobody and not pid and not c.get("guest") and not c.get("no_auth"):
            blocked = "the case names no test user, so nobody knows whose login it needs — pass --curl"
        elif c.get("guest") and be_execute.signed_in(own_env):
            blocked = ("the case is for a guest, but names no test user and the captured curl carries a login — "
                       "give it a guest persona with its own curl")
        elif why := header_map.client_conflict(c, own_env):
            blocked = why
        elif unmet:
            blocked = "depends on " + ", ".join(f"{d} ({outcome.get(d) or 'not run'})" for d in unmet)
        if blocked:
            r = {"status": "BLOCKED", "detail": blocked, "elapsed": 0}
        else:
            row = prepared.rows.get(pid) or {}
            if row.get("account") and users[pid].get("single_use") and c.get("method", "GET") not in ("GET", "HEAD"):
                # before the request: a run that dies here must not leave a changed user that looks fresh
                accounts.mark_used(book, row["account"], book.accounts[row["account"]].phones[row["slot"]],
                                   ctx.run_dir.name, c["extid"])
            r = be_execute.run_case({**c, "identity_checked": pid in checked}, own_env,
                                    timeout=timeout, curl_path=curl_path)
            if r.get("cleanup_error") and pid:
                # every persona on this login: they are one account, and it is no longer as any of them expects
                for other in [p for p, u in users.items() if u.get("curl") and u["curl"] == users[pid].get("curl")]:
                    blocked_users[other] = (f"persona {other}: the cleanup of {c['extid']} failed "
                                            f"({r['cleanup_error']}), and it runs on that account")
        r["detail"] = mask_text(r["detail"])
        outcome[c["extid"]] = r["status"]
        finished_at = datetime.now(UTC)  # when the request ended, not when its row reaches the store
        tally[r["status"]] = tally.get(r["status"], 0) + 1
        row = {"extid": c["extid"], "path": c["path"], "status": r["status"], "detail": r["detail"],
               "http_status": r.get("http", ""), "duration_s": r.get("elapsed")}
        results.append(row)
        if store is not None:
            props = {"http_status": r.get("http", ""), "environment": env_name, "build": build,
                     "endpoint": c["path"]}
            if cohort_path:
                props["cohort_observed"] = (be_execute.dig(r.get("payload") or {}, cohort_path)
                                            if r.get("payload") else "")
            execution_id = store.record_execution(
                run.run_id, c["extid"], r["status"], actual=r["detail"],
                duration_s=r.get("duration_s", r.get("elapsed")), props=props, finished_at=finished_at)
            if attach_responses and r.get("payload") is not None:
                # The `actual` property is cut at 900 characters; the attachment is the whole body. One
                # name per case, replaced on a re-run, so the execution holds this run's evidence only.
                name = f"response-{c['extid']}.json"
                body = json.dumps(mask(r["payload"]), indent=2, sort_keys=True).encode()
                if store.attach("execution", execution_id, name, body, replace=True):
                    decisions.record(ctx, stage.name, "response_attached",
                                     why="response body kept as evidence beside the execution, personal data masked",
                                     extid=c["extid"], name=name, bytes=len(body))
                else:
                    not_uploaded[c["extid"]] = str(getattr(store, "last_error", "") or "the store did not take it")
                    decisions.record(ctx, stage.name, "response_not_attached",
                                     why=f"the result is recorded, its evidence is not: {not_uploaded[c['extid']]}",
                                     extid=c["extid"], name=name)
    closed, receipt = close_run(store, header.get("run_id", ""))
    write_json(ctx.path(RESULTS_OUT), {**header, "results": results, "tally": tally,
                                       **({"evidence_not_uploaded": not_uploaded} if not_uploaded else {}),
                                       **({"store_receipt": receipt} if receipt else {}),
                                       **({"finish_run_error": closed} if closed else {})})
    said = "  ".join(f"{k}={v}" for k, v in sorted(tally.items()))
    if not_uploaded:
        said += f"  · evidence NOT uploaded for {len(not_uploaded)}: {', '.join(sorted(not_uploaded))}"
    if left := derived.get("not_confirmed"):
        said += f"  · selected but not a CONFIRMED {exec_tag} case: {', '.join(left)}"
    return said


def _gate(ctx: RunContext) -> list[str]:
    data, bad = read_json_gated(ctx.path(RESULTS_OUT), expect=dict)
    if bad:
        return bad
    if data.get("offline"):
        return []
    results = data.get("results")
    if not isinstance(results, list):
        return [f"{RESULTS_OUT} has no results array"]
    out = []
    if not results:
        out.append("no case was executed — the run recorded nothing")
    for row in results:
        # Every case must carry the four fields a reader needs; an outcome with no detail is not evidence.
        for field in ("extid", "status", "detail", "http_status", "duration_s"):
            if field not in row:
                out.append(f"{row.get('extid', '<no extid>')}: results row is missing {field!r}")
        if row.get("status") not in ("PASS", "FAIL", "BLOCKED", "ERROR"):
            out.append(f"{row.get('extid')}: status {row.get('status')!r} is not "
                       f"PASS/FAIL/BLOCKED/ERROR")
    tally = data.get("tally") or {}
    if isinstance(tally, dict) and sum(tally.values()) != len(results):
        out.append(f"tally sums to {sum(tally.values())} but there are {len(results)} results")
    return out


STAGE = Stage(
    name="execute_be",
    requires=("qa/spec.json",),
    outputs=(RESULTS_OUT,),
    build_prompt=lambda ctx: "",
    gate=_gate,
    engine=_run,
)
