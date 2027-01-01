"""HOME ASSISTANT: the hub, its add-ons and its entities.

Two plain requests each poll, with a long-lived access token: GET /api/config and GET /api/states. On an
install with a Supervisor (Home Assistant OS) a WebSocket is kept open as well and asked for the host,
the core's statistics, the add-ons and the Supervisor's own health report. Everything is read-only:
the only WebSocket command used is "supervisor/api" with the method "get".

Processor, memory and temperature of the machine come from Home Assistant's System Monitor integration
when it is set up; without it the core's own figures are used and there is no temperature.

Every power sensor found is handed to the app, so any system's SETUP can point at a metering plug.
"""

import json
import ssl
from datetime import datetime

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from ..net import Problem, client, explain, record
from .base import Check, Field, Module, Node, Section, number

SHOWN_UNAVAILABLE = 20
WATTS = {"w": 1.0, "kw": 1000.0, "mw": 0.001}
MONITOR = {"processor_use": "cpu_pct", "memory_usage": "mem_pct", "memory_use_percent": "mem_pct", "processor_temperature": "temp_c",
           "disk_usage": "disk_pct", "disk_use_percent": "disk_pct"}


class Lost(Problem):
    """The WebSocket failed. A new connection may work."""


class Refused(Problem):
    """Home Assistant answered a command with an error."""

    def __init__(self, code: str, message: str):
        super().__init__(f"Home Assistant: {message}")
        self.code = code


def address(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    return url if "://" in url else f"http://{url}"


class Socket:
    """Home Assistant's WebSocket API, signed in and ready for commands."""

    def __init__(self, ctx):
        url, tls = address(ctx.cfg.get("url")), None
        if url.startswith("https://"):
            tls = ssl.create_default_context()
            if not ctx.cfg.get("verify"):
                tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE
        self.ctx, self.n = ctx, 0
        ctx.debug("Opening a WebSocket to Home Assistant; it is kept between polls")
        try:
            # legacy=True: the connection is kept between polls instead of living inside one "with" block
            self.ws = connect("ws" + url[4:] + "/api/websocket", ssl=tls, open_timeout=10, max_size=16 * 1024 * 1024, legacy=True)
            json.loads(self.ws.recv(timeout=10))  # Home Assistant speaks first
            self.ws.send(json.dumps({"type": "auth", "access_token": (ctx.cfg.get("token") or "").strip()}))
            answer = json.loads(self.ws.recv(timeout=10))
        except (OSError, WebSocketException, TimeoutError, ValueError) as e:
            raise Lost(explain(e, "Home Assistant's WebSocket")) from None
        if answer.get("type") != "auth_ok":
            self.close()
            raise Problem("Home Assistant refused the access token. Make a new long-lived token and enter it under SETUP.")

    def call(self, kind: str, timeout: float = 15, **kw):
        self.n += 1
        self.ctx.debug(f"Home Assistant command {kind} {kw.get('endpoint', '')}".rstrip())
        try:
            self.ws.send(json.dumps({"id": self.n, "type": kind, **kw}))
            while True:
                m = json.loads(self.ws.recv(timeout=timeout))
                if m.get("id") == self.n and m.get("type") == "result":
                    break
        except (OSError, WebSocketException, TimeoutError, ValueError) as e:
            raise Lost(f"The connection to Home Assistant was lost: {e or type(e).__name__}") from None
        record(f"ws {kind} {kw.get('endpoint', '')}", json.dumps(m, indent=1))
        if not m.get("success"):
            err = m.get("error") or {}
            raise Refused(str(err.get("code") or ""), str(err.get("message") or "the command failed"))
        return m.get("result")

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001 - closing a dead connection may fail, and that is fine
            pass


# ---- Reading answers: pure functions ---------------------------------------


def _entities(states) -> list[dict]:
    return [s for s in states or [] if isinstance(s, dict) and s.get("entity_id")]


def _value(s: dict) -> float | None:
    try:
        return float(s.get("state"))
    except (TypeError, ValueError):
        return None


def power_sensors(states) -> dict[str, float]:
    """Watts by entity id, for every power sensor that has a reading right now."""
    out = {}
    for s in _entities(states):
        a = s.get("attributes") or {}
        scale = WATTS.get(str(a.get("unit_of_measurement") or "").lower())
        if a.get("device_class") == "power" and scale and (v := _value(s)) is not None:
            out[s["entity_id"]] = round(v * scale, 3)
    return out


def system_monitor(states) -> dict:
    """Readings of the System Monitor integration: cpu_pct, mem_pct, temp_c, disk_pct and boot (a timestamp).

    Current installs name the sensors sensor.system_monitor_processor_use and so on; older ones leave out "system_monitor_".
    """
    out = {}
    for s in _entities(states):
        domain, _, name = s["entity_id"].partition(".")
        if domain != "sensor":
            continue
        name = name.removeprefix("system_monitor_")
        if name == "last_boot":
            try:
                out["boot"] = datetime.fromisoformat(str(s.get("state"))).timestamp()
            except ValueError:
                pass
            continue
        key = MONITOR.get(name) or next((k for n, k in MONITOR.items() if n.startswith("disk_") and name.startswith(n)), None)
        if key and key not in out and (v := _value(s)) is not None:
            out[key] = round(v, 1)
    return out


def health(resolution) -> Check | None:
    """The Supervisor's own verdict on the install."""
    if not isinstance(resolution, dict):
        return None
    unhealthy, unsupported = resolution.get("unhealthy") or [], resolution.get("unsupported") or []
    issues = [str(i.get("type") or "unknown") for i in resolution.get("issues") or [] if isinstance(i, dict)]
    if unhealthy:
        return Check("health", "warn", f"The Supervisor reports this install as unhealthy: {', '.join(map(str, unhealthy))}", 300)
    if issues:
        return Check("health", "warn", f"Home Assistant has {len(issues)} repair issue{'' if len(issues) == 1 else 's'}: {', '.join(issues)}", 300)
    if unsupported:
        return Check("health", "notice", f"The Supervisor reports this install as unsupported: {', '.join(map(str, unsupported))}")
    return Check("health", "ok", "No repair issues")


def summary(config: dict, states, host: dict | None, core: dict | None, addons: list | None, resolution: dict | None, now: float) -> Node:
    """One poll's answers as a tile. host, core, addons and resolution are None on an install without a Supervisor."""
    config, host, core = config or {}, host or {}, core or {}
    entities, monitor = _entities(states), system_monitor(states)
    m, checks, sections = {}, [], []

    for key, fallback in (("cpu_pct", core.get("cpu_percent")), ("mem_pct", core.get("memory_percent")), ("temp_c", None)):
        value = monitor.get(key, number(fallback))
        if value is not None:
            m[key] = round(value, 1)
    total, used = number(host.get("disk_total")), number(host.get("disk_used"))
    if total and used is not None:
        m["disk_pct"] = round(100 * used / total, 1)
    elif "disk_pct" in monitor:
        m["disk_pct"] = monitor["disk_pct"]
    boot = number(host.get("boot_timestamp"))
    boot = boot / 1e6 if boot else monitor.get("boot")  # the Supervisor counts in microseconds
    if boot and now >= boot:
        m["uptime_s"] = int(now - boot)

    gone = sorted(s["entity_id"] for s in entities if s.get("state") == "unavailable")
    waiting = sorted(([str((s.get("attributes") or {}).get("title") or (s.get("attributes") or {}).get("friendly_name") or s["entity_id"]),
                       str((s.get("attributes") or {}).get("installed_version") or ""), str((s.get("attributes") or {}).get("latest_version") or "")]
                      for s in entities if s["entity_id"].startswith("update.") and s.get("state") == "on"), key=lambda r: r[0].lower())
    m["unavailable"], m["updates"] = len(gone), len(waiting)

    version = str(config.get("version") or "")
    if config.get("recovery_mode") or config.get("safe_mode"):
        mode = "recovery mode" if config.get("recovery_mode") else "safe mode"
        checks.append(Check("core", "warn", f"Home Assistant is running in {mode}: integrations are not loaded", 300))
    elif config.get("state") == "RUNNING":
        checks.append(Check("core", "ok", f"Home Assistant {version} is running".replace("  ", " "), 300))
    elif config.get("state"):
        checks.append(Check("core", "warn", f"Home Assistant is not fully running: its state is {config['state']}", 300))
    if (verdict := health(resolution)) is not None:
        checks.append(verdict)

    addon_rows = []
    for a in sorted((a for a in addons or [] if isinstance(a, dict) and a.get("name")), key=lambda a: str(a["name"]).lower()):
        state = str(a.get("state") or "unknown")
        addon_rows.append([str(a["name"]), state, str(a.get("version") or ""), str(a.get("version_latest") or "") if a.get("update_available") else ""])
        if a.get("boot") == "auto" and state != "started":
            checks.append(Check(f"addon:{a.get('slug') or a['name']}", "warn", f"Add-on {a['name']} is set to start on boot but is {state}", 300))
    if waiting:
        checks.append(Check("update", "notice", f"{len(waiting)} update{' is' if len(waiting) == 1 else 's are'} waiting"))

    rows = [["Version", version], ["Operating system", str(host.get("operating_system") or "")], ["Hostname", str(host.get("hostname") or "")],
            ["Entities", str(len(entities)) if entities else ""]]
    if any(r[1] for r in rows):
        sections.append(Section("SYSTEM", "kv", rows=[r for r in rows if r[1]]))
    if addon_rows:
        sections.append(Section("ADD-ONS", "table", ["Name", "State", "Version", "Update"], addon_rows))
    if waiting:
        sections.append(Section("UPDATES", "table", ["What", "Installed", "Available"], waiting))
    if gone:
        shown = [[e] for e in gone[:SHOWN_UNAVAILABLE]]
        if len(gone) > SHOWN_UNAVAILABLE:
            shown.append([f"and {len(gone) - SHOWN_UNAVAILABLE} more"])
        sections.append(Section("UNAVAILABLE", "table", ["Entity"], shown))

    words = [f"{len(waiting)} update{'' if len(waiting) == 1 else 's'}" if waiting else "", f"{len(gone)} unavailable" if gone else ""]
    return Node(headline=", ".join(w for w in words if w) or "All entities available", metrics=m, checks=checks, sections=sections)


# ---- The module ------------------------------------------------------------


class HomeAssistant(Module):
    type, name, icon, hotkey, order = "homeassistant", "HOME ASSISTANT", "homeassistant", "H", 80
    about = "The hub, its add-ons and its entities"
    interval = 60
    fields = [
        Field("url", "Address", required=True, help="For example http://homeassistant.local:8123"),
        Field("token", "Long-lived access token", "password", required=True,
              help="In Home Assistant, click your name, open Security, and create one at the bottom. Use an administrator account."),
        Field("verify", "Check certificate", "bool", False),
    ]
    connect = """Argus reads Home Assistant with a long-lived access token. It never calls a service and never changes anything.

1. In Home Assistant, click your name at the bottom left and open the **Security** tab.
2. At the bottom, under **Long-lived access tokens**, press **Create token**, name it `Argus` and copy it. It is shown once.
   Use an **administrator** account: add-ons and host details are only shown to administrators.
3. Back here, enter the address and the token under SETUP and press SAVE AND TEST.

**For processor, memory and temperature of the machine,** add the **System Monitor** integration
(Settings > Devices & services > Add integration) and enable its "Processor use", "Memory usage",
"Processor temperature" and "Last boot" sensors. Without it Argus shows the figures of Home Assistant's own
process, and no temperature.

**Power for any system.** Argus reads every power sensor Home Assistant has. On any system's SETUP tab, put a
metering plug's entity (for example `sensor.rack_plug_power`) in "Power sensor in Home Assistant", and that
system shows true wall power."""

    def _client(self, ctx) -> httpx.Client:
        c = ctx.state.get("client")
        if c is None:
            headers = {"Authorization": f"Bearer {(ctx.cfg.get('token') or '').strip()}"}
            c = ctx.state["client"] = client(ctx, address(ctx.cfg.get("url")), verify=bool(ctx.cfg.get("verify")), headers=headers)
        return c

    def _http(self, ctx, path: str):
        try:
            r = self._client(ctx).get(path)
        except httpx.HTTPError as e:
            raise Problem(explain(e, "Home Assistant")) from None
        if r.status_code == 401:
            raise Problem("Home Assistant refused the access token. Make a new long-lived token and enter it under SETUP.")
        if r.status_code != 200:
            raise Problem(f"Home Assistant answered {r.status_code} for {path}. It may still be starting.")
        try:
            return r.json()
        except ValueError:
            raise Problem("The answer was not understood: this does not look like Home Assistant. Check the address.") from None

    def _ask(self, ctx, endpoint: str):
        """One read from the Supervisor over the kept WebSocket. A lost connection is replaced once."""
        for attempt in (1, 2):
            try:
                if "socket" not in ctx.state:
                    ctx.state["socket"] = Socket(ctx)
                return ctx.state["socket"].call("supervisor/api", endpoint=endpoint, method="get")
            except Lost:
                self._hang_up(ctx)
                if attempt == 2:
                    raise
                ctx.debug("The WebSocket to Home Assistant was lost; opening a new one")

    def _hang_up(self, ctx):
        if s := ctx.state.pop("socket", None):
            s.close()

    def _supervisor(self, ctx, config: dict) -> tuple[dict | None, dict | None, list | None, dict | None]:
        """Host, core statistics, add-ons and health report; all None where there is no Supervisor to ask."""
        if ctx.state.get("no_supervisor"):
            return None, None, None, None
        if "hassio" not in (config.get("components") or []):
            ctx.state["no_supervisor"] = True
            ctx.notice("This Home Assistant has no Supervisor (a container install), so add-ons and host details are not shown.")
            return None, None, None, None
        try:
            host, core = self._ask(ctx, "/host/info"), self._ask(ctx, "/core/stats")
            addons = (self._ask(ctx, "/addons") or {}).get("addons") or []
            resolution = self._ask(ctx, "/resolution/info")
            for a in addons:  # whether a stopped add-on should be running is only in its own details
                if isinstance(a, dict) and a.get("slug") and a.get("state") != "started":
                    a["boot"] = (self._ask(ctx, f"/addons/{a['slug']}/info") or {}).get("boot")
        except Refused as e:
            ctx.state["no_supervisor"] = True
            self._hang_up(ctx)
            why = "the access token must belong to an administrator" if e.code == "unauthorized" else str(e)
            ctx.notice(f"Add-ons and host details are not shown: {why}.")
            return None, None, None, None
        return host, core, addons, resolution

    def close(self, ctx):
        self._hang_up(ctx)
        if c := ctx.state.pop("client", None):
            c.close()

    def _read(self, ctx) -> tuple[dict, list, tuple]:
        config = self._http(ctx, "/api/config")
        if not isinstance(config, dict) or "version" not in config:
            raise Problem("The answer was not understood: this does not look like Home Assistant. Check the address.")
        states = self._http(ctx, "/api/states")
        return config, states if isinstance(states, list) else [], self._supervisor(ctx, config)

    def test(self, ctx):
        try:
            config, states, (_, _, addons, _) = self._read(ctx)
        finally:
            self.close(ctx)
        said = f"Connected to Home Assistant {config['version']}: {len(_entities(states))} entities, {len(power_sensors(states))} power sensors"
        return said + (f", {len(addons)} add-ons." if addons is not None else ". Add-ons and host details are not available with this install or token.")

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        config, states, (host, core, addons, resolution) = self._read(ctx)
        for entity, watts in power_sensors(states).items():
            ctx.app.power_sensors[entity] = (watts, now)
        return [summary(config, states, host, core, addons, resolution, now)]
