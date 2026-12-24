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

from ... import be_execute, be_spec, personas, route_map
from ...store import finish_run, get_store
from .. import feature_of, python_stage, read_json, read_json_gated, write_json
from ..derive_spec import suite_personas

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


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    from rfc_agent import decisions

    feature = feature_of(ctx)
    exec_tag = str(ctx.flag("testing.exec_tag", "exec:http"))
    dry_run = bool(ctx.flag("testing.dry_run", False))
    offline = bool(ctx.flag("testing.offline", False))
    timeout = int(ctx.flag("testing.timeout_s", be_execute.DEFAULT_TIMEOUT_S))
    curl_path = str(ctx.flag("testing.curl_path", be_execute.DEFAULT_CURL))
    cohort_path = str(ctx.flag("testing.cohort_path", "") or "")
    attach_responses = bool(ctx.flag("testing.attach_responses", False))

    spec = read_json(ctx.path("qa/spec.json"), []) or []
    if not spec:
        raise GateFailure("qa/spec.json is empty — run derive_spec first, or fix the cases it dropped.")

    curl_file = ctx.inputs.get("curl") or ctx.flag("testing.curl", "")
    users = suite_personas(ctx)
    envs = _persona_envelopes(users)
    if not curl_file and not envs:
        raise EngineFailure(
            "execute_be needs a captured curl for the request envelope (host, auth, headers): "
            "pass --curl <file>, or --personas <file> with a curl per persona. "
            "Capture it from the browser's network tab against the target host."
        )
    env = be_execute.parse_curl(Path(str(curl_file)).expanduser().read_text()) if curl_file \
        else next(iter(envs.values()))
    if not env.get("origin"):
        raise EngineFailure(f"no http(s) URL found in {curl_file} — is it a captured curl command?")

    # Route rewriting: contract path -> deployed path.
    route_path = ctx.inputs.get("route_map") or ctx.flag("testing.route_map", "") or None
    spec, rewrites = route_map.apply_route_map(spec, path=route_path)
    for extid, frm, to in rewrites:
        decisions.record(ctx, stage.name, "route_rewritten",
                         why="the contract states the in-service path; the edge exposes another. The map "
                             "is explicit and reviewed, never inferred.",
                         extid=extid, **{"from": frm, "to": to})

    env_name = str(ctx.inputs.get("env") or ctx.flag("testing.env", "") or "")
    build = str(ctx.inputs.get("build") or ctx.flag("testing.build", "") or "")
    header = {
        "feature": feature, "environment": env_name, "build": build, "origin": env["origin"],
        "headers": len(env["headers"]), "cookie": bool(env["cookie"]),
        "cases": len(spec), "dry_run": dry_run, "offline": offline,
        "rewrites": [{"extid": e, "from": f, "to": t} for e, f, t in rewrites],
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
        run = store.create_run(feature, build, env_name, [c["extid"] for c in spec], require_tag=exec_tag)
        header["run_id"] = run.run_id
        header["run_url"] = run.url
        header["skipped_unconfirmed"] = list(run.skipped_unconfirmed)
        header["skipped_wrong_execution"] = list(run.skipped_wrong_execution)
        # An unattached case has nowhere to record its outcome, so executing it would produce a result
        # nobody ever sees. Skip it loudly instead.
        attached = set(run.attached)
        to_run = [c for c in spec if c["extid"] in attached]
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
    checked: set[str] = set()
    for pid in sorted({c.get("persona") for c in to_run} & set(envs)):
        text = str(users[pid].get("check") or "")
        if not text:
            continue
        text, missing = personas.fill(text, users)
        check, why = be_spec.parse_check(text) if not missing else (None, f"needs {', '.join(missing)}")
        if check:
            routed, _ = route_map.apply_route_map([{"extid": pid, **check}], path=route_path)
            check = routed[0]
            why = be_execute.check_state(check, envs[pid], timeout, curl_path)
        if why:
            blocked_users[pid] = f"persona {pid} session invalid or not the expected user: {why}"
        else:
            checked.add(pid)

    results, tally = [], {}
    outcome: dict[str, str] = {}
    for c in to_run:
        pid = c.get("persona")
        unmet = [d for d in c.get("depends_on", []) if outcome.get(d) != "PASS"]
        if pid in blocked_users:
            r = {"status": "BLOCKED", "detail": blocked_users[pid], "elapsed": 0}
        elif unmet:
            r = {"status": "BLOCKED", "elapsed": 0, "detail": "depends on " + ", ".join(
                f"{d} ({outcome.get(d) or 'not run'})" for d in unmet)}
        else:
            r = be_execute.run_case({**c, "identity_checked": pid in checked}, envs.get(pid, env),
                                    timeout=timeout, curl_path=curl_path)
            if r.get("cleanup_error") and pid:
                blocked_users[pid] = f"persona {pid}: the cleanup of {c['extid']} failed ({r['cleanup_error']})"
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
                body = json.dumps(r["payload"], indent=2, sort_keys=True).encode()
                if store.attach("execution", execution_id, name, body, replace=True):
                    decisions.record(ctx, stage.name, "response_attached",
                                     why="full response body kept as evidence beside the execution",
                                     extid=c["extid"], name=name, bytes=len(body))
    closed = finish_run(store, header.get("run_id", ""))
    write_json(ctx.path(RESULTS_OUT), {**header, "results": results, "tally": tally,
                                       **({"finish_run_error": closed} if closed else {})})
    return "  ".join(f"{k}={v}" for k, v in sorted(tally.items()))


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
