"""A made-up home lab, for ARGUS_DEMO=1.

Every type of system is here with believable numbers that move with the clock,
so the page can be built, shown and photographed without a real server. The
same clock time always gives the same numbers.
"""

import hashlib
import math

from .base import Check, Module, Node, Section

GB = 1024**3


def wave(now: float, period: float, low: float, high: float, phase: float = 0.0) -> float:
    return low + (high - low) * (0.5 + 0.5 * math.sin(2 * math.pi * (now / period + phase)))


def jitter(now: float, salt: str, spread: float, step: int = 30) -> float:
    """A small offset that changes every `step` seconds, the same for the same moment."""
    digest = hashlib.blake2b(f"{salt}:{int(now // step)}".encode(), digest_size=4).digest()
    return (int.from_bytes(digest) / 0xFFFFFFFF - 0.5) * 2 * spread


def mix(now: float, salt: str, low: float, high: float, period: float = 3600, spread: float = 0.08) -> float:
    span = high - low
    value = wave(now, period, low, high, jitter(0, salt, 0.5)) + jitter(now, salt, span * spread)
    floor = max(low - span * 0.1, 0.0) if low >= 0 else low - span * 0.1  # a rate or a percentage never dips under zero
    return round(max(floor, min(high + span * 0.1, value)), 1)


def mbit(n: float) -> float:
    return round(n * 1_000_000, 0)


def since(now: float, days: float) -> float:
    return round(days * 86400 + now % 86400)


class Demo(Module):
    """Shared by every fake system. `at` is pure: the time comes in, the nodes come out."""

    def test(self, ctx):
        return "This is the demo lab. Nothing real is connected."

    def collect(self, ctx):
        return self.at(ctx.app.clock())

    def at(self, now: float) -> list[Node]:
        raise NotImplementedError


class Unraid(Demo):
    type, name, icon, hotkey, order = "unraid", "UNRAID", "nas", "U", 10
    about = "Array, disks and the server itself"

    def at(self, now):
        cpu, gpu = mix(now, "un-cpu", 6, 34, 2700), mix(now, "un-gpu", 8, 41, 1900)
        disks = [("parity", "sdb", 36, 0, None), ("disk1", "sdc", 34, 0, 71), ("disk2", "sdd", 35, 0, 64), ("disk3", "sde", 33, 0, 58),
                 ("disk4", "sdf", None, 0, 12), ("cache", "nvme0n1", 41, 0, 38)]
        parity_pct = round((now % 43200) / 432, 1)
        rows = [[n, d, f"{t + round(jitter(now, n, 1))} C" if t else "asleep", "OK", e, f"{u}%" if u is not None else ""] for n, d, t, e, u in disks]
        return [Node(
            headline="Array started, 6 disks",
            metrics={
                "cpu_pct": cpu, "mem_pct": mix(now, "un-mem", 38, 47, 7200), "disk_pct": 61.4, "temp_c": round(38 + cpu / 4, 1),
                "net_rx_bps": mbit(mix(now, "un-rx", 1, 42, 1300)), "net_tx_bps": mbit(mix(now, "un-tx", 0.4, 9, 1700)),
                "power_w": round(31 + cpu * 0.9 + gpu * 0.5, 1), "uptime_s": since(now, 41), "load1": round(cpu / 12, 2),
                "gpu_pct": gpu, "gpu_temp_c": round(44 + gpu / 3, 1),
            },
            power_source="cpu+gpu",
            checks=[
                Check("array", "ok", "The array is started"),
                Check("parity", "ok", "No parity errors"),
                Check("paritycheck", "notice", f"Parity check running, {parity_pct}% done"),
            ],
            sections=[
                Section("ARRAY", "kv", rows=[["State", "Started"], ["Parity check", f"{parity_pct}%"], ["Last check", "0 errors"],
                                             ["Size", "32 TB"], ["Free", "12.4 TB"]]),
                Section("DISKS", "table", ["Disk", "Device", "Temp", "State", "Errors", "Used"], rows),
                Section("POOLS", "bars", rows=[["cache", 38, "380 GB of 1 TB"], ["array", 61.4, "19.6 TB of 32 TB"]]),
                Section("GPU", "kv", rows=[["Card", "GTX 1050 Ti"], ["Load", f"{gpu:.0f}%"], ["Temperature", f"{44 + gpu / 3:.0f} C"],
                                           ["Power", f"{18 + gpu * 0.5:.0f} W"], ["Fan", f"{30 + gpu / 2:.0f}%"]]),
            ],
        )]


class Docker(Demo):
    type, name, icon, hotkey, order = "docker", "DOCKER", "docker", "D", 20
    about = "Containers on the server"
    NAMES = ["plex", "frigate", "pihole", "soteria", "argus-monitor", "couchdb", "sonarr", "radarr", "prowlarr", "sabnzbd", "overseerr",
             "audiobookshelf", "mosquitto", "esphome", "vaultwarden", "nginx-proxy", "cloudflared", "netmon", "grafana", "prometheus",
             "paperless", "tdarr"]

    def at(self, now):
        rows, total_cpu, total_mem = [], 0.0, 0.0
        for i, name in enumerate(self.NAMES):
            if name == "tdarr":
                rows.append([name, "exited (137)", "", "", 0, "", "haveagitgat/tdarr"])
                continue
            cpu = max(0.0, mix(now, f"dk-{name}", 0, 6 if i > 2 else 18, 900 + i * 70))
            mem = round(mix(now, f"dkm-{name}", 0.08, 0.9 if i > 2 else 2.8, 5000 + i * 300, 0.02), 2)
            total_cpu, total_mem = total_cpu + cpu / 4, total_mem + mem
            rows.append([name, "running", f"{cpu:.1f}%", f"{mem:.2f} GB", 0, f"{3 + i % 9} d", f"{name}:latest"])
        rows.sort(key=lambda r: r[1] == "running")
        return [Node(
            headline="21 of 22 running",
            metrics={"cpu_pct": round(total_cpu, 1), "mem_used": round(total_mem * GB), "running": 21, "total": 22},
            checks=[Check("stopped:tdarr", "warn", "tdarr stopped (exit code 137)", 900)],
            sections=[Section("CONTAINERS", "table", ["Name", "State", "CPU", "RAM", "Restarts", "Up", "Image"], rows)],
        )]


class PfSense(Demo):
    type, name, icon, hotkey, order = "pfsense", "PFSENSE", "firewall", "P", 30
    about = "Firewall, gateway and internet link"

    def at(self, now):
        latency = mix(now, "pf-lat", 8, 15, 800)
        rx, tx = mbit(mix(now, "pf-rx", 2, 180, 1500)), mbit(mix(now, "pf-tx", 0.5, 22, 2100))
        states = round(mix(now, "pf-st", 1800, 4200, 3000))
        return [Node(
            headline=f"WAN {latency:.0f} ms, 0% loss",
            metrics={"cpu_pct": mix(now, "pf-cpu", 2, 11, 1100), "mem_pct": mix(now, "pf-mem", 21, 24, 9000), "disk_pct": 11.0,
                     "temp_c": mix(now, "pf-temp", 48, 54, 4000), "net_rx_bps": rx, "net_tx_bps": tx, "uptime_s": since(now, 112),
                     "gw_latency_ms": latency, "gw_loss_pct": 0.0, "pf_states": states},
            checks=[Check("gateway:WAN_DHCP", "ok", f"WAN_DHCP answers in {latency:.0f} ms"), Check("states", "ok", f"{states} of 400000 states"),
                    Check("service:unbound", "ok", "unbound is running"), Check("service:dpinger", "ok", "dpinger is running")],
            sections=[
                Section("GATEWAYS", "table", ["Gateway", "Latency", "Deviation", "Loss"], [["WAN_DHCP", f"{latency:.1f} ms", "0.8 ms", "0%"]]),
                Section("INTERFACES", "table", ["Interface", "In", "Out"],
                        [["WAN (igb0)", f"{rx / 1e6:.1f} Mb/s", f"{tx / 1e6:.1f} Mb/s"], ["LAN (igb1)", f"{tx / 1e6:.1f} Mb/s", f"{rx / 1e6:.1f} Mb/s"],
                         ["IOT (igb1.20)", "0.3 Mb/s", "0.1 Mb/s"], ["CAMERAS (igb1.30)", "0.1 Mb/s", "14.2 Mb/s"]]),
                Section("SERVICES", "kv", rows=[["unbound", "running"], ["dpinger", "running"], ["dhcpd", "running"], ["ntpd", "running"]]),
                Section("VPN", "table", ["Tunnel", "Peer", "Last handshake"], [["tun_wg0", "phone", "41 s ago"], ["tun_wg0", "laptop", "3 h ago"]]),
            ],
        )]


class PiHole(Demo):
    type, name, icon, hotkey, order = "pihole", "PI-HOLE", "pihole", "I", 40
    about = "DNS filtering and the resolver behind it"

    def at(self, now):
        queries = round(38000 * (now % 86400) / 86400 + 400)
        blocked = mix(now, "ph-b", 27, 34, 6000, 0.02)
        return [Node(
            headline=f"{blocked:.1f}% blocked",
            metrics={"cpu_pct": mix(now, "ph-cpu", 1, 7, 700), "mem_pct": mix(now, "ph-mem", 31, 34, 8000), "temp_c": mix(now, "ph-t", 41, 46, 5000),
                     "uptime_s": since(now, 63), "dns_queries": queries, "blocked_pct": blocked, "clients": 27,
                     "dns_ms": mix(now, "ph-ms", 14, 46, 500)},
            checks=[Check("dns", "ok", "DNS lookups are answered"), Check("blocking", "ok", "Blocking is on"),
                    Check("update", "notice", "Pi-hole 6.7 is available (this is 6.4.3)")],
            sections=[Section("LAST 24 HOURS", "kv", rows=[["Queries", f"{queries:,}"], ["Blocked", f"{blocked:.1f}%"], ["Clients", "27"],
                                                   ["Domains on lists", "412,906"], ["Lists updated", "2 days ago"], ["Blocking", "On"]])],
        )]


class Omada(Demo):
    type, name, icon, hotkey, order = "omada", "OMADA", "controller", "O", 50
    about = "Controller, switches and access points"

    def at(self, now):
        clients = round(mix(now, "om-cl", 19, 31, 9000, 0.03))
        ap_w = mix(now, "om-apw", 6.2, 8.9, 1300)
        ports = [["1", "uplink", "1000 Mb", "", "48 Mb/s", "9 Mb/s"], ["2", "AP OFFICE", "1000 Mb", f"{ap_w:.1f}", "3 Mb/s", "21 Mb/s"],
                 ["3", "unraid", "1000 Mb", "", "9 Mb/s", "41 Mb/s"], ["4", "camera door", "100 Mb", "4.1", "6 Mb/s", "0.1 Mb/s"],
                 ["5", "camera yard", "100 Mb", "3.8", "5 Mb/s", "0.1 Mb/s"], ["6", "home assistant", "1000 Mb", "", "0.2 Mb/s", "0.3 Mb/s"],
                 ["7", "", "down", "", "", ""], ["8", "", "down", "", "", ""]]
        return [
            Node(headline=f"2 devices, {clients} clients", metrics={"clients": clients, "devices": 2},
                 checks=[Check("devices", "ok", "Every adopted device is connected")],
                 sections=[Section("CONTROLLER", "kv", rows=[["Version", "5.15.24.21"], ["Site", "Home"], ["Clients", str(clients)]]),
                           Section("DEVICES", "table", ["Device", "Model", "State", "Firmware"],
                                   [["SWITCH", "SG2008P", "connected", "3.20.1"], ["AP OFFICE", "EAP610", "connected", "1.6.0"]])]),
            Node(key="switch", name="SWITCH", icon="switch", headline=f"6 of 8 ports up, {ap_w + 7.9:.1f} W PoE",
                 metrics={"cpu_pct": mix(now, "sw-cpu", 4, 12, 900), "mem_pct": mix(now, "sw-mem", 44, 47, 9000), "uptime_s": since(now, 19),
                          "net_rx_bps": mbit(mix(now, "sw-rx", 8, 70, 1400)), "net_tx_bps": mbit(mix(now, "sw-tx", 3, 30, 1600)),
                          "poe_w": round(ap_w + 7.9, 1)},
                 checks=[Check("connected", "ok", "Connected to the controller")],
                 sections=[Section("PORTS", "table", ["Port", "Name", "Link", "PoE W", "In", "Out"], ports)]),
            Node(key="ap-office", name="AP OFFICE", icon="ap", headline=f"{clients - 6} clients",
                 metrics={"cpu_pct": mix(now, "ap-cpu", 5, 19, 800), "mem_pct": mix(now, "ap-mem", 46, 52, 7000), "uptime_s": since(now, 19),
                          "net_rx_bps": mbit(mix(now, "ap-rx", 0.3, 21, 1200)), "net_tx_bps": mbit(mix(now, "ap-tx", 0.1, 3, 1500)),
                          "clients": clients - 6, "power_w": ap_w},
                 power_source="poe",
                 checks=[Check("connected", "ok", "Connected to the controller"), Check("firmware", "notice", "Firmware 1.6.2 is available")],
                 sections=[Section("RADIOS", "table", ["Band", "Channel", "Clients", "Load"],
                                   [["2.4 GHz", "6", "9", "31%"], ["5 GHz", "149", str(clients - 15), "12%"]])]),
        ]


class Frigate(Demo):
    type, name, icon, hotkey, order = "frigate", "FRIGATE", "cctv", "F", 60
    about = "Cameras, detection and recordings"

    def at(self, now):
        inference = mix(now, "fr-inf", 9, 14, 600)
        cams = [["door", 5.0, mix(now, "fr-d", 0.4, 3.1, 400), 5.0, 0], ["driveway", 5.1, mix(now, "fr-w", 0, 2.2, 700), 5.1, 0],
                ["yard", 0.0, 0.0, 0.0, 0], ["garage", 5.0, 0.0, 5.0, 0]]
        return [Node(
            headline="3 of 4 cameras",
            metrics={"cpu_pct": mix(now, "fr-cpu", 14, 38, 1000), "mem_pct": mix(now, "fr-mem", 11, 14, 8000), "gpu_pct": mix(now, "fr-gpu", 8, 30, 1900),
                     "disk_pct": 81.2, "uptime_s": since(now, 6), "inference_ms": inference, "cameras_ok": 3},
            checks=[Check("camera:door", "ok", "door: 5 FPS"), Check("camera:driveway", "ok", "driveway: 5 FPS"),
                    Check("camera:yard", "crit", "Camera yard sends no video", 120), Check("camera:garage", "ok", "garage: 5 FPS"),
                    Check("detector:coral", "ok", f"coral answers in {inference:.0f} ms")],
            sections=[
                Section("CAMERAS", "table", ["Camera", "Camera FPS", "Detect FPS", "Process FPS", "Skipped"],
                        [[c[0], f"{c[1]:.1f}", f"{c[2]:.1f}", f"{c[3]:.1f}", c[4]] for c in cams]),
                Section("DETECTORS", "kv", rows=[["coral", f"{inference:.1f} ms"], ["Version", "0.16.2"]]),
                Section("STORAGE", "bars", rows=[["recordings", 81.2, "1.62 TB of 2 TB"], ["clips", 12.0, "2.4 GB of 20 GB"], ["cache", 4.0, "40 MB of 1 GB"]]),
            ],
        )]


class Mac(Demo):
    type, name, icon, hotkey, order = "mac", "MAC MINI", "desktop", "M", 70
    about = "The Mac on the desk"

    def at(self, now):
        cpu = mix(now, "mac-cpu", 3, 46, 1500)
        procs = [["Xcode", f"{cpu * 0.5:.1f}", "6.1"], ["Claude", f"{cpu * 0.2:.1f}", "3.4"], ["WindowServer", "4.2", "1.1"],
                 ["Brave Browser", "3.0", "4.8"], ["Obsidian", "0.9", "1.7"]]
        return [Node(
            headline="Thermal state nominal",
            metrics={"cpu_pct": cpu, "mem_pct": mix(now, "mac-mem", 52, 71, 6000), "disk_pct": 43.8, "uptime_s": since(now, 9),
                     "net_rx_bps": mbit(mix(now, "mac-rx", 0.1, 34, 1000)), "net_tx_bps": mbit(mix(now, "mac-tx", 0.1, 6, 1300)),
                     "power_w": round(4 + cpu * 0.45, 1)},
            power_source="chip",
            checks=[Check("thermal", "ok", "No thermal throttling")],
            sections=[Section("SYSTEM", "kv", rows=[["Model", "Mac mini (M4)"], ["Cores", "10"], ["Memory", "24 GB"], ["Thermal state", "Nominal"]]),
                      Section("TOP PROCESSES", "table", ["Process", "CPU %", "RAM %"], procs)],
        )]


class HomeAssistant(Demo):
    type, name, icon, hotkey, order = "homeassistant", "HOME ASSISTANT", "homeassistant", "H", 80
    about = "The hub, its add-ons and its entities"

    def at(self, now):
        return [Node(
            headline="2 updates, 4 unavailable",
            metrics={"cpu_pct": mix(now, "ha-cpu", 3, 17, 900), "mem_pct": mix(now, "ha-mem", 41, 46, 9000), "temp_c": mix(now, "ha-t", 47, 55, 3000),
                     "disk_pct": 37.0, "uptime_s": since(now, 14), "unavailable": 4, "updates": 2, "power_w": mix(now, "ha-w", 4.1, 5.6, 1000)},
            power_source="wall",
            checks=[Check("core", "ok", "Home Assistant 2026.12.3 is running"), Check("health", "ok", "No repair issues"),
                    Check("update", "notice", "2 updates are waiting")],
            sections=[
                Section("ADD-ONS", "table", ["Name", "State", "Version", "Update"],
                        [["Mosquitto broker", "started", "6.5.1", ""], ["ESPHome", "started", "2026.12.0", "2026.12.2"],
                         ["Terminal & SSH", "started", "9.17.0", ""], ["Studio Code Server", "stopped", "5.19.3", ""]]),
                Section("UPDATES", "table", ["What", "Installed", "Available"],
                        [["ESPHome", "2026.12.0", "2026.12.2"], ["Home Assistant Core", "2026.12.3", "2027.1.0"]]),
                Section("UNAVAILABLE", "table", ["Entity"],
                        [["light.garage_bench"], ["sensor.attic_temperature"], ["sensor.attic_humidity"], ["switch.printer_plug"]]),
            ],
        )]


def backfill(app, now: float, hours: int = 24, step: int = 120) -> None:
    """Write a day of history so the graphs are not empty on the first visit."""
    for m in app.modules.values():
        rows, t = [], now - hours * 3600
        while t < now:
            for node in m.at(t):
                nid = m.type if not node.key else f"{m.type}:{node.key}"
                rows += [(t, nid, k, float(v)) for k, v in node.metrics.items()]
            t += step
        app.db.many("INSERT INTO samples (ts, node, metric, value) VALUES (?, ?, ?, ?)", rows)
    app.history.rollup(now)
