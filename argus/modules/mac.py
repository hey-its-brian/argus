"""MAC MINI: a Mac, over SSH.

One SSH connection is kept open and one fixed script is run on it each poll. The script only reads:
sysctl, top, memory_pressure, df, netstat, route, pmset and ps. Written against macOS 14 and later on
Apple silicon; Intel Macs work too. macOS offers no temperature reading without extra software, so there
is none here.

Chip power is optional, because it needs root: `powermetrics` is run through `sudo -n`, which only works
after one line has been added to the Mac's sudoers (see HOW TO CONNECT). Without that line the Mac simply
shows no power.
"""

import re

from ..net import Problem
from .base import Check, Field, Module, Node, Section, script_parts, ssh_close, ssh_script

PARTS = {
    "sys": "sysctl hw.ncpu hw.memsize kern.boottime hw.model machdep.cpu.brand_string",
    "os": "sw_vers -productVersion",
    "cpu": "top -l 2 -n 0 -s 1 | grep 'CPU usage'",
    "mem": "memory_pressure | tail -1",
    "disk": "df -k /System/Volumes/Data",
    "net": "netstat -ibn",
    "route": "route -n get default | grep interface",
    "therm": "pmset -g therm",
    "ps": "ps -Aceo pcpu,pmem,comm -r | head -6",
}
POWER = "sudo -n powermetrics --samplers cpu_power -n 1 -i 1000 | grep 'Combined Power'"


def script(power: bool) -> str:
    """The one command Argus runs. Each part may fail by itself without losing the rest."""
    parts = {**PARTS, **({"power": POWER} if power else {})}
    return "; ".join(f"echo @@{name}; ({command}) 2>&1 || true" for name, command in parts.items())


# ---- Reading text: pure functions ------------------------------------------


def system(text: str) -> dict:
    """Cores, memory in bytes, boot time, model and chip from the named sysctl lines. Missing lines are left out."""
    v = dict(re.findall(r"^([\w.]+): (.*)$", text, re.M))
    out = {}
    if v.get("hw.ncpu", "").isdigit():
        out["cores"] = int(v["hw.ncpu"])
    if v.get("hw.memsize", "").isdigit():
        out["memory"] = int(v["hw.memsize"])
    if m := re.search(r"sec = (\d+)", v.get("kern.boottime", "")):
        out["boot"] = float(m[1])
    if v.get("hw.model"):
        out["model"] = v["hw.model"].strip()
    if v.get("machdep.cpu.brand_string"):
        out["chip"] = v["machdep.cpu.brand_string"].strip()
    return out


def cpu(text: str) -> float | None:
    """Percent busy: 100 minus idle of top's second reading. Its first reading is the average since boot."""
    idle = re.findall(r"([\d.]+)% idle", text)
    return round(100 - float(idle[1]), 1) if len(idle) >= 2 else None


def memory(text: str) -> float | None:
    """Percent in use, from the free percentage macOS itself reports (it counts reclaimable memory as free)."""
    m = re.search(r"free percentage:\s*(\d+)%", text)
    return float(100 - int(m[1])) if m else None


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
        if len(n) >= 10 and n[2].startswith("<Link#") and n[-2].isdigit() and n[-5].isdigit():
            out[n[0].rstrip("*")] = (int(n[-5]), int(n[-2]))
    return out


def route(text: str) -> str:
    m = re.search(r"^\s*interface: (\S+)", text, re.M)
    return m[1] if m else ""


def thermal(text: str) -> int | None:
    """The speed macOS allows the processor, in percent. None when nothing is recorded, which means full speed."""
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", text)
    return int(m[1]) if m else None


def processes(text: str) -> list[list]:
    """The busiest processes as [name, CPU percent, memory percent]."""
    out = []
    for line in text.splitlines():
        n = line.split(None, 2)
        if len(n) == 3 and re.fullmatch(r"[\d.]+", n[0]) and re.fullmatch(r"[\d.]+", n[1]):
            out.append([n[2].strip(), n[0], n[1]])
    return out


def power(text: str) -> float | None:
    """Watts from powermetrics' "Combined Power (CPU + GPU + ANE): 6312 mW"."""
    m = re.search(r"Combined Power[^:]*:\s*([\d.]+)\s*mW", text)
    return round(float(m[1]) / 1000, 1) if m else None


# ---- The module ------------------------------------------------------------


class Mac(Module):
    type, name, icon, hotkey, order = "mac", "MAC MINI", "desktop", "M", 70
    about = "The Mac on the desk"
    fields = [
        Field("host", "Address", required=True, help="The Mac's IP address or name, without http://"),
        Field("port", "SSH port", "number", 22),
        Field("user", "User", required=True, help="Your short user name on the Mac, as shown by `whoami`."),
        Field("password", "Password", "password", help="Leave empty to sign in with Argus's SSH key, which is the better way."),
        Field("power", "Read chip power", "bool", False, help="Needs one sudo rule on the Mac. See HOW TO CONNECT."),
    ]
    connect = """Argus reads the Mac over SSH. It runs one fixed set of read-only commands and never changes anything.

1. On the Mac, open **System Settings > General > Sharing** and turn on **Remote Login**.
2. In Argus, open **SETTINGS > SSH** and copy the public key shown there.
3. On the Mac, open Terminal and add that key to your account (paste the key in place of `KEY`, keeping the quotes):

   `mkdir -p ~/.ssh && echo "KEY" >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys`

4. Back here, enter the Mac's address and your user name under SETUP and press SAVE AND TEST.

**Chip power (optional).** macOS only tells root how much power the chip draws. To let Argus read it, and
nothing else, run `sudo visudo -f /etc/sudoers.d/argus` on the Mac and add this one line, with your user
name in place of `brian`:

`brian ALL=(root) NOPASSWD: /usr/bin/powermetrics --samplers cpu_power -n 1 -i 1000`

Then turn on "Read chip power" under SETUP. This is the chip's own draw, not what the Mac takes from the wall.
For wall power, point the "Power sensor in Home Assistant" field at a metering plug.

A Mac that is asleep does not answer, and shows as down until it wakes."""

    def _run(self, ctx) -> dict[str, str]:
        parts = script_parts(ssh_script(ctx, script(bool(ctx.cfg.get("power"))), "the Mac"))
        found = parts.get("sys")
        if found is None or "net" not in parts or (found and not system(found)):
            raise Problem("The answer was not understood: this does not look like a Mac. Check the address and the user.")
        return parts

    def close(self, ctx):
        ssh_close(ctx)

    def test(self, ctx):
        try:
            p = self._run(ctx)
        finally:
            self.close(ctx)
        s = system(p.get("sys", ""))
        said = f"Connected to {s.get('model', 'the Mac')} ({s.get('chip', 'unknown chip')}) over SSH, macOS {p.get('os', 'unknown')}."
        if ctx.cfg.get("power"):
            watts = power(p.get("power", ""))
            said += f" Chip power is {watts} W." if watts is not None else " Chip power could not be read: the sudo rule is missing (see HOW TO CONNECT)."
        return said

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        p = self._run(ctx)
        part = lambda name: p.get(name, "")  # noqa: E731
        s, m = system(part("sys")), {}
        for name, value in (("cpu_pct", cpu(part("cpu"))), ("mem_pct", memory(part("mem"))), ("disk_pct", disk(part("disk")))):
            if value is not None:
                m[name] = value
        if "boot" in s and now >= s["boot"]:
            m["uptime_s"] = int(now - s["boot"])

        link = route(part("route"))
        for name, (rx, tx) in interfaces(part("net")).items():
            r, t = ctx.rate(f"rx:{name}", rx, now), ctx.rate(f"tx:{name}", tx, now)
            if name == link and r is not None and t is not None:
                m["net_rx_bps"], m["net_tx_bps"] = round(r * 8), round(t * 8)

        source = ""
        if ctx.cfg.get("power"):
            if (watts := power(part("power"))) is not None:
                m["power_w"], source = watts, "chip"
                ctx.state.pop("power_warned", None)
            elif not ctx.state.get("power_warned"):
                ctx.state["power_warned"] = True
                why = part("power").splitlines()[0] if part("power") else "no answer"
                ctx.notice(f"Chip power could not be read ({why}). Add the sudo rule from HOW TO CONNECT, or turn off 'Read chip power'.")

        limit = thermal(part("therm"))
        slowed = limit is not None and limit < 100
        checks = [Check("thermal", "warn", f"macOS is slowing the processor to {limit}% speed because of heat", 120) if slowed
                  else Check("thermal", "ok", "No thermal throttling", 120)]

        rows = [["Model", s.get("model", "")], ["Chip", s.get("chip", "")], ["macOS", part("os").splitlines()[0] if part("os") else ""],
                ["Cores", str(s.get("cores", ""))], ["Memory", f"{s['memory'] / 2**30:.0f} GB" if "memory" in s else ""], ["Network", link],
                ["Thermal state", f"Limited to {limit}%" if slowed else "Nominal" if part("therm") else ""]]
        sections = [Section("SYSTEM", "kv", rows=[r for r in rows if r[1]])] if any(r[1] for r in rows) else []
        if top := processes(part("ps")):
            sections.append(Section("TOP PROCESSES", "table", ["Process", "CPU %", "RAM %"], top))

        if slowed:
            headline = f"Slowed down by heat to {limit}% speed"
        else:
            headline = ", ".join(x for x in (s.get("chip", ""), f"macOS {part('os').splitlines()[0]}" if part("os") else "") if x) or "Connected"
        return [Node(headline=headline, metrics=m, checks=checks, sections=sections, power_source=source)]
