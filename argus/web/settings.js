import { act, api, app, applyLook, button, h, page, section, sureButton, toast } from "./ui.js";

const DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"];  // the server counts Monday as day 0

export async function settings() {
  let C = await api("GET", "settings");
  const save = async (x, msg = "Saved") => { C = await api("PUT", "settings", x); applyLook(C); toast(msg); };
  const field = (label, input, help) => { input.id ||= `s-${label.replace(/\W/g, "")}`; return h("div.f", h("label", { for: input.id }, label), input, help && h("p.help", help)); };
  const pick = (value, options, onchange) => { const el = h("select.short", { onchange }, options.map(([v, t]) => h("option", { value: v }, t))); el.value = value; return el; };
  const toggle = (label, on, help) => { const i = h("input", { type: "checkbox", role: "switch", checked: on }); return [i, h("div.f", h("label.switch", i, label), help && h("p.help", help))]; };
  const form = (fn, ...kids) => h("form", { onsubmit: (e) => { e.preventDefault(); act(e.submitter, fn); } }, kids, h("div", h("button.btn.cut.go", { type: "submit" }, "SAVE")));
  const panel = (t, ...kids) => h("div.panel.cut.tab", section(t), kids);
  const whole = (value, min, max) => h("input", { type: "number", min, max, step: 1, value, required: true });

  // Alerts
  const url = h("input", { value: C.alerts.url, spellcheck: "false", placeholder: "https://" });
  const token = h("input", { type: "password", autocomplete: "new-password", placeholder: C.alert_token ? "Saved. Type to replace it." : "" });
  const least = pick(C.alerts.min_level, [["warn", "Warnings and critical problems"], ["crit", "Only critical problems"]]);
  const alertRest = h("div", { style: "display:grid;gap:20px" },
    field("Address", url, "ntfy: the topic, such as https://ntfy.sh/my-topic. Discord: the webhook of a channel."),
    field("Access token", token, "Only if the address needs one."), field("Send", least));
  const kind = pick(C.alerts.kind, [["off", "Nowhere"], ["ntfy", "ntfy"], ["discord", "Discord"], ["webhook", "Another webhook (JSON)"]], () => { alertRest.hidden = kind.value === "off"; });
  alertRest.hidden = kind.value === "off";
  const saveAlerts = async () => {
    await save({ alerts: { kind: kind.value, url: url.value, min_level: least.value }, ...(token.value && { alert_token: token.value }) });
    token.value = ""; token.placeholder = C.alert_token ? "Saved. Type to replace it." : "";
  };

  // Quiet windows
  let quiet = C.quiet.map((w) => ({ ...w, days: [...w.days] }));
  const windows = h("div", { style: "display:grid;gap:12px" });
  const drawQuiet = () => windows.replaceChildren(...(quiet.length ? quiet.map((w, i) => h("div.quiet",
    h("div.seg", { role: "group", "aria-label": "Days this window starts on" }, DAYS.map((d, n) => button(d, () => {
      w.days = w.days.includes(n) ? w.days.filter((x) => x !== n) : [...w.days, n].sort(); drawQuiet();
    }, "sm", { "aria-pressed": String(w.days.includes(n)) }))),
    h("label", { for: `q-s${i}` }, "from"), h("input", { type: "time", id: `q-s${i}`, value: w.start, required: true, onchange: (e) => { w.start = e.target.value; } }),
    h("label", { for: `q-e${i}` }, "until"), h("input", { type: "time", id: `q-e${i}`, value: w.end, required: true, onchange: (e) => { w.end = e.target.value; } }),
    button("REMOVE", () => { quiet.splice(i, 1); drawQuiet(); }, "sm no"))) : [h("p.label", "No quiet windows. Alerts go out at any hour.")]));
  drawQuiet();
  const saveQuiet = async () => {
    if (quiet.some((w) => !w.days.length)) throw new Error("Pick at least one day for every window");
    if (quiet.some((w) => w.start === w.end)) throw new Error("A window cannot start and end at the same time");
    await save({ quiet });
    quiet = C.quiet.map((w) => ({ ...w, days: [...w.days] })); drawQuiet();
  };

  // History and the event log
  const raw = whole(C.raw_hours, 1, 168), roll = whole(C.rollup_days, 1, 365), logDays = whole(C.log_days, 1, 3650);
  const [dbg, dbgBox] = toggle("Record debug messages", C.log_debug, "Everything Argus does, including each poll. Passwords are never written to the log.");

  // SSH
  const hosts = h("div");
  const drawHosts = () => hosts.replaceChildren(...(C.ssh_hosts.length ? C.ssh_hosts.map((x) => h("div.kv", h("span", x), sureButton("FORGET", "SURE?", async () => {
    await api("DELETE", `ssh/${encodeURIComponent(x)}`); C = await api("GET", "settings"); drawHosts();
  }))) : [h("p.label", "None yet")]));
  drawHosts();

  // Style
  const colors = [["NETRUNNER", "#00f0ff"], ["ARASAKA", "#ff2a6d"], ["NOMAD", "#f3e600"], ["MILITECH", "#39ff14"]], look = h("div.seg");
  const drawLook = () => look.replaceChildren(...colors.map(([n, c], i) => button([h("span", { style: `width:14px;height:14px;background:${c}` }), n], (b) => act(b, async () => { await save({ accent: i }); drawLook(); }), "", { "aria-pressed": String(C.accent === i) })));
  drawLook();
  const fx = h("input", { type: "checkbox", role: "switch", checked: C.effects, onchange: (e) => act(e.target, () => save({ effects: e.target.checked })) });

  // Password
  const cur = h("input", { type: "password", autocomplete: "current-password", required: true }), neu = h("input", { type: "password", autocomplete: "new-password", minlength: 8, required: true });

  page(h("div.head", h("h1", "// SETTINGS"), h("span.label", `Argus ${C.version}${C.demo ? ", demo lab" : ""}`)),
    panel("ALERTS",
      h("p.help", { style: "margin-bottom:16px;max-width:860px" }, "An alert goes out once when a problem opens and once when it clears, never in between. The Mac menu bar app shows the same problems, and is the one that notices when Argus itself stops answering."),
      form(saveAlerts, field("Tell me on", kind), alertRest),
      h("div", { style: "margin-top:14px" }, button("SAVE AND SEND A TEST", (b) => act(b, async () => { await saveAlerts(); const r = await api("POST", "settings/test-alert"); toast(r.message, r.ok ? "ok" : "bad"); })))),
    panel("QUIET WINDOWS",
      h("p.help", { style: "margin-bottom:16px;max-width:860px" }, "For planned work, such as the night Soteria stops containers to back them up. Inside a window the page and EVENTS still show every change, but no alert is sent unless the problem is still open when the window ends. A window that ends earlier than it starts runs past midnight."),
      h("form", { style: "max-width:none", onsubmit: (e) => { e.preventDefault(); act(e.submitter, saveQuiet); } }, windows,
        h("div.row", button("ADD A WINDOW", () => { quiet.push({ days: [6], start: "02:30", end: "04:30" }); drawQuiet(); }), h("button.btn.cut.go", { type: "submit" }, "SAVE")))),
    panel("HISTORY", form(() => save({ raw_hours: Number(raw.value), rollup_days: Number(roll.value) }),
      field("Hours to keep every reading", raw, "After that, readings are kept as 5-minute averages with their lowest and highest values."),
      field("Days to keep the 5-minute averages", roll))),
    panel("EVENT LOG", form(() => save({ log_debug: dbg.checked, log_days: Number(logDays.value) }), dbgBox, field("Days to keep events", logDays))),
    panel("SSH", h("div", { style: "display:grid;gap:14px;max-width:900px" },
      h("p", "Argus signs in to pfSense and to the Mac over SSH with this key. Add this line to ", h("span", { class: "accent" }, "~/.ssh/authorized_keys"), " on that machine (on pfSense: System, User Manager, the user's Authorized SSH Keys):"),
      h("pre.key", C.ssh_key),
      h("div", button("COPY", async () => {
        try { await navigator.clipboard.writeText(C.ssh_key); toast("Copied"); }
        catch { getSelection().selectAllChildren(document.querySelector("pre.key")); toast("Selected. Press Cmd+C to copy."); }
      }, "sm")),
      h("p", "Machines Argus remembers:"), hosts)),
    panel("STYLE", h("div", { style: "display:grid;gap:18px" }, look, h("label.switch", fx, "Scanlines and text effects"))),
    panel("ACCOUNT", form(async () => { await api("POST", "password", { current: cur.value, new: neu.value }); cur.value = neu.value = ""; toast("Password changed. Other devices were signed out."); }, field("Current password", cur), field("New password", neu)),
      h("div", { style: "margin-top:18px" }, button("SIGN OUT", (b) => act(b, async () => { await api("POST", "logout"); app.gate(); })))));
  return {};
}
