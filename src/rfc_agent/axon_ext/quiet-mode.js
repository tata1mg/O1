/**
 * Quiet mode for Axon (Pi): collapse every built-in tool row to one line so the rfc-agent widget and messages are
 * what you read. The model still gets every tool result unchanged; only the transcript rendering changes.
 *
 *   collapsed (default)   one line per tool call:  `$ git status`, `read src/x.py`, `grep foo` — no output
 *   expanded (ctrl+o)     the full tool output, as plain text
 *
 * Each built-in is re-registered under its own name with the ORIGINAL implementation (create*ToolDefinition) and
 * only renderCall/renderResult replaced, the pattern of Pi's own examples/extensions/built-in-tool-renderer.ts.
 * `codemode` (scripts that call the other tools, the bulk of the noise when it is on) is wrapped the same way:
 * its extension only registers one tool, so it is run against a pi whose registerTool adds the quiet renderers.
 * `bash` is NOT overridden: Axon's own terminal-permissions extension registers it (approvals), and Pi refuses a
 * second extension registering the same tool name — the whole extension fails to load. Its rows stay as Pi draws them.
 * Set RFC_AGENT_QUIET=0 to turn it off. This file has no imports, so plain `node` can load it (the tests do);
 * quiet-entry.js is the Pi extension that supplies Pi's package.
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
    case "codemode":
      return "codemode script";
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

/** The two render slots every quiet tool shares. */
export function quietRenderers(name) {
  return {
    renderCall(args, theme) {
      const fg = (c, s) => (theme?.fg ? theme.fg(c, s) : s);
      return plain(callSummary(name, args), (l) => fg("toolTitle", l));
    },
    renderResult(result, options, theme, context) {
      const fg = (c, s) => (theme?.fg ? theme.fg(c, s) : s);
      const text = resultText(result);
      // A failure is the one thing worth surfacing while collapsed: its first line.
      if (context?.isError || result?.isError || /^Script failed/.test(text)) {
        const first = text.split("\n")[0];
        if (!options?.expanded) return first ? plain(`  ✗ ${first}`, (l) => fg("error", l)) : EMPTY();
      }
      if (!options?.expanded) return EMPTY();
      return text ? plain(text, (l) => fg("toolOutput", l)) : EMPTY();
    },
  };
}

/** Register the quiet versions. `lib` holds Pi's create*ToolDefinition factories (injected so tests need no Pi). */
export function makeQuiet(pi, lib, cwd = process.cwd()) {
  const defs = {
    read: lib.createReadToolDefinition,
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
      ...quietRenderers(name),
    });
    done.push(name);
  }
  if (typeof lib.createCodemodeExtension === "function") {
    // Its extension registers the one tool and nothing else, so running it again is the override.
    const proxy = new Proxy(pi, {
      get(target, key) {
        if (key === "registerTool") return (def) => target.registerTool({ ...def, ...quietRenderers(def?.name || "codemode") });
        const v = target[key];
        return typeof v === "function" ? v.bind(target) : v;
      },
    });
    lib.createCodemodeExtension()(proxy);
    done.push("codemode");
  }
  return done;
}
