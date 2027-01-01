"""SQLite storage. One connection shared by every thread behind a lock."""

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS systems (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 0,
  interval INTEGER NOT NULL DEFAULT 30,
  config TEXT NOT NULL DEFAULT '{}',
  thresholds TEXT NOT NULL DEFAULT '{}',
  power_entity TEXT NOT NULL DEFAULT '',
  sort INTEGER NOT NULL DEFAULT 100
);
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  system TEXT NOT NULL,
  name TEXT NOT NULL,
  icon TEXT NOT NULL,
  state TEXT NOT NULL,
  snapshot TEXT NOT NULL,
  ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (ts REAL NOT NULL, node TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL);
CREATE INDEX IF NOT EXISTS samples_node ON samples (node, metric, ts);
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS rollups (
  node TEXT NOT NULL,
  metric TEXT NOT NULL,
  ts REAL NOT NULL,
  avg REAL,
  min REAL,
  max REAL,
  PRIMARY KEY (node, metric, ts)
);
CREATE TABLE IF NOT EXISTS problems (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  node TEXT NOT NULL,
  key TEXT NOT NULL,
  status TEXT NOT NULL,
  message TEXT NOT NULL,
  hold REAL NOT NULL DEFAULT 0,
  first_seen REAL NOT NULL,
  opened REAL,
  last_bad REAL NOT NULL,
  resolved REAL,
  alerted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS problems_open ON problems (resolved, node);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created REAL NOT NULL,
  title TEXT NOT NULL,
  message TEXT NOT NULL,
  level TEXT NOT NULL,
  tries INTEGER NOT NULL DEFAULT 0,
  next_try REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  level INTEGER NOT NULL,
  system TEXT,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS logs_level ON logs (level, id);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ssh_hosts (host TEXT PRIMARY KEY, keytype TEXT NOT NULL, key TEXT NOT NULL);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        path.chmod(0o600)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(SCHEMA)

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        with self._lock:
            row = self._con.execute(sql, args).fetchone()
            return dict(row) if row else None

    def run(self, sql: str, *args) -> int:
        """Execute a write. Returns the new row id for inserts."""
        with self._lock:
            return self._con.execute(sql, args).lastrowid

    def many(self, sql: str, rows: list) -> None:
        """One write for many rows, in a single transaction."""
        if not rows:
            return
        with self._lock:
            self._con.execute("BEGIN")
            try:
                self._con.executemany(sql, rows)
            finally:
                self._con.execute("COMMIT")

    def update(self, table: str, key: str, value, **cols) -> None:
        sets = ", ".join(f"{c} = ?" for c in cols)
        self.run(f"UPDATE {table} SET {sets} WHERE {key} = ?", *cols.values(), value)

    def get(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key = ?", key)
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.run(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            key,
            json.dumps(value),
        )

    def close(self) -> None:
        with self._lock:
            self._con.close()
