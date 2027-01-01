"""What a system module looks like.

To watch a new kind of system, drop a file in this folder with a `Module`
subclass. It is found by itself: the tile, the settings form, the graphs and
the status all come from what the class declares and what `collect` returns.

    class Example(Module):
        type = "example"
        name = "EXAMPLE"
        icon = "server"                # a key in web/icons.js
        hotkey = "X"
        order = 110
        about = "Health of Example"
        fields = [Field("url", "Address", required=True)]
        connect = "What to turn on at the other end, in Markdown."

        def test(self, ctx):
            return "Connected"         # or raise Problem("why not")

        def collect(self, ctx):
            return [Node(metrics={"cpu_pct": 12.0}, checks=[Check("fan", "ok", "The fan turns")])]

Keep connections in `ctx.state` and reuse them on the next poll. Never sign in
again on every poll: that fills session tables and login logs on the system
being watched.
"""

from dataclasses import asdict, dataclass, field

import paramiko

from ..net import Problem, client, explain, ssh, ssh_run

__all__ = ["Check", "Context", "Field", "Module", "Node", "Problem", "Section", "client", "explain", "ssh", "ssh_run"]

STANDARD = ("cpu_pct", "mem_pct", "disk_pct", "temp_c", "net_rx_bps", "net_tx_bps", "power_w", "uptime_s")


@dataclass
class Field:
    key: str
    label: str
    type: str = "text"  # text, password, number, bool, select, lines
    default: object = ""
    help: str = ""
    required: bool = False
    options: list = field(default_factory=list)  # select: [value, label] pairs
    when: dict = field(default_factory=dict)  # only shown when these other fields match

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Check:
    """One thing that is right or wrong. `hold` is how many seconds it must stay wrong before it counts."""

    key: str
    status: str  # ok, notice, warn, crit
    message: str
    hold: int | None = None


@dataclass
class Section:
    """A block on the system's page. kv: rows of [label, value]. table: columns and rows. bars: rows of [label, percent, text]."""

    title: str
    kind: str
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)


@dataclass
class Node:
    """One tile's worth of readings. `key` is empty for the system itself, or names a device behind it."""

    key: str = ""
    name: str = ""
    icon: str = ""
    headline: str = ""
    metrics: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    sections: list = field(default_factory=list)
    power_source: str = ""


class Context:
    """What a module gets to work with during a test or a poll."""

    def __init__(self, app, system: str, cfg: dict, state: dict | None = None):
        self.app, self.system, self.cfg = app, system, cfg
        self.state = state if state is not None else {}
        self.db, self.box = app.db, app.box

    def debug(self, message):
        self.app.log.debug(message, self.system)

    def notice(self, message):
        self.app.log.notice(message, self.system)

    def rate(self, key: str, value: float, now: float) -> float | None:
        """Per-second change of a counter since the last poll. None on the first reading, or when the counter went backwards."""
        seen = self.state.setdefault("_rates", {})
        before = seen.get(key)
        seen[key] = (value, now)
        if before is None:
            return None
        old, then = before
        if now <= then or value < old:
            return None
        return (value - old) / (now - then)


def busy_pct(before: tuple[int, int] | None, now: tuple[int, int]) -> float | None:
    """CPU use between two readings of (busy ticks, all ticks). None on the first reading or after a reboot."""
    if not before or now[1] <= before[1] or now[0] < before[0]:
        return None
    return round(100 * (now[0] - before[0]) / (now[1] - before[1]), 1)


def script_parts(output: str) -> dict[str, str]:
    """The output of a script made of "echo @@name; command" steps, cut at its @@name lines."""
    out, name = {}, None
    for line in output.splitlines():
        if line.startswith("@@"):
            name = line[2:].strip()
            out[name] = []
        elif name is not None:
            out[name].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def ssh_script(ctx: Context, script: str, what: str, timeout: int = 20) -> str:
    """Run one script on the SSH connection kept in ctx.state, made from the settings host, port, user and password.

    A connection that died since the last poll is replaced once.
    """
    cfg = ctx.cfg
    for attempt in (1, 2):
        try:
            if "ssh" not in ctx.state:
                ctx.state["ssh"] = ssh(ctx, cfg["host"], int(cfg.get("port") or 22), cfg["user"], cfg.get("password") or "")
            return ssh_run(ctx, ctx.state["ssh"], script, timeout=timeout).decode(errors="replace")
        except (paramiko.SSHException, OSError, EOFError) as e:
            ssh_close(ctx)
            if attempt == 2:
                raise Problem(explain(e, f"{what} over SSH")) from None
            ctx.debug(f"The SSH connection was lost ({e}); connecting again")
        except Problem:
            ssh_close(ctx)
            raise
    raise Problem(f"{what} over SSH: no connection")  # not reached; the loop returns or raises


def ssh_close(ctx: Context) -> None:
    if c := ctx.state.pop("ssh", None):
        try:
            c.close()
        except Exception:  # noqa: BLE001 - closing a dead connection may fail, and that is fine
            pass


def number(value) -> float | None:
    """A number from an API answer, or None for anything else (a missing field, a word, true or false)."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def speed(bps: float) -> str:
    return f"{bps / 1e6:.1f} Mb/s" if bps >= 1e5 else f"{bps / 1e3:.0f} kb/s"


def size(n: float) -> str:
    """A number of bytes in the unit that fits, with three figures: 1.62 TB, 43.0 MB, 512 GB."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if n >= 100 or unit == "B" else f"{n:.1f} {unit}" if n >= 10 else f"{n:.2f} {unit}"
        n /= 1000
    return ""


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{seconds // size} {unit} ago"
    return f"{seconds} s ago"


class Module:
    type = ""
    name = ""
    icon = "server"
    hotkey = ""
    order = 100
    about = ""
    interval = 30
    fields: list[Field] = []
    connect = ""

    def defaults(self) -> dict:
        return {f.key: f.default for f in self.fields}

    def active_fields(self, cfg: dict) -> list[Field]:
        return [f for f in self.fields if all(cfg.get(k) == v for k, v in f.when.items())]

    def missing(self, cfg: dict) -> list[str]:
        return [f.label for f in self.active_fields(cfg) if f.required and cfg.get(f.key) in ("", None, [])]

    def test(self, ctx: Context) -> str:
        raise NotImplementedError

    def collect(self, ctx: Context) -> list[Node]:
        raise NotImplementedError

    def close(self, ctx: Context) -> None:
        """Drop any connection kept in ctx.state. Called after a failed poll and when a system is turned off."""
