"""Metric history: every reading for a day, then five-minute averages for a month."""

import math

BUCKET = 300  # seconds in a rollup


class History:
    def __init__(self, db):
        self.db = db

    def record(self, node: str, metrics: dict, ts: float) -> None:
        rows = []
        for metric, value in metrics.items():
            if isinstance(value, (int, float)) and not (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
                rows.append((ts, node, metric, float(value)))
        self.db.many("INSERT INTO samples (ts, node, metric, value) VALUES (?, ?, ?, ?)", rows)

    def series(self, node: str, metric: str, since: float, until: float, now: float | None = None) -> list[list[float]]:
        """Points as [time, average, lowest, highest]. Recent ranges come from the readings, older ones from the rollups."""
        now = until if now is None else now
        if since >= now - self.db.get("raw_hours", 24) * 3600:
            rows = self.db.all("SELECT ts, value FROM samples WHERE node = ? AND metric = ? AND ts >= ? AND ts <= ? ORDER BY ts",
                               node, metric, since, until)
            return [[r["ts"], r["value"], r["value"], r["value"]] for r in rows]
        rows = self.db.all("SELECT ts, avg, min, max FROM rollups WHERE node = ? AND metric = ? AND ts >= ? AND ts <= ? ORDER BY ts",
                           node, metric, since, until)
        return [[r["ts"], r["avg"], r["min"], r["max"]] for r in rows]

    def sparks(self, metrics: list[str], now: float, minutes: int = 60, points: int = 30) -> dict[str, dict[str, list]]:
        """The last hour of several metrics for every node, in one query. A point without readings is None."""
        start, width = now - minutes * 60, minutes * 60 / points
        marks = ", ".join("?" for _ in metrics)
        rows = self.db.all(
            f"SELECT node, metric, CAST((ts - ?) / ? AS INTEGER) AS slot, AVG(value) AS v FROM samples "
            f"WHERE ts >= ? AND ts <= ? AND metric IN ({marks}) GROUP BY node, metric, slot",
            start, width, start, now, *metrics,
        )
        out: dict[str, dict[str, list]] = {}
        for r in rows:
            line = out.setdefault(r["node"], {}).setdefault(r["metric"], [None] * points)
            line[min(r["slot"], points - 1)] = r["v"]
        return out

    def spark(self, node: str, metric: str, now: float, minutes: int = 60, points: int = 30) -> list:
        return self.sparks([metric], now, minutes, points).get(node, {}).get(metric, [None] * points)

    def rollup(self, now: float) -> None:
        """Fill in every finished five-minute bucket that has not been rolled up yet."""
        until = now - now % BUCKET
        since = self.db.get("rolled_until")
        if since is None:
            first = self.db.one("SELECT MIN(ts) AS ts FROM samples")["ts"]
            if first is None:
                return
            since = first - first % BUCKET
        if since >= until:
            return
        self.db.run(
            "INSERT OR REPLACE INTO rollups (node, metric, ts, avg, min, max) "
            "SELECT node, metric, CAST(ts / ? AS INTEGER) * ?, AVG(value), MIN(value), MAX(value) FROM samples "
            "WHERE ts >= ? AND ts < ? GROUP BY node, metric, CAST(ts / ? AS INTEGER)",
            BUCKET, float(BUCKET), since, until, BUCKET,
        )
        self.db.set("rolled_until", until)

    def prune(self, now: float, raw_hours: int | None = None, rollup_days: int | None = None) -> None:
        raw_hours = self.db.get("raw_hours", 24) if raw_hours is None else raw_hours
        rollup_days = self.db.get("rollup_days", 30) if rollup_days is None else rollup_days
        self.db.run("DELETE FROM samples WHERE ts < ?", now - raw_hours * 3600)
        self.db.run("DELETE FROM rollups WHERE ts < ?", now - rollup_days * 86400)

    def forget(self, system: str) -> None:
        for table in ("samples", "rollups"):
            self.db.run(f"DELETE FROM {table} WHERE node = ? OR node LIKE ?", system, system + ":%")
