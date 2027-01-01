import { act, api, app, button, h, logLines, page, section } from "./ui.js";

const LEVELS = [["warning", "WARNING"], ["notice", "NOTICE +"], ["info", "INFO +"], ["debug", "DEBUG (ALL)"]];
const PAGE = 200;

/** The event log, newest first. New lines arrive on their own while the first page is showing. */
export function events(level, system = "") {
  if (!LEVELS.some(([k]) => k === level)) level = "info";
  let rows = [], more = true, busy = false;
  const list = h("div"), foot = h("div", { style: "margin-top:14px" }), bar = h("div.row", { style: "margin-bottom:16px" });
  const query = (extra) => new URLSearchParams({ level, system, limit: PAGE, ...extra }).toString();

  const draw = () => {
    list.replaceChildren(rows.length ? logLines(rows) : h("p.empty", "Nothing in the log matches."));
    foot.replaceChildren(more && rows.length ? button("OLDER", (b) => act(b, older)) : "");
  };
  const load = async () => { rows = await api("GET", `log?${query()}`); more = rows.length === PAGE; draw(); };
  const older = async () => { const r = await api("GET", `log?${query({ before: rows.at(-1).id })}`); more = r.length === PAGE; rows.push(...r); draw(); };
  const newer = async () => {
    if (busy) return;
    busy = true;
    const asked = `${level}/${system}`;
    try {
      const top = rows[0]?.id ?? 0, fresh = (await api("GET", `log?${query()}`)).filter((r) => r.id > top);
      if (fresh.length && asked === `${level}/${system}`) { rows = [...fresh, ...rows]; draw(); }
    } catch { /* the next poll tries again */ } finally { busy = false; }
  };

  const levels = h("div.seg", { role: "group", "aria-label": "Show this level and everything above it" });
  const drawLevels = () => levels.replaceChildren(...LEVELS.map(([k, t]) =>
    button(t, () => { level = k; drawLevels(); act(null, load); }, "sm", { "aria-pressed": String(k === level) })));
  drawLevels();
  const pick = h("select.short", { "aria-label": "System", onchange: (e) => { system = e.target.value; act(null, load); } },
    h("option", { value: "" }, "All systems"), h("option", { value: "argus" }, "Argus itself"),
    app.O.systems.map((x) => h("option", { value: x.id }, x.name)));
  pick.value = system;
  bar.append(levels, pick);

  page(h("div.head", h("h1", "// EVENTS"), h("span.label", "INFO is what worked. NOTICE is anything out of the ordinary. WARNING is every problem. DEBUG is everything.")),
    h("div.panel.cut.tab", section("EVENTS"), bar, list, foot));
  act(null, load);
  return { refresh: newer };
}
