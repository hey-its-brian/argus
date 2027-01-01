"""Turns readings into statuses and problems. No network, no clock: the time always comes in.

A failing check has to stay failing for its holding time before it becomes an
open problem, and has to stay good for as long before the problem closes. That
is what keeps a value hovering around its limit from alerting every minute.
"""

from datetime import datetime, timedelta

from .modules.base import Check

DEFAULTS = {
    "cpu_warn": 90, "cpu_hold": 600,
    "mem_warn": 90, "mem_hold": 600,
    "disk_warn": 85, "disk_crit": 95,
    "temp_warn": 80, "temp_hold": 300,
}
RANK = {"ok": 0, "notice": 1, "warn": 2, "crit": 3}
MISSES_BEFORE_DOWN = 2


def standard_checks(metrics: dict, thresholds: dict) -> list[Check]:
    """The checks every system gets, for the standard metrics it reports."""
    t = DEFAULTS | {k: v for k, v in thresholds.items() if v not in ("", None)}
    out = []
    if (v := metrics.get("cpu_pct")) is not None:
        bad = v > t["cpu_warn"]
        out.append(Check("cpu", "warn" if bad else "ok", f"CPU at {v:.0f}%" + (f" (limit {t['cpu_warn']:g}%)" if bad else ""), t["cpu_hold"]))
    if (v := metrics.get("mem_pct")) is not None:
        bad = v > t["mem_warn"]
        out.append(Check("mem", "warn" if bad else "ok", f"RAM at {v:.0f}%" + (f" (limit {t['mem_warn']:g}%)" if bad else ""), t["mem_hold"]))
    if (v := metrics.get("disk_pct")) is not None:
        status = "crit" if v > t["disk_crit"] else "warn" if v > t["disk_warn"] else "ok"
        limit = t["disk_crit"] if status == "crit" else t["disk_warn"]
        out.append(Check("disk", status, f"Storage {v:.0f}% full" + (f" (limit {limit:g}%)" if status != "ok" else "")))
    if (v := metrics.get("temp_c")) is not None:
        bad = v > t["temp_warn"]
        out.append(Check("temp", "warn" if bad else "ok", f"{v:.0f} C" + (f" (limit {t['temp_warn']:g} C)" if bad else ""), t["temp_hold"]))
    return out


class Tracker:
    """Remembers which checks are failing and for how long. Everything is in the database, so a restart changes nothing."""

    def __init__(self, db):
        self.db = db
        self._misses: dict[str, int] = {}

    def _rows(self, node: str) -> dict[str, dict]:
        return {r["key"]: r for r in self.db.all("SELECT * FROM problems WHERE node = ? AND resolved IS NULL", node)}

    def _state(self, node: str) -> str:
        worst = max((RANK[r["status"]] for r in self._rows(node).values() if r["opened"] is not None), default=0)
        return "crit" if worst == RANK["crit"] else "warn" if worst == RANK["warn"] else "ok"

    def update(self, node: str, checks: list[Check], now: float) -> tuple[str, list[dict], list[dict]]:
        """A good poll. Returns the node's state and the problems that just opened and just resolved."""
        self._misses.pop(node, None)
        rows, opened, resolved = self._rows(node), [], []
        failing = {c.key: c for c in checks if RANK.get(c.status, 0) >= RANK["warn"]}
        for key, c in failing.items():
            hold, row = float(c.hold or 0), rows.get(key)
            if row is None:
                pid = self.db.run(
                    "INSERT INTO problems (node, key, status, message, hold, first_seen, opened, last_bad) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    node, key, c.status, c.message, hold, now, now if hold <= 0 else None, now,
                )
                if hold <= 0:
                    opened.append(self.db.one("SELECT * FROM problems WHERE id = ?", pid))
                continue
            worse = row["opened"] is not None and RANK[c.status] > RANK[row["status"]]
            opens = row["opened"] is None and now - row["first_seen"] >= hold
            self.db.update("problems", "id", row["id"], status=c.status, message=c.message, hold=hold, last_bad=now,
                           opened=now if opens else row["opened"])
            if opens or worse:
                opened.append(self.db.one("SELECT * FROM problems WHERE id = ?", row["id"]))
        for key, row in rows.items():
            if key in failing:
                continue
            if row["opened"] is None:
                self.db.run("DELETE FROM problems WHERE id = ?", row["id"])  # it never held long enough to count
            elif key == "reachable" or now - row["last_bad"] >= row["hold"]:
                self.db.update("problems", "id", row["id"], resolved=now)
                resolved.append(row | {"resolved": now})
        return self._state(node), opened, resolved

    def missed(self, node: str, now: float, message: str) -> tuple[str, list[dict], list[dict]]:
        """A poll that got no usable answer. The second in a row makes the node DOWN."""
        self._misses[node] = self._misses.get(node, 0) + 1
        row = self._rows(node).get("reachable")
        if row is not None:
            self.db.update("problems", "id", row["id"], last_bad=now, message=message)
            return "down", [], []
        if self._misses[node] < MISSES_BEFORE_DOWN:
            return self._state(node), [], []
        pid = self.db.run(
            "INSERT INTO problems (node, key, status, message, hold, first_seen, opened, last_bad) VALUES (?, 'reachable', 'crit', ?, 0, ?, ?, ?)",
            node, message, now, now, now,
        )
        return "down", [self.db.one("SELECT * FROM problems WHERE id = ?", pid)], []

    def open(self) -> list[dict]:
        return self.db.all("SELECT * FROM problems WHERE resolved IS NULL AND opened IS NOT NULL ORDER BY opened")

    def forget(self, system: str) -> None:
        self.db.run("DELETE FROM problems WHERE node = ? OR node LIKE ?", system, system + ":%")
        for node in [n for n in self._misses if n == system or n.startswith(system + ":")]:
            del self._misses[node]


def in_quiet(windows: list[dict], when: datetime) -> bool:
    """Whether `when` falls in a quiet window. A window's days name the day it starts on; Monday is 0."""
    clock = when.strftime("%H:%M")
    yesterday = (when - timedelta(days=1)).weekday()
    for w in windows or []:
        start, end, days = w.get("start", ""), w.get("end", ""), w.get("days", [])
        if not start or not end or start == end:
            continue
        if start < end:
            if when.weekday() in days and start <= clock < end:
                return True
        elif (when.weekday() in days and clock >= start) or (yesterday in days and clock < end):
            return True
    return False
