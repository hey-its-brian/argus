"""UNRAID: the server Argus runs on, read from three folders mapped read-only into the container.

Nothing is asked of Unraid over the network. The host's /proc and /sys give the hardware numbers, and
/var/local/emhttp holds the state files Unraid's own web page is drawn from (var.ini and disks.ini).
Field names follow Unraid 7.1; they have been stable since version 6.
"""

import re
import shutil
import subprocess
from pathlib import Path

from ..net import Problem
from .base import Check, Field, Module, Node, Section

CPU_SENSORS = ("coretemp", "k10temp", "zenpower")
NVIDIA = ["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu,power.draw,fan.speed,memory.used,memory.total", "--format=csv,noheader,nounits"]
DISK_WARN_C, DISK_CRIT_C = 50, 60
STATUS_WORDS = {
    "DISK_DSBL": "is disabled", "DISK_NP_DSBL": "is disabled and not in its slot", "DISK_NP_MISSING": "is missing",
    "DISK_INVALID": "is invalid", "DISK_WRONG": "is the wrong disk for its slot", "DISK_DSBL_NEW": "is disabled, with a new disk in its slot",
}

# ---- Reading text: pure functions ------------------------------------------


def cpu_busy_total(text: str) -> tuple[int, int]:
    """Busy and total jiffies from the first line of /proc/stat. Waiting on disk counts as idle."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            n = [int(x) for x in line.split()[1:9]]
            n += [0] * (8 - len(n))
            total = sum(n)
            return total - n[3] - n[4], total
    raise Problem("The answer was not understood: /proc/stat has no cpu line")


def cpu_pct(before: tuple[int, int] | None, now: tuple[int, int]) -> float | None:
    if not before or now[1] <= before[1] or now[0] < before[0]:
        return None
    return round(100 * (now[0] - before[0]) / (now[1] - before[1]), 1)


def meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo as kilobytes by name."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"(\w+):\s+(\d+)", line)
        if m:
            out[m[1]] = int(m[2])
    return out


def mem_pct(m: dict[str, int]) -> float | None:
    """Memory that programs cannot get back. MemAvailable leaves out the file cache, which MemFree would count as used."""
    total = m.get("MemTotal")
    free = m.get("MemAvailable", m.get("MemFree"))
    return round(100 * (total - free) / total, 1) if total and free is not None else None


def net_counters(text: str) -> dict[str, tuple[int, int]]:
    """/proc/net/dev as received and sent bytes by interface."""
    out = {}
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        n = rest.split()
        if sep and len(n) >= 9 and n[0].isdigit():
            out[name.strip()] = (int(n[0]), int(n[8]))
    return out


def ini(text: str) -> dict[str, dict[str, str]]:
    """Unraid's state files: key="value" lines under ["quoted"] section names. Keys before any section land under ""."""
    out: dict[str, dict[str, str]] = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        m = re.fullmatch(r'\[\s*"?([^"\]]*)"?\s*\]', line)
        if m:
            section = m[1]
            out.setdefault(section, {})
        elif "=" in line and not line.startswith((";", "#")):
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            out.setdefault(section, {})[key.strip()] = value
    return out


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def disks(parsed: dict[str, dict[str, str]]) -> list[dict]:
    """Every real disk in disks.ini: no empty slots and no boot flash drive. Sizes are in kilobytes."""
    out = []
    for name, d in parsed.items():
        kind, status = d.get("type", ""), d.get("status", "")
        if not name or kind == "Flash" or status == "DISK_NP":
            continue
        size, free, used = _int(d.get("fsSize")), _int(d.get("fsFree")), _int(d.get("fsUsed"))
        if used is None and size and free is not None:
            used = size - free
        out.append({
            "name": d.get("name") or name, "device": d.get("device", ""), "type": kind, "status": status,
            "temp": _int(d.get("temp")), "errors": _int(d.get("numErrors")) or 0, "asleep": d.get("spundown") == "1",
            "fs_size": size or 0, "fs_used": used if size else None,
        })
    return out


def disk_checks(found: list[dict]) -> list[Check]:
    out = []
    for d in found:
        name = d["name"]
        if d["status"] == "DISK_NEW":
            out.append(Check(f"disk:{name}", "notice", f"{name} is a new disk that is not part of the array yet"))
        elif d["status"] not in ("DISK_OK", ""):
            out.append(Check(f"disk:{name}", "crit", f"{name} {STATUS_WORDS.get(d['status'], 'reports ' + d['status'])}"))
        elif d["errors"] > 0:
            out.append(Check(f"disk:{name}", "warn", f"{name} has had {d['errors']} read or write errors"))
        else:
            out.append(Check(f"disk:{name}", "ok", f"{name} is healthy"))
        if d["temp"] is not None:  # a disk that is spun down reports no temperature, and is not woken to ask
            t = d["temp"]
            status = "crit" if t >= DISK_CRIT_C else "warn" if t >= DISK_WARN_C else "ok"
            limit = f" (limit {DISK_CRIT_C if status == 'crit' else DISK_WARN_C} C)" if status != "ok" else ""
            out.append(Check(f"disktemp:{name}", status, f"{name} is at {t} C{limit}", 300))
    return out


def array_checks(var: dict[str, str]) -> tuple[list[Check], float | None]:
    """Checks from var.ini, and how far a running parity check is (None when none is running)."""
    state = var.get("mdState", "")
    out = [Check("array", "ok", "The array is started") if state == "STARTED"
           else Check("array", "crit", f"The array is not started ({state.lower().replace('_', ' ') or 'state unknown'})")]
    errors = _int(var.get("sbSyncErrs")) or 0
    out.append(Check("parity", "warn", f"The last parity check found {errors} errors") if errors else Check("parity", "ok", "No parity errors"))
    pos, size = _int(var.get("mdResyncPos")) or 0, _int(var.get("mdResyncSize")) or 0
    progress = round(100 * pos / size, 1) if pos and size else None
    if progress is not None:
        doing = "Parity check" if var.get("mdResyncAction", "check").startswith("check") else "Rebuild"
        out.append(Check("paritycheck", "notice", f"{doing} running, {progress:.1f}% done"))
    return out, progress


def gpu(csv: str) -> dict:
    """One line of nvidia-smi: load, temperature, watts, fan, memory used and total. Fields the card lacks are left out."""
    line = next((x for x in csv.splitlines() if x.strip()), "")
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != 6:
        return {}
    out = {}
    for key, raw in zip(("gpu_pct", "gpu_temp_c", "gpu_w", "fan_pct", "mem_used", "mem_total"), parts, strict=True):
        try:
            out[key] = float(raw)
        except ValueError:
            continue
    return out


def _size(kb: float) -> str:
    n = kb * 1024
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if n >= 100 or unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return ""


# ---- The module ------------------------------------------------------------


def _read(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


class Unraid(Module):
    type, name, icon, hotkey, order = "unraid", "UNRAID", "nas", "U", 10
    about = "Array, disks and the server itself"
    fields = [
        Field("proc", "Folder with the server's /proc", default="/host/proc", required=True),
        Field("sys", "Folder with the server's /sys", default="/host/sys", required=True),
        Field("emhttp", "Folder with /var/local/emhttp", default="/host/emhttp", required=True,
              help="Unraid keeps the state of the array and every disk here."),
    ]
    connect = """Argus reads Unraid from three folders, mapped read-only into its container.
The Unraid template adds them for you:

- `/proc` as `/host/proc`
- `/sys` as `/host/sys`
- `/var/local/emhttp` as `/host/emhttp`

Nothing on Unraid needs to be turned on, and Argus cannot change anything there.

For the graphics card's load, temperature and watts, add `--runtime=nvidia` to Extra Parameters
in the container's settings. This needs the Nvidia Driver plugin, which Frigate and Plex use as well.

The watts shown are what the processor (and the graphics card) report about themselves, not what
the server draws from the wall. For wall power, put the server on a metering smart plug and pick
its sensor under SETUP."""

    def _var(self, cfg: dict) -> dict[str, str]:
        text = _read(Path(cfg["emhttp"]) / "var.ini")
        if text is None:
            raise Problem(f"The folder {cfg['emhttp']} is not mapped, so the array cannot be read. Map /var/local/emhttp to it, read-only.")
        return ini(text).get("", {})

    def test(self, ctx):
        cfg = ctx.cfg
        var = self._var(cfg)
        if _read(Path(cfg["proc"]) / "stat") is None:
            raise Problem(f"The folder {cfg['proc']} is not mapped. Map the server's /proc to it, read-only.")
        count = len(disks(ini(_read(Path(cfg["emhttp"]) / "disks.ini") or "")))
        state = "started" if var.get("mdState") == "STARTED" else "not started"
        return f"Reading {var.get('NAME', 'the server')}, Unraid {var.get('version', '?')}. The array is {state} with {count} disks."

    def collect(self, ctx):
        csv = None
        if shutil.which("nvidia-smi"):
            try:
                csv = subprocess.run(NVIDIA, capture_output=True, text=True, timeout=8, check=False).stdout
            except (OSError, subprocess.SubprocessError) as e:
                ctx.debug(f"nvidia-smi did not answer: {e}")
        return self.collect_at(ctx, ctx.app.clock(), csv)

    def collect_at(self, ctx, now: float, gpu_csv: str | None) -> list[Node]:
        cfg = ctx.cfg
        proc, sys_, em = Path(cfg["proc"]), Path(cfg["sys"]), Path(cfg["emhttp"])
        var = self._var(cfg)
        m: dict = {}

        stat = _read(proc / "stat")
        if stat is None:
            raise Problem(f"The folder {proc} is not mapped. Map the server's /proc to it, read-only.")
        reading = cpu_busy_total(stat)
        if (v := cpu_pct(ctx.state.get("cpu"), reading)) is not None:
            m["cpu_pct"] = v
        ctx.state["cpu"] = reading
        if (v := mem_pct(meminfo(_read(proc / "meminfo") or ""))) is not None:
            m["mem_pct"] = v
        if text := _read(proc / "uptime"):
            m["uptime_s"] = int(float(text.split()[0]))
        if text := _read(proc / "loadavg"):
            m["load1"] = float(text.split()[0])

        # Pid 1 is in the server's own network namespace; plain /proc/net/dev would show the container's.
        net = _read(proc / "1" / "net" / "dev")
        if net is not None:
            counters = net_counters(net)
            real = [n for n in counters if (sys_ / "class" / "net" / n / "device").exists()]
            rx = ctx.rate("rx", sum(counters[n][0] for n in real), now) if real else None
            tx = ctx.rate("tx", sum(counters[n][1] for n in real), now) if real else None
            if rx is not None and tx is not None:
                m["net_rx_bps"], m["net_tx_bps"] = round(rx * 8, 0), round(tx * 8, 0)

        temps = []
        for chip in sorted((sys_ / "class" / "hwmon").glob("*/name")):
            if (_read(chip) or "").strip() in CPU_SENSORS:
                temps += [int(t) / 1000 for f in chip.parent.glob("temp*_input") if (t := (_read(f) or "").strip()).lstrip("-").isdigit()]
        if temps:
            m["temp_c"] = round(max(temps), 1)

        # Intel's energy counter, in millionths of a joule. Its rate is the processor's watts.
        watts, sources = 0.0, []
        energy = (_read(sys_ / "class" / "powercap" / "intel-rapl:0" / "energy_uj") or "").strip()
        if energy.isdigit() and (rate := ctx.rate("rapl", int(energy), now)) is not None:
            watts += rate / 1e6
            sources.append("cpu")
        card = gpu(gpu_csv or "")
        for key in ("gpu_pct", "gpu_temp_c"):
            if key in card:
                m[key] = card[key]
        if "gpu_w" in card:
            watts += card["gpu_w"]
            sources.append("gpu")
        if sources:
            m["power_w"] = round(watts, 1)

        found = disks(ini(_read(em / "disks.ini") or ""))
        data = [d for d in found if d["type"] == "Data" and d["fs_size"] and d["fs_used"] is not None]
        size, used = sum(d["fs_size"] for d in data), sum(d["fs_used"] for d in data)
        if size:
            m["disk_pct"] = round(100 * used / size, 1)

        checks, progress = array_checks(var)
        started = var.get("mdState") == "STARTED"
        array_rows = [["State", var.get("fsState") or ("Started" if started else "Stopped")]]
        if progress is not None:
            array_rows.append(["Parity check", f"{progress:.1f}%"])
        array_rows.append(["Last check", f"{_int(var.get('sbSyncErrs')) or 0} errors"])
        if size:
            array_rows += [["Size", _size(size)], ["Free", _size(size - used)]]
        if var.get("version"):
            array_rows.append(["Unraid", var["version"]])
        pct = lambda d: round(100 * d["fs_used"] / d["fs_size"], 1) if d["fs_size"] and d["fs_used"] is not None else None  # noqa: E731
        rows = [[d["name"], d["device"], "asleep" if d["temp"] is None and d["asleep"] else f"{d['temp']} C" if d["temp"] is not None else "",
                 "OK" if d["status"] == "DISK_OK" else d["status"].removeprefix("DISK_"), d["errors"],
                 f"{pct(d):.0f}%" if pct(d) is not None else ""] for d in found]
        pools = [[d["name"], pct(d), f"{_size(d['fs_used'])} of {_size(d['fs_size'])}"] for d in found if d["type"] == "Cache" and pct(d) is not None]
        if size:
            pools.append(["array", m["disk_pct"], f"{_size(used)} of {_size(size)}"])
        sections = [Section("ARRAY", "kv", rows=array_rows), Section("DISKS", "table", ["Disk", "Device", "Temp", "State", "Errors", "Used"], rows)]
        if pools:
            sections.append(Section("POOLS", "bars", rows=pools))
        if card:
            words = {"gpu_pct": ("Load", "{:.0f}%"), "gpu_temp_c": ("Temperature", "{:.0f} C"), "gpu_w": ("Power", "{:.0f} W"), "fan_pct": ("Fan", "{:.0f}%")}
            gpu_rows = [[label, form.format(card[k])] for k, (label, form) in words.items() if k in card]
            if "mem_used" in card and "mem_total" in card:
                gpu_rows.append(["Memory", f"{card['mem_used']:.0f} of {card['mem_total']:.0f} MB"])
            sections.append(Section("GPU", "kv", rows=gpu_rows))

        return [Node(
            headline=f"Array {'started' if started else 'stopped'}, {len(found)} disks",
            metrics=m, power_source="+".join(sources), checks=checks + disk_checks(found), sections=sections,
        )]
