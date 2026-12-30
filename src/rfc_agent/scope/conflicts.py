"""Where the operator's instructions contradict the PRD — found up front, decided by the operator.

Instructions already win over the PRD (docs/SCOPE.md). What was missing is the operator seeing WHERE: a model reads
the PRD and the instructions once, right after the PRD is fetched, and lists the real contradictions ("the PRD
says mWeb only, your instruction says include the apps"). Additions are not conflicts. Each one is put to the
operator (instruction wins / PRD wins / own ruling) before Figma opens or repos are picked, and the decision is
written into the PRD copy every later stage reads. The check is a best guess by a model, so it never blocks: any
failure prints one line and the run goes on with "instructions win", as before.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .. import observe, stop_cause

CONFLICT_MODEL = "claude-sonnet-5-5"  # config SCOPE.CONFLICT_MODEL
TIMEOUT_S = 180
MAX_CONFLICTS = 6

PROMPT = """You compare a PRD with the operator's instructions for an RFC. The instructions win where they differ.

List ONLY real contradictions: places where following the instruction means NOT doing, or doing the opposite of,
something the PRD states (scope, platform, behaviour, a number, an owner, a rule). An instruction that only adds a
constraint, a preference, a focus or a hint ("reuse the existing CTAs array", "keep it small") is NOT a conflict.
One item per contradicting instruction: when one instruction contradicts several PRD lines, quote the main
line and name the others in "why". If nothing contradicts, return an empty list. At most {max} items, most
important first.

Reply with ONE JSON object and nothing else:
{{"conflicts": [{{"instruction": "<the exact words from the instructions>",
  "prd_quote": "<the exact PRD sentence it contradicts, under 200 characters>",
  "prd_section": "<the PRD heading it sits under, or empty>",
  "why": "<one short sentence: what differs>"}}]}}

=== INSTRUCTIONS ===
{instructions}

=== PRD ===
{prd}
"""


def _json_object(text: str, key: str = "conflicts") -> dict | None:
    """The last JSON object in a model reply (it may sit in a code fence or follow a sentence)."""
    for m in reversed(list(re.finditer(r"\{", text))):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[m.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and key in obj:
            return obj
    return None


def _clean(raw: list, instructions: str) -> list[dict]:
    out: list[dict] = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        ins, quote = str(c.get("instruction") or "").strip(), str(c.get("prd_quote") or "").strip()
        if not ins or not quote:
            continue
        out.append({"id": len(out) + 1, "instruction": ins[:400], "prd_quote": quote[:300],
                    "prd_section": str(c.get("prd_section") or "").strip()[:120],
                    "why": str(c.get("why") or "").strip()[:240],
                    "in_instructions": ins in instructions})
        if len(out) == MAX_CONFLICTS:
            break
    return out


def _binary(cfg) -> str:
    return str((cfg.get("AGENT.CLAUDE_BIN") if cfg else None) or "claude")


def real_claude_blocked(cfg) -> bool:
    """The test suite must never start the real claude."""
    b = Path(_binary(cfg))
    return bool(os.environ.get("RFC_AGENT_NO_REAL_CLAUDE")) and b.name == "claude" and not b.is_file()


def ask_model(prompt: str, model: str, cfg, log_dir: Path | None, *, label: str) -> tuple[str, float]:
    """One question to a model with no tools, on whichever engine the run uses. -> (reply, cost in USD)."""
    from . import context

    if context._on_axon(cfg):
        _, result = context._axon_agent(prompt, model, cfg, log_dir, label=label, use_context=False,
                                        timeout_s=TIMEOUT_S)
    else:
        p = subprocess.run([_binary(cfg), "-p", "--model", model, "--tools", "", "--setting-sources", "",
                            "--output-format", "json"], input=prompt, capture_output=True, text=True,
                           timeout=TIMEOUT_S, cwd=tempfile.gettempdir())
        try:
            result = json.loads(p.stdout)
        except ValueError:
            raise ValueError(stop_cause.describe_missing_result(p.returncode, p.stderr)) from None
    if result.get("is_error"):
        raise ValueError(str(result.get("result") or "the model reported an error")[:200])
    return str(result.get("result") or ""), round(float(result.get("total_cost_usd") or 0), 4)


def detect(prd_text: str, instructions: str, cfg, log_dir: Path | None = None) -> dict:
    """→ {ok, conflicts: [{id, instruction, prd_quote, prd_section, why, in_instructions}], cost_usd, seconds,
    error}."""
    out = {"ok": False, "conflicts": [], "cost_usd": 0.0, "seconds": 0.0, "error": None}
    model = str((cfg.get("SCOPE.CONFLICT_MODEL") if cfg else None) or CONFLICT_MODEL)
    if real_claude_blocked(cfg):
        out["error"] = "test guard: not starting the real claude"
        return out
    body = re.sub(r"\A---\n.*?\n---\n", "", prd_text, count=1, flags=re.DOTALL)
    prompt = PROMPT.format(max=MAX_CONFLICTS, instructions=instructions.strip(), prd=body)
    t0 = time.monotonic()
    try:
        text, out["cost_usd"] = ask_model(prompt, model, cfg, log_dir, label="conflicts")
        obj = _json_object(text)
        if obj is None:
            raise ValueError("no conflicts JSON in the reply")
        out["conflicts"] = _clean(obj["conflicts"], instructions)
        out["ok"] = True
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        out["error"] = (str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}")[:200]
    out["seconds"] = round(time.monotonic() - t0, 1)
    observe.llm_call("conflict-check", model=model, prompt=prompt, output={"conflicts": out["conflicts"]},
                     cost_usd=out["cost_usd"], seconds=out["seconds"], error=out["error"] or "")
    return out


def apply(instructions: str, conflicts: list[dict], decisions: list[dict]) -> tuple[str, str]:
    """(effective instructions, the "Conflicts resolved" section for the PRD copy).

    `decisions`: [{id, choice: "instruction" | "prd" | "custom", text}]; a missing or unknown one means the
    instruction wins. When the PRD wins or the operator rules, the contradicting words are cut from the
    instructions (when they appear verbatim) so no later stage follows them."""
    by_id = {d.get("id"): d for d in decisions if isinstance(d, dict)}
    eff, lines = instructions, []
    for c in conflicts:
        d = by_id.get(c["id"]) or {}
        choice = d.get("choice") if d.get("choice") in ("prd", "custom") else "instruction"
        where = f" ({c['prd_section']})" if c.get("prd_section") else ""
        prd = f'PRD{where}: "{c["prd_quote"]}"'
        if choice == "instruction":
            lines.append(f'- {prd} — **overridden**: the operator chose the instruction: "{c["instruction"]}".')
            continue
        if c.get("in_instructions"):
            eff = " ".join(eff.replace(c["instruction"], " ").split())
        if choice == "prd":
            lines.append(f'- {prd} — **stands**: the operator chose the PRD; the instruction "{c["instruction"]}" '
                         "is not to be followed.")
        else:
            text = str(d.get("text") or "").strip()
            lines.append(f'- {prd} — **ruled by the operator**: "{text or c["instruction"]}".')
    section = ("## Conflicts resolved by the operator\n\nThe operator was shown each place where the instructions "
               "contradicted the PRD and decided:\n\n" + "\n".join(lines) + "\n") if lines else ""
    return eff, section
