/**
 * Agent cards for /rfc in Axon (Pi): what every headless agent is doing, and a fullscreen view of any one of them.
 *
 * The pipeline already writes one log per agent (logs/agents/<stage>.<label>.<step>.log, the files Claude Code's
 * cards tail): a "▶ … started" line, one `#n Tool target` line per call, `💬` lines for what the agent said and a
 * closing "■" line. This file turns those logs into
 *
 *   cards     parseCardLog / createCardStore: one card per agent (state, calls, time, last action, files written)
 *   widget    widgetLines: the compact cards shown above the editor while a run is going
 *   viewer    AgentViewer: a fullscreen overlay (ctx.ui.custom) with every agent in a sidebar and the selected
 *             agent's whole log, styled and scrollable, live while the agent runs
 *   messages  messageLines: styled rendering of the /rfc messages posted into the conversation
 *
 * No imports from Pi: components are plain {render(width), handleInput, invalidate} objects and styling comes
 * from the theme Pi passes in, so plain `node` can load and test this file (tests/fixtures/axon/agent_cards_cases.mjs).
 * Only characters one terminal column wide are used, so width arithmetic on string length is right.
 */

import fs from "node:fs";
import path from "node:path";

// ---- styling ------------------------------------------------------------------------------------------

/** Semantic styles from Pi's theme; with no theme (tests, RPC mode) every style is the identity. */
export function styler(theme) {
  const id = (s) => s;
  const fg = (token) => (s) => {
    try {
      return theme?.fg ? theme.fg(token, s) : s;
    } catch {
      return s;
    }
  };
  const bold = (s) => {
    try {
      return theme?.bold ? theme.bold(s) : s;
    } catch {
      return s;
    }
  };
  const bg = (token) => (s) => {
    try {
      return theme?.bg ? theme.bg(token, s) : s;
    } catch {
      return s;
    }
  };
  return {
    id,
    bold,
    accent: fg("accent"),
    ok: fg("success"),
    warn: fg("warning"),
    err: fg("error"),
    dim: fg("dim"),
    muted: fg("muted"),
    tool: fg("toolTitle"),
    out: fg("toolOutput"),
    panel: bg("customMessageBg"),
    select: (s) => {
      try {
        return theme?.bg ? theme.bg("selectedBg", s) : s;
      } catch {
        return s;
      }
    },
  };
}

const ANSI = /\x1b\[[0-9;:]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g;
export const stripAnsi = (s) => String(s ?? "").replace(ANSI, "");
const CONTROL = /[\x00-\x08\x0b-\x1f\x7f-\x9f]/g;
/** One log line as plain text: escape sequences and other control bytes removed, tabs as two spaces. */
export const plainText = (s) => stripAnsi(s).replace(/\t/g, "  ").replace(CONTROL, "");

/** Cut plain text to `w` columns, ending in … when something was cut. */
export function cut(text, w) {
  const t = String(text ?? "");
  if (w <= 0) return "";
  return t.length > w ? t.slice(0, Math.max(0, w - 1)) + "…" : t;
}

/**
 * One line from [text, style?] parts, cut to `width`. `pad` fills the rest with spaces (for a background);
 * `right` parts are aligned to the right edge when they fit next to the left ones.
 */
export function line(parts, width, { pad = false, right = null, fill = (s) => s } = {}) {
  const w = Math.max(1, width);
  const rlen = right ? right.reduce((n, [t]) => n + t.length, 0) : 0;
  const leftLen = parts.reduce((n, [t]) => n + t.length, 0);
  let all = parts;
  let gap = 0;
  if (right && leftLen + 1 + rlen <= w) {
    gap = w - leftLen - rlen;
    all = [...parts, [" ".repeat(gap)], ...right];
  } else if (right && rlen + 4 < w) {
    // not enough room for both: cut the left side, keep the right
    const room = w - rlen - 1;
    all = [...cutParts(parts, room), [" "], ...right];
  }
  const out = cutParts(all, w);
  const used = out.reduce((n, [t]) => n + t.length, 0);
  if (pad && used < w) out.push([" ".repeat(w - used)]);
  return out.map(([t, st]) => (st && t ? st(t) : t)).map(fill).join("");
}

function cutParts(parts, w) {
  const out = [];
  let left = w;
  for (const [t, st] of parts) {
    if (left <= 0) break;
    if (t.length <= left) {
      out.push([t, st]);
      left -= t.length;
    } else {
      out.push([cut(t, left), st]);
      left = 0;
    }
  }
  return out;
}

/** Word-wrap plain text to `w` columns; over-long words are broken. Always at least one line. */
export function wrap(text, w) {
  const width = Math.max(4, w);
  const out = [];
  for (const raw of String(text ?? "").split("\n")) {
    let cur = "";
    for (let word of raw.split(/\s+/).filter(Boolean)) {
      while (word.length > width) {
        if (cur) {
          out.push(cur);
          cur = "";
        }
        out.push(word.slice(0, width));
        word = word.slice(width);
      }
      if (!cur) cur = word;
      else if (cur.length + 1 + word.length <= width) cur += " " + word;
      else {
        out.push(cur);
        cur = word;
      }
    }
    out.push(cur);
  }
  return out;
}

export function elapsed(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m`;
}

// ---- parsing one agent's log ----------------------------------------------------------------------------

/** "investigate.T1.run" → {stage, label, step}. The label may itself contain dots. */
export function parseCardName(name) {
  const parts = String(name).split(".");
  if (parts.length < 3) return { stage: parts[0] || "", label: parts[1] || parts[0] || name, step: "" };
  return { stage: parts[0], label: parts.slice(1, -1).join("."), step: parts[parts.length - 1] };
}

/** What an agent is, from its label: T1 → tracer, UI1 → ui reader, lead, discovery, … */
export function roleOf(label, stage = "") {
  if (/^T\d+/i.test(label)) return "tracer";
  if (/^UI\d*/i.test(label)) return "ui reader";
  if (label === "lead") return "lead";
  if (label === "discovery") return "discovery";
  if (/^(R-?F|flow)/i.test(label)) return "flow reviewer";
  if (/^(R-?X|cross)/i.test(label)) return "cross reviewer";
  return stage || "agent";
}

const TS = /^(\d\d:\d\d:\d\d)  (.*)$/;

/** logs/agents/*.log text → events: start | tool | text | end | note, each with its clock time. */
export function parseCardLog(text) {
  const events = [];
  for (const line of String(text || "").split("\n")) {
    // Agent messages and tool targets are shown as text: no byte of theirs reaches the terminal as a control.
    const raw = plainText(line);
    if (!raw.trim()) continue;
    const m = TS.exec(raw);
    if (!m) {
      // a continuation of a multi-line message
      const last = events[events.length - 1];
      if (last && (last.kind === "text" || last.kind === "note")) last.text += "\n" + raw.replace(/^ {1,3}/, "");
      continue;
    }
    const [, t, body] = m;
    let r;
    if ((r = /^#(\d+) (\S+)(?: (.*))?$/.exec(body))) {
      events.push({ t, kind: "tool", n: Number(r[1]), tool: r[2], target: (r[3] || "").trim() });
    } else if (body.startsWith("💬")) {
      events.push({ t, kind: "text", text: body.replace(/^💬\s?/, "") });
    } else if ((r = /^▶ (.*)$/.exec(body))) {
      const model = /model (\S+)/.exec(r[1])?.[1] || "";
      const session = /session (\S+)/.exec(r[1])?.[1] || "";
      events.push({ t, kind: "start", model, session, text: r[1] });
    } else if ((r = /^■ (.*)$/.exec(body))) {
      const msg = r[1].replace(/\s*· open it:.*$/, "");
      events.push({
        t,
        kind: "end",
        ok: msg.startsWith("done"),
        text: msg,
        calls: Number(/(\d+) calls/.exec(msg)?.[1] ?? NaN),
        seconds: Number(/(\d+(?:\.\d+)?)s\b/.exec(msg)?.[1] ?? NaN),
      });
    } else {
      events.push({ t, kind: "note", text: body });
    }
  }
  return events;
}

const WRITERS = new Set(["Write", "Edit", "NotebookEdit", "write", "edit"]);

/** Events → the numbers and facts a card shows. */
export function summarizeEvents(events) {
  const byTool = new Map();
  const wrote = [];
  let calls = 0;
  let last = null;
  let lastText = "";
  let start = null;
  let end = null;
  for (const e of events) {
    if (e.kind === "start") start = e;
    else if (e.kind === "end") end = e;
    else if (e.kind === "tool") {
      calls = Math.max(calls, e.n);
      last = e;
      byTool.set(e.tool, (byTool.get(e.tool) || 0) + 1);
      if (WRITERS.has(e.tool) && e.target && !wrote.includes(e.target)) wrote.push(e.target);
    } else if (e.kind === "text" && e.text.trim()) lastText = e.text.trim();
  }
  return {
    calls: end && Number.isFinite(end.calls) ? end.calls : calls,
    byTool: [...byTool.entries()].sort((a, b) => b[1] - a[1]),
    wrote,
    last,
    lastText,
    model: start?.model || "",
    session: start?.session || "",
    started: start?.t || events[0]?.t || "",
    end,
  };
}

/** HH:MM:SS (today, or yesterday if that is in the future) → epoch ms. */
export function clockMs(hms, now = Date.now()) {
  const m = /^(\d\d):(\d\d):(\d\d)$/.exec(hms || "");
  if (!m) return null;
  const d = new Date(now);
  d.setHours(Number(m[1]), Number(m[2]), Number(m[3]), 0);
  let ms = d.getTime();
  if (ms > now + 60_000) ms -= 86_400_000;
  return ms;
}

// ---- the cards of one run ---------------------------------------------------------------------------------

/**
 * Reads logs/agents/*.log (cached by size and mtime, so polling every second is cheap) into cards.
 * `refresh(alive)` rebuilds `store.cards` (oldest first) and returns whether the cards changed (a card added, or
 * one's state or size); a log with no "■" line is `running` while the run's process is alive and `stopped` once
 * it is not.
 */
export function createCardStore(runDir) {
  const dir = path.join(runDir, "logs", "agents");
  const cache = new Map();
  let key = "";
  return {
    runDir,
    cards: [],
    refresh(alive = true, now = Date.now()) {
      let names = [];
      try {
        names = fs.readdirSync(dir).filter((f) => f.endsWith(".log"));
      } catch {}
      const cards = [];
      for (const f of names) {
        const file = path.join(dir, f);
        let st;
        try {
          st = fs.statSync(file);
        } catch {
          continue;
        }
        let hit = cache.get(file);
        if (!hit || hit.size !== st.size || hit.mtimeMs !== st.mtimeMs) {
          let text = "";
          try {
            text = fs.readFileSync(file, "utf8");
          } catch {}
          const events = parseCardLog(text);
          hit = { size: st.size, mtimeMs: st.mtimeMs, events, sum: summarizeEvents(events) };
          cache.set(file, hit);
        }
        const name = f.replace(/\.log$/, "");
        const { stage, label, step } = parseCardName(name);
        const { sum, events } = hit;
        const failed = sum.end && !sum.end.ok;
        const state = sum.end ? (failed ? "failed" : "done") : alive ? "running" : "stopped";
        const startMs = clockMs(sum.started, now) ?? st.birthtimeMs ?? st.mtimeMs;
        const endMs = sum.end ? clockMs(sum.end.t, now) ?? st.mtimeMs : alive ? now : st.mtimeMs;
        const seconds = sum.end && Number.isFinite(sum.end.seconds) ? sum.end.seconds : (endMs - startMs) / 1000;
        cards.push({
          name, file, stage, label, step, role: roleOf(label, stage), state,
          calls: sum.calls, last: sum.last, lastText: sum.lastText, byTool: sum.byTool, wrote: sum.wrote,
          model: sum.model, session: sum.session, seconds: Math.max(0, seconds), startMs,
          endText: sum.end?.text || "", events, mtimeMs: st.mtimeMs, size: st.size,
        });
      }
      cards.sort((a, b) => a.startMs - b.startMs || a.name.localeCompare(b.name, undefined, { numeric: true }));
      this.cards = cards;
      const k = JSON.stringify(cards.map((c) => [c.name, c.state, c.size]));
      const changed = k !== key;
      key = k;
      return changed;
    },
  };
}

/** Sum of cost_usd over logs/status.json's agents, or null when none report one. */
export function statusCost(status) {
  const costs = (Array.isArray(status?.agents) ? status.agents : []).map((a) => a?.cost_usd).filter((c) => typeof c === "number");
  return costs.length ? costs.reduce((a, b) => a + b, 0) : null;
}

// ---- shared bits of style -----------------------------------------------------------------------------

const ICON = { running: "▶", done: "✓", failed: "✗", stopped: "■" };
const stateStyle = (S, state) => ({ running: S.accent, done: S.ok, failed: S.err, stopped: S.warn })[state] || S.dim;

/** Name of a tool as shown: mcp__fleetlens__list_interfaces → fleetlens·list_interfaces. */
export function toolName(t) {
  const m = /^mcp__([^_]+(?:_[^_]+)*)__(.+)$/.exec(t || "");
  return m ? `${m[1]}·${m[2]}` : t || "";
}

function toolStyle(S, tool) {
  if (WRITERS.has(tool)) return S.warn;
  if (/^mcp__/.test(tool)) return S.accent;
  return S.tool;
}

// ---- the widget above the editor ----------------------------------------------------------------------------

/** Style one run update (a milestone, a banner, an answer) as parts. */
export function updateParts(text, S) {
  if (text.startsWith("── ")) return [["▸ ", S.accent], [text.slice(3), (s) => S.bold(S.accent(s))]];
  if (/^answered\b|^done\b/i.test(text)) return [["✓ ", S.ok], [text, S.ok]];
  if (/\b(fail|failed|error|STOP)\b/i.test(text)) return [["✗ ", S.err], [text, S.err]];
  if (/\b(warn|retry|waiting)\b/i.test(text)) return [["! ", S.warn], [text, S.warn]];
  return [["› ", S.dim], [text]];
}

function actionParts(c, S) {
  if (c.state === "running" || c.state === "stopped") {
    if (!c.last) return [["starting…", S.dim]];
    return [[toolName(c.last.tool), toolStyle(S, c.last.tool)], [" " + c.last.target, S.dim]];
  }
  if (c.state === "failed") return [[c.endText || "failed", S.err]];
  const wrote = c.wrote.length ? `wrote ${c.wrote.join(", ")}` : c.lastText || "done";
  return [[wrote.replace(/\s+/g, " "), S.dim]];
}

/**
 * The widget: a header line, one compact card per agent (running first), the latest updates.
 * `info` = {name, stage, step, cards, updates, elapsedMs, cost, hint, rows}; returns styled lines.
 */
export function widgetLines(info, width, S) {
  const { cards = [], updates = [], rows = 40 } = info;
  const w = Math.max(20, width);
  const running = cards.filter((c) => c.state === "running").length;
  const done = cards.filter((c) => c.state === "done").length;
  const failed = cards.filter((c) => c.state === "failed").length;
  const out = [];

  const stage = [info.stage, info.step].filter(Boolean).join(" ");
  const bar = cards.length ? ` ${progressBar(done + failed, cards.length, 8)} ${done + failed}/${cards.length}` : "";
  const right = [
    [elapsed(info.elapsedMs || 0), S.dim],
    ...(info.cost != null ? [[`  $${info.cost.toFixed(2)}`, S.dim]] : []),
    ...(info.hint ? [[`  ${info.hint}`, S.muted]] : []),
  ];
  out.push(line([[" ● ", S.accent], ["rfc", (s) => S.bold(S.accent(s))], [`  ${info.name}`, S.dim], ["  " + stage, S.bold],
    [bar, S.dim], ...(failed ? [[`  ${failed} failed`, S.err]] : []), ...(running ? [[`  ${running} running`, S.accent]] : [])], w, { right }));

  const order = { running: 0, failed: 1, stopped: 2, done: 3 };
  const sorted = [...cards].sort((a, b) => order[a.state] - order[b.state] || (b.state === "done" ? b.startMs - a.startMs : a.startMs - b.startMs));
  const cap = rows < 30 ? 3 : rows < 40 ? 5 : 8;
  const shown = sorted.slice(0, cap);
  const roomy = shown.length <= 3 && rows >= 36;
  const dup = (c) => cards.filter((x) => x.label === c.label).length > 1;
  for (const c of shown) {
    const st = stateStyle(S, c.state);
    const name = dup(c) ? `${c.label} ${c.step}` : c.label;
    const stats = `${c.calls} call${c.calls === 1 ? "" : "s"} · ${elapsed(c.seconds * 1000)}`;
    const head = [[" ┃ ", st], [`${ICON[c.state]} `, st], [name, (s) => S.bold(st(s))]];
    if (roomy) {
      out.push(line([...head, [`  ${c.role}`, S.dim], [`  ${c.state === "running" ? "" : c.state}`, st]], w, { right: [[stats, S.dim]] }));
      out.push(line([[" ┃ ", st], ["  "], ...actionParts(c, S)], w));
    } else {
      out.push(line([...head, ["  "], ...actionParts(c, S)], w, { right: [[stats, S.dim]] }));
    }
  }
  if (sorted.length > shown.length) {
    const hidden = sorted.slice(shown.length);
    out.push(line([[`   +${hidden.length} more (${hidden.filter((c) => c.state === "done").length} done) — open all agents`, S.dim]], w));
  }
  for (const u of updates.slice(-(rows < 30 ? 2 : 3))) out.push(line([["   "], ...updateParts(u, S)], w));
  return out;
}

function progressBar(n, total, cells) {
  const filled = total ? Math.round((n / total) * cells) : 0;
  return "█".repeat(filled) + "░".repeat(cells - filled);
}

/** The widget as a Pi component; `info()` is read on every render so it always shows the live state. */
export function widgetComponent(info, theme, rowsOf = () => process.stdout.rows || 40) {
  const S = styler(theme);
  return {
    render: (width) => widgetLines({ ...info(), rows: rowsOf() }, width, S),
    invalidate() {},
  };
}

// ---- the fullscreen viewer -------------------------------------------------------------------------------------

const KEYS = {
  up: ["\x1b[A", "\x1bOA"],
  down: ["\x1b[B", "\x1bOB"],
  right: ["\x1b[C", "\x1bOC"],
  left: ["\x1b[D", "\x1bOD"],
  pgup: ["\x1b[5~"],
  pgdn: ["\x1b[6~"],
  home: ["\x1b[H", "\x1b[1~", "\x1bOH"],
  end: ["\x1b[F", "\x1b[4~", "\x1bOF"],
  tab: ["\t"],
  btab: ["\x1b[Z"],
  esc: ["\x1b"],
  enter: ["\r", "\n"],
};
const KB_IDS = {
  up: "tui.select.up", down: "tui.select.down", pgup: "tui.editor.pageUp", pgdn: "tui.editor.pageDown",
  esc: "tui.select.cancel", enter: "tui.select.confirm", left: "tui.editor.cursorLeft", right: "tui.editor.cursorRight",
};

/** A key press → "up" | "down" | … | the character itself. Raw sequences first, then Pi's configurable bindings. */
export function keyName(data, kb) {
  for (const [name, seqs] of Object.entries(KEYS)) if (seqs.includes(data)) return name;
  for (const [name, id] of Object.entries(KB_IDS)) {
    try {
      if (kb?.matches?.(data, id)) return name;
    } catch {}
  }
  return data;
}

/** One card's log as styled, wrapped lines of exactly the pane's width. */
export function logLines(card, width, S) {
  const w = Math.max(20, width);
  const out = [];
  const TIME = 9; // "13:45:12 "
  const body = w - TIME - 1;
  const lastTextIdx = (() => {
    for (let i = card.events.length - 1; i >= 0; i--) if (card.events[i].kind === "text") return i;
    return -1;
  })();
  card.events.forEach((e, i) => {
    const time = [[`${e.t} `, S.dim]];
    const indent = [[" ".repeat(TIME)]];
    if (e.kind === "start") {
      out.push(line([...time, ["▶ started", S.accent], [e.model ? `  ${e.model}` : "", S.dim]], w));
    } else if (e.kind === "tool") {
      const num = `#${e.n}`.padEnd(5);
      const name = toolName(e.tool);
      const head = num + name.padEnd(Math.max(8, name.length)) + " ";
      const parts = wrap(e.target || "", Math.max(10, body - head.length));
      out.push(line([...time, [num, S.dim], [name.padEnd(Math.max(8, name.length)) + " ", toolStyle(S, e.tool)], [parts[0] || ""]], w));
      for (const p of parts.slice(1, 6)) out.push(line([...indent, [" ".repeat(head.length)], [p]], w));
      if (parts.length > 6) out.push(line([...indent, [" ".repeat(head.length)], ["…", S.dim]], w));
    } else if (e.kind === "text") {
      const final = i === lastTextIdx && card.state !== "running";
      const lines = wrap(e.text, body - 2);
      lines.forEach((l, k) => out.push(line([...(k ? indent : time), ["▎ ", final ? S.ok : S.muted], [l, final ? S.bold : S.muted]], w)));
    } else if (e.kind === "end") {
      const st = e.ok ? S.ok : S.err;
      out.push(line([...time, [e.ok ? "✓ " : "✗ ", st], [e.text, (s) => S.bold(st(s))]], w));
    } else {
      for (const [k, l] of wrap(e.text, body).entries()) out.push(line([...(k ? indent : time), [l, S.dim]], w));
    }
  });
  if (card.state === "running") out.push(line([[" ".repeat(TIME)], ["▶ working…", S.accent]], w));
  if (card.state === "stopped") out.push(line([[" ".repeat(TIME)], ["■ the run ended before this agent finished", S.warn]], w));
  return out;
}

function detailHeader(card, width, S, extra = {}) {
  const st = stateStyle(S, card.state);
  const w = Math.max(20, width);
  const out = [];
  const stats = [
    card.model && card.model.replace(/^[^/]+\//, ""),
    `${card.calls} call${card.calls === 1 ? "" : "s"}`,
    elapsed(card.seconds * 1000),
    extra.cost != null && `$${extra.cost.toFixed(3)}`,
  ].filter(Boolean).join(" · ");
  out.push(line([[` ${ICON[card.state]} `, st], [card.label, (s) => S.bold(st(s))], [`  ${card.role}`, S.dim], [`  ${card.state}`, st]], w, { right: [[stats + " ", S.dim]] }));
  out.push(line([[` ${card.name}`, S.dim], ...(card.session ? [[`  session ${card.session.slice(0, 8)}`, S.dim]] : [])], w));
  if (card.byTool.length) {
    out.push(line([[" "], ...card.byTool.slice(0, 7).flatMap(([t, n], i) => [[i ? "  " : ""], [toolName(t), toolStyle(S, t)], [` ${n}`, S.dim]])], w));
  }
  if (card.wrote.length) out.push(line([[" wrote ", S.dim], [card.wrote.join(", "), S.warn]], w));
  return out;
}

/** The fullscreen viewer: sidebar of agents + the selected agent's whole log. */
export class AgentViewer {
  constructor({ tui, theme, kb, done, store, alive = () => true, title = "", cost = () => null, select }) {
    this.tui = tui;
    this.S = styler(theme);
    this.kb = kb;
    this.closeFn = done;
    this.store = store;
    this.alive = alive;
    this.title = title;
    this.cost = cost;
    this.follow = true;
    this.scroll = 0;
    this.side = 0; // sidebar scroll
    this.selName = null;
    this.cache = null;
    this.maxScroll = 0;
    this.store.refresh(this.alive());
    this.pick(select);
    this.timer = setInterval(() => {
      if (this.store.refresh(this.alive())) {
        this.invalidate();
        this.tui?.requestRender?.();
      } else if (this.card()?.state === "running") this.tui?.requestRender?.(); // the clock
    }, 800);
    this.timer.unref?.();
  }

  /** Select by name, label or index; default: the first running card, else the newest. */
  pick(sel) {
    const cards = this.store.cards;
    const hit = sel && cards.find((c) => c.name === sel || c.label === sel);
    const run = cards.find((c) => c.state === "running");
    this.selName = (hit || run || cards[cards.length - 1])?.name ?? null;
    this.follow = true;
  }

  card() {
    return this.store.cards.find((c) => c.name === this.selName) || null;
  }

  index() {
    return Math.max(0, this.store.cards.findIndex((c) => c.name === this.selName));
  }

  close(v) {
    clearInterval(this.timer);
    this.closeFn?.(v);
  }

  dispose() {
    clearInterval(this.timer);
  }

  invalidate() {
    this.cache = null;
  }

  rows() {
    return Math.max(10, this.tui?.terminal?.rows || process.stdout.rows || 30);
  }

  move(d) {
    const cards = this.store.cards;
    if (!cards.length) return;
    const i = Math.min(cards.length - 1, Math.max(0, this.index() + d));
    this.selName = cards[i].name;
    this.scroll = 0;
    this.follow = true;
    this.invalidate();
  }

  handleInput(data) {
    const k = keyName(data, this.kb);
    const page = Math.max(3, this.rows() - 8);
    const set = (v) => {
      this.follow = false;
      this.scroll = Math.max(0, Math.min(this.maxScroll, v));
    };
    if (k === "esc" || k === "q") return this.close();
    if (k === "right" || k === "tab" || k === "]" || k === "l") this.move(1);
    else if (k === "left" || k === "btab" || k === "[" || k === "h") this.move(-1);
    else if (k === "up" || k === "k") set(this.scroll - 1);
    else if (k === "down" || k === "j") set(this.scroll + 1);
    else if (k === "pgup" || k === "b") set(this.scroll - page);
    else if (k === "pgdn" || k === " ") set(this.scroll + page);
    else if (k === "home" || k === "g") set(0);
    else if (k === "end" || k === "G") this.follow = true;
    else if (k === "f") this.follow = !this.follow;
    else return;
    this.tui?.requestRender?.();
  }

  render(width) {
    const S = this.S;
    const w = Math.max(40, width);
    const rows = this.rows();
    const cards = this.store.cards;
    const card = this.card();
    const wide = w >= 96;
    const sideW = wide ? Math.min(34, Math.floor(w / 3)) : 0;
    const paneW = wide ? w - sideW - 1 : w;
    const bodyH = rows - 4;
    const out = [];

    const running = cards.filter((c) => c.state === "running").length;
    const failed = cards.filter((c) => c.state === "failed").length;
    out.push(line([[" rfc-agent ", (s) => S.bold(S.accent(s))], [`· agents  ${this.title}`, S.dim],
      [`  ${cards.length} total`, S.dim], ...(running ? [[` · ${running} running`, S.accent]] : []),
      ...(failed ? [[` · ${failed} failed`, S.err]] : [])], w, { right: [["esc close ", S.muted]] }));
    out.push(S.dim("─".repeat(w)));

    // detail pane
    let detail = [];
    if (!card) detail = [line([["  no agents have started yet — this fills in as they do", S.dim]], paneW)];
    else {
      const head = detailHeader(card, paneW, S, { cost: this.cost(card) });
      const key = `${card.name}:${card.size}:${paneW}`;
      if (!this.cache || this.cache.key !== key) this.cache = { key, lines: logLines(card, paneW, S) };
      const log = this.cache.lines;
      const viewH = Math.max(1, bodyH - head.length - 1);
      this.maxScroll = Math.max(0, log.length - viewH);
      if (this.follow) this.scroll = this.maxScroll;
      this.scroll = Math.max(0, Math.min(this.maxScroll, this.scroll));
      detail = [...head, S.dim("─".repeat(paneW)), ...log.slice(this.scroll, this.scroll + viewH)];
      this.pos = log.length ? `${Math.min(log.length, this.scroll + viewH)}/${log.length}` : "0/0";
    }

    // sidebar
    let side = [];
    if (wide) {
      const items = [];
      let stage = null;
      cards.forEach((c) => {
        if (c.stage !== stage) {
          stage = c.stage;
          items.push({ head: stage });
        }
        items.push({ c });
      });
      const selAt = items.findIndex((it) => it.c?.name === this.selName);
      if (selAt < this.side) this.side = Math.max(0, selAt - 1);
      if (selAt >= this.side + bodyH) this.side = selAt - bodyH + 1;
      side = items.slice(this.side, this.side + bodyH).map((it) => {
        if (it.head) return line([[` ${it.head}`, S.dim]], sideW, { pad: true });
        const c = it.c;
        const st = stateStyle(S, c.state);
        const sel = c.name === this.selName;
        const l = line([[sel ? " ▌" : "  ", S.accent], [`${ICON[c.state]} `, st], [c.label, sel ? S.bold : S.id], [`  ${c.step}`, S.dim]], sideW,
          { pad: true, right: [[`${c.calls} `, S.dim]] });
        return sel ? S.select(l) : l;
      });
    }

    for (let i = 0; i < bodyH; i++) {
      const d = (detail[i] ?? "") + "";
      const dpad = " ".repeat(Math.max(0, paneW - stripAnsi(d).length));
      if (wide) out.push((side[i] ?? " ".repeat(sideW)) + S.dim("│") + d + dpad);
      else out.push(d + dpad);
    }
    out.push(S.dim("─".repeat(w)));
    const nav = wide ? "←/→ agent" : `←/→ agent ${this.index() + 1}/${cards.length}`;
    out.push(line([[` ${nav}  ↑/↓ scroll  PgUp/PgDn page  g top  G end  f follow ${this.follow ? "on" : "off"}`, S.muted]], w,
      { right: [[(this.pos || "") + " ", S.dim]] }));
    return out.slice(0, rows);
  }
}

// ---- messages in the conversation ----------------------------------------------------------------------------------

/** A /rfc message's text → styled, wrapped lines (inside a panel with a coloured left bar). */
export function messageLines(message, width, S, { expanded = false } = {}) {
  const w = Math.max(24, width);
  const raw = message?.content;
  const text = Array.isArray(raw) ? raw.map((b) => (typeof b === "string" ? b : b?.text ?? "")).join("\n") : String(raw ?? "");
  const d = message?.details || {};
  const bodyW = w - 3;
  const rawLines = text.split("\n");
  const kind = d.kind || "info";
  const ok = d.ok !== false;
  const barStyle = kind === "finish" ? (ok ? S.ok : S.err) : kind === "error" ? S.err : S.accent;
  const body = [];

  const classify = (l) => {
    let m;
    if (/^rfc-agent run /.test(l)) return null; // folded into the title
    if ((m = /^(read|full): (.+)$/.exec(l))) return [[`${m[1]}  `, S.dim], [m[2], S.accent]];
    if ((m = /^(done in .+)$/.exec(l))) return [["✓ ", S.ok], [m[1], (s) => S.bold(S.ok(s))]];
    if ((m = /^(STOPPED at .+|STOP: .+)$/.exec(l))) return [["✗ ", S.err], [m[1], S.err]];
    if (/^\/rfc /.test(l)) {
      const [cmd, ...rest] = l.split(/\s{2,}/);
      return [[cmd, S.accent], ...(rest.length ? [["  " + rest.join("  "), S.dim]] : [])];
    }
    if (/\b(FAIL|BLOCKED|not started|ERROR)\b|^✗/.test(l)) return [[l, S.err]];
    if (/\b(WARN|warning)\b/.test(l)) return [[l, S.warn]];
    if (/\b(READY|OK)\b|^✓|^ok\b/.test(l)) return [[l, S.ok]];
    if (/^\s*$/.test(l)) return [[""]];
    return [[l]];
  };
  for (const l of rawLines) {
    const parts = classify(l);
    if (!parts) continue;
    const plain = parts.map(([t]) => t).join("");
    if (plain.length <= bodyW) body.push(line(parts, bodyW));
    else for (const piece of wrap(plain, bodyW)) body.push(line([[piece, parts[parts.length - 1][1]]], bodyW));
  }

  const dirLine = /^rfc-agent run (.+)$/m.exec(text)?.[1] || d.runDir || "";
  const titles = {
    start: "rfc-agent · started",
    finish: ok ? "rfc-agent · finished" : "rfc-agent · stopped",
    help: "rfc-agent · /rfc",
    doctor: "rfc-agent · doctor",
    error: "rfc-agent · problem",
  };
  const title = titles[kind] || "rfc-agent";
  const all = [
    line([[title, (s) => S.bold(barStyle(s))], ...(dirLine ? [[`  ${path.basename(dirLine)}`, S.dim]] : [])], bodyW),
    ...body,
  ];
  if (!expanded && all.length > 24) all.splice(24, all.length - 24, line([["…  (expand to see all)", S.dim]], bodyW));
  return all.map((l) => S.panel(`${barStyle("▌")} ${l}${" ".repeat(Math.max(0, bodyW - stripAnsi(l).length))} `));
}

export function messageComponent(message, options, theme) {
  const S = styler(theme);
  return {
    render: (width) => ["", ...messageLines(message, width, S, { expanded: !!options?.expanded })],
    invalidate() {},
  };
}

// ---- plain-text list (RPC mode, no custom UI) ---------------------------------------------------------------------

/** The cards as plain text, for a transcript message when a fullscreen view is not available. */
export function cardsText(cards) {
  if (!cards.length) return "no agents have started yet";
  return cards
    .map((c) => {
      const last = c.state === "running" && c.last ? ` · ${toolName(c.last.tool)} ${c.last.target}`.trimEnd() : c.endText ? ` · ${c.endText}` : "";
      return `${ICON[c.state]} ${c.label} (${c.role}) ${c.state} · ${c.calls} calls · ${elapsed(c.seconds * 1000)}${last}`;
    })
    .join("\n");
}
