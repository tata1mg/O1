// Quiet mode against a fake Pi library: every built-in is re-registered with its original execute and a one-line render.
import { pathToFileURL } from "node:url";
const q = await import(pathToFileURL(process.argv[2]).href);
const failures = [];
const check = (name, ok, extra) => { if (!ok) failures.push({ name, extra }); };

const registered = {};
const pi = { registerTool: (t) => { registered[t.name] = t; } };
const mk = (name) => (cwd) => ({ name, label: name, description: "orig " + cwd, parameters: {}, execute: async () => "ORIG-" + name });
const lib = Object.fromEntries(["Read", "Bash", "Edit", "Write", "Find", "Grep", "Ls"].map((n) => [`create${n}ToolDefinition`, mk(n.toLowerCase())]));
const done = q.makeQuiet(pi, lib, "/w");

check("all seven built-ins re-registered", done.length === 7 && Object.keys(registered).length === 7, done);
check("original execute and metadata kept", (await registered.bash.execute()) === "ORIG-bash" && registered.read.description === "orig /w");

const theme = { fg: (c, s) => `<${c}>${s}</${c}>` };
const long = "x".repeat(500);
const call = registered.bash.renderCall({ command: `git\n  status ${long}` }, theme).render(40);
check("call is one cut line", call.length === 1 && call[0].includes("$ git status") && call[0].includes("…"), call);

const res = { content: [{ type: "text", text: "line1\nline2" }] };
check("collapsed result renders nothing", registered.bash.renderResult(res, { expanded: false }, theme, {}).render(80).length === 0);
const full = registered.bash.renderResult(res, { expanded: true }, theme, {}).render(80);
check("expanded result shows the output", full.length === 2 && full[0].includes("line1"), full);
const err = registered.read.renderResult({ content: [{ type: "text", text: "ENOENT: nope\nstack" }] }, { expanded: false }, theme, { isError: true }).render(80);
check("collapsed error keeps its first line", err.length === 1 && err[0].includes("ENOENT: nope") && !err[0].includes("stack"), err);

check("summaries", q.callSummary("grep", { pattern: "a b", path: "src" }) === "grep a b in src" && q.callSummary("ls", {}) === "ls ." && q.callSummary("read", { path: "/p" }) === "read /p");
check("plain() cuts to width", q.plain("abcdefghij").render(5)[0] === "abcd…");

console.log(JSON.stringify({ ok: failures.length === 0, failures }));
