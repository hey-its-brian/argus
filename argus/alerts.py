"""Decides which problems are announced, and keeps trying until an alert is delivered.

An alert goes out when a problem opens and when it ends, never in between.
Inside a quiet window nothing new is announced; a problem that is still open
when the window ends is announced then.
"""

from datetime import datetime

from . import notify
from .rules import RANK, in_quiet

GIVE_UP_AFTER = 86400
DEFAULT = {"kind": "off", "url": "", "min_level": "warn"}


class Outbox:
    def __init__(self, db, log, box=None, send=notify.send):
        self.db, self.log, self.box, self.send = db, log, box, send

    def _cfg(self) -> dict:
        return DEFAULT | (self.db.get("alerts") or {})

    def _on(self) -> bool:
        cfg = self._cfg()
        return cfg["kind"] != "off" and bool(cfg["url"].strip())

    def _queue(self, title: str, message: str, level: str, now: datetime) -> None:
        self.db.run("INSERT INTO outbox (created, title, message, level, next_try) VALUES (?, ?, ?, ?, 0)",
                    now.timestamp(), title, message, level)

    def problem_opened(self, problem: dict, name: str, now: datetime) -> None:
        """Call for every problem the tracker reports as opened, including one that just got worse."""
        row = self.db.one("SELECT * FROM problems WHERE id = ?", problem["id"])
        if row is None or row["resolved"] is not None or not self._on():
            return
        rank = RANK[row["status"]]
        if rank <= row["alerted"] or rank < RANK[self._cfg()["min_level"]]:
            return
        if in_quiet(self.db.get("quiet", []), now):
            return
        word = "Critical" if row["status"] == "crit" else "Warning"
        self._queue(f"{name}: {row['message']}", f"{word} since {now:%H:%M}", "warning" if row["status"] == "crit" else "notice", now)
        self.db.update("problems", "id", row["id"], alerted=rank)

    def problem_resolved(self, problem: dict, name: str, now: datetime) -> None:
        """Only a problem that was announced gets an all-clear. That one is sent in a quiet window too."""
        row = self.db.one("SELECT * FROM problems WHERE id = ?", problem["id"])
        if row is None or not row["alerted"] or not self._on():
            return
        self._queue(f"{name} is back to normal", row["message"], "info", now)
        self.db.update("problems", "id", row["id"], alerted=0)

    def window_closed(self, open_problems: list[dict], names: dict, now: datetime) -> None:
        """A quiet window just ended: announce what is still wrong."""
        for p in open_problems:
            system = p["node"].split(":")[0]
            self.problem_opened(p, names.get(p["node"]) or names.get(system) or system.upper(), now)

    def flush(self, now: float) -> None:
        """Send what is due. A failed alert is tried again after 30 s, 60 s, 2 min ... up to every 15 min, for a day."""
        for row in self.db.all("SELECT * FROM outbox WHERE next_try <= ? ORDER BY id", now):
            if now - row["created"] > GIVE_UP_AFTER:
                self.db.run("DELETE FROM outbox WHERE id = ?", row["id"])
                self.log.warning(f"An alert could not be delivered for a day and was dropped: {row['title']}")
                continue
            try:
                self.send(self._cfg(), self._token(), row["title"], row["message"], row["level"])
            except Exception as e:  # noqa: BLE001 - whatever went wrong, the alert stays queued
                tries = row["tries"] + 1
                self.db.update("outbox", "id", row["id"], tries=tries, next_try=now + min(900, 30 * 2 ** (tries - 1)))
                if tries == 1:
                    self.log.warning(f"An alert could not be sent and will be tried again: {e}")
                continue
            self.db.run("DELETE FROM outbox WHERE id = ?", row["id"])

    def _token(self) -> str:
        sealed = self.db.get("alert_token")
        if not sealed or self.box is None:
            return ""
        try:
            return self.box.open(sealed)
        except ValueError:
            return ""
