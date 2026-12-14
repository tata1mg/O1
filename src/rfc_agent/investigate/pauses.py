"""Investigate's two pauses, on Scope's confirm mechanism (terminal list, or files for /rfc-agent:investigate).

File mode: writes confirm/investigate-pause<N>.proposal.json and waits for confirm/investigate-pause<N>.answers.json:
  {"selected": [n, ...], "feedback": "free text", "answers": {"Q1": "text"}, "notes": {"<item key>": "text"}}
Scope's repos are final: no pause adds a repo.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from .. import observe
from ..scope import confirm

HEADINGS = {
    "retry": "Repos in scope WITHOUT a snapshot (cannot be traced) — tick to retry the snapshot",
    "question": "Open questions (tick to answer)",
}


def ask_approach(
    run_dir: Path,
    header: str,
    options: list[dict],
    recommended: str,
    *,
    file_mode: bool,
    accept_defaults: bool,
    timeout_s: int = 3600,
    prd: str | None = None,
    agent_recommended: str | None = None,
    must_choose: bool = False,
) -> dict:
    """The approach pause: the human approves one candidate approach.

    recommended: the default when nobody picks — the PRD's approach when there is one that passed the checks,
    else the agent's recommendation. must_choose: the PRD's approach failed the checks, so nothing is preselected
    and the human is asked (an unattended run takes the default). options: [{"id", "label", "note", "tags",
    "card"}]. File mode writes confirm/investigate-approach.proposal.json and waits for
    confirm/investigate-approach.answers.json: {"selected": [n], "feedback": "free text"} (or {"approach": "A2"}).
    No answer before the timeout takes the default when it is the PRD's approach, else stops the run.
    Returns {"approach", "feedback", "chosen_by": "human" | "default"}; recorded as `operator:approach`."""
    ans = _ask_approach(run_dir, header, options, recommended, file_mode=file_mode, accept_defaults=accept_defaults,
                        timeout_s=timeout_s, prd=prd, agent_recommended=agent_recommended or recommended,
                        must_choose=must_choose)  # fmt: skip
    observe.operator("approach", {"recommended": agent_recommended or recommended, "prd": prd, **ans})
    return ans


def _ask_approach(run_dir, header, options, recommended, *, file_mode, accept_defaults, timeout_s, prd=None,
                  agent_recommended=None, must_choose=False) -> dict:  # fmt: skip
    ids = [o["id"] for o in options]
    default = recommended if recommended in ids else (ids[0] if ids else "")
    lines = [
        f"   {'→' if o['id'] == default and not must_choose else ' '} {i:>2}. {o['id']} {o['label']}"
        + (" " + " ".join(f"[{x}]" for x in o.get("tags") or []) if o.get("tags") else "")
        + (f"  — {o['note']}" if o.get("note") else "")
        for i, o in enumerate(options, 1)
    ]
    listing = "\n".join(lines)
    if accept_defaults or not options:
        print(f"\n{header}\n{listing}\n  → {default} (default)\n", file=sys.stderr)
        return {"approach": default, "feedback": "", "chosen_by": "default"}
    if file_mode or not sys.stdin.isatty():
        base = run_dir / "confirm"
        base.mkdir(parents=True, exist_ok=True)
        prop, ans = base / "investigate-approach.proposal.json", base / "investigate-approach.answers.json"
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "header": header,
                    "recommended": agent_recommended or default,
                    "prd": prd,
                    "default": default,
                    "must_choose": must_choose,
                    "items": [
                        {"n": i, "kind": "approach", "key": o["id"], "label": o["label"], "note": o.get("note", ""),
                         "tags": o.get("tags") or [], "include": o["id"] == default and not must_choose,
                         "card": o.get("card", {})}  # fmt: skip
                        for i, o in enumerate(options, 1)
                    ],
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(prop)
        print(
            f"  [investigate] WAITING FOR APPROACH: proposal at {prop} — answers expected at {ans}",
            file=sys.stderr,
            flush=True,
        )
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                if prd and default == prd and not must_choose:  # nobody picked: go ahead with the PRD's approach
                    print(f"  [investigate] no answer within {timeout_s // 60} min — going ahead with the PRD's "
                          f"approach {prd}", file=sys.stderr, flush=True)  # fmt: skip
                    return {"approach": default, "feedback": "", "chosen_by": "default"}
                raise SystemExit(f"investigate: no answer for the approach pause within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        data = json.loads(ans.read_text(encoding="utf-8"))
        pick = data.get("approach") if data.get("approach") in ids else None
        sel = [int(x) for x in data.get("selected") or [] if str(x).isdigit() and 1 <= int(x) <= len(ids)]
        if not pick and sel:
            pick = ids[sel[0] - 1]
        return {
            "approach": pick or default,
            "feedback": str(data.get("feedback") or "").strip(),
            "chosen_by": "human" if pick else "default",
        }
    # terminal
    pick, feedback = (None if must_choose else default), ""
    while True:
        print(f"\n{header}\n{listing}\n\n  chosen: {pick or '— pick one'}\n  a number picks · "
              "f <text> = notes for the RFC · Enter accepts · q aborts", file=sys.stderr)  # fmt: skip
        a = input("  > ").strip()
        if a.lower() == "q":
            raise SystemExit("investigate: aborted by operator")
        if not a and pick:
            break
        if not a:
            print("  ! the PRD's approach failed the checks: pick an approach", file=sys.stderr)
            continue
        if a.startswith("f "):
            feedback = a[2:].strip()
        elif a.isdigit() and 1 <= int(a) <= len(ids):
            pick = ids[int(a) - 1]
        else:
            print("  ! pick a number from the list", file=sys.stderr)
    return {"approach": pick, "feedback": feedback, "chosen_by": "human"}


def _render(items: list[confirm.Item]) -> str:
    out, last = [], None
    for i, it in enumerate(items, 1):
        if it.kind != last:
            out.append(f"\n  {HEADINGS.get(it.kind, it.kind)}")
            last = it.kind
        out.append(f"   [{'x' if it.include else ' '}] {i:>2}. {it.label}" + (f"  — {it.note}" if it.note else ""))
    return "\n".join(out)


def ask(n: int, run_dir: Path, header: str, items: list[confirm.Item], **kw) -> dict:
    """Returns {"items": [...], "feedback": str, "answers": {qid: text}, "notes": {item key: text}}. The answer is
    recorded on the trace as `operator:pause<n>`."""
    ans = _ask(n, run_dir, header, items, **kw)
    observe.operator(
        f"pause{n}",
        {
            "header": header.strip().splitlines()[0] if header.strip() else "",
            "accepted_defaults": bool(kw.get("accept_defaults")),
            "selected": [f"{it.kind}:{it.key}" for it in ans["items"] if it.include],
            "not_selected": [f"{it.kind}:{it.key}" for it in ans["items"] if not it.include],
            "feedback": ans.get("feedback", ""),
            "answers": ans.get("answers", {}),
            "notes": ans.get("notes", {}),
        },
    )
    return ans


def _ask(
    n: int,
    run_dir: Path,
    header: str,
    items: list[confirm.Item],
    *,
    file_mode: bool,
    accept_defaults: bool,
    questions: dict[str, dict] | None = None,
    timeout_s: int = 3600,
) -> dict:
    """Returns {"items": [...], "feedback": str, "answers": {qid: text}, "notes": {item key: text}}."""
    questions = questions or {}
    if accept_defaults:
        print(f"\n{header}{_render(items)}\n", file=sys.stderr)
        return {"items": items, "feedback": "", "answers": {}, "notes": {}}
    if file_mode or not sys.stdin.isatty():
        base = run_dir / "confirm"
        base.mkdir(parents=True, exist_ok=True)
        prop, ans = base / f"investigate-pause{n}.proposal.json", base / f"investigate-pause{n}.answers.json"
        ans.unlink(missing_ok=True)
        tmp = prop.with_suffix(".tmp")  # atomic for the reader
        tmp.write_text(
            json.dumps(
                {
                    "header": header,
                    "items": [
                        {
                            "n": i,
                            "kind": it.kind,
                            "key": it.key,
                            "label": it.label,
                            "note": it.note,
                            "include": it.include,
                            **({"question": questions[it.key]} if it.kind == "question" else {}),
                        }
                        for i, it in enumerate(items, 1)
                    ],
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(prop)
        print(
            f"  [investigate] WAITING FOR PAUSE {n}: proposal at {prop} — answers expected at {ans}",
            file=sys.stderr,
            flush=True,
        )
        t0 = time.monotonic()
        while not ans.exists():
            if time.monotonic() - t0 > timeout_s:
                raise SystemExit(f"investigate: no answers for pause {n} within {timeout_s // 60} min")
            time.sleep(1)
        time.sleep(0.3)
        data = json.loads(ans.read_text(encoding="utf-8"))
        keep = {int(x) for x in data.get("selected") or []}
        for i, it in enumerate(items, 1):
            it.include = i in keep
        return {
            "items": items,
            "feedback": str(data.get("feedback") or ""),
            "answers": {k: str(v) for k, v in (data.get("answers") or {}).items() if str(v).strip()},
            "notes": {k: str(v) for k, v in (data.get("notes") or {}).items() if str(v).strip()},
        }
    # terminal
    feedback = ""
    notes: dict[str, str] = {}
    while True:
        print(
            f"\n{header}{_render(items)}\n\n  numbers toggle · f <text> = feedback · "
            "n <number> <text> = note on an item · Enter accepts · q aborts",
            file=sys.stderr,
        )
        a = input("  > ").strip()
        if a.lower() == "q":
            raise SystemExit("investigate: aborted by operator")
        if not a:
            break
        if a.startswith("f "):
            feedback = a[2:].strip()
            continue
        if a.startswith("n "):
            parts = a[2:].strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit() and 1 <= int(parts[0]) <= len(items):
                notes[items[int(parts[0]) - 1].key] = parts[1]
            else:
                print("  ! note is `n <number> <text>`", file=sys.stderr)
            continue
        err = (
            "repos are fixed at Scope — rerun /rfc-agent:scope to change them"
            if a.startswith("+")
            else confirm.apply(items, a, None)
        )
        if err:
            print(f"  ! {err}", file=sys.stderr)
    answers = {}
    for it in items:
        if it.kind == "question" and it.include:
            q = questions.get(it.key, {})
            hint = f" [Enter = suggested: {q.get('suggested_answer')}]" if q.get("suggested_answer") else ""
            text = input(f"  {it.key}: {q.get('question', it.label)}{hint}\n  answer> ").strip()
            answers[it.key] = text or str(q.get("suggested_answer") or "")
    return {"items": items, "feedback": feedback, "answers": {k: v for k, v in answers.items() if v}, "notes": notes}
