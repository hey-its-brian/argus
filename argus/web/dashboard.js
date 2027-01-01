import { spark } from "./charts.js";
import { POWER_SOURCES, app, fmt, h, icon, keyed, logLines, page, plural, section, state } from "./ui.js";

const dash = () => h("span.label", "-");

/** One cell of the table: the number, with the last hour drawn faintly behind it. */
function cell(text, ...sparks) {
  if (text == null) return h("td.num", dash());
  return h("td.num.sp", sparks.filter((x) => x), h("span", text));
}

function row(sys, n, sub) {
  const m = n.metrics, sp = n.spark ?? {}, off = !sys.enabled;
  const has = (k) => m[k] != null, pct = { min: 0, max: 100 };
  const up = h("td.num.wide", has("uptime_s") ? fmt.uptime(m.uptime_s) : dash());
  const name = h("td", h("a.sys", { href: `#/systems/${sys.id}/status/${encodeURIComponent(n.id)}`, class: sub ? "sub" : "" }, icon(n.icon), n.name));
  const status = h("td", state(off ? "off" : n.state), n.stale && h("span.age", { title: "No newer reading has arrived" }, fmt.ago(n.ts)));
  const bare = !has("cpu_pct") && !has("mem_pct") && !has("mem_used") && !has("disk_pct");
  if (off || bare) {
    return h("tr", { class: off ? "dead" : n.stale ? "stale" : "" }, name, status,
      h("td.label", { colspan: 5 }, off ? "" : n.headline), h("td.wide"), up);
  }
  const net = has("net_rx_bps") && has("net_tx_bps");
  return h("tr", { class: n.stale ? "stale" : "", title: n.headline },
    name, status,
    cell(has("cpu_pct") ? fmt.pct(m.cpu_pct) : null, spark(sp.cpu_pct, pct)),
    cell(has("mem_pct") ? fmt.pct(m.mem_pct) : has("mem_used") ? fmt.bytes(m.mem_used) : null, spark(sp.mem_pct, pct)),
    cell(has("disk_pct") ? fmt.pct(m.disk_pct) : null),
    cell(has("temp_c") ? fmt.temp(m.temp_c) : null, spark(sp.temp_c)),
    cell(net ? fmt.ratePair(m.net_rx_bps, m.net_tx_bps) : null, spark(sp.net_rx_bps, { min: 0 }), spark(sp.net_tx_bps, { min: 0, cls: "two" })),
    h("td.num.sp.wide", { title: has("power_w") ? POWER_SOURCES[n.power_source] ?? "" : null }, has("power_w") ? [spark(sp.power_w), h("span", fmt.watts(m.power_w))] : dash()),
    up);
}

function verdict(O) {
  const on = O.systems.filter((x) => x.enabled), setup = on.filter((x) => x.state === "setup");
  if (!on.length) return ["NOTHING IS ON", "warn", "Open SYSTEMS and pick the first one to set up"];
  if (O.problems.length) {
    return [plural(O.problems.length, "PROBLEM"), O.status === "crit" ? "bad" : "warn", [...new Set(O.problems.map((p) => p.name))].join(", ")];
  }
  if (O.status !== "ok") return [O.status === "crit" ? "CRITICAL" : "WARNING", O.status === "crit" ? "bad" : "warn", "A system is not answering"];
  if (setup.length) return [`${setup.length} TO SET UP`, "warn", setup.map((x) => x.name).join(", ")];
  return ["ALL NOMINAL", "ok", `${plural(on.length, "system")} answering`];
}

export function dashboard() {
  const time = h("div.clock"), date = h("div.day"), rest = h("div"), right = h("div"), tbody = h("tbody"), recent = h("div");
  const tickClock = () => {
    const now = Date.now() / 1000;
    time.replaceChildren(fmt.clock(now), h("small", fmt.date(now, { second: "2-digit" }).padStart(2, "0")));
    date.textContent = fmt.date(now, { weekday: "long", day: "numeric", month: "short", year: "numeric" }).toUpperCase();
  };
  const kv = (label, value, cls = "label") => h("div.kv", h("span", label), h("span", { class: cls }, value));
  const refresh = () => {
    const O = app.O, [big, cls, small] = verdict(O), net = O.internet, loss = net?.loss_pct ?? 0;
    const sig = JSON.stringify([big, cls, small, net, O.power, O.problems.map((p) => [p.id, p.message, fmt.span(O.now - p.opened)])]);
    if (sig !== rest.dataset.sig) rest.replaceChildren(
      h("section", h("h2", "STATUS"), h("div.verdict", { class: cls }, big), h("p.label", small)),
      h("section", h("h2", "INTERNET"), net ? [
        net.latency_ms != null && kv("Gateway", `${Math.round(net.latency_ms)} ms`),
        kv("Loss", `${loss < 10 ? loss.toFixed(1) : Math.round(loss)}%`, loss >= 5 ? "bad" : loss > 0 ? "warn" : "label"),
        net.rx_bps != null && kv("In", fmt.rate(net.rx_bps)),
        net.tx_bps != null && kv("Out", fmt.rate(net.tx_bps)),
      ] : h("p.label", "No firewall is reporting yet")),
      h("section", h("h2", "POWER"), O.power.parts.length ? [
        h("div.verdict", fmt.watts(O.power.watts)),
        h("p.label", { style: "margin-bottom:8px" }, `Across ${plural(O.power.parts.length, "system")} that report it`),
        O.power.parts.map((p) => h("div.kv", { title: POWER_SOURCES[p.source] ?? "" }, h("span", p.name, p.source && h("span.src", p.source.toUpperCase())), h("span.label", fmt.watts(p.watts)))),
      ] : h("p.label", "Nothing reports power yet")),
      h("section", h("h2", "OPEN PROBLEMS"), O.problems.length
        ? O.problems.map((p) => h("a.prob", { href: `#/systems/${p.system}/status/${encodeURIComponent(p.node)}`, class: p.status === "warn" ? "warn" : "bad" },
          h("div.kv", h("span", p.name), h("span.label", fmt.span(O.now - p.opened))), h("p", p.message)))
        : h("p.label", "None")),
    );
    rest.dataset.sig = sig;
    const waiting = (sys) => ({ id: sys.id, name: sys.name, icon: sys.icon, state: sys.state, metrics: {},
      headline: sys.state === "setup" ? "Open it to finish setting it up" : sys.state === "waiting" ? "Waiting for the first answer" : "" });
    const items = O.systems.flatMap((sys) => (sys.nodes.length ? sys.nodes : [waiting(sys)]).map((n) => ({ sys: { id: sys.id, enabled: sys.enabled }, n, sub: n.id !== sys.id, age: n.stale ? Math.floor(O.now / 30) : 0 })));
    keyed(tbody, items, (it) => it.n.id, (it) => row(it.sys, it.n, it.sub));
    recent.replaceChildren(O.recent.length ? logLines(O.recent) : h("p.empty", "Nothing out of the ordinary has happened yet."));
  };
  right.append(
    h("div.panel.cut.tab", section("SYSTEM STATUS"), h("div.scroll", h("table.grid",
      h("thead", h("tr", h("th", "System"), h("th", "Status"), h("th.num", "CPU"), h("th.num", "RAM"), h("th.num", "Disk"), h("th.num", "Temp"),
        h("th.num", "Net in/out"), h("th.num.wide", "Power"), h("th.num.wide", "Up"))),
      tbody))),
    h("div.panel.cut.tab", section("RECENT NOTICES AND WARNINGS"), recent));
  page(h("div.head", h("h1", "// DASHBOARD"), h("span.label", "Each number has the last hour drawn behind it. A dash means the system cannot report that.")),
    h("div.dash", h("div.livep.cut.tab", time, date, rest), right));
  tickClock(); refresh();
  const timer = setInterval(tickClock, 1000);
  return { refresh, leave: () => clearInterval(timer) };
}
