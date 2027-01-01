"""PFSENSE: the firewall, over SSH.

One SSH connection is kept open and one fixed script is run on it each poll. The script only reads:
sysctl, df, netstat, route, pfctl -s and the status sockets of dpinger (the gateway monitor).
Written against pfSense CE 2.7 and Plus 24 (FreeBSD 14). Every part of the script may fail by
itself (an account without the right to read the firewall state, for example) without losing the rest.
"""

import re

import paramiko

from ..net import Problem, explain, ssh, ssh_run
from .base import Check, Field, Module, Node, Section, ago, busy_pct

PARTS = {
    "cpu": "sysctl -n kern.cp_time",
    "mem": "sysctl hw.pagesize " + " ".join(f"vm.stats.vm.v_{x}_count" for x in ("page", "free", "inactive", "laundry", "cache")),
    "boot": "sysctl -n kern.boottime",
    "temp": "sysctl dev.cpu hw.acpi.thermal | grep -E 'temperature:'",
    "disk": "df -k /",
    "net": "netstat -ibn -f link",
    "route": "route -n get default",
    "pfinfo": "pfctl -si",
    "pflimits": "pfctl -sm",
    "gateways": 'for s in /var/run/dpinger_*.sock; do nc -U "$s"; echo; done',
    "services": "pgrep -lf 'unbound|dpinger|dhcpd|kea-dhcp4|openvpn|ntpd'",
    "wg": "wg show all latest-handshakes",
}
SCRIPT = "; ".join(f"echo @@{name}; ({command}) 2>&1 || true" for name, command in PARTS.items())
KNOWN_SERVICES = ("unbound", "dpinger", "dhcpd", "kea-dhcp4", "openvpn", "ntpd")
NOT_TRAFFIC = re.compile(r"^(lo|enc|pflog|pfsync)\d+$")
LOSS_WARN, LOSS_CRIT, STATES_WARN = 5, 50, 80

# ---- Reading text: pure functions ------------------------------------------


def split(output: str) -> dict[str, str]:
    """The script's output, cut at its @@name lines."""
    out, name = {}, None
    for line in output.splitlines():
        if line.startswith("@@"):
            name = line[2:].strip()
            out[name] = []
        elif name is not None:
            out[name].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def cp_time(text: str) -> tuple[int, int] | None:
    """Busy and total ticks from kern.cp_time: user, nice, system, interrupt, idle."""
    n = text.split()
    if len(n) != 5 or not all(x.isdigit() for x in n):
        return None
    ticks = [int(x) for x in n]
    return sum(ticks[:4]), sum(ticks)


def memory(text: str) -> float | None:
    """Percent of memory in use, counted as pfSense's own dashboard does: everything that is not free, inactive or cache."""
    v = {m[1]: int(m[2]) for m in re.finditer(r"^vm\.stats\.vm\.v_(\w+)_count: (\d+)$", text, re.M)}
    total = v.get("page")
    if not total or "free" not in v:
        return None
    return round(100 * (total - v["free"] - v.get("inactive", 0) - v.get("cache", 0)) / total, 1)


def boottime(text: str) -> float | None:
    m = re.search(r"sec = (\d+)", text)
    return float(m[1]) if m else None


def temperature(text: str) -> float | None:
    """The hottest processor core, or without core sensors the hottest thermal zone."""
    found = [(m[1], float(m[2])) for m in re.finditer(r"^(\S+)\.temperature: (-?[\d.]+)C", text, re.M)]
    cores = [t for name, t in found if name.startswith("dev.cpu.")]
    return max(cores or [t for _, t in found], default=None)


def disk(text: str) -> float | None:
    for line in text.splitlines()[1:]:
        n = line.split()
        if len(n) >= 6 and n[2].isdigit() and n[3].isdigit() and int(n[2]) + int(n[3]):
            return round(100 * int(n[2]) / (int(n[2]) + int(n[3])), 1)
    return None


def interfaces(text: str) -> dict[str, tuple[int, int]]:
    """Received and sent bytes by interface, from the link-level rows only. The address rows repeat the same traffic."""
    out = {}
    for line in text.splitlines():
        n = line.split()
        if len(n) >= 11 and n[2].startswith("<Link#") and n[-2].isdigit() and n[-5].isdigit():
            out[n[0].rstrip("*")] = (int(n[-5]), int(n[-2]))
    return out


def route(text: str) -> str:
    m = re.search(r"^\s*interface: (\S+)", text, re.M)
    return m[1] if m else ""


def pf_states(si: str, sm: str) -> tuple[int | None, int | None]:
    """How many connections the firewall is tracking, and the most it will track."""
    now, limit = re.search(r"current entries\s+(\d+)", si), re.search(r"^states\s+hard limit\s+(\d+)", sm, re.M)
    return (int(now[1]) if now else None), (int(limit[1]) if limit else None)


def gateways(text: str) -> list[dict]:
    """What dpinger reports for each gateway: name, then latency and its deviation in microseconds, then percent lost."""
    out = []
    for m in re.finditer(r"^(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$", text, re.M):
        out.append({"name": m[1], "latency_ms": round(int(m[2]) / 1000, 1), "deviation_ms": round(int(m[3]) / 1000, 1), "loss_pct": float(m[4])})
    return out


def services(text: str) -> set[str]:
    return {name for name in KNOWN_SERVICES if re.search(rf"^\d+ \S*/{re.escape(name)}(\s|$)", text, re.M)}


def wireguard(text: str, now: float) -> list[list]:
    """WireGuard peers as [tunnel, start of the public key, last handshake]."""
    out = []
    for m in re.finditer(r"^(\S+)\t(\S+)\t(\d+)$", text, re.M):
        out.append([m[1], m[2][:8] + "...", ago(now - int(m[3])) if int(m[3]) else "never"])
    return out


def _rate(bps: float) -> str:
    return f"{bps / 1e6:.1f} Mb/s" if bps >= 1e5 else f"{bps / 1e3:.0f} kb/s"


# ---- The module ------------------------------------------------------------


class PfSense(Module):
    type, name, icon, hotkey, order = "pfsense", "PFSENSE", "firewall", "P", 30
    about = "Firewall, gateway and internet link"
    fields = [
        Field("host", "Address", required=True, help="The firewall's IP address or name, without http://"),
        Field("port", "SSH port", "number", 22),
        Field("user", "User", default="admin", required=True),
        Field("password", "Password", "password", help="Leave empty to sign in with Argus's SSH key, which is the better way."),
        Field("wan", "WAN interface", help="Leave empty to use the interface of the default route. Example: igb0"),
        Field("watch", "Services that must be running", "lines", default=["dpinger", "unbound"],
              help="One per line, from: unbound, dpinger, dhcpd, kea-dhcp4, openvpn, ntpd. Remove unbound if the DNS Resolver is turned off."),
    ]
    connect = """Argus reads pfSense over SSH. It runs one fixed set of read-only commands and never changes anything.

1. In pfSense, open **System > Advanced > Admin Access** and turn on **Secure Shell Server**. Leave the
   login method on "Public Key Only" if you can.
2. In Argus, open **SETTINGS > SSH** and copy the public key shown there.
3. In pfSense, open **System > User Manager**, edit the user Argus will use (`admin` is the simple choice)
   and paste the key into **Authorized SSH Keys**. Save.
4. Back here, enter the firewall's address under SETUP and press SAVE AND TEST.

A separate user works too. Give it the privilege "User - System: Shell account access". Without admin rights
it cannot read the firewall's state table or the gateway monitor, so those rows stay empty; everything else works.

The first connection remembers the firewall's host key. If you reinstall pfSense, forget the old key under
SETTINGS > SSH."""

    def _run(self, ctx) -> dict[str, str]:
        """Run the script on the kept connection. A dead connection is replaced once."""
        cfg = ctx.cfg
        for attempt in (1, 2):
            try:
                if "ssh" not in ctx.state:
                    ctx.state["ssh"] = ssh(ctx, cfg["host"], int(cfg.get("port") or 22), cfg["user"], cfg.get("password") or "")
                text = ssh_run(ctx, ctx.state["ssh"], SCRIPT, timeout=20).decode(errors="replace")
                break
            except (paramiko.SSHException, OSError, EOFError) as e:
                self.close(ctx)
                if attempt == 2:
                    raise Problem(explain(e, "pfSense over SSH")) from None
                ctx.debug(f"The SSH connection was lost ({e}); connecting again")
            except Problem:
                self.close(ctx)
                raise
        parts = split(text)
        if "cpu" not in parts or "net" not in parts:
            raise Problem("The answer was not understood: this does not look like a pfSense shell. Check the address and the user.")
        return parts

    def close(self, ctx):
        if c := ctx.state.pop("ssh", None):
            try:
                c.close()
            except Exception:  # noqa: BLE001 - closing a dead connection may fail, and that is fine
                pass

    def test(self, ctx):
        try:
            p = self._run(ctx)
        finally:
            self.close(ctx)
        wan = ctx.cfg.get("wan") or route(p.get("route", "")) or "not found"
        states = pf_states(p.get("pfinfo", ""), p.get("pflimits", ""))[0]
        seen = len(gateways(p.get("gateways", "")))
        return (f"Connected to pfSense over SSH. WAN is {wan}, {seen} gateway{'' if seen == 1 else 's'} watched, "
                + (f"{states} firewall states." if states is not None else "but this user may not read the firewall state."))

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        p = self._run(ctx)
        part = lambda name: p.get(name, "")  # noqa: E731
        m: dict = {}

        ticks = cp_time(part("cpu"))
        if ticks and (v := busy_pct(ctx.state.get("cpu"), ticks)) is not None:
            m["cpu_pct"] = v
        if ticks:
            ctx.state["cpu"] = ticks
        for key, value in (("mem_pct", memory(part("mem"))), ("disk_pct", disk(part("disk"))), ("temp_c", temperature(part("temp")))):
            if value is not None:
                m[key] = value
        if (boot := boottime(part("boot"))) is not None and now >= boot:
            m["uptime_s"] = int(now - boot)

        counters = interfaces(part("net"))
        wan = (ctx.cfg.get("wan") or "").strip() or route(part("route"))
        rates = {}
        for name, (rx, tx) in counters.items():
            r, t = ctx.rate(f"rx:{name}", rx, now), ctx.rate(f"tx:{name}", tx, now)
            if r is not None and t is not None:
                rates[name] = (r * 8, t * 8)
        if wan in rates:
            m["net_rx_bps"], m["net_tx_bps"] = round(rates[wan][0]), round(rates[wan][1])

        checks = []
        seen = gateways(part("gateways"))
        for g in seen:
            loss = g["loss_pct"]
            if loss > LOSS_CRIT:
                checks.append(Check(f"gateway:{g['name']}", "crit", f"{g['name']} is down: {loss:.0f}% of pings are lost", 120))
            elif loss > LOSS_WARN:
                checks.append(Check(f"gateway:{g['name']}", "warn", f"{g['name']} is losing {loss:.0f}% of pings", 120))
            else:
                checks.append(Check(f"gateway:{g['name']}", "ok", f"{g['name']} answers in {g['latency_ms']:.0f} ms", 120))
        worst = max(seen, key=lambda g: (g["loss_pct"], g["latency_ms"]), default=None)
        if worst:
            m["gw_latency_ms"], m["gw_loss_pct"] = worst["latency_ms"], worst["loss_pct"]

        states, limit = pf_states(part("pfinfo"), part("pflimits"))
        if states is not None:
            m["pf_states"] = states
            if limit:
                full = 100 * states / limit
                tail = " in use, the table is nearly full" if full > STATES_WARN else ""
                checks.append(Check("states", "warn" if full > STATES_WARN else "ok", f"{states} of {limit} firewall states{tail}"))

        running = services(part("services"))
        for name in [str(x).strip() for x in ctx.cfg.get("watch") or [] if str(x).strip()]:
            checks.append(Check(f"service:{name}", "ok", f"{name} is running") if name in running
                          else Check(f"service:{name}", "warn", f"{name} is not running"))

        sections = []
        if seen:
            sections.append(Section("GATEWAYS", "table", ["Gateway", "Latency", "Deviation", "Loss"],
                                    [[g["name"], f"{g['latency_ms']:.1f} ms", f"{g['deviation_ms']:.1f} ms", f"{g['loss_pct']:.0f}%"] for g in seen]))
        shown = sorted((n for n in counters if not NOT_TRAFFIC.match(n)), key=lambda n: (n != wan, n))
        if shown:
            speed = lambda n: [_rate(rates[n][0]), _rate(rates[n][1])] if n in rates else ["", ""]  # noqa: E731
            sections.append(Section("INTERFACES", "table", ["Interface", "In", "Out"], [[f"{n} (WAN)" if n == wan else n, *speed(n)] for n in shown]))
        listed = [n for n in KNOWN_SERVICES if n in running or n in (ctx.cfg.get("watch") or [])]
        sections.append(Section("SERVICES", "kv", rows=[[n, "running" if n in running else "not running"] for n in listed]))
        if peers := wireguard(part("wg"), now):
            sections.append(Section("VPN", "table", ["Tunnel", "Peer", "Last handshake"], peers))

        headline = f"{worst['name']} {worst['latency_ms']:.0f} ms, {worst['loss_pct']:.0f}% loss" if worst else "Connected, no gateway is being watched"
        return [Node(headline=headline, metrics=m, checks=checks, sections=sections)]
