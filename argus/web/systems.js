import { graph } from "./charts.js";
import { act, api, app, button, fmt, formFor, h, icon, keyed, markdown, metric, page, plural, section, state, stateClass, sureButton, toast } from "./ui.js";

/* ---- System tiles ------------------------------------------------------- */

function tiles() {
  const grid = h("div.tiles"), picker = h("div");
  let picking = false;

  const tile = ({ sys, n, sub }) => {
    const st = sys.enabled ? n.state : "off";
    return h("a.tile.cut.tab", {
      href: sub ? `#/systems/${sys.id}/status/${encodeURIComponent(n.id)}` : `#/systems/${sys.id}`, "data-id": n.id,
      class: sys.enabled ? `s-${st}` : "is-off",
    },
      h("span.key", { "aria-hidden": "true" }, !sys.enabled ? "OFF" : sub ? `VIA ${sys.name}` : sys.hotkey),
      icon(n.icon), h("h2", n.name),
      sys.enabled ? [state(st), h("span.label.line", n.stale ? `last heard ${fmt.ago(n.ts)}` : n.headline)] : h("span", "disabled"));
  };
  const own = (sys) => sys.nodes.find((n) => n.id === sys.id)
    ?? { id: sys.id, name: sys.name, icon: sys.icon, state: sys.state, headline: sys.state === "setup" ? "needs setup" : sys.state === "waiting" ? "waiting for the first answer" : "" };
  // Only what a tile shows goes into its data, so a tile is rebuilt when its words change and not on every reading.
  const shown = (sys, n, sub) => ({
    sub, sys: { id: sys.id, name: sys.name, enabled: sys.enabled, hotkey: sys.hotkey },
    n: { id: n.id, name: n.name, icon: n.icon, state: n.state, headline: n.headline, stale: !!n.stale, ts: n.stale ? n.ts : 0 }, age: n.stale ? Math.floor(app.O.now / 30) : 0,
  });
  const add = h("button.tile.cut.add", { type: "button", "data-id": "+", "aria-expanded": "false", onclick: () => { picking = !picking; add.setAttribute("aria-expanded", String(picking)); drawPicker(); } },
    icon("plus"), h("h2", "ADD A SYSTEM"), h("span.label", "a second Docker host, another Pi-hole..."));

  const refresh = () => {
    const items = app.O.systems.flatMap((sys) => [shown(sys, own(sys), false), ...sys.nodes.filter((n) => n.id !== sys.id).map((n) => shown(sys, n, true))]);
    keyed(grid, [...items, { add: true }], (it) => (it.add ? "+" : it.n.id), (it) => (it.add ? add : tile(it)));
  };

  async function drawPicker() {
    if (!picking) { picker.replaceChildren(); return; }
    const types = await api("GET", "types");
    picker.replaceChildren(h("div.panel.cut.tab", { style: "margin-top:18px" }, section("WHAT KIND OF SYSTEM?"),
      h("div.types", types.map((t) => h("button.type.cut", { type: "button", onclick: (e) => act(e.currentTarget, async () => {
        const r = await api("POST", "systems", { type: t.type });
        await app.poll();
        app.go(`systems/${r.id}/setup`);
      }) }, icon(t.icon), h("span", h("b.disp", t.name), h("span.label", t.about)))))));
    picker.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  const on = app.O.systems.filter((x) => x.enabled).length;
  page(h("div.head", h("h1", "// SELECT SYSTEM"), h("span.label.grow", `${on} of ${app.O.systems.length} on. Open a grey one to turn it on.`),
    h("span.label.wide", "Press a tile's letter to open it")), grid, picker);
  refresh();
  return { refresh };
}

/* ---- One system --------------------------------------------------------- */

const TABS = [["status", "STATUS"], ["setup", "SETUP"], ["connect", "HOW TO CONNECT"]];
const RANGES = [["1h", "1H"], ["24h", "24H"], ["7d", "7D"], ["30d", "30D"]];
let range = "1h";       // remembered while the page is open, so every system opens on the range last used

async function one(id, tab, focus) {
  let S = await api("GET", `systems/${encodeURIComponent(id)}`);
  tab ||= S.missing.length || !S.enabled ? "setup" : "status";
  const top = h("div.panel.cut.tab"), body = h("div"), path = `systems/${encodeURIComponent(id)}`;
  let tabView = null;

  const reload = async () => { S = await api("GET", path); drawTop(); };
  const save = async (changes) => { S = await api("PUT", path, changes); await app.poll(); drawTop(); };

  function drawTop() {
    const me = S.nodes.find((n) => n.id === S.id);
    const line = S.state === "setup" ? `Fill in first: ${S.missing.join(", ")}`
      : S.state === "off" ? "Argus is not watching this system"
        : me ? `${me.headline}${me.headline ? "  //  " : ""}checked ${fmt.ago(me.ts)}` : "Waiting for the first answer";
    top.replaceChildren(
      h("div.top", icon(S.icon),
        h("div.grow", h("h1", S.name), h("p.label", S.about)),
        h("label.switch", h("input", {
          type: "checkbox", role: "switch", checked: S.enabled,
          onchange: async (e) => {
            const on = e.target.checked;
            await act(e.target, () => save({ enabled: on }));
            if (S.enabled !== on) e.target.checked = S.enabled;
            if (S.enabled && S.missing.length && tab !== "setup") app.go(`systems/${id}/setup`);
          },
        }), S.enabled ? "ON" : "OFF")),
      h("div.top", { style: "margin-top:18px" }, h("div.grow", state(S.state), h("p.label.msg", line))),
    );
  }

  const tabs = { status: statusTab, setup: setupTab, connect: connectTab };
  if (!tabs[tab]) tab = "status";
  page(h("div.head", h("a.btn.cut", { href: "#/systems" }, icon("back"), "SYSTEMS")), top,
    h("div.tabs", TABS.map(([k, t]) => h("a.btn.cut", { href: `#/systems/${id}/${k}`, "aria-current": k === tab ? "page" : null }, t))), body);
  drawTop();
  tabView = tabs[tab]();

  /* ---- STATUS: graphs, checks and the system's own sections ---- */

  function statusTab() {
    const blocks = new Map(), ranges = h("div.seg", { role: "group", "aria-label": "How far back the graphs go" }), list = h("div");
    let drawn = 0, loading = false;

    const drawRanges = () => ranges.replaceChildren(...RANGES.map(([k, t]) =>
      button(t, () => { range = k; drawRanges(); loadGraphs(true); }, "sm", { "aria-pressed": String(k === range) })));

    function block(n) {
      let b = blocks.get(n.id);
      if (!b) {
        b = { head: h("div.nhead"), graphs: h("div.graphs"), rest: h("div.rest"), boxes: new Map() };
        b.el = h("div.panel.cut.tab", { id: `node-${n.id}` }, b.head, b.graphs, b.rest);
        blocks.set(n.id, b);
      }
      b.head.replaceChildren(icon(n.icon), h("h2.disp", n.name), state(S.enabled ? n.state : "off"), h("span.label.grow", n.headline), h("span.label", `checked ${fmt.ago(n.ts)}`));
      for (const name of n.graphs) {
        if (!b.boxes.has(name)) { const box = h("div.gbox", h("h3", metric.title(name)), h("div.gslot")); b.boxes.set(name, box); b.graphs.append(box); }
      }
      for (const [name, box] of b.boxes) if (!n.graphs.includes(name)) { box.remove(); b.boxes.delete(name); }
      b.rest.replaceChildren(...[
        n.checks.length ? [section("CHECKS"), h("div.checks", n.checks.map((c) => h("div.check", state(c.status), h("span.msg", c.message))))] : [],
        n.sections.map(drawSection)].flat(3));
      return b.el;
    }

    function draw() {
      if (!S.nodes.length) {
        list.replaceChildren(h("div.panel.cut", h("p.empty", S.enabled ? "No answer yet. The first reading arrives within a poll or two." : "Turn this system on to start collecting readings.")));
        return;
      }
      const els = S.nodes.map(block);
      for (const [nid, b] of blocks) if (!S.nodes.some((n) => n.id === nid)) { b.el.remove(); blocks.delete(nid); }
      if (list.children.length !== els.length || els.some((el, i) => list.children[i] !== el)) list.replaceChildren(...els);
    }

    async function loadGraphs(force) {
      if (loading || (!force && (Date.now() - drawn < 30000 || list.querySelector(".graph:hover")))) return;
      loading = true; drawn = Date.now();
      const want = range;
      try {
        await Promise.all(S.nodes.flatMap((n) => n.graphs.map(async (name) => {
          const r = await api("GET", `nodes/${encodeURIComponent(n.id)}/history?metric=${encodeURIComponent(name)}&range=${want}`);
          if (want === range) blocks.get(n.id)?.boxes.get(name)?.lastChild.replaceChildren(graph(r.points, { name, range: want }));
        })));
      } catch { /* the next refresh tries again */ } finally { loading = false; }
    }

    body.replaceChildren(h("div.row", { style: "margin-bottom:18px" }, h("span.label", "Graphs show the last"), ranges,
      h("span.label.wide", "The line is the average. The band behind it runs from the lowest to the highest reading.")), list);
    drawRanges(); draw(); loadGraphs(true);
    if (focus) requestAnimationFrame(() => document.getElementById(`node-${focus}`)?.scrollIntoView({ block: "start", behavior: "smooth" }));
    return { refresh: () => { draw(); loadGraphs(false); } };
  }

  /* ---- SETUP: how to reach it, how often, and what counts as a problem ---- */

  function setupTab() {
    const name = h("input", { id: "s-name", value: S.name, maxlength: 40, spellcheck: "false" });
    const f = formFor(S.fields, S.config), out = h("div", { role: "status" });
    const say = (text, kind) => out.replaceChildren(h("div.say", { class: kind }, text));
    const store = async () => {
      const changes = {}, cfg = f.changes();
      if (name.value.trim() && name.value.trim() !== S.name) changes.name = name.value.trim();
      if (Object.keys(cfg).length) changes.config = cfg;
      if (Object.keys(changes).length) await save(changes);
      f.saved(S.config);
    };

    const t = S.thresholds, num = (id, value, max) => h("input", { type: "number", id, min: 0, max, step: "any", value, required: true });
    const lim = {
      cpu_warn: num("t-cw", t.cpu_warn, 100), cpu_hold: num("t-ch", t.cpu_hold / 60, 1440), mem_warn: num("t-mw", t.mem_warn, 100), mem_hold: num("t-mh", t.mem_hold / 60, 1440),
      disk_warn: num("t-dw", t.disk_warn, 100), disk_crit: num("t-dc", t.disk_crit, 100), temp_warn: num("t-tw", t.temp_warn, 150), temp_hold: num("t-th", t.temp_hold / 60, 1440),
    };
    const every = h("input", { type: "number", id: "s-every", min: 5, max: 3600, value: S.interval, required: true });
    const lab = (input, text) => h("label", { for: input.id }, text);
    const limit = (title, ...parts) => h("div.limit", h("span.lab", title), parts);

    const power = h("div");
    let sensor = null;
    const drawPower = (sensors) => {
      const known = sensors.map((x) => x.entity);
      sensor = sensors.length
        ? h("select", { id: "s-power" }, h("option", { value: "" }, "None"),
          [...new Set([...known, S.power_entity].filter(Boolean))].map((e) => h("option", { value: e }, known.includes(e) ? `${e}  (${fmt.watts(sensors.find((x) => x.entity === e).watts)})` : `${e}  (not reporting)`)))
        : h("input", { id: "s-power", placeholder: "sensor.server_plug_power", spellcheck: "false", autocapitalize: "off" });
      sensor.value = S.power_entity;
      power.replaceChildren(h("div.f", h("label", { for: "s-power" }, "Power sensor in Home Assistant"), sensor,
        h("p.help", sensors.length
          ? "Pick the metering plug this system is on. Its wall power then replaces any component figure."
          : "Home Assistant has not reported any power sensors yet. You can type the entity of a metering plug, or come back once HOME ASSISTANT is on.")));
    };
    drawPower([]);
    api("GET", "power-sensors").then(drawPower).catch(() => {});

    body.replaceChildren(
      h("div.panel.cut.tab", section("CONNECTION"),
        h("form", { onsubmit: (e) => { e.preventDefault(); act(e.submitter, async () => { await store(); toast("Saved"); }); } },
          h("div.f", h("label", { for: "s-name" }, "Name"), name, h("p.help", "Shown on the tile and in alerts.")),
          S.fields.length ? f.el : h("p.label", "This kind of system needs no connection settings."),
          h("div.row", h("button.btn.cut.go", { type: "submit" }, "SAVE"),
            button("SAVE AND TEST", (b) => act(b, async () => {
              await store();
              say("Testing...", "");
              try { say((await api("POST", `${path}/test`, {})).message, "ok"); } catch (e) { say(e.message, "bad"); }
            }))),
          out)),
      h("div.panel.cut.tab", section("POLLING AND LIMITS"),
        h("form", { onsubmit: (e) => {
          e.preventDefault();
          act(e.submitter, async () => {
            const th = Object.fromEntries(Object.entries(lim).map(([k, i]) => [k, Number(i.value) * (k.endsWith("_hold") ? 60 : 1)]));
            await save({ interval: Number(every.value), thresholds: th, power_entity: sensor.value.trim() });
            toast("Saved");
          });
        } },
          h("div.limit", lab(every, "Ask this system every"), every, h("span.label", "seconds")),
          h("div", { style: "display:grid;gap:12px" },
            limit("CPU", lab(lim.cpu_warn, "warn above"), lim.cpu_warn, "%", lab(lim.cpu_hold, "for"), lim.cpu_hold, "minutes"),
            limit("RAM", lab(lim.mem_warn, "warn above"), lim.mem_warn, "%", lab(lim.mem_hold, "for"), lim.mem_hold, "minutes"),
            limit("Disk", lab(lim.disk_warn, "warn above"), lim.disk_warn, "%", lab(lim.disk_crit, "critical above"), lim.disk_crit, "%"),
            limit("Temperature", lab(lim.temp_warn, "warn above"), lim.temp_warn, "C", lab(lim.temp_hold, "for"), lim.temp_hold, "minutes"),
            h("p.help", "A reading must stay over its limit for the whole time before it counts, and stay under it as long before it clears.")),
          power,
          h("div", h("button.btn.cut.go", { type: "submit" }, "SAVE")))),
      h("div.panel.cut", section("REMOVE"),
        h("div.row", h("p.label.grow", "Removes this system from Argus together with its history. Nothing changes on the system itself."),
          sureButton("REMOVE THIS SYSTEM", "SURE? ITS HISTORY GOES TOO", async () => {
            await api("DELETE", path);
            await app.poll();
            toast(`${S.name} removed`);
            app.go("systems");
          }, "no"))));
    return {};
  }

  function connectTab() {
    body.replaceChildren(h("div.panel.cut.tab", section("HOW TO CONNECT"),
      S.connect ? markdown(S.connect) : h("p.empty", app.O.demo ? "This is a made-up system, so there is nothing to connect." : "Nothing needs to be turned on at the other end.")));
    return {};
  }

  return {
    refresh: () => {
      const o = app.O.systems.find((x) => x.id === id);
      if (!o) return;
      const newer = o.nodes.length !== S.nodes.length || o.nodes.some((n) => S.nodes.find((x) => x.id === n.id)?.ts !== n.ts);
      if (o.state !== S.state || newer) reload().then(() => tabView?.refresh?.()).catch(() => {});
    },
  };
}

/* ---- The blocks a module describes -------------------------------------- */

const numeric = (v) => typeof v === "number" || /^-?[\d.,]+(\s?[^\s\d]{1,5})?$/.test(String(v));

function drawSection(sec) {
  let inner;
  if (sec.kind === "kv") {
    inner = h("div.kvs", sec.rows.map(([k, v]) => h("div.kv", h("span.label", k), h("span", String(v)))));
  } else if (sec.kind === "bars") {
    inner = h("div.bars", sec.rows.map(([label, pct, text]) => [
      h("span", label),
      h("div.meter", { class: pct >= 95 ? "bad" : pct >= 85 ? "warn" : "", role: "img", "aria-label": `${Math.round(pct)}% full` }, h("i", { style: `width:${Math.min(Math.max(pct, 0), 100)}%` })),
      h("span.label", `${Math.round(pct)}%${text ? `  ${text}` : ""}`)]));
  } else {
    const right = sec.columns.map((_, i) => { const cells = sec.rows.map((r) => r[i]).filter((v) => v !== "" && v != null); return cells.length > 0 && cells.every(numeric); });
    inner = h("div.scroll", h("table",
      h("thead", h("tr", sec.columns.map((c, i) => h("th", { class: right[i] ? "num" : "" }, c)))),
      h("tbody", sec.rows.map((r) => h("tr", r.map((v, i) => h("td", { class: right[i] ? "num" : "" }, v === "" || v == null ? h("span.label", "-") : String(v))))))));
  }
  return [section(sec.title), inner];
}

export const systems = (id, tab, focus) => (id ? one(id, tab, focus) : tiles());
