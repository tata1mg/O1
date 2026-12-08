// Agent cards + fullscreen viewer (agent-cards.js) and their wiring in rfc-command.js, under plain node.
//   node agent_cards_cases.mjs <agent-cards.js> <rfc-command.js> <scratch dir>
// Prints one JSON line {ok, failures:[...]} — the python test asserts on it.
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [, , cardsJs, cmdJs, scratch] = process.argv;
const c = await import(pathToFileURL(cardsJs).href);
const cmd = await import(pathToFileURL(cmdJs).href);
const failures = [];
const check = (name, ok, got) => { if (!ok) failures.push({ name, got }); };

const run = path.join(scratch, "run");
const agents = path.join(run, "logs", "agents");
fs.mkdirSync(agents, { recursive: true });
const hms = (d) => d.toTimeString().slice(0, 8);
const t = (s) => hms(new Date(Date.now() - s * 1000));
const write = (name, lines) => fs.writeFileSync(path.join(agents, `${name}.log`), lines.join("\n") + "\n");

write("investigate.T1.run", [
  `${t(60)}  ▶ investigate · T1 started · model anthropic/claude-sonnet-5.5 · session abcdef12-0000`,
  `${t(58)}  #1 Grep 'x|y' in _snap/api`,
  `${t(57)}  💬 first line`,
  "   second line of the thought",
  `${t(55)}  #2 mcp__fleetlens__list_interfaces service_id=service:a`,
  `${t(50)}  #3 Write facts/T1.md`,
  `${t(49)}  #4 Edit facts/T1.md`,
  `${t(48)}  💬 all traced`,
  `${t(47)}  ■ done · 4 calls, 13.0s · open it: cd /r && claude --resume abcdef12-0000 --fork-session`,
]);
write("investigate.T2.run", [
  `${t(40)}  ▶ investigate · T2 started · model anthropic/claude-sonnet-5.5 · session 99999999`,
  `${t(38)}  #1 Read ${"deep/".repeat(40)}file.py`,
]);
write("investigate.lead.run", [
  `${t(90)}  ▶ investigate · lead started · model anthropic/claude-opus-5.5 · session 11111111`,
  `${t(80)}  ■ FAILED: timeout after 900s`,
]);
write("investigate.lead.fix", [`${t(30)}  ▶ investigate · lead started · model anthropic/claude-opus-5.5 · session 22222222`]);

// ---- parsing
const ev = c.parseCardLog(fs.readFileSync(path.join(agents, "investigate.T1.run.log"), "utf8"));
check("parse: kinds in order", ev.map((e) => e.kind).join(",") === "start,tool,text,tool,tool,tool,text,end", ev.map((e) => e.kind));
check("parse: start carries model and session", ev[0].model === "anthropic/claude-sonnet-5.5" && ev[0].session === "abcdef12-0000", ev[0]);
check("parse: tool line", ev[1].n === 1 && ev[1].tool === "Grep" && ev[1].target === "'x|y' in _snap/api", ev[1]);
check("parse: multi-line thought is one event", ev[2].text === "first line\nsecond line of the thought", ev[2]);
check("parse: end drops the claude --resume hint", ev[7].ok && ev[7].calls === 4 && ev[7].seconds === 13 && !/resume/.test(ev[7].text), ev[7]);
check("parseCardName", JSON.stringify(c.parseCardName("investigate.T1.run")) === JSON.stringify({ stage: "investigate", label: "T1", step: "run" }) &&
  c.parseCardName("review.flow.A.confirm").label === "flow.A");
check("roleOf", c.roleOf("T3") === "tracer" && c.roleOf("lead") === "lead" && c.roleOf("UI1") === "ui reader");
check("roleOf reviewers (anchored)", c.roleOf("R-F1") === "flow reviewer" && c.roleOf("flow.A") === "flow reviewer" &&
  c.roleOf("R-X") === "cross reviewer" && c.roleOf("cross") === "cross reviewer" &&
  c.roleOf("workflow", "draft") === "draft" && c.roleOf("x-cross", "draft") === "draft");
check("toolName shortens mcp tools", c.toolName("mcp__fleetlens__list_interfaces") === "fleetlens·list_interfaces" && c.toolName("Grep") === "Grep");

// ---- the card store
const store = c.createCardStore(run);
check("store: first refresh reports a change", store.refresh(true) === true);
check("store: second refresh reports none", store.refresh(true) === false);
const by = Object.fromEntries(store.cards.map((x) => [x.name, x]));
check("store: four cards", store.cards.length === 4, store.cards.map((x) => x.name));
check("states: done / running / failed / running", by["investigate.T1.run"].state === "done" && by["investigate.T2.run"].state === "running" &&
  by["investigate.lead.run"].state === "failed" && by["investigate.lead.fix"].state === "running", Object.values(by).map((x) => x.state));
check("T1 facts: calls, wrote, tools, seconds", by["investigate.T1.run"].calls === 4 && by["investigate.T1.run"].wrote.join() === "facts/T1.md" &&
  by["investigate.T1.run"].byTool[0][0] && by["investigate.T1.run"].seconds === 13, by["investigate.T1.run"]);
check("failed card keeps its reason", /timeout after 900s/.test(by["investigate.lead.run"].endText));
store.refresh(false);
check("a card with no ■ line is `stopped` once the run is gone", store.cards.find((x) => x.name === "investigate.T2.run").state === "stopped");
store.refresh(true);
fs.appendFileSync(path.join(agents, "investigate.T2.run.log"), `${t(1)}  #2 Grep 'z' in a\n`);
check("store notices a grown log", store.refresh(true) === true && store.cards.find((x) => x.name === "investigate.T2.run").calls === 2);
check("statusCost sums", c.statusCost({ agents: [{ cost_usd: 0.5 }, { cost_usd: 0.25 }, {}] }) === 0.75 && c.statusCost({ agents: [] }) === null);

// ---- widget
const S = c.styler(null);
const info = { name: "run1", stage: "investigate", step: "1b", cards: store.cards, updates: ["── Investigate", "answered pause 1"], elapsedMs: 125000, cost: 0.31, hint: "alt+a" };
for (const [width, rows] of [[120, 50], [80, 24], [40, 20]]) {
  const lines = c.widgetLines({ ...info, rows }, width, S);
  check(`widget ${width}x${rows}: every line fits`, lines.every((l) => c.stripAnsi(l).length <= width), lines.map((l) => c.stripAnsi(l).length));
}
const wide = c.widgetLines({ ...info, rows: 50 }, 120, S).map(c.stripAnsi);
check("widget header: stage, progress, clock, cost", /investigate 1b/.test(wide[0]) && /2\/4/.test(wide[0]) && /2m05s/.test(wide[0]) && /\$0\.31/.test(wide[0]) && /1 failed/.test(wide[0]) || /2 running/.test(wide[0]), wide[0]);
check("widget: running agents come first", /▶ T2|▶ lead/.test(wide[1]), wide[1]);
check("widget: two `lead` cards are told apart by step", wide.some((l) => /lead run/.test(l)) && wide.some((l) => /lead fix/.test(l)), wide);
check("widget: finished card says what it wrote", wide.some((l) => /✓ T1.*wrote facts\/T1\.md/.test(l)), wide);
check("widget: failed card says why", wide.some((l) => /✗ lead run.*timeout/.test(l)), wide);
check("widget: updates styled with markers", wide.some((l) => /▸ Investigate/.test(l)) && wide.some((l) => /✓ answered pause 1/.test(l)), wide);
const many = Array.from({ length: 12 }, (_, i) => ({ ...by["investigate.T1.run"], name: `x.T${i}.run`, label: `T${i}` }));
const capped = c.widgetLines({ ...info, cards: many, rows: 24 }, 100, S).map(c.stripAnsi);
check("widget: caps rows and counts the rest", capped.some((l) => /\+9 more/.test(l)) && capped.length < 12, capped);
const themed = c.styler({ fg: (tok, s) => `\x1b[3m${s}\x1b[39m`, bold: (s) => `\x1b[1m${s}\x1b[22m`, bg: (_t, s) => s });
check("widget: styled lines still measure to the width", c.widgetLines({ ...info, rows: 50 }, 100, themed).every((l) => c.stripAnsi(l).length <= 100));

// ---- viewer
let closed = 0;
let renders = 0;
const tui = { terminal: { rows: 30 }, requestRender: () => renders++ };
const viewer = (select) => new c.AgentViewer({ tui, theme: null, done: () => closed++, store, alive: () => true, title: "run1", select });
let v = viewer();
check("viewer opens on a running agent", v.card()?.state === "running", v.card()?.name);
for (const width of [120, 90, 60]) {
  const lines = v.render(width);
  check(`viewer ${width}: exactly the terminal's rows`, lines.length === 30, lines.length);
  check(`viewer ${width}: no line wider than the screen`, lines.every((l) => c.stripAnsi(l).length <= width), lines.map((l) => c.stripAnsi(l).length).filter((n) => n > width));
}
let out = v.render(120).map(c.stripAnsi);
check("viewer: header, sidebar with every agent, footer keys", /rfc-agent · agents/.test(out[0]) && /esc close/.test(out[0]) &&
  ["T1", "T2", "lead"].every((l) => out.some((r) => r.includes(l))) && /f follow on/.test(out.at(-1)), out);
v.close();
v = viewer("T1");
out = v.render(120).map(c.stripAnsi);
check("viewer select by label", v.card().name === "investigate.T1.run");
check("viewer: detail header shows tool counts and files written", out.some((l) => /wrote facts\/T1\.md/.test(l)) && out.some((l) => /fleetlens·list_interfaces 1/.test(l)), out);
check("viewer: the whole log is there, thoughts included", out.some((l) => /#1\s+Grep\s+'x\|y'/.test(l)) && out.some((l) => /▎ first line/.test(l)) &&
  out.some((l) => /second line of the thought/.test(l)) && out.some((l) => /✓ done · 4 calls/.test(l)), out);
v.handleInput("\x1b[C");
check("viewer: → moves to the next agent", v.card().name !== "investigate.T1.run");
v.handleInput("\x1b[D");
check("viewer: ← moves back", v.card().name === "investigate.T1.run");
v.handleInput("f");
check("viewer: f toggles follow", v.follow === false);
const closedBefore = closed;
v.handleInput("q");
check("viewer: q closes", closed === closedBefore + 1);
v = viewer("T2");
out = v.render(100).map(c.stripAnsi);
check("viewer: a long path wraps instead of being cut", out.filter((l) => /deep\/deep/.test(l)).length >= 2, out);
// scrolling: a long log
write("investigate.T9.run", [`${t(20)}  ▶ investigate · T9 started · model m · session s`,
  ...Array.from({ length: 80 }, (_, i) => `${t(19)}  #${i + 1} Read file${i + 1}.py`)]);
v.store.refresh(true);
v.pick("T9");
out = v.render(120).map(c.stripAnsi);
check("viewer: follows the tail of a long log", out.some((l) => /#80\s+Read\s+file80\.py/.test(l)) && !out.some((l) => /#1\s+Read\s+file1\.py/.test(l)), out.slice(-8));
v.handleInput("g");
out = v.render(120).map(c.stripAnsi);
check("viewer: g jumps to the top and stops following", out.some((l) => /#1\s+Read\s+file1\.py/.test(l)) && v.follow === false);
v.handleInput("\x1b[6~");
check("viewer: PgDn scrolls", v.scroll > 0, v.scroll);
v.handleInput("G");
v.render(120);
check("viewer: G follows the end again", v.follow === true && v.scroll === v.maxScroll);
const before = renders;
v.handleInput("\x1b[B");
check("viewer: keys request a render", renders > before);
v.close();
check("viewer: dispose stops the timer", (() => { const x = viewer(); x.dispose(); return true; })());
const empty = new c.AgentViewer({ tui, theme: null, done() {}, store: c.createCardStore(path.join(scratch, "nothing")), alive: () => true });
check("viewer: no agents yet says so", empty.render(100).map(c.stripAnsi).some((l) => /no agents have started yet/.test(l)));
empty.dispose();

// ---- messages
const fin = c.messageLines({ content: "rfc-agent run /a/b/prd-1\ndone in 41m, $3.20\nread: /a/b/out/rfc.readable.md\nContinue it", details: { kind: "finish", ok: true } }, 70, S).map(c.stripAnsi);
check("message: titled, run folder folded in, closing lines styled",
  /rfc-agent · finished\s+prd-1/.test(fin[0]) && fin.some((l) => /✓ done in 41m/.test(l)) && fin.some((l) => /read\s+\/a\/b\/out\/rfc\.readable\.md/.test(l)) &&
  !fin.some((l) => /^▌ rfc-agent run \/a/.test(l)), fin);
const stopped = c.messageLines({ content: "rfc-agent run /r\nSTOPPED at review", details: { kind: "finish", ok: false } }, 70, S).map(c.stripAnsi);
check("message: a stopped run says stopped", /rfc-agent · stopped/.test(stopped[0]) && stopped.some((l) => /✗ STOPPED at review/.test(l)), stopped);
check("message: every line is exactly as wide as asked", c.messageLines({ content: "x".repeat(300), details: {} }, 50, S).every((l) => c.stripAnsi(l).length === 50));
check("cardsText lists agents", /✓ T1 \(tracer\) done · 4 calls/.test(c.cardsText(store.cards)) && c.cardsText([]) === "no agents have started yet");

// ---- wiring in rfc-command.js (TUI mode)
const handlers = {}, commands = {}, shortcuts = {}, renderers = {}, messages = [];
const widgets = [];
let customCalls = 0;
let viewerFromCommand = null;
const ui = {
  notify() {}, setStatus() {}, setWorkingMessage() {},
  setWidget: (_k, w) => widgets.push(w),
  custom: async (factory, opts) => { customCalls++; viewerFromCommand = factory(tui, null, null, () => {}); check("custom overlay is fullscreen", opts.overlay && opts.overlayOptions.width === "100%" && opts.overlayOptions.maxHeight === "100%", opts); viewerFromCommand.dispose(); },
};
const ctx = { cwd: scratch, hasUI: true, mode: "tui", ui };
const pi = {
  on: (n, f) => { handlers[n] = f; }, registerCommand: (n, o) => { commands[n] = o; }, registerTool() {},
  registerShortcut: (k, o) => { shortcuts[k] = o; }, registerMessageRenderer: (k, f) => { renderers[k] = f; },
  sendMessage: (m) => messages.push(m),
};
fs.writeFileSync(path.join(scratch, "pyproject.toml"), "");
cmd.default(pi, { project: scratch, uv: "uv" });
check("registers alt+a and a styled renderer for /rfc messages", !!shortcuts["alt+a"] && typeof renderers["rfc-agent"] === "function");
const comp = renderers["rfc-agent"]({ content: "rfc-agent run /r\ndone in 1m", details: { kind: "finish", ok: true } }, { expanded: false }, null);
check("renderer returns a component", comp.render(60).length >= 2 && typeof comp.invalidate === "function");
handlers.session_start?.({}, ctx);
await shortcuts["alt+a"].handler(ctx);
check("alt+a with no run followed doesn't open anything", customCalls === 0);
fs.writeFileSync(path.join(run, "logs", "axon-rfc.pid"), "1");
await commands.rfc.handler(`agents ${run}`, { ...ctx, cwd: scratch });
check("/rfc agents <run dir> opens the fullscreen view", customCalls === 1);
await commands.rfc.handler(`agents ${run}`, { ...ctx, mode: "rpc", ui: { ...ui, custom: undefined } });
check("without a custom UI /rfc agents posts the list as text", messages.some((m) => /✓ T1 \(tracer\)/.test(m.content)), messages);

// ---- log text is shown as text: escape sequences and control bytes never reach the terminal
const dirty = c.parseCardLog(`12:00:00  💬 hi \x1b[31mred\x1b[0m\x07 a\tb\r\n12:00:01  #1 Read \x1b]0;title\x07x.py`);
check("parseCardLog strips escape sequences and control bytes", dirty[0].text === "hi red a  b" && dirty[1].target === "x.py", dirty);

// ---- a run this session isn't following is live while its pid is (run.pid from any launcher)
const other = path.join(scratch, "other");
fs.mkdirSync(path.join(other, "logs", "agents"), { recursive: true });
fs.writeFileSync(path.join(other, "logs", "agents", "investigate.T9.run.log"), `${t(20)}  ▶ investigate · T9 started · model m · session s\n${t(10)}  #1 Read a.py\n`);
const rpc = { ...ctx, mode: "rpc", ui: { ...ui, custom: undefined } };
const lastMsg = () => messages[messages.length - 1]?.content || "";
await commands.rfc.handler(`agents ${other}`, rpc);
check("untracked run with no pid file: unfinished agents are stopped", /T9 \(tracer\) stopped/.test(lastMsg()), lastMsg());
fs.writeFileSync(path.join(other, "logs", "run.pid"), JSON.stringify({ pid: process.pid }));
check("runPid reads logs/run.pid", cmd.runPid(other) === process.pid && cmd.runPid(run) === 1);
await commands.rfc.handler(`agents ${other}`, rpc);
check("untracked run whose pid is alive: unfinished agents are running", /T9 \(tracer\) running/.test(lastMsg()), lastMsg());

// ---- two followed runs each get their own widget
const keys = new Set();
const ui2 = { ...ui, custom: undefined, setWidget: (k) => keys.add(k), setStatus() {} };
const rpc2 = { ...ctx, mode: "rpc", ui: ui2 };
await commands.rfc.handler(`attach ${run}`, rpc2);
await commands.rfc.handler(`attach ${other}`, rpc2);
check("each followed run has its own widget key", keys.size === 2 && [...keys].some((k) => k.endsWith(run)) && [...keys].some((k) => k.endsWith(other)), [...keys]);

console.log(JSON.stringify({ ok: failures.length === 0, failures }));
process.exit(0);
