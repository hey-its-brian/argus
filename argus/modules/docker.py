"""DOCKER: the containers on a Docker host, through its socket or a socket proxy.

Uses the Docker Engine API, version 1.41 or later (Docker 20.10 and up) for one-shot statistics.
Only GET requests are ever sent: the list of containers, and for each one its details and statistics.
"""

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from ..net import Problem, client, explain
from .base import Check, Field, Module, Node, Section

STOPPED_HOLD = 900      # Soteria stops containers to back them up; a short stop is not a problem
RESTART_WINDOW = 600
RESTART_LOOP = 3
AT_ONCE = 8
GB = 1024**3


def address(url: str) -> str:
    """Docker writes addresses as tcp://host:port; the API behind them is plain HTTP."""
    url = url.strip().rstrip("/")
    if url.startswith("tcp://"):
        return "http://" + url[6:]
    return url if "://" in url else f"http://{url}"


def transport(cfg: dict) -> httpx.BaseTransport | None:
    """How to reach Docker: a Unix socket, or None for an ordinary address."""
    if cfg.get("source") != "socket":
        return None
    path = cfg.get("socket") or "/var/run/docker.sock"
    if not Path(path).exists():
        raise Problem(f"The Docker socket {path} is not mapped into the Argus container. Add it as a read-only path, or use a socket proxy address.")
    return httpx.HTTPTransport(uds=path)


# ---- Reading answers: pure functions ---------------------------------------


def memory(stats: dict | None) -> int | None:
    """Bytes a container really holds: its usage without the file cache, as `docker stats` counts it."""
    mem = (stats or {}).get("memory_stats") or {}
    if "usage" not in mem:
        return None
    detail = mem.get("stats") or {}
    return max(0, mem["usage"] - detail.get("inactive_file", detail.get("total_inactive_file", 0)))


def container_row(listing: dict, inspect: dict | None, stats: dict | None, cpu_rate: float | None, ncpu: int) -> dict:
    """One container, from its line in the list, its details and its statistics. `cpu_rate` is CPU nanoseconds used per second."""
    state = (inspect or {}).get("State") or {}
    text = listing.get("Status", "")
    names = listing.get("Names") or []
    health = (state.get("Health") or {}).get("Status") or next((h for h in ("unhealthy", "healthy") if f"({h})" in text), "")
    code = state.get("ExitCode")
    if code is None and (m := re.search(r"Exited \((\d+)\)", text)):
        code = int(m[1])
    up = re.match(r"Up ([^(]+)", text)
    return {
        "id": listing.get("Id", ""), "name": names[0].lstrip("/") if names else listing.get("Id", "")[:12],
        "state": listing.get("State", "unknown"), "health": health, "exit_code": code,
        "restarts": (inspect or {}).get("RestartCount", 0) or 0, "up": up[1].strip() if up else "",
        "image": listing.get("Image", ""), "mem": memory(stats),
        "cpu_pct": round(cpu_rate / 1e9 / ncpu * 100, 1) if cpu_rate is not None and ncpu else None,
    }


def stopped_checks(rows: list[dict], known_running: set, expected: set) -> list[Check]:
    """A container that was running on an earlier poll and is not now. One never seen running is left alone."""
    out = []
    for r in rows:
        if r["state"] in ("exited", "dead") and r["name"] in known_running and r["name"] not in expected:
            code = f" (exit code {r['exit_code']})" if r["exit_code"] is not None else ""
            out.append(Check(f"stopped:{r['name']}", "warn", f"{r['name']} stopped{code}", STOPPED_HOLD))
    return out


def state_words(r: dict) -> str:
    if r["state"] == "running":
        return f"running ({r['health']})" if r["health"] else "running"
    if r["state"] in ("exited", "dead") and r["exit_code"] is not None:
        return f"{r['state']} ({r['exit_code']})"
    return r["state"]


def _size(n: int) -> str:
    return f"{n / GB:.1f} GB" if n >= GB / 10 else f"{n / 1024**2:.0f} MB"


# ---- The module ------------------------------------------------------------


class Docker(Module):
    type, name, icon, hotkey, order = "docker", "DOCKER", "docker", "D", 20
    about = "Containers on the server"
    fields = [
        Field("source", "Reach Docker through", "select", "socket",
              options=[["socket", "Its socket, mapped into this container"], ["address", "An address (socket proxy)"]]),
        Field("socket", "Socket", default="/var/run/docker.sock", when={"source": "socket"}, required=True),
        Field("url", "Address", when={"source": "address"}, required=True, help="For example tcp://192.168.1.155:2375"),
        Field("expected_stopped", "Containers that are meant to be stopped", "lines", default=[],
              help="One name per line. Argus never raises a problem for these."),
    ]
    connect = """Docker can be reached in two ways.

**The socket.** Map `/var/run/docker.sock` into the Argus container, read-only. The Unraid template has this path,
switched off until you turn it on. It is the simple way, and it is also the powerful one: anything that can talk to
the Docker socket can control every container on the server. Argus only ever sends GET requests (a test in its
code fails if any other kind is sent), but the access itself is broad.

**A socket proxy.** Run a small proxy container, such as `tecnativa/docker-socket-proxy` with `CONTAINERS=1`, that
passes on read requests only. Then choose "An address" here and enter the proxy's address, for example
`tcp://192.168.1.155:2375`. Argus then cannot do more than read, whatever happens.

A container that stops is reported after 15 minutes, so a backup that stops and restarts containers stays quiet.
List containers you keep stopped on purpose under "Containers that are meant to be stopped"."""

    def _client(self, ctx) -> httpx.Client:
        c = ctx.state.get("client")
        if c is None:
            cfg = ctx.cfg
            t = transport(cfg)
            base = "http://docker" if cfg.get("source") == "socket" else address(cfg.get("url", ""))
            c = ctx.state["client"] = client(ctx, base, **({"transport": t} if t else {}))
        return c

    def _get(self, ctx, path: str, quiet: bool = False):
        try:
            r = self._client(ctx).get(path)
        except httpx.HTTPError as e:
            if quiet:
                return None
            if isinstance(e, httpx.ConnectError) and ctx.cfg.get("source") == "socket":
                raise Problem("Docker did not accept the connection on its socket. Is the socket mapped, and may Argus read it?") from None
            raise Problem(explain(e, "Docker")) from None
        if r.status_code in (401, 403):
            if quiet:
                return None
            raise Problem(f"The socket proxy refused the request (HTTP {r.status_code}). Allow CONTAINERS=1 on it. Argus only sends GET requests.")
        if r.status_code >= 400:
            if quiet:
                return None
            raise Problem(f"Docker answered {r.status_code} for {path}")
        try:
            return r.json()
        except ValueError:
            if quiet:
                return None
            raise Problem(f"The answer was not understood: {path} did not return JSON") from None

    def close(self, ctx):
        if c := ctx.state.pop("client", None):
            c.close()

    def test(self, ctx):
        try:
            version, info, listing = self._get(ctx, "/version"), self._get(ctx, "/info", quiet=True) or {}, self._get(ctx, "/containers/json?all=1")
        finally:
            self.close(ctx)
        if not isinstance(listing, list):
            raise Problem("The answer was not understood: the list of containers is missing")
        running = sum(1 for c in listing if c.get("State") == "running")
        return f"Connected to Docker {version.get('Version', '?')} on {info.get('Name', 'the server')}: {running} of {len(listing)} containers running."

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        listing = self._get(ctx, "/containers/json?all=1")
        if not isinstance(listing, list):
            raise Problem("The answer was not understood: the list of containers is missing")

        def details(c: dict):
            cid = c.get("Id", "")
            inspect = self._get(ctx, f"/containers/{cid}/json", quiet=True)
            stats = self._get(ctx, f"/containers/{cid}/stats?stream=false&one-shot=true", quiet=True) if c.get("State") == "running" else None
            return c, inspect, stats

        with ThreadPoolExecutor(AT_ONCE) as pool:
            found = list(pool.map(details, listing))

        ncpu = max([(s or {}).get("cpu_stats", {}).get("online_cpus") or 0 for _, _, s in found] + [ctx.state.get("ncpu", 0)])
        if not ncpu:
            ncpu = (self._get(ctx, "/info", quiet=True) or {}).get("NCPU") or 0
        ctx.state["ncpu"] = ncpu
        rows = []
        for c, inspect, stats in found:
            used = ((stats or {}).get("cpu_stats") or {}).get("cpu_usage", {}).get("total_usage")
            rate = ctx.rate(f"cpu:{c.get('Id')}", used, now) if used is not None else None
            rows.append(container_row(c, inspect, stats, rate, ncpu))

        expected = {str(n).strip() for n in ctx.cfg.get("expected_stopped") or []}
        names = {r["name"] for r in rows}
        key = f"docker_running:{ctx.system}"
        known = (set(ctx.db.get(key) or []) | {r["name"] for r in rows if r["state"] == "running"}) & names
        if sorted(known) != (ctx.db.get(key) or []):
            ctx.db.set(key, sorted(known))

        checks = stopped_checks(rows, known, expected)
        history = ctx.state.setdefault("restarts", {})
        for r in rows:
            seen = [x for x in history.get(r["name"], []) if x[0] >= now - RESTART_WINDOW] + [(now, r["restarts"])]
            history[r["name"]] = seen
            if r["name"] in expected:
                continue
            if r["health"] == "unhealthy" and r["state"] == "running":
                checks.append(Check(f"health:{r['name']}", "warn", f"{r['name']} is failing its health check"))
            if r["restarts"] - seen[0][1] >= RESTART_LOOP or r["state"] == "restarting":
                checks.append(Check(f"restarts:{r['name']}", "warn", f"{r['name']} keeps restarting ({r['restarts']} times so far)"))
        for gone in set(history) - names:
            del history[gone]

        troubled = {c.key.split(":", 1)[1] for c in checks}
        rows.sort(key=lambda r: (0 if r["name"] in troubled else 1 if r["state"] != "running" else 2, r["name"].lower()))
        running = [r for r in rows if r["state"] == "running"]
        metrics = {"running": len(running), "total": len(rows)}
        if any(r["cpu_pct"] is not None for r in running):
            metrics["cpu_pct"] = round(sum(r["cpu_pct"] or 0 for r in running), 1)
        if any(r["mem"] is not None for r in running):
            metrics["mem_used"] = sum(r["mem"] or 0 for r in running)
        if not checks:
            checks.append(Check("containers", "ok", "Every container that should be running is running"))
        table = [[r["name"], state_words(r), f"{r['cpu_pct']:.1f}%" if r["cpu_pct"] is not None else "", _size(r["mem"]) if r["mem"] is not None else "",
                  r["restarts"], r["up"], r["image"]] for r in rows]
        return [Node(
            headline=f"{len(running)} of {len(rows)} running", metrics=metrics, checks=checks,
            sections=[Section("CONTAINERS", "table", ["Name", "State", "CPU", "RAM", "Restarts", "Up", "Image"], table)],
        )]
