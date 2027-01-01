import { fmt, metric, s } from "./ui.js";

/** Cut a list into runs, starting a new run wherever `gap(previous, current)` says the line should break. */
function runs(items, gap) {
  const out = [];
  let run = null, last = null;
  for (const it of items) {
    if (it == null) { run = null; last = null; continue; }
    if (!run || (last && gap(last, it))) { run = []; out.push(run); }
    run.push(it); last = it;
  }
  return out;
}

const path = (pts) => pts.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)} ${y.toFixed(1)}`).join("");

/**
 * A small line with no axes, stretched to fill whatever box it is put in. The line breaks at null.
 * A percentage is always drawn against 0 to 100, so a quiet CPU looks quiet.
 */
export function spark(values, { width = 100, height = 30, min, max, cls = "" } = {}) {
  const svg = s("svg", { viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none", class: `spark ${cls}`, "aria-hidden": "true" });
  const real = (values ?? []).filter((v) => v != null);
  if (real.length < 2) return svg;
  let lo = min ?? Math.min(...real), hi = max ?? Math.max(...real);
  if (min == null && max == null) {  // free scale: keep small ripples small
    const room = Math.max(hi - lo, Math.abs(hi) * 0.25, 1e-9);
    lo = Math.max(lo - (room - (hi - lo)) / 2, Math.min(0, lo)); hi = lo + room;
  }
  const step = width / (values.length - 1), y = (v) => height - 2 - ((Math.min(Math.max(v, lo), hi) - lo) / (hi - lo || 1)) * (height - 4);
  const pts = values.map((v, i) => (v == null ? null : [i * step, y(v)]));
  for (const run of runs(pts, () => false)) {
    if (run.length < 2) continue;
    svg.append(
      s("path", { class: "area", d: `${path(run)}L${run.at(-1)[0].toFixed(1)} ${height}L${run[0][0].toFixed(1)} ${height}Z` }),
      s("path", { class: "line", d: path(run) }));
  }
  return svg;
}

/** Round a range outward to friendly numbers and return the tick values inside it. */
function ticks(lo, hi, about = 4) {
  const raw = (hi - lo) / about || 1, mag = 10 ** Math.floor(Math.log10(raw)), n = raw / mag;
  const step = (n >= 5 ? 10 : n >= 2.5 ? 5 : n >= 1.5 ? 2.5 : n >= 1 ? 2 : 1) * mag;
  const first = Math.floor(lo / step) * step, out = [];
  for (let v = first; v < hi + step * 0.999; v += step) out.push(Math.abs(v) < step / 1e6 ? 0 : v);
  return out;
}

const RANGES = { "1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };

/**
 * One metric over time. `points` is [[ts, average, lowest, highest], ...]. Draws the average as a line over a band
 * from lowest to highest, with a value axis, a time axis and a readout that follows the pointer.
 */
export function graph(points, { name, range = "1h", now = Date.now() / 1000 } = {}) {
  const W = 420, H = 170, L = 60, R = 10, T = 24, B = 22, kind = metric.kind(name), say = (v) => metric.text(name, v);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "graph", role: "img", "aria-label": `${metric.title(name)} over the last ${range}` });
  const from = now - RANGES[range], readout = s("text", { x: W - R, y: 14, class: "read", "text-anchor": "end" });
  svg.append(readout);
  if (!points.length) {
    svg.append(s("text", { x: W / 2, y: H / 2, "text-anchor": "middle" }, "No readings in this range yet"));
    return svg;
  }

  // The value axis. Percentages keep the full 0 to 100; everything else starts at zero unless it sits far above it.
  let lo = Math.min(...points.map((p) => p[2])), hi = Math.max(...points.map((p) => p[3]));
  if (kind === "pct") { lo = 0; hi = 100; } else {
    if (lo >= 0 && lo < hi * 0.6) lo = 0;
    if (hi - lo < Math.abs(hi) * 0.05 || hi === lo) { const pad = Math.max(Math.abs(hi) * 0.05, 0.5); lo -= lo === 0 ? 0 : pad; hi += pad; }
  }
  const marks = ticks(lo, hi, 3);
  lo = marks[0]; hi = marks.at(-1);
  const x = (ts) => L + ((ts - from) / (now - from)) * (W - L - R), y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
  for (const v of marks) {
    svg.append(s("line", { class: "gridl", x1: L, x2: W - R, y1: y(v), y2: y(v) }), s("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end" }, say(v)));
  }

  // The time axis.
  const label = (ts) => (range === "1h" || range === "24h" ? fmt.clock(ts) : fmt.date(ts, { month: "short", day: "numeric" }));
  for (let i = 0; i <= 4; i++) {
    const ts = from + ((now - from) * i) / 4;
    svg.append(s("text", { x: x(ts), y: H - 6, "text-anchor": i === 0 ? "start" : i === 4 ? "end" : "middle" }, i === 4 ? "now" : label(ts)));
  }

  // A hole in the readings (Argus was off, the system was down) breaks the line instead of being drawn across.
  const gaps = points.slice(1).map((p, i) => p[0] - points[i][0]).sort((a, b) => a - b), usual = gaps[Math.floor(gaps.length / 2)] ?? 0;
  const shown = points.filter((p) => p[0] >= from);
  for (const run of runs(shown, (a, b) => usual && b[0] - a[0] > usual * 2.5)) {
    const top = run.map((p) => [x(p[0]), y(p[3])]), bottom = run.map((p) => [x(p[0]), y(p[2])]).reverse();
    if (run.length > 1) svg.append(s("path", { class: "band", d: `${path(top)}L${path(bottom).slice(1)}Z` }), s("path", { class: "line", d: path(run.map((p) => [x(p[0]), y(p[1])])) }));
    else svg.append(s("circle", { class: "dot", cx: x(run[0][0]), cy: y(run[0][1]), r: 2 }));
  }

  // The readout: the newest value until the pointer is over the graph, then the value under it.
  const rule = s("line", { class: "rule", y1: T, y2: H - B, visibility: "hidden" }), dot = s("circle", { class: "dot", r: 3.5, visibility: "hidden" });
  const rest = () => {
    const p = shown.at(-1);
    readout.textContent = p ? `now ${say(p[1])}` : "";
    rule.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden");
  };
  const point = (e) => {
    if (!shown.length) return;
    const box = svg.getBoundingClientRect(), at = from + (((e.clientX - box.left) / box.width) * W - L) / (W - L - R) * (now - from);
    const p = shown.reduce((best, q) => (Math.abs(q[0] - at) < Math.abs(best[0] - at) ? q : best));
    const spread = say(p[2]) === say(p[3]) ? "" : `  (${say(p[2])} to ${say(p[3])})`;
    readout.textContent = `${range === "1h" || range === "24h" ? fmt.clock(p[0]) : fmt.stamp(p[0]).slice(0, -3)}  ${say(p[1])}${spread}`;
    for (const el of [rule, dot]) el.setAttribute("visibility", "visible");
    rule.setAttribute("x1", x(p[0])); rule.setAttribute("x2", x(p[0]));
    dot.setAttribute("cx", x(p[0])); dot.setAttribute("cy", y(p[1]));
  };
  svg.append(rule, dot);
  svg.addEventListener("pointermove", point);
  svg.addEventListener("pointerleave", rest);
  rest();
  return svg;
}
