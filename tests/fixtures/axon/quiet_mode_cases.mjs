// Quiet mode against a fake Pi library: every built-in is re-registered with its original execute and a one-line render.
import { pathToFileURL } from "node:url";
const q = await import(pathToFileURL(process.argv[2]).href);
const failures = [];
const check = (name, ok, extra) => { if (!ok) failures.push({ name, extra }); };

const registered = {};
const pi = { registerTool: (t) => { registered[t.name] = t; } };
const mk = (name) => (cwd) => ({ name, label: name, description: "orig " + cwd, parameters: {}, execute: async () => "ORIG-" + name });
const lib = Object.fromEntries(["Read", "Bash", "Edit", "Write", "Find", "Grep", "Ls"].map((n) => [`create${n}ToolDefinition`, mk(n.toLowerCase())]));
// codemode's own extension registers one tool through pi; quiet mode runs it against a proxy that adds the renderers.
const handlersSeen = [];
lib.createCodemodeExtension = () => (p) => { p.registerTool({ name: "codemode", execute: async () => "ORIG-codemode", defaultActive: false }); handlersSeen.push(typeof p.on); };
pi.on = () => {};
const done = q.makeQuiet(pi, lib, "/w");

check("six built-ins and codemode re-registered; bash left to Axon's terminal-permissions", done.length === 7 && Object.keys(registered).length === 7 && !registered.bash, done);
check("codemode keeps its own execute and defaultActive", (await registered.codemode.execute()) === "ORIG-codemode" && registered.codemode.defaultActive === false);
check("codemode row is one short line, nothing under it",
  registered.codemode.renderCall({ code: "x".repeat(900) }, { fg: (c, s) => s }).render(80).join("") === "codemode script" &&
  registered.codemode.renderResult({ content: [{ type: "text", text: "Script completed\n==> text 1/3 <==\nbig" }] }, { expanded: false }, { fg: (c, s) => s }, {}).render(80).length === 0);
check("codemode failure keeps its first line",
  registered.codemode.renderResult({ content: [{ type: "text", text: "Script failed after 1s\nScript error: boom" }] }, { expanded: false }, { fg: (c, s) => s }, {}).render(80)[0].includes("Script failed after 1s"));
check("original execute and metadata kept", (await registered.grep.execute()) === "ORIG-grep" && registered.read.description === "orig /w");

const theme = { fg: (c, s) => `<${c}>${s}</${c}>` };
const long = "x".repeat(500);
const call = registered.grep.renderCall({ pattern: `a\n  b ${long}` }, theme).render(40);
check("call is one cut line", call.length === 1 && call[0].includes("grep a b") && call[0].includes("…"), call);

const res = { content: [{ type: "text", text: "line1\nline2" }] };
check("collapsed result renders nothing", registered.grep.renderResult(res, { expanded: false }, theme, {}).render(80).length === 0);
const full = registered.grep.renderResult(res, { expanded: true }, theme, {}).render(80);
check("expanded result shows the output", full.length === 2 && full[0].includes("line1"), full);
const err = registered.read.renderResult({ content: [{ type: "text", text: "ENOENT: nope\nstack" }] }, { expanded: false }, theme, { isError: true }).render(80);
check("collapsed error keeps its first line", err.length === 1 && err[0].includes("ENOENT: nope") && !err[0].includes("stack"), err);

check("summaries", q.callSummary("grep", { pattern: "a b", path: "src" }) === "grep a b in src" && q.callSummary("ls", {}) === "ls ." && q.callSummary("read", { path: "/p" }) === "read /p");
check("plain() cuts to width", q.plain("abcdefghij").render(5)[0] === "abcd…");

// the widget's per-agent rows come from logs/status.json
if (process.argv[3]) {
  const m = await import(pathToFileURL(process.argv[3]).href);
  const row = m.agentRow({ id: "lead", state: "running", tool_calls: 18, last: "Grep 'mismatch'\n in src" });
  check("agent row", row === "▶ lead · 18 calls · Grep 'mismatch' in src", row);
  check("agent row, finished + cut", m.agentRow({ id: "t1", state: "done", tool_calls: 3, last: "y".repeat(300) }, 40).length === 40 && m.agentRow({ id: "t1", state: "done" }) === "✓ t1 · done");
  check("readStatus tolerates missing and half-written files", m.readStatus("/nope/status.json") === null);
}

console.log(JSON.stringify({ ok: failures.length === 0, failures }));
