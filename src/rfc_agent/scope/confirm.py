"""The one interactive checkpoint of the run: repos, extra pages, Jira, Figma sections, branches — and,
when no design came through, whether to go on without one.

Everything is numbered; the operator toggles numbers, adds repos, overrides branches, then presses Enter.
After this nothing in the run asks a human anything.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field

from .repos import is_valid_repo_name


@dataclass
class Item:
    kind: str          # repo | page | jira | figma
    key: str           # repo name | page id | jira key | "<export idx>:<section name>"
    label: str
    note: str = ""
    include: bool = True
    extra: dict = field(default_factory=dict)


_HEADINGS = {"repo": "Repos", "page": "Child / linked Confluence pages (fetched only if ticked)",
             "jira": "Jira referenced in the PRD (fetched only if ticked)", "figma": "Figma sections"}

HELP = ("  numbers toggle (e.g. `3 7 9`) · `b 2=feature/x` sets repo 2's branch\n"
        "  optional: `+web_app_vite,orders_service` adds repos the suggestions missed (traced like the ticked ones)\n"
        "  Enter continues with the ticked items · `q` aborts")


def render(items: list[Item]) -> str:
    out, last = [], None
    for i, it in enumerate(items, 1):
        if it.kind != last:
            out.append(f"\n  {_HEADINGS[it.kind]}")
            last = it.kind
        box = "[x]" if it.include else "[ ]"
        note = f"  — {it.note}" if it.note else ""
        out.append(f"   {box} {i:>2}. {it.label}{note}")
    return "\n".join(out)


def apply(items: list[Item], answer: str, add_repo) -> str | None:
    """Apply one line of operator input. Returns an error message, or None."""
    a = answer.strip()
    if a.startswith("+"):
        names = [n.strip() for n in a[1:].split(",") if n.strip()]
        bad = [n for n in names if not is_valid_repo_name(n)]
        if bad:
            return f"not a repo name: {', '.join(bad)} (letters, digits, . _ - only)"
        for name in names:
            if not any(it.kind == "repo" and it.key == name for it in items):
                pos = max((i for i, it in enumerate(items) if it.kind == "repo"), default=-1) + 1
                items.insert(pos, add_repo(name))
        return None
    if a.startswith("b "):
        try:
            num, branch = a[2:].split("=", 1)
            it = items[int(num.strip()) - 1]
        except (ValueError, IndexError):
            return "branch override is `b <number>=<branch>`"
        if it.kind != "repo":
            return f"{num.strip()} is not a repo"
        it.extra["branch"] = branch.strip()
        it.extra["branch_from"] = "operator override"
        it.note = f"{branch.strip()} (your override)"
        return None
    for tok in a.replace(",", " ").split():
        if not tok.isdigit() or not 1 <= int(tok) <= len(items):
            return f"not a valid number: {tok}"
        it = items[int(tok) - 1]
        it.include = not it.include
    return None


def no_design_stop(reason: str) -> SystemExit:
    return SystemExit(f"scope: STOP: no design available ({reason}) — rerun with --figma <link> (or add the link "
                      "to the PRD), or rerun with --no-figma to go on without one")


DESIGN_PROPOSAL = "confirm/design.proposal.json"
DESIGN_ANSWERS = "confirm/design.answers.json"


FIGMA_LINKS_PROPOSAL = "confirm/figma-links.proposal.json"
FIGMA_LINKS_ANSWERS = "confirm/figma-links.answers.json"


def ask_figma_links(links: list[dict], run_dir=None, use_file: bool = False, timeout_s: int = 3600) -> list[int]:
    """The PRD links the SAME Figma file more than once (say, the whole page and one wireframe of it). Each link is
    opened in Figma and needs its own plugin run, so ask which to use before any of them opens. `links` are dicts
    with url, what (where it points) and label (the PRD's own words, may be empty). Returns the 0-based indexes to
    use, in order; an empty or unreadable answer means all of them.

    Terminal: type the numbers, Enter = all. File mode: confirm/figma-links.proposal.json ->
    confirm/figma-links.answers.json {"use": [1, 2]} (1-based)."""
    n = len(links)

    def _indexes(raw) -> list[int]:
        got = sorted({int(x) - 1 for x in raw if str(x).strip().isdigit() and 1 <= int(x) <= n})
        return got or list(range(n))

    if use_file:
        import json
        import time
        from pathlib import Path

        run_dir = Path(run_dir)
        prop, ans = run_dir / FIGMA_LINKS_PROPOSAL, run_dir / FIGMA_LINKS_ANSWERS
        prop.parent.mkdir(parents=True, exist_ok=True)
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")
        tmp.write_text(json.dumps({"same_file": True, "links": [{"n": i + 1, **lk} for i, lk in enumerate(links)]},
                                  indent=2), encoding="utf-8")
        tmp.replace(prop)
        print(f"  [scope] WAITING FOR FIGMA LINKS: proposal at {prop} — answers expected at {ans}", file=sys.stderr,
              flush=True)
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                raise SystemExit(f"scope: no answer arrived in {ans} within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        return _indexes(json.loads(ans.read_text(encoding="utf-8")).get("use") or [])
    if not sys.stdin.isatty():
        return list(range(n))
    print(f"\n  The PRD links the same Figma file {n} times. Each link opens Figma again and needs its own "
          "plugin run:", file=sys.stderr)
    for i, lk in enumerate(links, 1):
        print(f"    {i}  {lk['what']}" + (f" — \"{lk['label']}\"" if lk.get("label") else ""), file=sys.stderr)
    try:
        pick = input("  Use which? numbers separated by commas, Enter = all > ").strip()
    except EOFError:
        pick = ""
    return _indexes(re.split(r"[,\s]+", pick) if pick else [])


CONFLICTS_PROPOSAL = "confirm/conflicts.proposal.json"
CONFLICTS_ANSWERS = "confirm/conflicts.answers.json"
_CHOICES = ("instruction", "prd", "custom")


def ask_conflicts(conflicts: list[dict], run_dir=None, use_file: bool = False, timeout_s: int = 3600) -> list[dict]:
    """Where the operator's instructions contradict the PRD: one decision per conflict, asked before anything else
    in Scope uses the PRD. -> [{id, choice: "instruction" | "prd" | "custom", text}]; a missing, unknown or
    unreadable decision means the instruction wins (what Scope always did).

    Terminal: 1 / Enter = instruction, 2 = PRD, or type your own ruling. File mode: confirm/conflicts.proposal.json
    -> confirm/conflicts.answers.json {"decisions": [{"id": 1, "choice": "prd", "text": ""}]}."""
    def _clean(raw) -> list[dict]:
        out = []
        for d in raw if isinstance(raw, list) else []:
            if isinstance(d, dict) and d.get("id") in {c["id"] for c in conflicts}:
                out.append({"id": d["id"], "choice": d["choice"] if d.get("choice") in _CHOICES else "instruction",
                            "text": str(d.get("text") or "").strip()[:500]})
        return out

    if use_file:
        import json
        import time
        from pathlib import Path

        run_dir = Path(run_dir)
        prop, ans = run_dir / CONFLICTS_PROPOSAL, run_dir / CONFLICTS_ANSWERS
        prop.parent.mkdir(parents=True, exist_ok=True)
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")
        tmp.write_text(json.dumps({"conflicts": conflicts, "options": list(_CHOICES)}, indent=2), encoding="utf-8")
        tmp.replace(prop)
        print(f"  [scope] WAITING FOR CONFLICTS: proposal at {prop} — answers expected at {ans}", file=sys.stderr,
              flush=True)
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                raise SystemExit(f"scope: no answer arrived in {ans} within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        return _clean(json.loads(ans.read_text(encoding="utf-8")).get("decisions"))
    if not sys.stdin.isatty():
        return []
    print(f"\n  Your instructions seem to contradict the PRD in {len(conflicts)} place(s). Instructions win unless "
          "you say otherwise.", file=sys.stderr)
    out = []
    for c in conflicts:
        where = f" ({c['prd_section']})" if c.get("prd_section") else ""
        print(f"\n  {c['id']}. PRD{where}: \"{c['prd_quote']}\"\n     You wrote: \"{c['instruction']}\"\n"
              f"     {c['why']}", file=sys.stderr)
        try:
            pick = input("  [Enter] use my instruction · [2] the PRD stands · or type your own ruling > ").strip()
        except EOFError:
            pick = ""
        if pick == "2":
            out.append({"id": c["id"], "choice": "prd", "text": ""})
        elif pick and pick != "1":
            out.append({"id": c["id"], "choice": "custom", "text": pick[:500]})
        else:
            out.append({"id": c["id"], "choice": "instruction", "text": ""})
    return out


PRD_CONFLICTS_PROPOSAL = "confirm/prd-conflicts.proposal.json"
PRD_CONFLICTS_ANSWERS = "confirm/prd-conflicts.answers.json"
_PRD_CHOICES = ("code", "a", "b", "custom")


def ask_prd_conflicts(issues: list[dict], run_dir=None, use_file: bool = False, timeout_s: int = 3600) -> list[dict]:
    """Where the PRD contradicts itself: one decision per pair of quotes, asked before anything uses the PRD.
    -> [{id, choice: "code" | "a" | "b" | "custom", text}]; a missing, unknown or unreadable decision means the
    code decides (Investigate checks it and the RFC reports what it found).

    Terminal: Enter = the code decides, 1 / 2 = that quote holds, or type your own ruling. File mode:
    confirm/prd-conflicts.proposal.json -> confirm/prd-conflicts.answers.json
    {"decisions": [{"id": 1, "choice": "a", "text": ""}]}."""
    def _clean(raw) -> list[dict]:
        out = []
        for d in raw if isinstance(raw, list) else []:
            if isinstance(d, dict) and d.get("id") in {c["id"] for c in issues}:
                out.append({"id": d["id"], "choice": d["choice"] if d.get("choice") in _PRD_CHOICES else "code",
                            "text": str(d.get("text") or "").strip()[:500]})
        return out

    if use_file:
        import json
        import time
        from pathlib import Path

        run_dir = Path(run_dir)
        prop, ans = run_dir / PRD_CONFLICTS_PROPOSAL, run_dir / PRD_CONFLICTS_ANSWERS
        prop.parent.mkdir(parents=True, exist_ok=True)
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")
        tmp.write_text(json.dumps({"issues": issues, "options": list(_PRD_CHOICES)}, indent=2), encoding="utf-8")
        tmp.replace(prop)
        print(f"  [scope] WAITING FOR PRD CONFLICTS: proposal at {prop} — answers expected at {ans}", file=sys.stderr,
              flush=True)
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                raise SystemExit(f"scope: no answer arrived in {ans} within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        return _clean(json.loads(ans.read_text(encoding="utf-8")).get("decisions"))
    if not sys.stdin.isatty():
        return []
    print(f"\n  The PRD seems to contradict itself in {len(issues)} place(s). Which line holds?", file=sys.stderr)
    out = []
    for c in issues:
        sa, sb = (f" ({c[k]})" if c.get(k) else "" for k in ("section_a", "section_b"))
        print(f"\n  {c['id']}. [1]{sa} \"{c['quote_a']}\"\n     [2]{sb} \"{c['quote_b']}\"\n     {c['why']}",
              file=sys.stderr)
        try:
            pick = input("  [Enter] let the code decide · [1] / [2] that line holds · or your own ruling > ").strip()
        except EOFError:
            pick = ""
        choice = {"": "code", "1": "a", "2": "b"}.get(pick, "custom")
        out.append({"id": c["id"], "choice": choice, "text": pick[:500] if choice == "custom" else ""})
    return out


def _valid_figma_url(url: str) -> bool:
    from . import figma

    return bool(figma.links_in(url or ""))


def ask_design(reason: str, run_dir=None, use_file: bool = False, timeout_s: int = 3600) -> str | None:
    """No Figma link came with the run (no --figma, none in the instructions, none in the PRD): ask before Scope
    goes looking. Returns the link to use, or None to go on without a design; stops the run on Stop.

    Terminal: three choices. File mode (what /rfc-agent:rfc and Axon's /rfc use): confirm/design.proposal.json
    -> confirm/design.answers.json {"choice": "proceed" | "stop" | "add", "figma_url": "<link>"}."""
    if use_file:
        import json
        import time
        from pathlib import Path

        run_dir = Path(run_dir)
        prop, ans = run_dir / DESIGN_PROPOSAL, run_dir / DESIGN_ANSWERS
        prop.parent.mkdir(parents=True, exist_ok=True)
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")
        tmp.write_text(json.dumps({"no_design": reason, "options": ["proceed", "stop", "add"]}, indent=2),
                       encoding="utf-8")
        tmp.replace(prop)
        print(f"  [scope] WAITING FOR DESIGN: proposal at {prop} — answers expected at {ans}", file=sys.stderr,
              flush=True)
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                raise SystemExit(f"scope: no answer arrived in {ans} within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        data = json.loads(ans.read_text(encoding="utf-8"))
        choice = data.get("choice")
        if choice == "add":
            url = str(data.get("figma_url") or "").strip()
            if not _valid_figma_url(url):
                raise SystemExit(f"scope: STOP: '{url[:80]}' is not a Figma design link "
                                 "(https://www.figma.com/design/<file key>/…) — rerun with the right link")
            return url
        if choice == "proceed":
            return None
        raise no_design_stop(reason)
    if not sys.stdin.isatty():
        raise no_design_stop(reason)
    print(f"\n  No design available ({reason}).\n"
          "    1  Proceed without a design\n    2  Stop\n    3  Add your design: paste a Figma link now",
          file=sys.stderr)
    while True:
        try:
            pick = input("  > ").strip()
        except EOFError:
            pick = "2"
        if pick == "1":
            return None
        if pick == "2":
            raise no_design_stop(reason)
        if pick == "3":
            try:
                url = input("  Figma link: ").strip()
            except EOFError:
                url = ""
            if _valid_figma_url(url):
                return url
            print("  ! not a Figma design link (https://www.figma.com/design/<file key>/…)", file=sys.stderr)


def ask(items: list[Item], add_repo, header: str, no_design: str | None = None) -> list[Item]:
    """`no_design`: why no Figma screens are available (None when there are some, or Figma was skipped on
    purpose) — the operator is asked whether to go on without a design before the run continues."""
    if not sys.stdin.isatty():
        raise SystemExit("scope: the confirm step needs a terminal — rerun interactively, or pass --yes "
                         "to accept the proposal as shown")
    while True:
        print(f"\n{header}{render(items)}\n\n{HELP}", file=sys.stderr)
        try:
            answer = input("  > ")
        except EOFError:
            answer = ""
        if answer.strip().lower() == "q":
            raise SystemExit("scope: aborted by operator")
        if not answer.strip():
            if not any(it.kind == "repo" and it.include for it in items):
                print("  ! at least one repo is needed", file=sys.stderr)
                continue
            if no_design:
                try:
                    go = input(f"  No design available ({no_design}). Continue without a design? [y/N] ")
                except EOFError:
                    go = ""
                if go.strip().lower() not in ("y", "yes"):
                    raise no_design_stop(no_design)
            return items
        err = apply(items, answer, add_repo)
        if err:
            print(f"  ! {err}", file=sys.stderr)


# ---- file-based confirm (the /rfc-agent:scope command shows it as selection questions) ---------------

PROPOSAL = "confirm/proposal.json"
ANSWERS = "confirm/answers.json"


def via_file(items: list[Item], add_repo, header: str, run_dir, timeout_s: int = 3600,
             no_design: str | None = None) -> list[Item]:
    """Write the proposal, wait for the answers file, apply it.

    proposal.json: {"header", "items": [{"n", "kind", "key", "label", "note", "include"}],
                    "no_design": "why"}                   only when no design is available
    answers.json:  {"selected": [n, ...],                 every item number to KEEP (repos/pages/jira/figma)
                    "add_repos": ["name", ...],           optional — repos to add (kept unless Bitbucket lacks them)
                    "branches": {"repo": "branch"},       optional — branch overrides
                    "proceed_without_design": true}       required to go on when the proposal has `no_design`
    The orchestrating Claude session renders the proposal as AskUserQuestion multi-selects and writes the
    answers; a human can also edit the file by hand."""
    import json
    import time
    from pathlib import Path

    run_dir = Path(run_dir)
    prop, ans = run_dir / PROPOSAL, run_dir / ANSWERS
    prop.parent.mkdir(parents=True, exist_ok=True)
    ans.unlink(missing_ok=True)
    tmp = prop.with_suffix(".tmp")  # atomic: a reader never sees a half-written proposal
    proposal = {"header": header, "items": [
        {"n": i, "kind": it.kind, "key": it.key, "label": it.label, "note": it.note, "include": it.include,
         **({"branch": it.extra["branch"]} if it.kind == "repo" and it.extra.get("branch") else {})}
        for i, it in enumerate(items, 1)]}
    if no_design:
        proposal["no_design"] = no_design
    tmp.write_text(json.dumps(proposal, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(prop)
    print(f"  [scope] WAITING FOR SELECTION: proposal at {prop} — answers expected at {ans}", file=sys.stderr,
          flush=True)
    t0 = time.monotonic()
    while not ans.exists():
        if time.monotonic() - t0 > timeout_s:
            raise SystemExit(f"scope: no selection arrived in {ans} within {timeout_s // 60} min")
        time.sleep(1)
    time.sleep(0.3)  # let the writer finish
    data = json.loads(ans.read_text(encoding="utf-8"))
    if no_design and data.get("proceed_without_design") is not True:
        raise no_design_stop(no_design)
    keep = {int(n) for n in data.get("selected") or []}
    for i, it in enumerate(items, 1):
        it.include = i in keep
    for name in data.get("add_repos") or []:
        apply(items, f"+{name}", add_repo)
    for repo, branch in (data.get("branches") or {}).items():
        for i, it in enumerate(items, 1):
            if it.kind == "repo" and it.key == repo:
                apply(items, f"b {i}={branch}", add_repo)
    if not any(it.kind == "repo" and it.include for it in items):
        raise SystemExit("scope: the selection kept no repos — at least one is needed")
    return items
