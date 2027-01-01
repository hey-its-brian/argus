"""The heart of Argus: which systems exist, when each is polled, and what happens to what comes back."""

import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import modules as module_loader
from .alerts import Outbox
from .db import DB
from .history import History
from .logs import NAMES as LOG_NAMES
from .logs import Log
from .modules.base import Context, Module, Node, Problem
from .net import explain
from .rules import DEFAULTS, Tracker, in_quiet, standard_checks
from .secrets import Box

SEALED = "enc:"
POWER_SENSOR_MAX_AGE = 300
FORGET_DEVICE_AFTER = 86400
MIN_INTERVAL, MAX_INTERVAL = 5, 3600
SPARK_METRICS = ["cpu_pct", "mem_pct", "temp_c", "net_rx_bps", "net_tx_bps", "power_w"]
LEVEL = {"ok": 0, "warn": 1, "crit": 2, "down": 2}  # how a node state counts toward the overall status


class App:
    def __init__(self, config_dir: Path, demo: bool = False, clock=time.time, modules: dict[str, Module] | None = None):
        self.config_dir, self.demo, self.clock = Path(config_dir), demo, clock
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.db = DB(self.config_dir / "argus.db")
        self.box = Box(self.config_dir / "secret.key")
        self.log = Log(self.db)
        self.modules = modules if modules is not None else module_loader.load(demo)
        self.history = History(self.db)
        self.tracker = Tracker(self.db)
        self.outbox = Outbox(self.db, self.log, self.box)
        self.power_sensors: dict[str, tuple[float, float]] = {}  # Home Assistant entity id -> (watts, when)

        self._lock = threading.RLock()
        self._states: dict[str, dict] = {}  # what each module keeps between polls (connections, counters)
        self._due: dict[str, float] = {}
        self._running: dict[str, tuple[Future, float, int]] = {}  # future, started, misses already counted
        self._said: dict[str, str] = {}
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="poll")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_upkeep = self._last_prune = 0.0
        self._was_quiet = False
        self._seed()
        if demo and not self.db.get("demo_backfilled"):
            from .modules import demo as demo_lab

            demo_lab.backfill(self, self.clock())
            self.db.set("demo_backfilled", True)

    # ---- Systems -----------------------------------------------------------

    def _seed(self) -> None:
        if self.db.get("seeded"):
            return
        for m in self.modules.values():
            self.db.run("INSERT OR IGNORE INTO systems (id, type, name, enabled, interval, sort) VALUES (?, ?, ?, ?, ?, ?)",
                        m.type, m.type, m.name, int(self.demo), m.interval, m.order)
        self.db.set("seeded", True)

    def systems(self) -> list[dict]:
        rows = self.db.all("SELECT * FROM systems ORDER BY sort, id")
        return [r for r in rows if r["type"] in self.modules]

    def system(self, sid: str) -> dict:
        row = self.db.one("SELECT * FROM systems WHERE id = ?", sid)
        if row is None or row["type"] not in self.modules:
            raise KeyError(sid)
        return row

    def module(self, sid: str) -> Module:
        return self.modules[self.system(sid)["type"]]

    def config(self, sid: str) -> dict:
        """The system's settings with defaults filled in and passwords readable."""
        s = self.system(sid)
        m = self.modules[s["type"]]
        out = m.defaults() | {k: v for k, v in json.loads(s["config"]).items() if k in m.defaults()}
        for f in m.fields:
            value = out.get(f.key)
            if f.type == "password" and isinstance(value, str) and value.startswith(SEALED):
                try:
                    out[f.key] = self.box.open(value[len(SEALED):])
                except ValueError as e:
                    self.log.warning(str(e), sid)
                    out[f.key] = ""
            if f.type == "password" and out.get(f.key):
                self.log.hide(out[f.key])
        return out

    def thresholds(self, sid: str) -> dict:
        return DEFAULTS | json.loads(self.system(sid)["thresholds"])

    def add(self, type_: str, name: str | None = None) -> str:
        m = self.modules[type_]
        with self._lock:
            taken = {r["id"] for r in self.db.all("SELECT id FROM systems")}
            n, sid = 1, type_
            while sid in taken:
                n += 1
                sid = f"{type_}-{n}"
            self.db.run("INSERT INTO systems (id, type, name, enabled, interval, sort) VALUES (?, ?, ?, 0, ?, ?)",
                        sid, type_, name or (m.name if n == 1 else f"{m.name} {n}"), m.interval, m.order)
        return sid

    def save(self, sid: str, *, name=None, enabled=None, interval=None, config=None, thresholds=None, power_entity=None) -> None:
        s = self.system(sid)
        m = self.modules[s["type"]]
        cols: dict = {}
        if name is not None and str(name).strip():
            cols["name"] = str(name).strip()[:40]
        if enabled is not None:
            cols["enabled"] = int(bool(enabled))
        if interval is not None:
            cols["interval"] = max(MIN_INTERVAL, min(MAX_INTERVAL, int(interval)))
        if thresholds is not None:
            cols["thresholds"] = json.dumps({k: float(v) for k, v in thresholds.items() if k in DEFAULTS and v not in ("", None)})
        if power_entity is not None:
            cols["power_entity"] = str(power_entity).strip()
        if config is not None:
            stored = json.loads(s["config"])
            for f in m.fields:
                if f.key not in config:
                    continue
                value = config[f.key]
                if f.type == "password":
                    if value in ("", None):
                        continue  # an empty password keeps the saved one
                    self.log.hide(str(value))
                    value = SEALED + self.box.seal(str(value))
                stored[f.key] = value
            cols["config"] = json.dumps(stored)
        if not cols:
            return
        self.db.update("systems", "id", sid, **cols)
        if "config" in cols or cols.get("enabled") == 0 or "interval" in cols:
            self._close(sid)
        with self._lock:
            self._due.pop(sid, None)

    def remove(self, sid: str) -> None:
        self.system(sid)
        self._close(sid)
        self.db.run("DELETE FROM systems WHERE id = ?", sid)
        self.db.run("DELETE FROM nodes WHERE system = ?", sid)
        self.db.run("DELETE FROM settings WHERE key LIKE ?", f"%:{sid}")
        self.history.forget(sid)
        self.tracker.forget(sid)
        with self._lock:
            self._due.pop(sid, None)
            self._said.pop(sid, None)

    def _ctx(self, sid: str, cfg: dict | None = None, state: dict | None = None) -> Context:
        if state is None:
            with self._lock:
                state = self._states.setdefault(sid, {})
        return Context(self, sid, self.config(sid) if cfg is None else cfg, state)

    def _close(self, sid: str) -> None:
        """Let the module drop its connections, and forget its counters."""
        with self._lock:
            state = self._states.pop(sid, None)
        if state is None:
            return
        try:
            self.module(sid).close(Context(self, sid, self.config(sid), state))
        except Exception as e:  # noqa: BLE001 - closing must never stop anything else
            self.log.debug(f"Closing the connection failed: {e}", sid)

    def test(self, sid: str, cfg: dict | None = None) -> str:
        """Try the settings, saved or not. Returns a sentence, or raises Problem with one."""
        m, saved = self.module(sid), self.config(sid)
        merged = dict(saved)
        for f in m.fields:
            if cfg is not None and f.key in cfg and not (f.type == "password" and cfg[f.key] in ("", None)):
                merged[f.key] = cfg[f.key]
            if f.type == "password" and merged.get(f.key):
                self.log.hide(str(merged[f.key]))
        if missing := m.missing(merged):
            raise Problem("Fill in: " + ", ".join(missing))
        ctx = Context(self, sid, merged, {})
        try:
            return m.test(ctx)
        except Problem:
            raise
        except Exception as e:  # noqa: BLE001
            raise Problem(explain(e, self.system(sid)["name"])) from None
        finally:
            try:
                m.close(ctx)
            except Exception:  # noqa: BLE001
                pass

    # ---- Reading what is stored --------------------------------------------

    def nodes(self, sid: str) -> list[dict]:
        rows = self.db.all("SELECT * FROM nodes WHERE system = ? ORDER BY id != system, name, id", sid)
        return [{"id": r["id"], "system": r["system"], "name": r["name"], "icon": r["icon"], "state": r["state"], "ts": r["ts"]}
                | json.loads(r["snapshot"]) for r in rows]

    def state(self, sid: str) -> str:
        s = self.system(sid)
        if not s["enabled"]:
            return "off"
        if self.modules[s["type"]].missing(self.config(sid)):
            return "setup"
        row = self.db.one("SELECT state FROM nodes WHERE id = ?", sid)
        return row["state"] if row else "waiting"

    def busy(self, sid: str) -> bool:
        with self._lock:
            running = self._running.get(sid)
        return bool(running and not running[0].done())

    def overview(self) -> dict:
        """Everything the dashboard and the menu bar app show, in one document."""
        from . import __version__

        now = self.clock()
        sparks = self.history.sparks(SPARK_METRICS, now)
        systems, names, parts, internet, worst = [], {}, [], None, 0
        for s in self.systems():
            m, state, nodes = self.modules[s["type"]], self.state(s["id"]), []
            for n in self.nodes(s["id"]) if s["enabled"] else []:
                names[n["id"]] = n["name"]
                metrics = n["metrics"]
                nodes.append({
                    "id": n["id"], "name": n["name"], "icon": n["icon"], "state": n["state"], "headline": n["headline"], "ts": n["ts"],
                    "stale": now - n["ts"] > 3 * s["interval"], "metrics": metrics, "power_source": n["power_source"],
                    "spark": sparks.get(n["id"], {}),
                })
                worst = max(worst, LEVEL.get(n["state"], 0))
                if "power_w" in metrics:
                    parts.append({"name": n["name"], "watts": metrics["power_w"], "source": n["power_source"]})
                if internet is None and "gw_loss_pct" in metrics:
                    internet = {"latency_ms": metrics.get("gw_latency_ms"), "loss_pct": metrics["gw_loss_pct"],
                                "rx_bps": metrics.get("net_rx_bps"), "tx_bps": metrics.get("net_tx_bps")}
            systems.append({"id": s["id"], "type": s["type"], "name": s["name"], "icon": m.icon, "hotkey": m.hotkey,
                            "enabled": bool(s["enabled"]), "state": state, "nodes": nodes})
        problems = [
            {"id": p["id"], "system": p["node"].split(":")[0], "node": p["node"], "name": names[p["node"]], "key": p["key"],
             "status": p["status"], "message": p["message"], "opened": p["opened"]}
            for p in self.tracker.open() if p["node"] in names
        ]
        recent = self.db.all("SELECT ts, level, system, message FROM logs WHERE level >= 30 ORDER BY id DESC LIMIT 12")
        return {
            "now": now, "version": __version__, "status": ("ok", "warn", "crit")[worst], "demo": self.demo, "accent": self.db.get("accent", 0),
            "problems": problems, "systems": systems, "internet": internet,
            "power": {"watts": round(sum(p["watts"] for p in parts), 1), "parts": parts},
            "recent": [r | {"level": LOG_NAMES[r["level"]]} for r in recent],
        }

    # ---- Polling -----------------------------------------------------------

    def poll(self, sid: str) -> None:
        """One poll of one system, in the caller's thread."""
        s = self.system(sid)
        m = self.modules[s["type"]]
        now = self.clock()
        try:
            ctx = self._ctx(sid)
            found = m.collect(ctx)
            if not isinstance(found, list) or not all(isinstance(n, Node) for n in found):
                raise TypeError("collect must return a list of Node")
        except Problem as e:
            self._miss(sid, str(e), now)
            return
        except Exception as e:  # noqa: BLE001 - a module that trips must only take its own tile down
            self._miss(sid, f"The answer from {s['name']} was not understood: {type(e).__name__}: {e}", now)
            return
        thresholds, seen = DEFAULTS | json.loads(s["thresholds"]), set()
        for node in found:
            seen.add(self._store(s, m, node, thresholds, now))
        self._said.pop(sid, None)
        self._vanished(s, seen, now)

    def _store(self, s: dict, m: Module, node: Node, thresholds: dict, now: float) -> str:
        nid = s["id"] if not node.key else f"{s['id']}:{node.key}"
        name = node.name or s["name"]
        metrics = {k: v for k, v in node.metrics.items() if v is not None}
        source = node.power_source
        if not node.key and s["power_entity"]:
            watts, when = self.power_sensors.get(s["power_entity"], (None, 0.0))
            if watts is not None and now - when <= POWER_SENSOR_MAX_AGE:
                metrics["power_w"], source = watts, "wall"
        checks = list(node.checks) + standard_checks(metrics, thresholds)
        state, opened, resolved = self.tracker.update(nid, checks, now)
        self._announce(name, s["id"], opened, resolved, now)
        snapshot = {
            "headline": node.headline, "metrics": metrics, "power_source": source,
            "checks": [asdict(c) for c in checks], "sections": [asdict(x) for x in node.sections],
        }
        self.db.run(
            "INSERT INTO nodes (id, system, name, icon, state, snapshot, ts) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET name = excluded.name, icon = excluded.icon, state = excluded.state, "
            "snapshot = excluded.snapshot, ts = excluded.ts",
            nid, s["id"], name, node.icon or m.icon, state, json.dumps(snapshot), now,
        )
        self.history.record(nid, metrics, now)
        return nid

    def _miss(self, sid: str, message: str, now: float) -> None:
        """A poll without a usable answer. The old numbers stay, marked by their age."""
        s = self.system(sid)
        if self._said.get(sid) != message:
            self._said[sid] = message
            self.log.debug(f"Poll failed: {message}", sid)
        self._close(sid)
        state, opened, resolved = self.tracker.missed(sid, now, message)
        self._announce(s["name"], sid, opened, resolved, now)
        if state == "down":
            self._mark_down(s)

    def _mark_down(self, s: dict) -> None:
        """The system and every device behind it show DOWN. A system that never answered gets an empty tile."""
        empty = json.dumps({"headline": "", "metrics": {}, "power_source": "", "checks": [], "sections": []})
        self.db.run("INSERT INTO nodes (id, system, name, icon, state, snapshot, ts) VALUES (?, ?, ?, ?, 'down', ?, 0) "
                    "ON CONFLICT (id) DO UPDATE SET state = 'down'", s["id"], s["id"], s["name"], self.modules[s["type"]].icon, empty)
        self.db.run("UPDATE nodes SET state = 'down' WHERE system = ?", s["id"])

    def _vanished(self, s: dict, seen: set, now: float) -> None:
        """Devices a system no longer lists: DOWN after two polls, gone after a day."""
        for row in self.db.all("SELECT id, name, ts FROM nodes WHERE system = ?", s["id"]):
            if row["id"] in seen or row["id"] == s["id"]:
                continue
            if now - row["ts"] > FORGET_DEVICE_AFTER:
                self.db.run("DELETE FROM nodes WHERE id = ?", row["id"])
                self.tracker.forget(row["id"])
                self.history.forget(row["id"])
                continue
            state, opened, resolved = self.tracker.missed(row["id"], now, f"{row['name']} is no longer reported by {s['name']}")
            self._announce(row["name"], s["id"], opened, resolved, now)
            if state == "down":
                self.db.update("nodes", "id", row["id"], state="down")

    def _announce(self, name: str, sid: str, opened: list, resolved: list, now: float) -> None:
        when = datetime.fromtimestamp(now)
        for p in opened:
            (self.log.warning if p["status"] == "crit" else self.log.notice)(f"{name}: {p['message']}", sid)
            self.outbox.problem_opened(p, name, when)
        for p in resolved:
            self.log.info(f"{name} is back to normal: {p['message']}", sid)
            self.outbox.problem_resolved(p, name, when)

    # ---- The clockwork -----------------------------------------------------

    def tick(self) -> None:
        """Start every poll that is due. Called once a second; safe to call at any time."""
        now = self.clock()
        for s in self.systems():
            sid = s["id"]
            if not s["enabled"] or self.modules[s["type"]].missing(self.config(sid)):
                continue
            limit = max(20, s["interval"])
            with self._lock:
                running = self._running.get(sid)
                if running and not running[0].done():
                    future, started, counted = running
                    overdue = int((now - started) // limit)
                    if overdue > counted:
                        self._running[sid] = (future, started, overdue)
                    else:
                        continue
                elif now < self._due.get(sid, 0):
                    continue
                else:
                    running = None
                    self._running[sid] = (self._pool.submit(self._run, sid, now), now, 0)
            if running:  # it hangs: count that as a missed poll, and leave it running
                self._stuck(s, limit, now)
        self._upkeep(now)

    def _stuck(self, s: dict, limit: int, now: float) -> None:
        state, opened, resolved = self.tracker.missed(s["id"], now, f"{s['name']} did not answer within {limit} seconds")
        self._announce(s["name"], s["id"], opened, resolved, now)
        if state == "down":
            self._mark_down(s)

    def _run(self, sid: str, started: float) -> None:
        try:
            self.poll(sid)
            s = self.system(sid)
            wait = min(300, s["interval"] * 4) if self.state(sid) == "down" else s["interval"]
        except KeyError:
            return  # removed while it was being polled
        except Exception as e:  # noqa: BLE001 - never let the worker die quietly
            self.log.warning(f"Polling failed inside Argus: {type(e).__name__}: {e}", sid)
            wait = 60
        with self._lock:
            self._due[sid] = started + wait

    def _upkeep(self, now: float) -> None:
        if now - self._last_upkeep < 60:
            return
        self._last_upkeep = now
        try:
            self.history.rollup(now)
            self.outbox.flush(now)
            quiet = in_quiet(self.db.get("quiet", []), datetime.fromtimestamp(now))
            if self._was_quiet and not quiet:
                names = {r["id"]: r["name"] for r in self.db.all("SELECT id, name FROM nodes")}
                self.outbox.window_closed(self.tracker.open(), names, datetime.fromtimestamp(now))
            self._was_quiet = quiet
            if now - self._last_prune >= 3600:
                self._last_prune = now
                self.history.prune(now)
                self.log.trim()
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"Housekeeping failed: {type(e).__name__}: {e}")

    def start(self) -> None:
        if self._thread:
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(1):
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001
                    self.log.warning(f"The poll loop tripped: {type(e).__name__}: {e}")

        self._thread = threading.Thread(target=loop, name="argus-clock", daemon=True)
        self._thread.start()
        self.log.info(f"Argus started, watching {sum(1 for s in self.systems() if s['enabled'])} systems")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        self._pool.shutdown(wait=False, cancel_futures=True)
        for sid in list(self._states):
            try:
                self._close(sid)
            except Exception:  # noqa: BLE001
                pass
