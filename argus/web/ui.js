import { ICONS } from "./icons.js";

/* ---- Small helpers ------------------------------------------------------ */

export const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";

/** What the shell shares with every page: the last overview, and two things only the shell can do. */
export const app = { O: null, poll: async () => {}, gate: async () => {} };

/** h("div.panel.cut", {onclick}, child, ...) builds an element. Text is always text, never HTML. */
export function h(spec, props, ...kids) {
  if (props instanceof Node || Array.isArray(props) || typeof props !== "object") { kids.unshift(props); props = null; }
  const [tag, ...cls] = spec.split(".");
  const el = document.createElement(tag || "div");
  if (cls.length) el.className = cls.join(" ");
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className += ` ${v}`;
    else if (k === "value" || k === "checked") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(3).filter((c) => c != null && c !== false && c !== ""));
  return el;
}

/** The same for SVG, where attributes are the whole story. */
export function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs ?? {})) if (v != null && v !== false) el.setAttribute(k, v);
  el.append(...kids.flat().filter((c) => c != null && c !== false));
  return el;
}

export function icon(name) {
  return s("svg", { viewBox: "0 0 24 24", class: "i", "aria-hidden": "true" }, s("path", { d: ICONS[name] ?? ICONS.server }));
}

export async function api(method, path, body) {
  let r;
  try {
    r = await fetch(`/api/${path}`, {
      method, headers: { "X-Argus": "1", ...(body !== undefined && { "Content-Type": "application/json" }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch { throw new Error("Argus is not answering. Is the container running?"); }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !["login", "session"].includes(path)) { app.gate(); throw new Error("Sign in again"); }
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Something went wrong (HTTP ${r.status})`);
  return data;
}

export function toast(text, kind = "ok") {
  const t = h("div.cut", { class: kind }, text);
  $("toast").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 9000 : 4500);
}

/** Run an action from a button: blocks double clicks and shows any error. */
export async function act(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); } catch (e) { toast(e.message, "bad"); } finally { if (btn) btn.disabled = false; }
}

export const button = (text, onclick, cls = "", props = {}) =>
  h("button.btn.cut", { type: "button", class: cls, onclick: (e) => onclick(e.currentTarget), ...props }, text);

/** A button that must be pressed twice. */
export function sureButton(text, sure, fn, cls = "sm no") {
  let armed = 0;
  return button(text, (b) => {
    if (armed) { clearTimeout(armed); armed = 0; b.textContent = text; b.classList.remove("sure"); act(b, fn); return; }
    b.textContent = sure; b.classList.add("sure");
    armed = setTimeout(() => { armed = 0; b.textContent = text; b.classList.remove("sure"); }, 4000);
  }, cls);
}

/** Accent color and scanlines, as saved in SETTINGS. */
export function applyLook(o) {
  app.effects = !!o.effects;
  document.documentElement.dataset.accent = o.accent;
  document.documentElement.dataset.effects = o.effects ? "on" : "off";
}

/**
 * Redraw a list, leaving alone every child whose data did not change. A refresh that rebuilt everything
 * would swallow a click that was halfway done and drop the keyboard focus.
 */
export function keyed(parent, items, key, make) {
  const old = new Map([...parent.children].map((el) => [el.dataset.k, el]));
  const next = items.map((it) => {
    const k = String(key(it)), sig = JSON.stringify(it), was = old.get(k);
    if (was && was.dataset.sig === sig) return was;
    const el = make(it);
    el.dataset.k = k; el.dataset.sig = sig;
    return el;
  });
  const same = next.length === parent.children.length && next.every((el, i) => el.dataset.k === parent.children[i].dataset.k);
  if (!same) { parent.replaceChildren(...next); return; }
  next.forEach((el, i) => {
    const was = parent.children[i];
    if (was === el) return;
    const focused = was.contains(document.activeElement);
    was.replaceWith(el);
    if (focused) (el.matches("a, button") ? el : el.querySelector("a, button"))?.focus();
  });
}

export const page = (...kids) => { $("main").replaceChildren(...kids.flat().filter(Boolean)); };
export const section = (title) => h("div.sec", h("h2", `// ${title}`));
export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/* ---- Words for times, sizes and readings -------------------------------- */

const date = (ts, o) => new Intl.DateTimeFormat("en-US", { hourCycle: "h23", ...o }).format(new Date(ts * 1000));
const fix = (n) => (n < 10 ? n.toFixed(1) : String(Math.round(n)));

export const fmt = {
  date,
  clock: (ts) => date(ts, { hour: "2-digit", minute: "2-digit" }),
  stamp: (ts) => `${date(ts, { month: "short", day: "numeric" })} ${date(ts, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`,
  span(sec) {
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return `${sec} s`;
    if (sec < 3600) return `${Math.floor(sec / 60)} min`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} h ${Math.floor((sec % 3600) / 60)} min`;
    return `${Math.floor(sec / 86400)} d ${Math.floor((sec % 86400) / 3600)} h`;
  },
  ago: (ts) => (ts ? `${fmt.span(Date.now() / 1000 - ts)} ago` : "never"),
  uptime: (sec) => (sec < 3600 ? `${Math.floor(sec / 60)}m` : sec < 86400 ? `${Math.floor(sec / 3600)}h` : `${Math.floor(sec / 86400)}d`),
  pct: (v) => `${Math.round(v)}%`,
  temp: (v) => `${Math.round(v)} C`,
  watts: (v) => `${fix(v)} W`,
  bytes(n) {
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < 4) { n /= 1024; i++; }
    return `${i ? fix(n) : Math.round(n)} ${u[i]}`;
  },
  /** Bits per second, shown as bytes per second the way a download window does. */
  rate(bps) {
    const b = bps / 8;
    return b >= 1e6 ? `${fix(b / 1e6)} MB/s` : b >= 1e3 ? `${fix(b / 1e3)} KB/s` : `${Math.round(b)} B/s`;
  },
  /** In and out together, in the unit of the larger one: "3.1 / 0.4 MB". */
  ratePair(rx, tx) {
    const [a, b] = [rx / 8, tx / 8], [div, unit] = Math.max(a, b) >= 1e6 ? [1e6, "MB"] : [1e3, "KB"];
    return `${fix(a / div)} / ${fix(b / div)} ${unit}`;
  },
  number: (v) => (Number.isInteger(v) ? v.toLocaleString("en-US") : Math.abs(v) < 100 ? v.toFixed(1) : String(Math.round(v))),
};

const TITLES = {
  cpu_pct: "CPU", mem_pct: "RAM", disk_pct: "DISK", temp_c: "TEMPERATURE", net_rx_bps: "NETWORK IN", net_tx_bps: "NETWORK OUT",
  power_w: "POWER", uptime_s: "UPTIME", gpu_pct: "GPU", gpu_temp_c: "GPU TEMPERATURE", load1: "LOAD", poe_w: "POE POWER",
  gw_latency_ms: "GATEWAY LATENCY", gw_loss_pct: "GATEWAY LOSS", mem_used: "RAM USED", dns_ms: "DNS LOOKUP", blocked_pct: "BLOCKED",
  inference_ms: "DETECTOR SPEED", pf_states: "FIREWALL STATES",
};
const UNITS = [[/_pct$/, "pct"], [/_c$/, "temp"], [/_bps$/, "rate"], [/_w$/, "watts"], [/(_used|_bytes)$/, "bytes"], [/_ms$/, "ms"], [/_s$/, "span"]];

/** A metric's name tells how to write its value: cpu_pct is a percentage, net_rx_bps a rate. */
export const metric = {
  kind: (name) => UNITS.find(([re]) => re.test(name))?.[1] ?? "number",
  title: (name) => TITLES[name] ?? name.replace(/_(pct|c|bps|w|ms|s)$/, "").replaceAll("_", " ").toUpperCase(),
  text(name, v) {
    const k = metric.kind(name);
    return k === "ms" ? `${fmt.number(v)} ms` : fmt[k](v);
  },
};

export const POWER_SOURCES = {
  wall: "wall power, from a Home Assistant sensor", poe: "PoE port on the switch", chip: "chip power only, not wall power",
  cpu: "CPU only, not wall power", "cpu+gpu": "CPU and GPU only, not wall power", gpu: "GPU only, not wall power",
};

const STATES = {
  ok: ["OK", "ok"], notice: ["NOTICE", "live"], warn: ["WARN", "warn"], crit: ["CRIT", "bad"], down: ["DOWN", "bad"],
  setup: ["NEEDS SETUP", "warn"], waiting: ["WAITING", "live"], off: ["OFF", "off"],
};
export const stateClass = (st) => (STATES[st] ?? STATES.waiting)[1];
export const state = (st) => h("span.state", { class: stateClass(st) }, (STATES[st] ?? [String(st).toUpperCase()])[0]);

/* ---- Log lines ---------------------------------------------------------- */

export function nameOf(id) {
  if (!id) return "ARGUS";
  for (const sys of app.O?.systems ?? []) {
    if (sys.id === id) return sys.name;
    const n = sys.nodes.find((x) => x.id === id);
    if (n) return n.name;
  }
  return id;
}

export function logLines(rows) {
  return h("div.log", rows.map((r) => h("div.l", { class: r.level },
    h("span", fmt.stamp(r.ts)), h("span.lv", r.level.toUpperCase()), h("span", nameOf(r.system)), h("span.m", r.message))));
}

/* ---- A form built from the fields a module declares --------------------- */

export function formFor(fields, config) {
  const values = { ...config }, touched = new Set(), el = h("div", { style: "display:grid;gap:20px" });
  let stored = { ...config };
  const boxes = fields.map((f) => {
    const id = `f-${f.key}`, set = (v) => { values[f.key] = v; touched.add(f.key); show(); };
    let input;
    if (f.type === "bool") {
      return [f, h("div.f", h("label.switch", h("input", { type: "checkbox", role: "switch", checked: !!values[f.key], onchange: (e) => set(e.target.checked) }), f.label), f.help && h("p.help", f.help))];
    }
    if (f.type === "select") {
      input = h("select", { id, onchange: (e) => set(e.target.value) }, f.options.map(([v, t]) => h("option", { value: v }, t)));
      input.value = values[f.key];
    } else if (f.type === "lines") {
      const v = values[f.key];
      input = h("textarea", { id, spellcheck: "false", oninput: (e) => set(e.target.value), value: Array.isArray(v) ? v.join("\n") : v ?? "" });
    } else if (f.type === "password") {
      const has = () => stored[`${f.key}__set`];
      input = h("input", { id, type: "password", autocomplete: "new-password", placeholder: has() ? "Saved. Type to replace it." : "", oninput: (e) => { values[f.key] = e.target.value; touched.add(f.key); } });
      return [f, h("div.f", h("label", { for: id }, f.label), input, f.help && h("p.help", f.help))];
    } else {
      input = h("input", { id, type: f.type === "number" ? "number" : "text", step: f.type === "number" ? "any" : null, spellcheck: "false", autocapitalize: "off", autocomplete: "off", value: values[f.key] ?? "", oninput: (e) => { values[f.key] = e.target.value; touched.add(f.key); } });
    }
    return [f, h("div.f", h("label", { for: id }, f.label), input, f.help && h("p.help", f.help))];
  });
  const show = () => boxes.forEach(([f, box]) => { box.hidden = !Object.entries(f.when ?? {}).every(([k, v]) => values[k] === v); });
  el.append(...boxes.map(([, box]) => box));
  show();
  return {
    el,
    changes: () => Object.fromEntries([...touched].map((k) => [k, values[k]])),
    saved: (cfg) => {
      stored = { ...cfg }; touched.clear();
      for (const [f, box] of boxes) if (f.type === "password") { const i = box.querySelector("input"); i.value = ""; i.placeholder = stored[`${f.key}__set`] ? "Saved. Type to replace it." : ""; }
    },
  };
}

/* ---- Connection notes (a small part of Markdown) ------------------------ */

export function markdown(text) {
  const inline = (t) => t.split(/(`[^`]+`|\*\*.+?\*\*)/).map((p) => (p.startsWith("`") ? h("code", p.slice(1, -1)) : p.startsWith("**") ? h("strong", ...inline(p.slice(2, -2))) : p));
  const root = h("div.md");
  let list = null, para = null, code = null;
  const flush = () => { if (para) { para.el.append(...inline(para.text)); para = null; } };
  const endCode = () => { if (code) { const cut = Math.min(...code.lines.filter((l) => l.trim()).map((l) => l.search(/\S/))); code.el.textContent = code.lines.map((l) => l.slice(cut)).join("\n").trim(); code = null; } };
  for (const line of text.split("\n")) {
    const item = line.match(/^(\d+\.|-) (.*)/);
    if (/^ {4,}\S/.test(line)) {
      flush();
      if (!code) { const c = h("code"); (list?.lastChild ?? root).append(h("pre", c)); code = { el: c, lines: [] }; }
      code.lines.push(line);
    } else if (!line.trim()) { flush(); if (code) code.lines.push(""); }
    else {
      endCode();
      if (item) {
        flush();
        const tag = item[1] === "-" ? "ul" : "ol";
        if (list?.localName !== tag) { list = h(tag); root.append(list); }
        const li = h("li"); list.append(li); para = { el: li, text: item[2] };
      } else if (para) para.text += ` ${line.trim()}`;
      else if (list && /^ /.test(line)) { const d = h("div"); list.lastChild.append(d); para = { el: d, text: line.trim() }; }
      else { list = null; const p = h("p"); root.append(p); para = { el: p, text: line }; }
    }
  }
  flush(); endCode();
  return root;
}
