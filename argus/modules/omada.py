"""OMADA: the controller and the switches and access points it manages, through the controller's Open API.

Argus signs in as an Open API app in client credentials mode with a viewer role, so it can read and nothing else.
The token lasts two hours; it is kept in ctx.state and replaced a minute before it runs out. Only GET requests
are sent, apart from asking for the token.

The controller answers HTTP 200 for nearly everything and puts the real outcome in "errorCode", so every
answer is checked there. Written against controller 5.15; the port and client field names are read loosely
because they have moved between controller versions.
"""

import re
import time
from collections import Counter

import httpx

from ..net import Problem, client, explain
from .base import Check, Field, Module, Node, Section, number, speed

STATES = {0: "disconnected", 1: "connected", 2: "pending", 3: "heartbeat missed", 4: "isolated"}
PENDING = 2
SPEEDS = {1: "10 Mb", 2: "100 Mb", 3: "1000 Mb", 4: "2.5 Gb", 5: "10 Gb", 6: "5 Gb"}
BANDS = {0: "2.4 GHz", 1: "5 GHz", 2: "5 GHz (2)", 3: "6 GHz"}
ICONS = {"switch": "switch", "ap": "ap", "gateway": "firewall"}
ORDER = {"gateway": 0, "switch": 1, "ap": 2}
TOKEN_ERRORS = (-44112, -44113)  # the token ran out, or is not known
BAD_SECRET = -44106
DEFAULT_PORT_NAME = re.compile(r"^(port|lag)?\s*\d+$", re.I)

# ---- Reading answers: pure functions ---------------------------------------


def key(mac) -> str:
    """A MAC address as a tile key: lower case with dashes."""
    return str(mac or "").strip().lower().replace(":", "-")


def uptime(value) -> int | None:
    """Seconds from the controller's "19day(s) 4h 12m 7s", or from a plain number."""
    if (n := number(value)) is not None:
        return int(n)
    found = re.findall(r"(\d+)\s*(day|h|m|s)", str(value or ""))
    if not found:
        return None
    size = {"day": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * size[unit] for n, unit in found)


def flat_ports(answer) -> list[dict]:
    """A switch's ports as flat dicts. The status numbers may sit beside the settings or inside "portStatus"."""
    if isinstance(answer, dict):
        answer = answer.get("data") if "data" in answer else answer.get("portList")
    if not isinstance(answer, list):
        return []
    return [{**p, **(p.get("portStatus") if isinstance(p.get("portStatus"), dict) else {})} for p in answer if isinstance(p, dict)]


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _name(thing: dict) -> str:
    return str(thing.get("name") or thing.get("hostName") or thing.get("mac") or "").strip()


def _firmware(device: dict) -> str:
    return str(device.get("firmwareVersion") or "").split(" ")[0]


def _sorted(devices: list[dict]) -> list[dict]:
    return sorted(devices, key=lambda d: (ORDER.get(d.get("type"), 9), _name(d).lower()))


def device_node(device: dict, ports: list | None, clients: list, rates: dict | None = None, feed: dict | None = None,
                plugged: dict | None = None) -> Node:
    """One switch or access point as a tile.

    ports: the switch's own ports from flat_ports, or None. rates: port number -> (bits in, bits out per second).
    feed: for a device plugged into a managed switch, that port's {"watts", "rx_bps", "tx_bps"} seen from the device.
    plugged: port number -> name of the Omada device plugged in there.
    """
    mac, kind, name = key(device.get("mac")), device.get("type") or "", _name(device)
    rates, plugged = rates or {}, plugged or {}
    node = Node(key=mac, name=name, icon=ICONS.get(kind, "server"))
    state = STATES.get(device.get("status"), "unknown")
    if state != "connected":
        node.headline = "Not connected"
        node.checks.append(Check("connected", "crit", f"{name} is not connected to the controller ({state})", 120))
        return node
    node.checks.append(Check("connected", "ok", "Connected to the controller"))
    if device.get("needUpgrade") is True:
        node.checks.append(Check("firmware", "notice", f"A firmware update is available (this is {_firmware(device) or 'unknown'})"))

    m = node.metrics
    for name_, value in (("cpu_pct", number(device.get("cpuUtil"))), ("mem_pct", number(device.get("memUtil")))):
        if value is not None:
            m[name_] = round(value, 1)
    if (up := uptime(device.get("uptime"))) is not None:
        m["uptime_s"] = up

    if kind == "ap":
        mine = [c for c in clients if key(c.get("apMac")) == mac]
    else:
        mine = [c for c in clients if not c.get("wireless") and key(c.get("switchMac") or c.get("gatewayMac")) == mac]
    m["clients"] = len(mine)
    node.headline = plural(len(mine), "client")

    if feed:
        if (watts := number(feed.get("watts"))) is not None and watts > 0:
            m["power_w"], node.power_source = round(watts, 1), "poe"
        if feed.get("rx_bps") is not None and feed.get("tx_bps") is not None:
            m["net_rx_bps"], m["net_tx_bps"] = round(feed["rx_bps"]), round(feed["tx_bps"])

    numbered = sorted((p for p in ports or [] if number(p.get("port")) is not None), key=lambda p: p["port"])
    if numbered:
        wired = {}
        for c in mine:
            wired.setdefault(c.get("port"), []).append(_name(c))
        rows, up_count, poe, has_poe = [], 0, 0.0, False
        for p in numbered:
            n, link = int(p["port"]), p.get("linkStatus") == 1
            up_count += link
            watts = number(p.get("poePower"))
            has_poe = has_poe or p.get("poe") is True or watts is not None
            poe += watts or 0.0
            label = str(p.get("name") or "").strip()
            if DEFAULT_PORT_NAME.match(label) or not label:
                on_port = wired.get(n, [])
                label = plugged.get(n) or (on_port[0] if len(on_port) == 1 else plural(len(on_port), "client") if on_port else "")
            flow = [speed(rates[n][0]), speed(rates[n][1])] if n in rates else ["", ""]
            rows.append([str(n), label, SPEEDS.get(p.get("linkSpeed"), "up") if link else "down", f"{watts:.1f}" if watts else "", *flow])
        node.headline = f"{up_count} of {len(numbered)} ports up"
        if has_poe:
            m["poe_w"] = round(poe, 1)
            node.headline += f", {poe:.1f} W PoE"
        if rates:
            m["net_rx_bps"], m["net_tx_bps"] = round(sum(r for r, _ in rates.values())), round(sum(t for _, t in rates.values()))
        node.sections.append(Section("PORTS", "table", ["Port", "Name", "Link", "PoE W", "In", "Out"], rows))

    if kind == "ap" and mine:
        radios = {}
        for c in mine:
            radios.setdefault(c.get("radioId"), []).append(c.get("channel"))
        band = lambda r: BANDS.get(r, "")  # noqa: E731
        rows = []
        for r, channels in sorted(radios.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
            usual = Counter(ch for ch in channels if ch is not None).most_common(1)  # the channel most of its clients report
            rows.append([band(r) or "unknown", str(usual[0][0]) if usual else "", len(channels)])
        node.sections.append(Section("RADIOS", "table", ["Band", "Channel", "Clients"], rows))
        signal = lambda c: f"{int(c['rssi'])} dBm" if number(c.get("rssi")) is not None else ""  # noqa: E731
        listed = sorted(mine, key=lambda c: _name(c).lower())[:60]
        node.sections.append(Section("CLIENTS", "table", ["Client", "Network", "Band", "Signal"],
                                     [[_name(c), str(c.get("ssid") or ""), band(c.get("radioId")), signal(c)] for c in listed]))
    return node


def controller_node(info: dict, devices: list, clients: list, site: str = "") -> Node:
    """The controller's own tile: how many devices and clients it has, and which devices are waiting to be adopted."""
    adopted = _sorted([d for d in devices if d.get("status") != PENDING])
    waiting = [d for d in devices if d.get("status") == PENDING]
    up = sum(d.get("status") == 1 for d in adopted)
    node = Node(metrics={"devices": len(adopted), "clients": len(clients)})
    if up == len(adopted):
        node.headline = f"{plural(len(adopted), 'device')}, {plural(len(clients), 'client')}"
        if adopted:
            node.checks.append(Check("devices", "ok", "Every adopted device is connected"))
    else:
        node.headline = f"{up} of {plural(len(adopted), 'device')} connected"  # each device's own tile carries the problem
    if waiting:
        names = ", ".join(_name(d) for d in waiting)
        node.checks.append(Check("pending", "notice", f"{plural(len(waiting), 'device')} waiting to be adopted: {names}"))
    wireless = sum(bool(c.get("wireless")) for c in clients)
    rows = [["Version", str(info.get("controllerVer") or "")], ["Site", site],
            ["Clients", f"{len(clients)} ({wireless} wireless, {len(clients) - wireless} wired)"]]
    node.sections.append(Section("CONTROLLER", "kv", rows=[r for r in rows if r[1]]))
    if devices:
        node.sections.append(Section("DEVICES", "table", ["Device", "Model", "State", "Firmware"], [
            [_name(d), str(d.get("model") or ""), STATES.get(d.get("status"), "unknown"), _firmware(d)] for d in adopted + waiting]))
    return node


# ---- The module ------------------------------------------------------------


class Omada(Module):
    type, name, icon, hotkey, order = "omada", "OMADA", "controller", "O", 50
    about = "Controller, switches and access points"
    fields = [
        Field("url", "Address", required=True, help="The controller's address. Example: https://192.168.1.230 (a software controller: add :8043)"),
        Field("client_id", "Client ID", required=True),
        Field("client_secret", "Client secret", "password", required=True),
        Field("site", "Site", help="Leave empty to use the first site."),
        Field("verify", "Check certificate", "bool", False, help="Leave off for the controller's own self-signed certificate."),
    ]
    connect = """Argus reads the Omada controller through its Open API, as an app that may look and not touch.

1. In the controller, switch to the **Global** view and open **Settings > Platform Integration > Open API**.
2. Press **Add New App**. Name it `Argus`, choose the mode **Client credentials**, the role **Viewer**,
   and give it **all sites** (or the one site Argus should watch). Save.
3. Open the new app's details and copy its **Client ID** and **Client Secret**.
4. Back here, enter the controller's address and those two values under SETUP and press SAVE AND TEST.

Every switch and access point the controller has adopted then gets its own tile. Power is shown where a
PoE switch measures it: a switch shows the total it is feeding, and an access point shows what its own port draws.

Argus asks for one token every two hours and reuses it in between."""

    def _client(self, ctx) -> httpx.Client:
        c = ctx.state.get("client")
        if c is None:
            url = (ctx.cfg.get("url") or "").strip().rstrip("/")
            c = ctx.state["client"] = client(ctx, url if "://" in url else f"https://{url}", verify=bool(ctx.cfg.get("verify")))
        return c

    def _send(self, ctx, method: str, path: str, **kw) -> dict:
        """One request. Returns the whole answer; the caller reads "errorCode"."""
        try:
            r = self._client(ctx).request(method, path, **kw)
        except httpx.HTTPError as e:
            raise Problem(explain(e, "the Omada controller")) from None
        try:
            doc = r.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or "errorCode" not in doc:
            if r.status_code == 401:
                return {"errorCode": TOKEN_ERRORS[0], "msg": "Not signed in"}
            raise Problem(f"The answer was not understood (HTTP {r.status_code}): this does not look like an Omada controller. Check the address.")
        return doc

    def _info(self, ctx) -> dict:
        if "info" not in ctx.state:
            info = self._send(ctx, "GET", "/api/info").get("result") or {}
            if not info.get("omadacId"):
                raise Problem("The answer was not understood: this does not look like an Omada controller. Check the address.")
            ctx.state["info"] = info
        return ctx.state["info"]

    def _token(self, ctx, now: float) -> str:
        kept = ctx.state.get("token")
        if kept and now < kept["until"] - 60:
            return kept["value"]
        cfg = ctx.cfg
        body = {"omadacId": self._info(ctx)["omadacId"], "client_id": cfg.get("client_id") or "", "client_secret": cfg.get("client_secret") or ""}
        doc = self._send(ctx, "POST", "/openapi/authorize/token", params={"grant_type": "client_credentials"}, json=body)
        result = doc.get("result") or {}
        if doc["errorCode"] == BAD_SECRET:
            raise Problem("The controller refused the client ID or secret. Copy both again from the app under Settings > Platform Integration.")
        if doc["errorCode"] != 0 or not result.get("accessToken"):
            raise Problem(f"The controller gave no token: {doc.get('msg') or 'no reason given'} (code {doc['errorCode']})")
        ctx.state["token"] = {"value": result["accessToken"], "until": now + (number(result.get("expiresIn")) or 7200)}
        ctx.debug("Got a new Omada token; it is kept until shortly before it runs out")
        return result["accessToken"]

    def _get(self, ctx, now: float, path: str, params: dict | None = None):
        """The "result" of one Open API request. A token the controller no longer accepts is replaced once."""
        for attempt in (1, 2):
            token = self._token(ctx, now)
            doc = self._send(ctx, "GET", f"/openapi/v1/{self._info(ctx)['omadacId']}{path}", params=params, headers={"Authorization": f"AccessToken={token}"})
            if doc["errorCode"] not in TOKEN_ERRORS or attempt == 2:
                break
            ctx.state.pop("token", None)
            ctx.debug("The controller no longer accepts the token; asking for a new one")
        if doc["errorCode"] != 0:
            raise Problem(f"The Omada controller answered: {doc.get('msg') or 'an error'} (code {doc['errorCode']})")
        return doc.get("result")

    def _all(self, ctx, now: float, path: str, size: int) -> list[dict]:
        """Every row of a paged list."""
        rows = []
        for page in range(1, 21):
            result = self._get(ctx, now, path, {"page": page, "pageSize": size})
            part = result.get("data") if isinstance(result, dict) else None
            if not isinstance(part, list) or not part:
                break
            rows += [r for r in part if isinstance(r, dict)]
            if len(rows) >= (number(result.get("totalRows")) or 0):
                break
        return rows

    def _site(self, ctx, now: float) -> dict:
        if "site" not in ctx.state:
            sites = [s for s in self._all(ctx, now, "/sites", 100) if s.get("siteId")]
            wanted = (ctx.cfg.get("site") or "").strip()
            if not sites:
                raise Problem("The controller shows this app no sites. Give the app access to a site under Settings > Platform Integration.")
            found = next((s for s in sites if wanted.lower() in (str(s.get("name") or "").lower(), str(s["siteId"]).lower())), None) if wanted else sites[0]
            if found is None:
                raise Problem(f"The controller has no site named '{wanted}'. It has: {', '.join(str(s.get('name')) for s in sites)}.")
            ctx.state["site"] = found
        return ctx.state["site"]

    def close(self, ctx):
        for name in ("token", "info", "site"):
            ctx.state.pop(name, None)
        if c := ctx.state.pop("client", None):
            c.close()

    def _read(self, ctx, now: float) -> tuple[dict, dict, list, list]:
        info, site = self._info(ctx), self._site(ctx, now)
        base = f"/sites/{site['siteId']}"
        devices = [d for d in self._all(ctx, now, f"{base}/devices", 100) if d.get("mac")]
        return info, site, devices, self._all(ctx, now, f"{base}/clients", 1000)

    def test(self, ctx):
        try:
            info, site, devices, clients = self._read(ctx, time.time())
        finally:
            self.close(ctx)
        adopted = [d for d in devices if d.get("status") != PENDING]
        return (f"Connected to Omada controller {info.get('controllerVer', '')}, site {site.get('name', '')}: "
                f"{plural(len(adopted), 'device')}, {plural(len(clients), 'client')}.")

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        info, site, devices, clients = self._read(ctx, now)
        ports, rates = {}, {}
        for d in devices:
            if d.get("type") != "switch" or d.get("status") != 1:
                continue
            mac = key(d["mac"])
            try:
                ports[mac] = flat_ports(self._get(ctx, now, f"/sites/{site['siteId']}/switches/{d['mac']}/ports"))
            except Problem as e:
                if not ctx.state.get("ports_warned"):
                    ctx.state["ports_warned"] = True
                    ctx.notice(f"The ports of {_name(d)} could not be read, so its tile has no ports or PoE power: {e}")
                continue
            rates[mac] = {}
            for p in ports[mac]:
                n, rx, tx = number(p.get("port")), number(p.get("rx")), number(p.get("tx"))
                if n is None or rx is None or tx is None:
                    continue
                r, t = ctx.rate(f"rx:{mac}:{int(n)}", rx, now), ctx.rate(f"tx:{mac}:{int(n)}", tx, now)
                if r is not None and t is not None:
                    rates[mac][int(n)] = (r * 8, t * 8)

        nodes = [controller_node(info, devices, clients, str(site.get("name") or ""))]
        for d in _sorted([d for d in devices if d.get("status") != PENDING]):
            mac, feed = key(d["mac"]), None
            above, at = key(d.get("uplinkDeviceMac")), number(d.get("uplinkDevicePort"))
            if above in ports and at is not None:
                port = next((p for p in ports[above] if p.get("port") == at), None)
                if port is not None:
                    seen = rates[above].get(int(at))  # what the switch sends out of this port is what the device receives
                    feed = {"watts": port.get("poePower"), "rx_bps": seen[1] if seen else None, "tx_bps": seen[0] if seen else None}
            plugged = {int(number(o.get("uplinkDevicePort"))): _name(o) for o in devices
                       if key(o.get("uplinkDeviceMac")) == mac and number(o.get("uplinkDevicePort")) is not None}
            nodes.append(device_node(d, ports.get(mac), clients, rates.get(mac), feed, plugged))
        return nodes
