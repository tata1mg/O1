"""`sources` — the Step-0 Resource Sufficiency Check, as data.

The generator SKILL demands an inventory table before anything else (SKILL.md:18-37): every source gets a
row, API Contract and Test Data are always their own rows and are "Blocked" when absent, and the report is
delivered before generation proceeds. In test_agent that table existed only in the chat transcript, so
nothing downstream could know which sources were actually available — and `run_chain.sh:124-129` did the
same path resolution in bash, unrecorded.

Here it is `qa/sources.json`, which is (a) the gate's input, (b) what the generator prompt is built from,
and (c) the evaluator's requirement list. The path-preference rule is ported verbatim: prefer the RFC
run's NORMALIZED local copy over the original URL/path. Measured 2026-08-11 (run_chain.sh:122-123):
passing URLs made the generator stop mid-run to ask for Confluence/Figma permissions, killing draft
after investigate had fully succeeded.

Every present source is also COPIED into `qa/sources/` and the copy's path recorded as `local`. The
persona stages run with the run dir as cwd, and a headless Claude child cannot read outside it without a
permission prompt nobody is there to answer — so prompts name the copy, not the original. The copy is also
the exact text this suite was generated from, which the original stops being the moment the RFC is revised.

The rfc-agent run layout moved under this stage. Its draft now writes the API contract and the implementation
plan as sections 5 and 6 of `out/rfc.md` (rfc_agent/draft/prompts/write.md), not as `out/contract.md` and
`out/detail/plan.md`, and scope writes `raw/figma_index.md` where `raw/figma.md` used to be. Reading only the
old paths reported the contract "blocked" while the RFC the generator read carried it verbatim, so every
backend case was tagged `manual` (2026-11-02, NR-DIGICHEM: 54 backend cases, 0 `http`). So a contract or
plan the run dir lacks is cut out of the RFC by its section heading, and Figma accepts either file.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from harness.contracts import RunContext, Stage

from .. import DECISIONS, feature_of, python_stage, read_json_gated, write_json  # noqa: F401

#: (label, inputs key, run-dir-relative location inside an --rfc-run-dir, always-a-row).
#: "always-a-row" marks the two sources the SKILL requires to be listed even when absent, because their
#: absence changes what the suite can claim: no contract -> no verbatim routes -> BE cases are guesswork;
#: no test data -> every Test Data cell must be flagged as invented.
SOURCE_SPECS: tuple[tuple[str, str, str | None, bool], ...] = (
    ("PRD", "prd", "raw/prd.md", True),
    ("RFC", "rfc", "out/rfc.md", True),
    ("API Contract", "contract", "out/contract.md", True),
    ("Implementation Plan", "plan", "out/detail/plan.md", False),
    ("Figma", "figma", "raw/figma.md", False),
    ("Test Data", "test_data", None, True),
)
#: Further run-dir-relative locations tried, in order, when SOURCE_SPECS' own is absent.
RFC_RUN_ALTERNATES: dict[str, tuple[str, ...]] = {"figma": ("raw/figma_index.md",)}
#: inputs key -> the RFC section that carries that source when the run dir has no file for it. Matched on the
#: heading's title, not its number, so a renumbered RFC still resolves.
RFC_SECTIONS: dict[str, str] = {"contract": "API contract", "plan": "Implementation plan"}
#: A source that must be present for generation to be worth attempting — the historical rule, still what an
#: RFC-grounded run is held to. Without an RFC (O1-8) the gate needs one of REQUIREMENT_KEYS instead.
REQUIRED_LABELS: tuple[str, ...] = ("PRD", "RFC")
#: The sources that state what to test. A suite needs at least one; the RFC is optional (O1-8).
REQUIREMENT_KEYS: tuple[str, ...] = ("prd", "jira", "brief")
#: `qa/sources.json` `grounding` for a run with no RFC. Written ONLY for such runs, so an RFC run's inventory is
#: byte-for-byte what it always was (QSphere and every reader of an RFC run see no new key).
NO_RFC = "no-rfc"
#: Run-dir-relative folder holding the copies the persona stages read.
SOURCES_DIR = "qa/sources"


def _resolve(ctx: RunContext, key: str, rfc_rel: str | None) -> Path | None:
    """Explicit --<key> wins; otherwise the RFC run dir's normalized copy."""
    explicit = ctx.inputs.get(key)
    if explicit:
        p = Path(str(explicit)).expanduser()
        if p.exists():
            return p
    rfc_run = ctx.inputs.get("rfc_run_dir")
    if rfc_run and rfc_rel:
        for rel in (rfc_rel, *RFC_RUN_ALTERNATES.get(key, ())):
            p = Path(str(rfc_run)).expanduser() / rel
            if p.exists():
                return p
    # An explicit path that does not exist is still reported (as missing, with the path) rather than
    # silently becoming "no source given" — the operator needs to see the typo.
    return Path(str(explicit)).expanduser() if explicit else None


def rfc_section(text: str, title: str) -> str:
    """The `## <n>. <title>` section of an RFC, heading included, up to the next `## ` heading. "" if absent."""
    m = re.search(rf"^##\s+(?:\d+\.\s*)?{re.escape(title)}\b.*$", text, re.MULTILINE | re.IGNORECASE)
    if not m:
        return ""
    end = re.search(r"^##\s", text[m.end():], re.MULTILINE)
    return text[m.start():m.end() + end.start() if end else len(text)].rstrip() + "\n"


def _from_rfc(ctx: RunContext, label: str, key: str, rfc_row: dict) -> dict | None:
    """A row for `key` cut out of the RFC's own section, or None when the RFC has no such section."""
    title = RFC_SECTIONS.get(key)
    if not title or rfc_row.get("status") != "present":
        return None
    section = rfc_section(Path(rfc_row["local"]).read_text(encoding="utf-8", errors="replace"), title)
    if not section.strip():
        return None
    local = ctx.path(f"{SOURCES_DIR}/{key}.md")
    local.write_text(section, encoding="utf-8")
    size = len(section.encode("utf-8"))
    return {"label": label, "key": key, "path": f"{rfc_row['path']}#{title}", "status": "present",
            "bytes": size, "local": str(local), "extracted_from": "RFC",
            "note": f"extracted from the RFC's '{section.splitlines()[0].lstrip('# ').strip()}' section"}


def _inventory(ctx: RunContext) -> dict:
    rows = []
    for label, key, rfc_rel, always in SOURCE_SPECS:
        path = _resolve(ctx, key, rfc_rel)
        if path is None:
            rfc_row = next((r for r in rows if r["key"] == "rfc"), {})
            extracted = _from_rfc(ctx, label, key, rfc_row)
            if extracted:
                rows.append(extracted)
                continue
            status = "blocked" if always else "missing"
            rows.append({"label": label, "key": key, "path": "", "status": status, "bytes": 0,
                         "note": "not supplied" + (" — always reported, its absence weakens the suite"
                                                   if always else "")})
            continue
        if path.is_file():
            size = path.stat().st_size
            row = {"label": label, "key": key, "path": str(path),
                   "status": "present" if size else "blocked", "bytes": size,
                   "note": "" if size else "file is empty"}
            if size:
                local = ctx.path(f"{SOURCES_DIR}/{key}{path.suffix or '.md'}")
                local.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, local)
                row["local"] = str(local)
            rows.append(row)
        else:
            rows.append({"label": label, "key": key, "path": str(path), "status": "missing",
                         "bytes": 0, "note": "path does not exist"})
    rows += _text_rows(ctx)
    inv = {"feature": feature_of(ctx), "rfc_run_dir": str(ctx.inputs.get("rfc_run_dir") or ""), "sources": rows}
    if not has_rfc(inv):
        inv["grounding"] = NO_RFC
    return inv


def _text_rows(ctx: RunContext) -> list[dict]:
    """Rows for the two O1-8 sources, only when given: a Jira row per ticket, and the Brief.

    Only when given, so a run without them has exactly the inventory it always had. Each is copied into
    `qa/sources/` like every other source; the ticket files were fetched into `inputs/` before this runs.
    """
    from ... import jira as jira_mod

    rows: list[dict] = []
    for key in jira_mod.keys(ctx.inputs.get("jira")):
        src = jira_mod.ticket_path(ctx.run_dir, key)
        rows.append(_copied_row(ctx, f"Jira {key}", "jira", src, f"jira-{key}", extra={"jira_key": key}))
    brief = str(ctx.inputs.get("brief") or "").strip()
    if brief:
        src = ctx.path(f"{jira_mod.INPUTS_DIR}/brief.md")
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("<!-- a brief typed by the person who started this run, kept verbatim -->\n\n" + brief + "\n",
                       encoding="utf-8")
        rows.append(_copied_row(ctx, "Brief", "brief", src, "brief"))
    return rows


def _copied_row(ctx: RunContext, label: str, key: str, src: Path, stem: str, extra: dict | None = None) -> dict:
    size = src.stat().st_size if src.is_file() else 0
    row = {"label": label, "key": key, "path": str(src), "status": "present" if size else "missing",
           "bytes": size, "note": "" if size else "not fetched", **(extra or {})}
    if size:
        local = ctx.path(f"{SOURCES_DIR}/{stem}{src.suffix or '.md'}")
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, local)
        row["local"] = str(local)
    return row


def has_rfc(inv: dict) -> bool:
    """Does this inventory have an RFC to ground the suite in? A run without one is generated from its PRD, Jira
    tickets and/or brief alone (O1-8), and every reader that changes behaviour for it asks this."""
    return any(r.get("key") == "rfc" and r.get("status") == "present" for r in inv.get("sources") or [])


def suite_tags(inv: dict) -> tuple[str, ...]:
    """The suite-level tags for every stored case (O1-8): `source:<key>` per present prd/rfc/jira/brief source and
    `jira:<KEY>` per ticket.

    Only for a run that used what O1-8 added — no RFC, or a Jira ticket / brief — so a plain PRD+RFC run stores
    exactly the tags it always did (an RFC suite re-uploaded to Kiwi is `unchanged`, not re-tagged).
    """
    rows = [r for r in inv.get("sources") or [] if r.get("status") == "present"]
    present = {r.get("key") for r in rows}
    if not no_rfc(inv) and not present & {"jira", "brief"}:
        return ()
    tags = [f"source:{k}" for k in ("prd", "rfc", "jira", "brief") if k in present]
    return tuple(tags + [f"jira:{k}" for k in jira_keys_of(inv)])


def no_rfc(inv: dict) -> bool:
    """Was this suite generated without an RFC? Only the explicit marker the `sources` stage writes counts: a
    hand-made inventory (a Kiwi-direct or QSphere execute folder, `sources: []`) is not a no-RFC generation."""
    return inv.get("grounding") == NO_RFC


def jira_keys_of(inv: dict) -> list[str]:
    return [str(r["jira_key"]) for r in inv.get("sources") or [] if r.get("key") == "jira" and r.get("jira_key")]


def _fetch_tickets(ctx: RunContext) -> None:
    """`--jira`: fetch the tickets into `inputs/` before the inventory reads them. A failure stops the run here,
    naming the fix, before anything is spent on generation."""
    from harness.contracts import PipelineConfigError

    from ... import jira as jira_mod

    try:
        wanted = jira_mod.keys(ctx.inputs.get("jira"))
    except ValueError as exc:
        raise PipelineConfigError(str(exc)) from exc
    if not wanted:
        return
    from rfc_agent.scope.atlassian import AtlassianError

    try:
        jira_mod.fetch(ctx.run_dir, wanted, ctx.config)
    except AtlassianError as exc:
        raise PipelineConfigError(f"--jira: {exc}") from exc


@python_stage
def _run(stage: Stage, ctx: RunContext) -> str:
    from rfc_agent import decisions

    _fetch_tickets(ctx)
    inv = _inventory(ctx)
    write_json(ctx.path("qa/sources.json"), inv)
    for row in inv["sources"]:
        if row.get("extracted_from"):
            decisions.record(ctx, stage.name, "source_extracted",
                             why=f"{row['label']} had no file in the RFC run, so it was taken from the "
                                 f"{row['extracted_from']}'s own section",
                             label=row["label"], path=row["path"], bytes=row["bytes"])
        if row["status"] != "present":
            decisions.record(ctx, stage.name, "source_missing",
                             why=f"{row['label']} is {row['status']} — recorded so the suite's coverage "
                                 f"claim can be read against what it actually had",
                             label=row["label"], path=row["path"], note=row["note"])
    present = [r["label"] for r in inv["sources"] if r["status"] == "present"]
    return f"{len(present)}/{len(inv['sources'])} sources present: {', '.join(present) or 'none'}"


def _gate(ctx: RunContext) -> list[str]:
    inv, bad = read_json_gated(ctx.path("qa/sources.json"), expect=dict)
    if bad:
        return bad
    if not inv.get("sources"):
        return ["qa/sources.json holds no source rows — the inventory is empty"]
    if not inv.get("feature"):
        return ["qa/sources.json has no feature — pass --feature"]
    by_label = {r["label"]: r for r in inv["sources"]}
    out = []
    # A source that was named but is not there (a typo, an empty file, an unfetched ticket) always stops the run:
    # the operator meant to give it, and generating without it would be a quieter, worse suite.
    for row in inv["sources"]:
        if row.get("key") in ("prd", "rfc", *REQUIREMENT_KEYS) and row.get("path") and row.get("status") != "present":
            out.append(f"{row['label']} is {row.get('status')} ({row['path']}) — fix the path or drop it")
    if out:
        return out
    # The RFC is optional (O1-8): a suite needs something that says what to test — a PRD, a Jira ticket or a brief.
    if not any(r.get("key") in REQUIREMENT_KEYS and r.get("status") == "present" for r in inv["sources"]):
        prd = by_label.get("PRD") or {}
        out.append(f"PRD is {prd.get('status', 'absent')} ({prd.get('path') or 'no path given'}) and there is no "
                   f"Jira ticket or brief — a suite cannot be generated without one of them. Pass --prd, --jira "
                   f"KEY or --brief TEXT (or --rfc-run-dir pointing at a completed RFC run).")
    return out


STAGE = Stage(
    name="sources",
    requires=(),
    outputs=("qa/sources.json",),
    build_prompt=lambda ctx: "",  # python stage: no model, no prompt
    gate=_gate,
    engine=_run,
)
