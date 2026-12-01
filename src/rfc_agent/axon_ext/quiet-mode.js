/**
 * Quiet mode for Axon (Pi): collapse every built-in tool row to one line so the rfc-agent widget and messages are
 * what you read. The model still gets every tool result unchanged; only the transcript rendering changes.
 *
 *   collapsed (default)   one line per tool call:  `$ git status`, `read src/x.py`, `grep foo` — no output
 *   expanded (ctrl+o)     the full tool output, as plain text
 *
 * Each built-in is re-registered under its own name with the ORIGINAL implementation (create*ToolDefinition) and
 * only renderCall/renderResult replaced, the pattern of Pi's own examples/extensions/built-in-tool-renderer.ts.
 * Set RFC_AGENT_QUIET=0 to turn it off. No dependencies at import time: Pi's package is loaded lazily by the
 * factory, so plain `node` can import this file (the tests do).
 */

/** A one-line-or-more component with no styling. Lines are cut to the width, so the TUI never gets an over-wide row. */
export function plain(text, color) {
  return {
    render(width) {
      const w = Math.max(1, width || 80);
      const lines = String(text ?? "").split("\n").map((l) => (l.length > w ? l.slice(0, Math.max(0, w - 1)) + "…" : l));
      return color ? lines.map((l) => (l ? color(l) : l)) : lines;
    },
    invalidate() {},
  };
}

const EMPTY = () => ({ render: () => [], invalidate() {} });

const oneLine = (s, n = 160) => {
  const t = String(s ?? "").replace(/\s+/g, " ").trim();
  return t.length > n ? t.slice(0, n - 1) + "…" : t;
};

/** What a collapsed call row says, per built-in tool. */
export function callSummary(name, args = {}) {
  switch (name) {
    case "bash":
      return `$ ${oneLine(args.command)}`;
    case "read":
    case "write":
    case "edit":
      return `${name} ${oneLine(args.path)}`;
    case "grep":
      return `grep ${oneLine(args.pattern)}${args.path ? ` in ${oneLine(args.path)}` : ""}`;
    case "find":
      return `find ${oneLine(args.pattern)}${args.path ? ` in ${oneLine(args.path)}` : ""}`;
    case "ls":
      return `ls ${oneLine(args.path || ".")}`;
    default:
      return name;
  }
}

function resultText(result) {
  return (result?.content || [])
    .filter((c) => c.type === "text")
    .map((c) => c.text)
    .join("\n")
    .trimEnd();
}

/** Register the quiet versions. `lib` holds Pi's create*ToolDefinition factories (injected so tests need no Pi). */
export function makeQuiet(pi, lib, cwd = process.cwd()) {
  const defs = {
    read: lib.createReadToolDefinition,
    bash: lib.createBashToolDefinition,
    edit: lib.createEditToolDefinition,
    write: lib.createWriteToolDefinition,
    find: lib.createFindToolDefinition,
    grep: lib.createGrepToolDefinition,
    ls: lib.createLsToolDefinition,
  };
  const done = [];
  for (const [name, create] of Object.entries(defs)) {
    if (typeof create !== "function") continue;
    pi.registerTool({
      ...create(cwd),
      renderCall(args, theme) {
        const fg = (c, s) => (theme?.fg ? theme.fg(c, s) : s);
        return plain(callSummary(name, args), (l) => fg("toolTitle", l));
      },
      renderResult(result, options, theme, context) {
        const fg = (c, s) => (theme?.fg ? theme.fg(c, s) : s);
        if (context?.isError || result?.isError) {
          // An error is the one thing worth surfacing while collapsed: first line only.
          const first = resultText(result).split("\n")[0];
          return first ? plain(`  ✗ ${first}`, (l) => fg("error", l)) : EMPTY();
        }
        if (!options?.expanded) return EMPTY();
        const text = resultText(result);
        return text ? plain(text, (l) => fg("toolOutput", l)) : EMPTY();
      },
    });
    done.push(name);
  }
  return done;
}

export default async function quiet(pi) {
  if (process.env.RFC_AGENT_QUIET === "0") return;
  let lib;
  try {
    lib = await import("@earendil-works/pi-coding-agent");
  } catch {
    return; // not running under Pi: nothing to quiet
  }
  makeQuiet(pi, lib);
}
