"""Scope: gather every input and settle every human decision before any model does real work.

    python -m rfc_agent.scope --prd <confluence url | page id | file> [--jira KEY] [--repos a,b] [--yes]
    python -m rfc_agent.scope cleanup <run_dir>      # remove the run's repo snapshots (git worktrees)

Repos you have not cloned (e.g. ones the context layer names) are shallow-cloned once into the repo cache
(~/.cache/rfc-agent/repos, override with RFC_AGENT_REPO_CACHE) and only fetched on later runs.

Steps (timed, written to logs/scope.json):
  1. context layer (fleetlens) health check (parallel with 2)
  2. PRD + child-page list + Jira via the claude.ai Atlassian connector (byte-exact, Haiku, no rewriting)
  3. Figma: per PRD link, open the node in the desktop app and wait for one plugin run (or reuse a cache)
     — scope candidates are computed meanwhile (an Opus agent that explores fleetlens)
  4. ONE confirm screen: repos (+branch), extra pages, Jira, Figma sections — or, with no design, whether
     to go on without one
  5. in parallel: repo snapshots pinned to the default branch, and the ticked pages/Jira
  6. scope.json + findings/scope_approved.json + raw/figma_index.md
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from harness.cli_errors import FriendlyParser

from .. import intake, observe
from ..config import get_config
from ..legacy_names import migrate_run_dir
from . import atlassian as at
from . import confirm, conflicts, context, figma, prd_check, repos


def _say(msg: str) -> None:
    print(f"  [scope] {msg}", file=sys.stderr, flush=True)


def _resolve_added_repo(name: str, repos_root: Path) -> tuple[str, repos.RemoteInfo]:
    """A repo the user typed: if Bitbucket lacks it, try the other -/_ spelling (merch-service -> merch_service)."""
    info = repos.probe_all([name], repos_root)[name]
    alt = name.replace("-", "_") if "-" in name else name.replace("_", "-")
    if info.remote != "missing" or alt == name:
        return name, info
    alt_info = repos.probe_all([alt], repos_root)[alt]
    if alt_info.remote != "ok":
        return name, info
    _say(f"'{name}' is not on Bitbucket — using '{alt}'")
    return alt, alt_info


def _dropped_added_repos(items: list) -> list[str]:
    """Repos the user added that were left out because Bitbucket does not have them."""
    return [it.key for it in items if it.kind == "repo" and not it.include
            and it.extra.get("remote") == "missing" and it.extra.get("why") == ["added by you"]]


class _Timer:
    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.steps: dict[str, float] = {}

    @contextlib.contextmanager
    def step(self, name: str):
        t = time.monotonic()
        try:
            yield
        finally:
            self.steps[name] = round(time.monotonic() - t, 1)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "page"


_FRESH: dict[tuple[str, str], Path] = {}  # one new folder per (root, name) per process, so every caller agrees


def _run_dir(args, cfg) -> Path:
    """The run folder: the given one, or a NEW `<name>-<timestamp>` folder (never an earlier run's).

    A PRD run always starts fresh, so rerunning the same PRD never mixes into or overwrites a previous run, and each
    run is its own Langfuse session. Continuing a stopped run is `--run-dir` without `--prd`. The name is chosen once
    per process: tracing, the whole-run entry and Scope all ask, and they must land in the same folder."""
    if args.run_dir:
        return Path(args.run_dir).expanduser()
    root = Path(args.out or cfg.get("RUNS_ROOT") or "~/rfc-runs").expanduser()
    key = at.jira_key_of(args.jira) if args.jira else None
    pid = at.page_id_of(args.prd)
    name = key.lower() if key else (f"prd-{pid}" if pid else _slugify(Path(args.prd).stem))
    if (str(root), name) not in _FRESH:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path, n = root / f"{name}-{stamp}", 2
        while path.exists():
            path, n = root / f"{name}-{stamp}-{n}", n + 1
        _FRESH[(str(root), name)] = path
    return _FRESH[(str(root), name)]


def _write_page(path: Path, page: dict, site: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    url = page["url"] or (f"{site.rstrip('/')}/wiki/pages/viewpage.action?pageId={page['id']}" if site else "")
    path.write_text(at.provenance(url or f"confluence page {page['id']}", page["title"], _now(),
                                  {"page_id": page["id"], "last_modified": page["last_modified"]})
                    + page["body"], encoding="utf-8")


def _write_jira(path: Path, key: str, call: at.ToolCall) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(at.provenance(f"jira {key}", key, _now()) + call.text, encoding="utf-8")


OVERRIDE_HEADER = ("## Run instructions from the operator\n\nThese come from the person running this RFC. Where they "
                   "conflict with the PRD below, they win; everywhere else the PRD stands.\n\n")


def _with_instructions(prd_text: str, instructions: str, resolved: str = "") -> str:
    """The PRD with the operator's instructions on top (after the provenance header, which stays first), then the
    conflicts and PRD contradictions the operator decided (when there were any)."""
    m = re.match(r"\A---\n.*?\n---\n", prd_text, flags=re.DOTALL)
    head = m.group(0) if m else ""
    top = (f"{OVERRIDE_HEADER}{instructions.strip()}\n\n" if instructions.strip() else "") + (
        f"{resolved.strip()}\n\n" if resolved else "")
    return f"{head}\n{top}---\n\n{prd_text[len(head):].lstrip(chr(10))}"


def _resolve_conflicts(cfg, prd_text: str, instructions: str, run_dir: Path, args) -> tuple[str, str]:
    """Find where the instructions contradict the PRD and let the operator decide each one, before Figma and the
    repos. -> (effective instructions, the "Conflicts resolved" section). Never stops the run: a failed check says
    so in one line and the instructions win, as they always did."""
    found = conflicts.detect(prd_text, instructions, cfg, run_dir / "logs")
    if not found["ok"]:
        _say(f"conflict check skipped ({found['error']}) — your instructions win where they differ from the PRD")
        return instructions, ""
    if not found["conflicts"]:
        _say("conflict check: your instructions add to the PRD, nothing in them contradicts it "
             f"(${found['cost_usd']:.2f}, {found['seconds']:.0f}s)")
        return instructions, ""
    _say(f"conflict check: {len(found['conflicts'])} place(s) where your instructions contradict the PRD")
    decisions = confirm.ask_conflicts(found["conflicts"], run_dir, args.confirm_file or not sys.stdin.isatty())
    effective, resolved = conflicts.apply(instructions, found["conflicts"], decisions)
    (run_dir / "raw" / "conflicts.json").write_text(
        json.dumps({"conflicts": found["conflicts"], "decisions": decisions}, indent=2), encoding="utf-8")
    observe.operator("conflicts", {"found": len(found["conflicts"]), "decisions": decisions})
    return effective, resolved


def _resolve_prd_conflicts(cfg, prd_text: str, instructions: str, run_dir: Path, args) -> str:
    """Find where the PRD contradicts itself and let the operator say which line holds, before Figma and the repos.
    -> the "PRD contradictions" section for the PRD copy ("" when there are none). Never stops the run; with --yes
    nobody is asked and the code decides."""
    found = prd_check.detect(prd_text, instructions, cfg, run_dir / "logs")
    if not found["ok"]:
        _say(f"PRD self-check skipped ({found['error']})")
        return ""
    cost = f"(${found['cost_usd']:.2f}, {found['seconds']:.0f}s)"
    if not found["issues"]:
        _say(f"PRD self-check: no contradictions that change the build {cost}")
        return ""
    _say(f"PRD self-check: the PRD contradicts itself in {len(found['issues'])} place(s) {cost}")
    for it in found["issues"]:
        _say(f'  "{it["quote_a"]}" vs. "{it["quote_b"]}"')
    decisions = [] if args.yes else confirm.ask_prd_conflicts(
        found["issues"], run_dir, args.confirm_file or not sys.stdin.isatty())
    (run_dir / "raw" / "prd_conflicts.json").write_text(
        json.dumps({"issues": found["issues"], "decisions": decisions}, indent=2), encoding="utf-8")
    observe.operator("prd_conflicts", {"found": len(found["issues"]), "decisions": decisions})
    return prd_check.section(found["issues"], decisions)


def _run_input(args, instructions: str, figma_source: str, links: list[dict], discarded: list[str]) -> dict:
    """What the operator gave this run, for the Langfuse trace (text clipped to 300 words)."""
    out = {"input_mode": args.input_mode,
           "figma": {"source": figma_source, "links": [lk["url"] for lk in links], "prd_links_discarded": discarded},
           "instructions": intake.clip_words(instructions) if instructions else None}
    if args.input_mode == "prompt":
        out["prompt"] = intake.clip_words(intake.read_text_arg(args.prompt_text))
    return out


def _blob_images(text: str) -> int:
    return len(re.findall(r"!\[[^\]]*\]\(blob:", text))


def _axon_atlassian(cfg, model: str, run_dir: Path):
    """On Axon (D-22) the PRD comes through Axon's own Atlassian sign-in; None keeps Claude's connector."""
    if not context._on_axon(cfg):
        return None
    from ..axon_agent import gateway_model, settings
    from .atlassian_axon import AxonConnectorSession

    ax = settings(cfg)
    log = run_dir / "logs" / "scope.atlassian.stream.jsonl"
    return lambda: AxonConnectorSession(log, axon_bin=ax["bin"], model=gateway_model(model, cfg),
                                        provider=ax["provider"], server=ax["atlassian_server"])


def _uses_axon(cfg) -> bool:
    """Does any stage of this run go through Axon (--engine, AGENT.ENGINE or a per-stage override)?"""
    from .. import axon_agent as ax

    try:
        return "axon" in {*ax.stage_engines(cfg).values(), os.environ.get(ax.ENGINE_ENV) or cfg.get("AGENT.ENGINE")}
    except (ValueError, TypeError):
        return False


@observe.entry("scope")
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["run-dir"]:  # where a run for these args lands — used by the commands before they start
        rp = FriendlyParser(prog="python -m rfc_agent.scope run-dir")
        rp.add_argument("--prd")
        rp.add_argument("--jira")
        rp.add_argument("--run-dir")
        rp.add_argument("--out")
        ns = rp.parse_known_args(argv[1:])[0]  # ignores other stages' options
        if not ns.prd and not ns.run_dir:
            print("run-dir: pass --prd (a new folder) or --run-dir (the folder to continue)", file=sys.stderr)
            return 2
        print(_run_dir(ns, get_config()))
        return 0
    if argv[:1] == ["cleanup"]:
        if len(argv) != 2:
            print("usage: python -m rfc_agent.scope cleanup <run_dir>", file=sys.stderr)
            return 2
        n = repos.cleanup(Path(argv[1]).expanduser() / "_snap")
        print(f"removed {n} snapshot(s)")
        return 0

    p = FriendlyParser(prog="python -m rfc_agent.scope", description="Scope: prepare a run's inputs.")
    p.add_argument("--prd", required=True, help="Confluence url, page id, or a local markdown file")
    p.add_argument("--jira", help="Jira key or url")
    p.add_argument("--repos", default="", help="repos you already know are in scope, comma list")
    p.add_argument("--repos-root", help="local checkouts root (default: config REPOS_ROOT)")
    p.add_argument("--run-dir", help="run directory (default: a new RUNS_ROOT/<jira-key or prd-id>-<timestamp>)")
    p.add_argument("--out", help="parent for the auto-named run dir (default: config RUNS_ROOT)")
    p.add_argument("--yes", action="store_true",
                   help="run unattended: ask nothing, and take the default for every decision that would pause scope")
    p.add_argument("--confirm-file", action="store_true",
                   help="confirm through files instead of the terminal: write confirm/proposal.json and wait for "
                        "confirm/answers.json (what /rfc-agent:scope uses; automatic when there is no terminal)")
    p.add_argument("--no-figma", action="store_true", help="skip Figma entirely")
    p.add_argument("--figma", action="append", default=[], metavar="URL",
                   help="a Figma design link to use instead of any in the PRD (repeatable)")
    p.add_argument("--instructions", metavar="TEXT|FILE",
                   help="extra instructions for this run; where they conflict with the PRD they win")
    p.add_argument("--input-mode", choices=("flags", "prompt"), default="flags", help=argparse.SUPPRESS)
    p.add_argument("--prompt-text", metavar="TEXT|FILE", help=argparse.SUPPRESS)
    p.add_argument("--reuse-figma", choices=("ask", "always", "never"), default="ask",
                   help="reuse a cached export of the same link (default: ask)")
    p.add_argument("--figma-wait", type=int, default=figma.WAIT_S, help="seconds to wait per Figma export")
    p.add_argument("--fresh-clone", action="store_true",
                   help="never touch your checkouts: take every repo from the repo cache "
                        "(~/.cache/rfc-agent/repos, shallow-cloned once, fetched on later runs)")
    p.add_argument("--model", default=at.DEFAULT_MODEL, help="model that makes the connector calls")
    from ..axon_agent import add_engine_args, apply_engine_args

    add_engine_args(p)
    args = p.parse_args(argv)
    apply_engine_args(args.engine, args.stage_engine)

    cfg = get_config()
    if _uses_axon(cfg):
        from ..doctor_table import double_install_stop, extension_sources

        if msg := double_install_stop(extension_sources()):
            for line in msg.splitlines():
                _say(("STOP: " if line.startswith("rfc-agent") else "      ") + line)
            return 1
    timer = _Timer()
    run_dir = _run_dir(args, cfg)
    migrate_run_dir(run_dir)
    for d in ("raw", "logs", "findings"):
        (run_dir / d).mkdir(parents=True, exist_ok=True)
    repos_root = Path(args.repos_root or cfg.get("REPOS_ROOT") or "~/Documents").expanduser()
    named = [r.strip() for r in args.repos.split(",") if r.strip()]
    for r in [r for r in named if not repos.is_valid_repo_name(r)]:
        _say(f"STOP: --repos '{r}' is not a repo name (letters, digits, . _ - only)")
        return 1
    interactive = not args.yes
    _say(f"run dir: {run_dir}")

    # 1 ∥ 2 — verify the backend the discovery agent will actually use while the connector warms up.
    on_axon = context._on_axon(cfg)
    spec = None if on_axon else context.spec_of(cfg)
    layer: dict = {}

    def _health() -> None:
        if on_axon:
            from .. import axon_agent

            try:
                binding = axon_agent.resolve_context(cfg, run_dir)
            except (ValueError, OSError) as e:
                layer.update(ok=False, why=str(e), fatal=True)
            else:
                b = binding.backend
                layer.update(ok=b is not None, why=binding.why, fatal=binding.fatal,
                             backend=b.name if b else None, label=b.label if b else None)
        else:
            layer["ok"], layer["why"] = context.health(spec)
            layer.update(backend="mind1-mcp", label="Mind1")

    t_layer = threading.Thread(target=_health, daemon=True)
    t_layer.start()

    scope: dict = {"prepared_at": _now(), "prd": args.prd, "jira": args.jira, "repos_root": str(repos_root)}
    cost = 0.0
    with contextlib.ExitStack() as stack:
        session: at.ConnectorSession | None = None
        pid = at.page_id_of(args.prd)
        jira_key = at.jira_key_of(args.jira) if args.jira else None
        descendants: list[dict] = []

        if pid or jira_key:
            with timer.step("atlassian_connect"):
                _say("starting the Atlassian connector session …")
                site = cfg.get("ATLASSIAN.SITE")
                if not site:
                    _say("STOP: ATLASSIAN.SITE is not set — add your team's site to ~/.config/rfc-agent/config.json "
                         "(or run /rfc-agent:setup)")
                    return 1
                try:
                    session, paid = at.open_session(stack, run_dir / "logs" / "scope.atlassian.stream.jsonl", site,
                                                    claude_bin=cfg.get("AGENT.CLAUDE_BIN", "claude"),
                                                    model=args.model, cwd=run_dir, say=_say,
                                                    make=_axon_atlassian(cfg, args.model, run_dir))
                    cost += paid
                except at.AtlassianError as e:
                    _say(f"STOP: {e}")
                    return 1
            with timer.step("atlassian_fetch"):
                try:
                    res = session.fetch(pages=[pid] if pid else [], page_descendants=[pid] if pid else [],
                                        jira=[jira_key] if jira_key else [])
                except at.AtlassianError as e:
                    _say(f"STOP: {e}")
                    return 1
                cost += res.cost_usd
                for c in res.calls:
                    if c.is_error:
                        _say(f"connector error on {c.name} {json.dumps(c.input)}: {c.text[:200]}")
                    elif c.op == "getConfluenceContent" and c.target == pid:
                        page = at.parse_page(c)
                        if page:
                            _write_page(run_dir / "raw" / "prd.md", page, site)
                            scope["prd_title"] = page["title"]
                    elif c.op == at.DESCENDANTS:
                        descendants = at.parse_descendants(c)
                    elif c.name == "getJiraIssue" and jira_key:
                        _write_jira(run_dir / "raw" / "jira.md", jira_key, c)
        if not pid:
            src = Path(args.prd).expanduser()
            if not src.is_file():
                _say(f"STOP: --prd {args.prd} is neither a Confluence page nor a file")
                return 1
            (run_dir / "raw" / "prd.md").write_text(
                at.provenance(str(src), src.stem, _now()) + src.read_text(encoding="utf-8"), encoding="utf-8")

        prd_path = run_dir / "raw" / "prd.md"
        if not prd_path.exists() or len(prd_path.read_text(encoding="utf-8")) < 200:
            _say("STOP: the PRD came back empty — see logs/scope.atlassian.stream.jsonl")
            return 1
        prd_text = prd_path.read_text(encoding="utf-8")
        prd_source_text = prd_text  # the PRD as written: its Figma links are the PRD's, not the instructions'
        _say(f"PRD: {scope.get('prd_title') or prd_path.name} ({len(prd_text):,} chars)"
             + (f", Jira {jira_key}" if jira_key else ""))
        instructions = intake.read_text_arg(args.instructions)
        if args.instructions and not instructions:
            _say("STOP: --instructions is empty")
            return 1
        prd_conflicts = _resolve_prd_conflicts(cfg, prd_source_text, instructions, run_dir, args)
        if instructions or prd_conflicts:
            (run_dir / "raw" / "prd.source.md").write_text(prd_source_text, encoding="utf-8")
        if instructions:
            (run_dir / "raw" / "instructions.md").write_text(instructions + "\n", encoding="utf-8")
            effective, resolved = instructions, ""
            if interactive:
                effective, resolved = _resolve_conflicts(cfg, prd_source_text, instructions, run_dir, args)
            prd_text = _with_instructions(prd_source_text, effective, f"{resolved}\n{prd_conflicts}".strip())
            prd_path.write_text(prd_text, encoding="utf-8")
            _say(f"instructions: {len(instructions.split())} words saved to raw/instructions.md — they override the "
                 "PRD where they conflict (the untouched PRD is raw/prd.source.md)")
        elif prd_conflicts:
            prd_text = _with_instructions(prd_source_text, "", prd_conflicts)
            prd_path.write_text(prd_text, encoding="utf-8")
        if args.input_mode == "prompt":
            (run_dir / "raw" / "prompt.md").write_text(intake.read_text_arg(args.prompt_text) + "\n", encoding="utf-8")
        blobs = _blob_images(prd_text)
        if blobs:
            _say(f"WARN: {blobs} embedded image(s) in the PRD cannot be fetched through the connector")
        scope["prd_images_not_fetched"] = blobs

        linked_ids = at.linked_page_ids(prd_text, exclude={pid or ""} | {d["id"] for d in descendants})
        body_jira = [k for k in at.jira_keys(prd_text) if k != jira_key]
        bad = [u for u in args.figma if not figma.links_in(u)]
        if bad:
            _say(f"STOP: --figma {bad[0][:80]} is not a Figma design link (https://www.figma.com/design/<file key>/…)")
            return 1
        picked = figma.choose_links(prd_source_text, args.figma, instructions)
        figma_links = [] if args.no_figma else picked["links"]
        figma_source, design_decided = ("skipped (--no-figma)" if args.no_figma else picked["source"]), False
        if picked["prd_links_discarded"] and not args.no_figma:
            _say(f"Figma: using the link you gave ({picked['source']}); the PRD's own "
                 f"{len(picked['prd_links_discarded'])} link(s) are ignored")
        if not args.no_figma and not figma_links and interactive:
            use_file = args.confirm_file or not sys.stdin.isatty()
            url = confirm.ask_design("the PRD links no Figma design and none was passed with --figma", run_dir,
                                     use_file)
            if url:
                figma_links, figma_source = figma.links_in(url), "added at the prompt"
            else:
                figma_source, design_decided = "none (continued without a design)", True
        if figma_source == "prd" and figma.same_file(figma_links) and interactive:
            labels = figma.link_labels(prd_source_text)
            shown = [{"url": lk["url"], "what": figma.describe(lk), "label": labels.get(lk["url"], "")}
                     for lk in figma_links]
            keep = confirm.ask_figma_links(shown, run_dir, args.confirm_file or not sys.stdin.isatty())
            if len(keep) < len(figma_links):
                _say(f"Figma: using {len(keep)} of the PRD's {len(figma_links)} links to the same file "
                     f"({', '.join(figma.describe(figma_links[i]) for i in keep)})")
                figma_links = [figma_links[i] for i in keep]
                figma_source = f"prd ({len(keep)} of {len(shown)} links, same file)"
        scope["figma_source"] = figma_source
        observe.operator("run_input", _run_input(args, instructions, figma_source, figma_links,
                                                 picked["prd_links_discarded"]))

        # 3 — figma exports (operator keypress) while scope candidates are computed in the background
        t_layer.join()
        if layer.get("ok"):
            _say(f"context layer: {layer.get('why')}")
        elif layer.get("fatal"):
            _say(f"STOP: context layer unavailable: {layer.get('why')}")
            return 1
        else:
            _say(f"context layer unavailable: {layer.get('why')}"
                 + ("" if named else " — add repos on the confirm screen (`+name`)"))
        cands: dict = {}

        def _gather() -> None:
            cands["meta"] = {}
            cands["list"] = context.gather(cfg, spec, bool(layer.get("ok")), prd_text, repos_root, named,
                                           meta=cands["meta"], log_dir=run_dir / "logs")
            cands["remote"] = repos.probe_all([c["repo"] for c in cands["list"]], repos_root)

        t_cands = threading.Thread(target=_gather, daemon=True)
        t0_cands = time.monotonic()
        t_cands.start()

        exports: list[dict] = []
        exporter: figma.Exporter | None = None
        if figma_links:
            with timer.step("figma_inventory"):
                not_imported, manifest, synced = figma.ensure_plugin()
                if synced:
                    _say(f"Figma plugin: refreshed the copy Figma loads ({', '.join(synced)}) with the repo's code")
                if not_imported:
                    _say("Figma plugin: import it once from its fixed folder, so it stays current across updates — "
                         "Figma → Plugins → Development → Import plugin from manifest… → " + manifest
                         + (" (then remove the old copy under Manage plugins in development)" if synced else ""))
                todo = []
                for n, link in enumerate(figma_links, 1):
                    ex = dict(link)
                    hit = figma.cached(link) if args.reuse_figma != "never" else None
                    reuse = False
                    if hit:
                        if args.reuse_figma == "always" or args.yes or args.confirm_file or not sys.stdin.isatty():
                            reuse = True
                        elif sys.stdin.isatty() and not args.confirm_file:
                            a = input(f"  Figma {n}/{len(figma_links)}: export of this link from "
                                      f"{figma.age_text(hit['exported_at'])} ({hit['frames']} screens) — reuse? [Y/n] ")
                            reuse = a.strip().lower() in ("", "y", "yes")
                    if reuse:
                        ex.update(mode="reused", run_dir_rel=figma.stage_into_run(Path(hit["dir"]), run_dir, link),
                                  exported_at=hit["exported_at"])
                        ex["sections"] = figma.sections(run_dir / ex["run_dir_rel"], prd_text)
                    else:
                        todo.append((n, link, ex))
                    exports.append(ex)
                if todo:
                    try:
                        exporter = stack.enter_context(contextlib.closing(figma.Exporter([lk for _, lk, _ in todo])))
                    except OSError as e:
                        for _, _, ex in todo:
                            ex.update(mode="failed", error=f"port 8790 busy ({e}) — is another export running?")
                        todo = []
                    for n, link, ex in todo:
                        frames, err = exporter.inventory(link, n, len(figma_links), args.figma_wait)
                        if frames is None:
                            ex.update(mode="failed", error=err)
                        else:
                            ex.update(mode="new", inventory=len(frames),
                                      sections=figma.inventory_sections(frames, prd_text))
                for n, ex in enumerate(exports, 1):
                    if ex.get("sections"):
                        count = sum(len(sec["frames"]) for sec in ex["sections"])
                        tag = " (reused export)" if ex["mode"] == "reused" else ""
                        _say(f"Figma {n}/{len(exports)}: {count} screens in {len(ex['sections'])} section(s){tag}")
                    else:
                        _say(f"Figma {n}/{len(exports)}: {ex.get('error')}")
        t_cands.join()
        timer.steps["scope_candidates_bg"] = round(time.monotonic() - t0_cands, 1)
        disc = cands.get("meta") or {}
        cost += disc.get("cost_usd") or 0
        if disc.get("discovery_error"):
            stream = "scope.discovery.run.stream.jsonl" if on_axon else "scope.discovery.stream.jsonl"
            _say(f"context layer: repo discovery failed ({disc['discovery_error']}) — see "
                 f"logs/{stream}; add repos on the confirm screen (`+name`)")
        elif disc.get("discovery"):
            d = disc["discovery"]
            n_maybe = sum(1 for x in d["services"] if x.get("tier") == "maybe")
            n_traced = sum(1 for x in d["services"] if x.get("tier") == "maybe" and x.get("traced"))
            _say(f"context layer: {len(d['services']) - n_maybe} service(s) that change + {n_maybe} maybe "
                 f"({n_traced} on a traced path, ticked) "
                 f"from {d.get('lookups', d['tool_calls'])} {layer.get('label') or 'context'} lookups "
                 f"({d['seconds']:.0f}s, ${d['cost_usd']:.2f})")
            if d.get("unowned_data"):
                _say("context layer: no owning service found for: " + "; ".join(d["unowned_data"])
                     + " — add its repo on the confirm screen (`+name`) if you know it")

        # 4 — the one confirm screen
        def repo_item(name: str, why: list[str] | None = None, info: repos.RemoteInfo | None = None,
                      proposed: bool = True) -> confirm.Item:
            if info is None:
                name, info = _resolve_added_repo(name, repos_root) if why is None else \
                    (name, repos.probe_all([name], repos_root)[name])
            local = (repos_root / name / ".git").exists()
            where = "local checkout" if local else ("in repo cache" if repos.is_cached(name) else "not cloned")
            flag, include = "", proposed  # an agent "maybe" is shown unticked
            if info.remote == "missing":
                # a context-layer service that maps to a name Bitbucket does not have: fix it now, not later
                flag = "⚠ NOT FOUND on Bitbucket (wrong name, or no access) — add the right name with +name · "
                include = include and local
            elif info.remote in ("unreachable", "unknown") and not local and not repos.is_cached(name):
                flag = "⚠ couldn't reach Bitbucket to check it (VPN?) · "
            return confirm.Item("repo", name, name, include=include,
                                note=f"{flag}{info.branch} · {where} · " + "; ".join(why or ["added by you"]),
                                extra={"branch": info.branch, "branch_from": info.how, "remote": info.remote,
                                       "why": why or ["added by you"]})

        items = [repo_item(c["repo"], c["why"], cands["remote"].get(c["repo"]), c.get("include", True))
                 for c in cands["list"]]
        items += [confirm.Item("page", d["id"], d["title"], include=False) for d in descendants]
        items += [confirm.Item("page", i, f"linked page {i}", include=False) for i in linked_ids]
        items += [confirm.Item("jira", k, k, include=False) for k in body_jira]
        for xi, ex in enumerate(exports):
            for s in ex.get("sections") or []:
                items.append(confirm.Item("figma", f"{xi}:{s['name']}", f"{s['name']} ({len(s['frames'])} screens)",
                                          note=f"PRD overlap {s['overlap']}", include=s["include"]))
        header = (f"── Scope · confirm ── PRD: {scope.get('prd_title') or prd_path.name}\n"
                  f"  context layer: {'' if layer.get('ok') else 'UNAVAILABLE — '}{layer.get('why')}")
        unowned = ((disc.get("discovery") or {}).get("unowned_data") or []) if disc else []
        if unowned:  # PRD data the agent found no owning service for: the operator may know it (+name)
            header += "\n  no owner found for: " + "; ".join(unowned)
        # no design to read (and Figma not skipped on purpose): the operator decides whether to go on
        no_design = None
        if not args.no_figma and not design_decided and not any(it.kind == "figma" for it in items):
            errs = [ex["error"] for ex in exports if ex.get("error")]
            no_design = ("the PRD links no Figma design" if not exports
                         else "no Figma screens could be read: " + "; ".join(errs or ["no sections found"]))
            _say(f"no design available — {no_design}")
        scope["no_design"] = no_design
        with timer.step("confirm_wait"):
            if interactive and (args.confirm_file or not sys.stdin.isatty()):
                items = confirm.via_file(items, repo_item, header, run_dir, no_design=no_design)
            elif interactive:
                items = confirm.ask(items, repo_item, header, no_design=no_design)
            else:
                print(f"\n{header}{confirm.render(items)}\n", file=sys.stderr)
                if no_design:
                    _say("WARNING: going on without a design (--yes)")
        for it in items:  # what happened to each repo typed by hand: never silent
            if it.kind == "repo" and it.extra.get("why") == ["added by you"] and it.include:
                _say(f"added repo '{it.key}' (branch {it.extra.get('branch', '?')}) — traced like the ticked ones")
        for name in _dropped_added_repos(items):  # file mode has no second screen to show it
            _say(f"WARNING: '{name}' is NOT on Bitbucket (wrong name, or no access) — dropped. "
                 "Rerun scope with the exact repo name.")
        observe.operator("confirm", {"accepted_defaults": not interactive,
                                     "selected": [f"{it.kind}:{it.key}" for it in items if it.include],
                                     "not_selected": [f"{it.kind}:{it.key}" for it in items if not it.include]})
        chosen = [it for it in items if it.kind == "repo" and it.include]
        if not chosen:
            _say("STOP: no repos in scope (context layer down and none named) — pass --repos")
            return 1
        for it in items:
            if it.kind == "figma":
                xi, name = it.key.split(":", 1)
                for s in exports[int(xi)]["sections"]:
                    if s["name"] == name:
                        s["include"] = it.include

        # 5 — snapshots ∥ extra pages ∥ Figma export of the picked sections
        for ex in exports:
            if ex.get("mode") == "new":
                exporter.release(ex, [f["id"] for sec in ex["sections"] if sec["include"] for f in sec["frames"]])
        with timer.step("snapshots_pages_figma"), ThreadPoolExecutor(max_workers=3) as pool:
            _say(f"snapshotting {len(chosen)} repo(s) …")
            fut_snap = pool.submit(repos.snapshot_all, [it.key for it in chosen], repos_root, run_dir / "_snap",
                                   branches={it.key: (it.extra["branch"], it.extra["branch_from"]) for it in chosen},
                                   fresh_clone=args.fresh_clone)
            fut_fig = pool.submit(exporter.wait) if exporter else None
            want_pages = [it for it in items if it.kind == "page" and it.include]
            want_jira = [it.key for it in items if it.kind == "jira" and it.include]
            fetched_pages: list[dict] = []
            if (want_pages or want_jira) and session:
                try:
                    res = session.fetch(pages=[it.key for it in want_pages], jira=want_jira)
                except at.AtlassianError as e:
                    _say(f"STOP: {e}")
                    return 1
                cost += res.cost_usd
                for c in res.calls:
                    if c.is_error:
                        _say(f"connector error on {c.name}: {c.text[:200]}")
                    elif c.op == "getConfluenceContent":
                        page = at.parse_page(c)
                        if page:
                            _write_page(run_dir / "raw" / "linked" / f"{page['id']}-{_slugify(page['title'])}.md", page,
                                        cfg.get("ATLASSIAN.SITE"))
                            fetched_pages.append({"id": page["id"], "title": page["title"]})
                    elif c.op == "getJiraIssue":
                        k = c.target
                        _write_jira(run_dir / "raw" / "linked" / f"jira-{k}.md", k, c)
            snaps = fut_snap.result()
            if fut_fig:
                fut_fig.result()
        for ex in exports:
            if ex.get("mode") != "new":
                continue
            sess = exporter.sess(ex)
            if (sess.out_dir / "index.json").exists():
                ex["run_dir_rel"] = figma.stage_into_run(sess.out_dir, run_dir, ex)
                idx = json.loads((sess.out_dir / "index.json").read_text(encoding="utf-8"))
                ex["exported_at"] = idx.get("exported_at")
                picked = {sec["name"] for sec in ex["sections"] if sec["include"]}
                ex["sections"] = figma.sections(run_dir / ex["run_dir_rel"], prd_text)
                for sec in ex["sections"]:
                    sec["include"] = sec["name"] in picked or not picked
            elif any(sec["include"] for sec in ex["sections"]):
                ex["error"] = "export did not finish"

    # 6 — artifacts
    for it, rec in zip(chosen, snaps, strict=True):
        rec["why"] = it.extra.get("why")
    figma_out = []
    for ex in exports:
        figma_out.append({k: v for k, v in ex.items() if k in ("url", "key", "node", "mode", "inventory", "error",
                                                                "run_dir_rel", "exported_at")}
                         | {"sections": [{"name": s["name"], "frames": len(s["frames"]), "include": s["include"]}
                                         for s in ex.get("sections") or []]})
    if any(ex.get("run_dir_rel") for ex in exports):
        figma.write_index(run_dir, exports)
    links_md = ["# Linked context", "", "## Child pages"] + [f"- {d['title']} — page id {d['id']}" for d in descendants]
    links_md += ["", "## Linked pages"] + [f"- page id {i}" for i in linked_ids]
    links_md += ["", "## Referenced Jira"] + [f"- {k}" for k in body_jira]
    links_md += ["", f"## Figma links used (source: {scope.get('figma_source', 'prd')})"]
    links_md += [f"- {lk['url']}" for lk in figma_links]
    (run_dir / "raw" / "links.md").write_text("\n".join(links_md) + "\n", encoding="utf-8")

    scope.update({
        "context_layer": {"ok": bool(layer.get("ok")), "why": layer.get("why"), "backend": layer.get("backend")},
        "repo_discovery": disc,
        "repos": snaps,
        "pages_included": fetched_pages,
        "jira_included": want_jira,
        "figma": figma_out,
        "connector_cost_usd": round(cost, 4),
        "timings_s": timer.steps | {"total": round(time.monotonic() - timer.t0, 1)},
    })
    (run_dir / "scope.json").write_text(json.dumps(scope, indent=2), encoding="utf-8")
    (run_dir / "findings" / "scope_approved.json").write_text(
        json.dumps({"repos": [r["repo"] for r in snaps]}, indent=2), encoding="utf-8")
    (run_dir / "logs" / "scope.json").write_text(json.dumps(scope["timings_s"], indent=2), encoding="utf-8")

    _summary(run_dir, scope)
    return 0


def _summary(run_dir: Path, scope: dict) -> None:
    print("\n── Scope done ─────────────────────────────", file=sys.stderr)
    for r in scope["repos"]:
        when = (r.get("commit_date") or "")[:10]
        extra = f" · fetch {r['fetch']}" if r.get("fetch", "ok") != "ok" else ""
        err = f" · {r['error']}" if r.get("error") and r["source"] == "context-index-only" else ""
        via = f" · via {r['via']}" + (" (new clone)" if r.get("cache") == "cloned" else "") if r.get("via") else ""
        print(f"  {r['repo']:<28} {r['source']:<24} {r.get('branch', '?')}@{(r.get('sha') or '')[:8]} "
              f"{when}{via}{extra}{err}", file=sys.stderr)
    for f in scope["figma"]:
        inc = sum(s["frames"] for s in f["sections"] if s["include"])
        listed = f.get("inventory") or sum(s["frames"] for s in f["sections"])
        print(f"  figma {f.get('node') or 'page'}: {inc} screens exported of {listed} found"
              + (f" · {f['error']}" if f.get("error") else ""), file=sys.stderr)
    if scope["pages_included"]:
        print(f"  extra pages: {', '.join(p['title'] for p in scope['pages_included'])}", file=sys.stderr)
    t = scope["timings_s"]
    print(f"  time: {t['total']}s total ({', '.join(f'{k} {v}s' for k, v in t.items() if k != 'total')})"
          f" · connector ${scope['connector_cost_usd']}", file=sys.stderr)
    print(f"  → {run_dir / 'scope.json'}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
