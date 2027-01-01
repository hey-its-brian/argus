"""FRIGATE: cameras, detectors and recording storage, through Frigate's own web API.

One request each poll: GET /api/stats. Every ten minutes also GET /api/config, only to learn which cameras
are switched on, so a camera that was turned off on purpose is not reported as broken. Written against
Frigate 0.14 to 0.16.

Port 5000 has no login. Port 8971 does: Argus signs in once with POST /api/login and keeps the cookie on
its client, signing in again only when Frigate stops accepting it.
"""

import re

import httpx

from ..net import Problem, client, explain
from .base import Check, Field, Module, Node, Section, number, size

CONFIG_EVERY = 600
SLOW_MS = 100
MB = 2**20  # Frigate reports storage in mebibytes

# ---- Reading the statistics: pure functions --------------------------------


def percent(value) -> float | None:
    """Frigate writes percentages as "12.5%", "12.5", "18 %" or, when it cannot tell, "-%"."""
    if (n := number(value)) is not None:
        return n
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%?\s*", str(value or ""))
    return float(m[1]) if m else None


def _release(version) -> str:
    """The release number without the build behind it: "0.16.2-4d58206" is "0.16.2"."""
    m = re.match(r"\d+(\.\d+)+", str(version or ""))
    return m[0] if m else ""


def _newer(latest: str, current: str) -> bool:
    tup = lambda v: tuple(int(n) for n in v.split("."))  # noqa: E731
    return bool(latest and current) and tup(latest) > tup(current)


def _one_decimal(value) -> str:
    return f"{n:.1f}" if (n := number(value)) is not None else ""


def enabled_cameras(config) -> set[str] | None:
    """The cameras switched on in Frigate's config, or None when the config could not be read."""
    cams = config.get("cameras") if isinstance(config, dict) else None
    if not isinstance(cams, dict):
        return None
    return {name for name, c in cams.items() if not (isinstance(c, dict) and c.get("enabled") is False)}


def read(stats: dict, version: str, enabled: set[str] | None) -> Node:
    """One set of statistics as a tile. `enabled` is the cameras that should be sending video; None means all of them."""
    m, checks, sections = {}, [], []
    service = stats.get("service") or {}
    cams = {name: c if isinstance(c, dict) else {} for name, c in (stats.get("cameras") or {}).items()}

    whole = (stats.get("cpu_usages") or {}).get("frigate.full_system") or {}
    for key, value in (("cpu_pct", percent(whole.get("cpu"))), ("mem_pct", percent(whole.get("mem")))):
        if value is not None:
            m[key] = round(value, 1)

    gpu_rows = []
    for name, g in (stats.get("gpu_usages") or {}).items():
        g = g if isinstance(g, dict) else {}
        load, mem, temp = percent(g.get("gpu")), percent(g.get("mem")), number(g.get("temp"))
        if load is not None:
            m["gpu_pct"] = max(m.get("gpu_pct", 0.0), round(load, 1))
        words = [f"{load:.0f}% load" if load is not None else "", f"{mem:.0f}% memory" if mem is not None else "", f"{temp:.0f} C" if temp is not None else ""]
        if any(words):
            gpu_rows.append([name, ", ".join(w for w in words if w)])

    # Cameras: the ones that should be sending video, whether or not the statistics mention them.
    wanted = sorted(cams if enabled is None else enabled | set(cams))
    rows, ok, counted = [], 0, 0
    for name in wanted:
        if enabled is not None and name not in enabled:
            rows.append([name, "off", "", "", ""])
            continue
        counted += 1
        c = cams.get(name, {})
        fps = number(c.get("camera_fps")) or 0.0
        if fps > 0:
            ok += 1
            checks.append(Check(f"camera:{name}", "ok", f"{name}: {fps:.0f} FPS"))
        else:
            checks.append(Check(f"camera:{name}", "crit", f"Camera {name} sends no video", 120))
        rows.append([name, *(_one_decimal(c.get(k)) for k in ("camera_fps", "detection_fps", "process_fps", "skipped_fps"))])
    m["cameras_ok"] = ok
    if rows:
        sections.append(Section("CAMERAS", "table", ["Camera", "Camera FPS", "Detect FPS", "Process FPS", "Skipped"], rows))

    detector_rows = []
    for name, d in (stats.get("detectors") or {}).items():
        ms = number((d or {}).get("inference_speed"))
        if ms is None:
            continue
        m["inference_ms"] = max(m.get("inference_ms", 0.0), round(ms, 1))
        detector_rows.append([name, f"{ms:.1f} ms"])
        checks.append(Check(f"detector:{name}", "warn", f"Detector {name} is slow: {ms:.0f} ms for each picture", 300) if ms > SLOW_MS
                      else Check(f"detector:{name}", "ok", f"{name} answers in {ms:.0f} ms", 300))
    current = _release(service.get("version")) or _release(version)
    if current:
        detector_rows.append(["Version", current])
    if detector_rows:
        sections.append(Section("DETECTORS", "kv", rows=detector_rows))
    if gpu_rows:
        sections.append(Section("GPU", "kv", rows=gpu_rows))

    bars = []
    for path, s in (service.get("storage") or {}).items():
        total, used = number((s or {}).get("total")), number((s or {}).get("used"))
        if not total or used is None:
            continue
        pct = round(100 * used / total, 1)
        label = path.rstrip("/").rsplit("/", 1)[-1] or path
        bars.append([label, pct, f"{size(used * MB)} of {size(total * MB)}"])
        if label == "recordings":
            m["disk_pct"] = pct
    if bars:
        sections.append(Section("STORAGE", "bars", rows=bars))

    if (up := number(service.get("uptime"))) is not None:
        m["uptime_s"] = int(up)
    latest = _release(service.get("latest_version"))
    if _newer(latest, current):
        checks.append(Check("update", "notice", f"Frigate {latest} is available (this is {current})"))

    headline = f"{ok} of {counted} cameras" if counted else "No cameras"
    return Node(headline=headline, metrics=m, checks=checks, sections=sections)


# ---- The module ------------------------------------------------------------


class Frigate(Module):
    type, name, icon, hotkey, order = "frigate", "FRIGATE", "cctv", "F", 60
    about = "Cameras, detection and recordings"
    fields = [
        Field("url", "Address", required=True, help="http://server:5000 needs no login. https://server:8971 does."),
        Field("user", "User name", help="Only for port 8971. A viewer account is enough."),
        Field("password", "Password", "password"),
        Field("verify", "Check certificate", "bool", False, help="Frigate's own certificate is self-signed, so this is off by default."),
    ]
    connect = """Argus reads Frigate's statistics through its web API. It never changes a setting and never touches recordings.

**The simple way: port 5000.** If Frigate's unauthenticated port is published on your server, enter
`http://your-server:5000` under SETUP and leave the user name and password empty.

**With a login: port 8971.**

1. In Frigate, open **Settings > Users** and add a user for Argus, for example `argus`, with the role **viewer**.
2. Back here, enter `https://your-server:8971`, that user name and its password under SETUP.
3. Press SAVE AND TEST.

A camera that is switched off in Frigate is shown as "off" and never reported as a problem. A camera that is
switched on and sends no video for two minutes is."""

    def _client(self, ctx) -> httpx.Client:
        c = ctx.state.get("client")
        if c is None:
            url = (ctx.cfg.get("url") or "").strip().rstrip("/")
            c = ctx.state["client"] = client(ctx, url if "://" in url else f"http://{url}", verify=bool(ctx.cfg.get("verify")))
        return c

    def _sign_in(self, ctx) -> None:
        try:
            r = self._client(ctx).post("/api/login", json={"user": ctx.cfg["user"], "password": ctx.cfg.get("password") or ""})
        except httpx.HTTPError as e:
            raise Problem(explain(e, "Frigate")) from None
        if r.status_code == 404:
            ctx.debug("Frigate has no login at this address; carrying on without one")
        elif r.status_code == 429:
            raise Problem("Frigate is turning sign-ins away for now: too many attempts. Check the password, then wait a few minutes.")
        elif r.status_code != 200:
            raise Problem(f"Frigate refused the login (HTTP {r.status_code}). Check the user name and password.")
        else:
            ctx.debug("Signed in to Frigate; the session cookie is kept")
        ctx.state["signed_in"] = True

    def _get(self, ctx, path: str) -> httpx.Response:
        """One GET with the kept session. A session Frigate no longer accepts is replaced once."""
        for attempt in (1, 2):
            if ctx.cfg.get("user") and not ctx.state.get("signed_in"):
                self._sign_in(ctx)
            try:
                r = self._client(ctx).get(path)
            except httpx.HTTPError as e:
                raise Problem(explain(e, "Frigate")) from None
            if r.status_code != 401:
                return r
            if not ctx.cfg.get("user"):
                raise Problem("Frigate asks for a login at this address. Fill in a user name and password, or use port 5000.")
            if attempt == 1:
                ctx.state["signed_in"] = False
                ctx.debug("Frigate no longer accepts the session; signing in again")
        raise Problem("Frigate turned down the session it had just given out.")

    def _stats(self, ctx) -> dict:
        r = self._get(ctx, "/api/stats")
        if r.status_code == 403:
            raise Problem("This Frigate user may not read the statistics. Give it the viewer role.")
        if r.status_code != 200:
            raise Problem(f"Frigate answered {r.status_code} for its statistics. It may still be starting.")
        try:
            stats = r.json()
        except ValueError:
            stats = None
        if not isinstance(stats, dict) or not ({"service", "cameras", "detectors"} & set(stats)):
            raise Problem("The answer was not understood: this does not look like Frigate. Check the address.")
        return stats

    def _slow_facts(self, ctx, now: float) -> tuple[str, set[str] | None]:
        """Frigate's version and its switched-on cameras, read again every ten minutes."""
        kept = ctx.state.get("facts")
        if kept and 0 <= now - kept["at"] < CONFIG_EVERY:
            return kept["version"], kept["enabled"]
        version, enabled = "", None
        r = self._get(ctx, "/api/version")
        if r.status_code == 200:
            version = r.text.strip().strip('"')
        r = self._get(ctx, "/api/config")
        if r.status_code == 200:
            try:
                enabled = enabled_cameras(r.json())
            except ValueError:
                pass
        if enabled is None:
            ctx.debug("Frigate's config could not be read, so every camera in the statistics counts as switched on")
        ctx.state["facts"] = {"at": now, "version": version, "enabled": enabled}
        return version, enabled

    def close(self, ctx):
        ctx.state.pop("signed_in", None)
        ctx.state.pop("facts", None)
        if c := ctx.state.pop("client", None):
            c.close()

    def test(self, ctx):
        try:
            stats = self._stats(ctx)
            version, enabled = self._slow_facts(ctx, 0)
        finally:
            self.close(ctx)
        node = read(stats, version, enabled)
        current = _release((stats.get("service") or {}).get("version")) or _release(version) or "of an unknown version"
        counted = sum(c.key.startswith("camera:") for c in node.checks)
        return f"Connected to Frigate {current}. {counted} camera{'' if counted == 1 else 's'} switched on, {node.metrics['cameras_ok']} sending video."

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        stats = self._stats(ctx)
        version, enabled = self._slow_facts(ctx, now)
        return [read(stats, version, enabled)]
