import { dashboard } from "./dashboard.js";
import { events } from "./events.js";
import { settings } from "./settings.js";
import { systems } from "./systems.js";
import { $, api, app, applyLook, fmt, h, icon, page, plural, section } from "./ui.js";

/* ---- Shell -------------------------------------------------------------- */

let view = null;        // { refresh, leave } of the page being shown
let stopDecode = () => {};
const NAV = [["", "DASHBOARD"], ["systems", "SYSTEMS"], ["events", "EVENTS"], ["settings", "SETTINGS"]];
const PAGES = { "": dashboard, systems, events, settings };
const route = () => location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
const go = (path) => { location.hash = `#/${path}`; };
const brand = (tag, props) => h(tag, props, "ARGUS", h("b", "//"));

const VERDICT = { ok: ["ALL NOMINAL", "", "home"], warn: ["WARNING", "warn", "alert"], crit: ["CRITICAL", "bad", "alert"] };

function drawBar() {
  const O = app.O, here = route()[0], on = O.systems.filter((x) => x.enabled).length;
  const [word, cls] = on ? VERDICT[O.status] : ["NOTHING ON", "idle"];
  $("bar").replaceChildren(h("div.in",
    brand("a.brand", { href: "#/" }),
    h("nav", { "aria-label": "Pages" }, NAV.map(([p, t]) => h("a.btn.cut", { href: `#/${p}`, "aria-current": p === here ? "page" : null }, t))),
    h("div.stats",
      O.demo && h("span.stat.warn", { title: "These are made-up systems. Start Argus without ARGUS_DEMO to watch real ones." }, "DEMO"),
      h("a.stat", { href: "#/", class: cls, title: "The worst status among the systems that are on" }, icon("apps"), word),
      h("a.stat", { href: "#/events/notice", class: O.problems.length ? (O.status === "crit" ? "bad" : "warn") : "idle", title: "Open problems. Click for the events behind them." }, icon("alert"), String(O.problems.length))),
  ));
}

function drawTicker() {
  const O = app.O, newest = [...O.problems].sort((a, b) => b.opened - a.opened)[0];
  let text, cls = "", tag = "SYS>";
  if (newest) {
    const more = O.problems.length - 1;
    text = `${newest.name}: ${newest.message}  //  ${fmt.span(O.now - newest.opened)}${more ? `  //  AND ${more} MORE` : ""}`;
    cls = newest.status === "warn" ? "warn" : "bad"; tag = newest.status === "warn" ? "WARNING>" : "CRITICAL>";
  } else {
    const on = O.systems.filter((x) => x.enabled), devices = on.reduce((n, x) => n + x.nodes.length, 0);
    text = [`${on.length} OF ${O.systems.length} SYSTEMS ON`, plural(devices, "DEVICE"), O.power.parts.length && `${Math.round(O.power.watts)} W`,
      O.internet?.latency_ms != null && `WAN ${Math.round(O.internet.latency_ms)} MS`].filter(Boolean).join("  //  ");
  }
  const f = $("ticker");
  f.hidden = false; f.className = cls;
  const old = f.querySelector(".t");
  if (old && f.dataset.tag === tag) { if (f.dataset.text !== text) { stopDecode(); old.textContent = text; } }
  else { f.replaceChildren(h("div.in.cut", h("span.tag", tag), h("span.t", text))); if (!old) decode(f.querySelector(".t"), text); }
  f.dataset.tag = tag; f.dataset.text = text;
}

/** The home screen's scrambled line that locks in from left to right. */
function decode(el, text) {
  if (!app.effects || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const noise = "!<>-_/\\[]{}=+*^?#%&0123456789ABCDEFXZ", t0 = performance.now(), ms = 1400;
  const timer = setInterval(() => {
    const p = (performance.now() - t0 - ms / 3) / (ms * 2 / 3);
    if (p >= 1) { stopDecode(); el.textContent = text; return; }
    const lock = Math.max(0, p) * text.length;
    el.textContent = [...text].map((c, i) => (i < lock || c === " " ? c : noise[Math.floor(Math.random() * noise.length)])).join("");
  }, 40);
  stopDecode = () => clearInterval(timer);
}

/* ---- Signing in --------------------------------------------------------- */

let polling = 0, live = false;

async function gate() {
  clearTimeout(polling); polling = 0; live = false;
  view?.leave?.(); view = null;
  const ses = await api("GET", "session");
  applyLook(ses);
  if (ses.signed_in) return begin();
  $("ticker").hidden = true;
  $("bar").replaceChildren(h("div.in", brand("span.brand")));
  const pw = h("input", { type: "password", id: "pw", autocomplete: ses.setup ? "new-password" : "current-password", required: true, minlength: ses.setup ? 8 : null });
  const again = h("input", { type: "password", id: "pw2", autocomplete: "new-password", required: true });
  const err = h("p.bad", { role: "alert" });
  page(h("div.gate", h("div.panel.cut.tab", section(ses.setup ? "FIRST START" : "SIGN IN"),
    h("p", ses.setup ? "Choose a password for Argus. It will hold the logins of your other systems, so make it a good one." : "Enter the Argus password."),
    h("form", { onsubmit: async (e) => {
      e.preventDefault(); err.textContent = "";
      if (ses.setup && pw.value !== again.value) { err.textContent = "The two passwords are different"; return; }
      try { await api("POST", ses.setup ? "setup" : "login", { password: pw.value }); await begin(); } catch (x) { err.textContent = x.message; pw.select(); }
    } },
      h("div.f", h("label", { for: "pw" }, "Password"), pw), ses.setup && h("div.f", h("label", { for: "pw2" }, "Password again"), again), err,
      h("div", h("button.btn.cut.go", { type: "submit" }, ses.setup ? "START" : "SIGN IN"))))));
  pw.focus();
}

/* ---- Running ------------------------------------------------------------ */

/** Fetch the overview and redraw. Runs every 5 seconds, and not at all while the tab is hidden. */
async function poll() {
  clearTimeout(polling);
  try {
    app.O = await api("GET", "overview");
    drawBar(); drawTicker(); view?.refresh?.();
  } catch (e) {
    if (!live) return;
    const f = $("ticker"); f.hidden = false; f.className = "bad"; f.dataset.tag = "";
    f.replaceChildren(h("div.in.cut", h("span.tag", "LINK>"), h("span.t", e.message)));
  }
  clearTimeout(polling);
  polling = live && !document.hidden ? setTimeout(poll, 5000) : 0;
}

let turn = 0;
async function show() {
  if (!app.O) return;
  const mine = ++turn, [a, ...rest] = route();
  view?.leave?.(); view = null;
  drawBar();
  try {
    const next = (await (PAGES[a] ?? dashboard)(...rest)) ?? {};
    if (mine === turn) view = next; else next.leave?.();
  } catch (e) { if (mine === turn) page(h("div.panel.cut", h("p.bad", e.message))); }
}

async function begin() { live = true; await poll(); if (app.O) await show(); }

app.poll = poll; app.gate = gate; app.go = go;

addEventListener("hashchange", () => { scrollTo(0, 0); show(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && live) poll(); });
addEventListener("keydown", (e) => {
  if (!live || !app.O || e.metaKey || e.ctrlKey || e.altKey || e.target.closest("input, select, textarea")) return;
  const here = route();
  if (e.key === "Escape") { go(here[0] === "systems" && here[1] ? "systems" : ""); return; }
  if (here[0] !== "systems" || here[1]) return;
  const tiles = [...document.querySelectorAll(".tile")], at = tiles.indexOf(document.activeElement);
  if (!tiles.length) return;
  const cols = getComputedStyle(document.querySelector(".tiles")).gridTemplateColumns.split(" ").length;
  const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -cols, ArrowDown: cols }[e.key];
  if (step) { e.preventDefault(); tiles[at < 0 ? 0 : Math.min(Math.max(at + step, 0), tiles.length - 1)].focus(); return; }
  const sys = app.O.systems.find((x) => x.enabled && x.hotkey && x.hotkey === e.key.toUpperCase());
  if (sys) go(`systems/${sys.id}`);
});

gate().catch((e) => page(h("div.panel.cut", h("p.bad", e.message))));
