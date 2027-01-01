"""The web server: JSON API and the page itself."""

import hashlib
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, notify
from .engine import App
from .logs import LEVELS, NAMES
from .modules.base import STANDARD, Problem
from .net import explain, public_key
from .rules import DEFAULTS
from .secrets import check_password, hash_password

WEB = Path(__file__).parent / "web"
COOKIE = "argus"
SESSION_DAYS = 30
MIN_PASSWORD = 8
RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
MAX_POINTS = 240
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def create(app_: App) -> FastAPI:
    core, db, log = app_, app_.db, app_.log

    @asynccontextmanager
    async def lifespan(_):
        core.start()
        yield
        core.stop()

    api = FastAPI(title="Argus", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @api.middleware("http")
    async def guard(request: Request, call_next):
        # A page on another site can submit a form here, but cannot add this header.
        if request.method not in ("GET", "HEAD") and request.headers.get("x-argus") != "1":
            return JSONResponse({"detail": "Missing X-Argus header"}, 403)
        r = await call_next(request)
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["X-Frame-Options"] = "SAMEORIGIN"
        r.headers["Referrer-Policy"] = "no-referrer"
        r.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'self'"
        )
        r.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
        return r

    @api.exception_handler(Problem)
    async def problem(_, e: Problem):
        return JSONResponse({"detail": str(e)}, 400)

    # ---- Signing in --------------------------------------------------------

    failures: dict[str, list[float]] = {}

    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def signed_in(request: Request) -> bool:
        token = request.cookies.get(COOKIE)
        return bool(token and db.one("SELECT 1 FROM sessions WHERE token = ? AND expires > ?", token_hash(token), time.time()))

    def need_login(request: Request) -> None:
        if not signed_in(request):
            raise HTTPException(401, "Sign in first")

    def begin(request: Request, response: Response) -> None:
        token = secrets.token_urlsafe(32)
        db.run("INSERT INTO sessions VALUES (?, ?)", token_hash(token), time.time() + SESSION_DAYS * 86400)
        response.set_cookie(
            COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict", secure=request.url.scheme == "https"
        )

    def new_password(password) -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise Problem(f"Use at least {MIN_PASSWORD} characters")
        return hash_password(password)

    @api.get("/api/health")
    def health():
        return {"status": "ok"}

    @api.get("/api/session")
    def session(request: Request):
        return {"setup": not db.get("password"), "signed_in": signed_in(request), "version": __version__,
                "accent": db.get("accent", 0), "effects": db.get("effects", True), "demo": core.demo}

    @api.post("/api/setup")
    def setup(request: Request, response: Response, password: str = Body(embed=True)):
        if db.get("password"):
            raise HTTPException(409, "A password is already set")
        db.set("password", new_password(password))
        begin(request, response)
        log.info("The Argus password was set")
        return {"ok": True}

    @api.post("/api/login")
    def login(request: Request, response: Response, password: str = Body(embed=True)):
        who, now = request.client.host if request.client else "?", time.time()
        recent = [t for t in failures.get(who, []) if t > now - 300]
        if len(recent) >= 5:
            raise HTTPException(429, "Too many wrong passwords. Wait five minutes.")
        stored = db.get("password")
        if not stored or not check_password(password, stored):
            failures[who] = recent + [now]
            log.warning(f"Wrong Argus password from {who}")
            raise HTTPException(401, "That password is not right")
        failures.pop(who, None)
        begin(request, response)
        log.debug(f"Signed in from {who}")
        return {"ok": True}

    @api.post("/api/logout")
    def logout(request: Request, response: Response):
        if token := request.cookies.get(COOKIE):
            db.run("DELETE FROM sessions WHERE token = ?", token_hash(token))
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @api.post("/api/password", dependencies=[Depends(need_login)])
    def change_password(request: Request, response: Response, current: str = Body(), new: str = Body()):
        if not check_password(current, db.get("password")):
            raise Problem("The current password is not right")
        db.set("password", new_password(new))
        db.run("DELETE FROM sessions")
        begin(request, response)
        log.notice("The Argus password was changed. Other devices were signed out.")
        return {"ok": True}

    auth = [Depends(need_login)]

    # ---- Systems -----------------------------------------------------------

    def known(sid: str) -> dict:
        try:
            return core.system(sid)
        except KeyError:
            raise HTTPException(404, "There is no such system") from None

    def from_form(m, config: dict) -> dict:
        """Turn what the form sent into the type each field stores."""
        out = {}
        for f in m.fields:
            if f.key not in config:
                continue
            v = config[f.key]
            if f.type == "number":
                try:
                    v = f.default if v in ("", None) else float(v)
                    v = int(v) if float(v).is_integer() else v
                except (TypeError, ValueError):
                    raise Problem(f"{f.label} must be a number") from None
            elif f.type == "bool":
                v = bool(v)
            elif f.type == "lines":
                v = [line.strip() for line in (v.splitlines() if isinstance(v, str) else v or []) if str(line).strip()]
            elif f.type == "select":
                if v not in [o[0] for o in f.options]:
                    raise Problem(f"{f.label} has a value that is not one of its choices")
            else:
                v = "" if v is None else str(v) if f.type == "password" else str(v).strip()
            out[f.key] = v
        return out

    def graphs(metrics: dict) -> list[str]:
        numeric = [k for k, v in metrics.items() if isinstance(v, int | float) and k != "uptime_s"]
        return [k for k in STANDARD if k in numeric] + sorted(k for k in numeric if k not in STANDARD)

    @api.get("/api/overview", dependencies=auth)
    def overview():
        return core.overview()

    @api.get("/api/types", dependencies=auth)
    def types():
        return [{"type": m.type, "name": m.name, "icon": m.icon, "about": m.about} for m in sorted(core.modules.values(), key=lambda m: (m.order, m.name))]

    @api.post("/api/systems", dependencies=auth)
    def add(type_: str = Body(embed=True, alias="type")):
        if type_ not in core.modules:
            raise HTTPException(404, "There is no such kind of system")
        sid = core.add(type_)
        log.notice(f"Added the system {core.system(sid)['name']}", sid)
        return {"id": sid}

    @api.get("/api/systems/{sid}", dependencies=auth)
    def detail(sid: str):
        s = known(sid)
        m, cfg = core.modules[s["type"]], core.config(sid)
        shown = {}
        for f in m.fields:
            if f.type == "password":
                shown[f.key], shown[f.key + "__set"] = "", bool(cfg.get(f.key))
            else:
                shown[f.key] = cfg.get(f.key)
        return {
            "id": sid, "type": s["type"], "name": s["name"], "icon": m.icon, "about": m.about, "enabled": bool(s["enabled"]),
            "interval": s["interval"], "state": core.state(sid), "fields": [f.as_dict() for f in m.fields], "config": shown,
            "thresholds": core.thresholds(sid), "power_entity": s["power_entity"], "connect": m.connect, "missing": m.missing(cfg),
            "nodes": [n | {"graphs": graphs(n["metrics"])} for n in core.nodes(sid)],
        }

    @api.put("/api/systems/{sid}", dependencies=auth)
    def save(sid: str, body: dict = Body()):
        s = known(sid)
        m = core.modules[s["type"]]
        changes = {k: body[k] for k in ("name", "enabled", "interval", "thresholds", "power_entity") if k in body}
        if "thresholds" in changes:
            try:
                changes["thresholds"] = {k: float(v) for k, v in dict(changes["thresholds"]).items() if k in DEFAULTS and v not in ("", None)}
            except (TypeError, ValueError):
                raise Problem("Every limit must be a number") from None
        if "interval" in changes and not isinstance(changes["interval"], int | float):
            raise Problem("The poll interval must be a number of seconds")
        if isinstance(body.get("config"), dict):
            changes["config"] = from_form(m, body["config"])
        core.save(sid, **changes)
        if "enabled" in changes and bool(changes["enabled"]) != bool(s["enabled"]):
            log.notice(f"{s['name']} was turned {'on' if changes['enabled'] else 'off'}", sid)
        else:
            log.debug(f"Settings of {s['name']} changed: {', '.join(sorted(changes))}", sid)
        return detail(sid)

    @api.post("/api/systems/{sid}/test", dependencies=auth)
    def test(sid: str, body: dict = Body(default={})):
        s = known(sid)
        cfg = from_form(core.modules[s["type"]], body["config"]) if isinstance(body.get("config"), dict) else None
        try:
            message = core.test(sid, cfg)
        except Problem as e:
            log.notice(f"Test failed: {e}", sid)
            raise
        log.info(f"Test passed: {message}", sid)
        return {"message": log.redact(message)}

    @api.delete("/api/systems/{sid}", dependencies=auth)
    def remove(sid: str):
        s = known(sid)
        core.remove(sid)
        log.notice(f"Removed the system {s['name']} and its history")
        return {"ok": True}

    @api.get("/api/nodes/{nid}/history", dependencies=auth)
    def history(nid: str, metric: str, range: str = "1h"):  # noqa: A002 - the query parameter is called range
        if range not in RANGES:
            raise Problem("The range must be one of " + ", ".join(RANGES))
        now = core.clock()
        return {"points": thin(core.history.series(nid, metric, now - RANGES[range], now, now=now), MAX_POINTS)}

    @api.get("/api/power-sensors", dependencies=auth)
    def power_sensors():
        return [{"entity": k, "watts": round(v[0], 1)} for k, v in sorted(core.power_sensors.items())]

    # ---- Log ---------------------------------------------------------------

    @api.get("/api/log", dependencies=auth)
    def logs(level: str = "info", system: str = "", before: int = 0, limit: int = 200):
        where, args = ["level >= ?"], [LEVELS.get(level, 20)]
        if system == "argus":
            where.append("system IS NULL")
        elif system:
            where.append("(system = ? OR system LIKE ?)")
            args += [system, system + ":%"]
        if before:
            where.append("id < ?")
            args.append(before)
        rows = db.all(f"SELECT * FROM logs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?", *args, min(max(limit, 1), 1000))
        return [{"id": r["id"], "ts": r["ts"], "level": NAMES[r["level"]], "system": r["system"], "message": r["message"]} for r in rows]

    # ---- Settings ----------------------------------------------------------

    @api.get("/api/settings", dependencies=auth)
    def settings():
        return {
            "alerts": {"kind": "off", "url": "", "min_level": "warn"} | (db.get("alerts") or {}), "alert_token": bool(db.get("alert_token")),
            "quiet": db.get("quiet", []), "accent": db.get("accent", 0), "effects": db.get("effects", True),
            "raw_hours": db.get("raw_hours", 24), "rollup_days": db.get("rollup_days", 30),
            "log_debug": db.get("log_debug", True), "log_days": db.get("log_days", 90),
            "ssh_key": public_key(db, core.box), "ssh_hosts": [h["host"] for h in db.all("SELECT host FROM ssh_hosts ORDER BY host")],
            "version": __version__, "demo": core.demo,
        }

    def quiet_ok(v) -> bool:
        return isinstance(v, list) and all(
            isinstance(w, dict) and isinstance(w.get("days"), list) and w["days"] and all(d in range(7) for d in w["days"])
            and all(isinstance(w.get(k), str) and CLOCK.match(w[k]) for k in ("start", "end")) and w["start"] != w["end"]
            for w in v
        )

    @api.put("/api/settings", dependencies=auth)
    def save_settings(body: dict = Body()):
        def whole(low, high):
            return lambda v: isinstance(v, int) and not isinstance(v, bool) and low <= v <= high

        checks = {
            "accent": lambda v: v in (0, 1, 2, 3), "effects": lambda v: isinstance(v, bool), "log_debug": lambda v: isinstance(v, bool),
            "raw_hours": whole(1, 168), "rollup_days": whole(1, 365), "log_days": whole(1, 3650), "quiet": quiet_ok,
        }
        for key, ok in checks.items():
            if key in body and not ok(body[key]):
                raise Problem(f"The value for {key.replace('_', ' ')} is not valid")
        a = body.get("alerts")
        if a is not None:
            if not isinstance(a, dict) or a.get("kind") not in notify.KINDS or a.get("min_level") not in ("warn", "crit"):
                raise Problem("The alert settings are not valid")
            if a["kind"] != "off" and not str(a.get("url", "")).startswith(("http://", "https://")):
                raise Problem("The alert address should start with http:// or https://")
            db.set("alerts", {"kind": a["kind"], "url": str(a.get("url", "")).strip(), "min_level": a["min_level"]})
        for key in checks:
            if key in body:
                db.set(key, [{"days": sorted(set(w["days"])), "start": w["start"], "end": w["end"]} for w in body[key]]
                       if key == "quiet" else body[key])
        log.debug_on = db.get("log_debug", True)
        if "alert_token" in body:
            token = str(body["alert_token"] or "")
            log.hide(token)
            db.set("alert_token", core.box.seal(token) if token else None)
        log.debug(f"Argus settings changed: {', '.join(sorted(body))}")
        return settings()

    @api.post("/api/settings/test-alert", dependencies=auth)
    def test_alert():
        cfg = db.get("alerts") or {}
        if cfg.get("kind", "off") == "off":
            raise Problem("Choose where to send alerts first")
        try:
            notify.send(cfg, core.outbox._token(), "Argus test", "Alerts are working.", "info")
        except Exception as e:  # noqa: BLE001
            message = log.redact(explain(e, "The alert address"))
            log.warning(f"The test alert failed: {message}")
            return {"ok": False, "message": message}
        log.info("Test alert sent")
        return {"ok": True, "message": "Sent. Check that it arrived."}

    @api.delete("/api/ssh/{host}", dependencies=auth)
    def forget_host(host: str):
        db.run("DELETE FROM ssh_hosts WHERE host = ?", host)
        log.notice(f"Forgot the SSH host key of {host}")
        return {"ok": True}

    WEB.mkdir(exist_ok=True)
    api.mount("/", StaticFiles(directory=WEB, html=True))
    return api


def thin(points: list[list[float]], most: int) -> list[list[float]]:
    """Merge neighbours until at most `most` points are left, keeping each group's lowest and highest."""
    if len(points) <= most:
        return points
    size, out = -(-len(points) // most), []
    for i in range(0, len(points), size):
        group = points[i:i + size]
        out.append([group[len(group) // 2][0], sum(p[1] for p in group) / len(group), min(p[2] for p in group), max(p[3] for p in group)])
    return out
