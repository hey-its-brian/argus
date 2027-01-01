"""PI-HOLE: the DNS filter, through the Pi-hole 6 web API, plus a real DNS lookup.

Pi-hole has only a few API sessions to give out. Argus signs in once, keeps the session in ctx.state and
sends it with every request; Pi-hole extends a session each time it is used, so one lasts for as long as
Argus keeps polling. Only GET requests are sent, apart from signing in and out.

The API can answer while DNS itself is broken, so every five minutes Argus also asks the Pi-hole on port 53
for a name that cannot be in its cache. An answer, even "no such name", proves the whole chain works.
"""

import os
import re

import httpx

from ..net import Problem, client, dns_lookup, explain
from .base import Check, Field, Module, Node, Section, ago

LOOKUP_EVERY = 300
LISTS_OLD = 14 * 86400
BLOCKING_HOLD = 600     # turning blocking off for a few minutes to get at a site is normal
RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}
PARTS = (("core", "Core"), ("web", "Web"), ("ftl", "FTL"), ("docker", "Docker image"))

# ---- Reading answers: pure functions ---------------------------------------


def address(url: str) -> str:
    """The Pi-hole's base address from what was typed: a bare IP works, and so does a pasted /admin link."""
    url = url.strip().rstrip("/")
    url = url.removesuffix("/admin")
    return url if "://" in url else f"http://{url}"


def number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def temperature(sensors: dict) -> float | None:
    """The processor temperature in Celsius. Pi-hole can be set to report Fahrenheit or Kelvin."""
    s = sensors.get("sensors") or {}
    t = number(s.get("cpu_temp"))
    if t is None:
        return None
    unit = str(s.get("unit") or "C").upper()
    if unit == "F":
        t = (t - 32) * 5 / 9
    elif unit == "K":
        t -= 273.15
    return round(t, 1)


def _numbers(version: str) -> tuple[int, ...] | None:
    return tuple(int(n) for n in version[1:].split(".")) if re.fullmatch(r"v\d+(\.\d+)*", version or "") else None


def versions(answer: dict) -> list[list[str]]:
    """Rows of [part, installed, available] for the parts that are installed."""
    out = []
    v = answer.get("version") or {}
    for key, title in PARTS:
        local = ((v.get(key) or {}).get("local") or {}).get("version")
        remote = ((v.get(key) or {}).get("remote") or {}).get("version")
        if local:
            out.append([title, str(local), str(remote or "")])
    return out


def updates(answer: dict) -> list[str]:
    """Parts with a newer release, as "Core v6.7". A development build has no number to compare and is left alone."""
    out = []
    for title, local, remote in versions(answer):
        have, offered = _numbers(local), _numbers(remote)
        if have and offered and offered > have:
            out.append(f"{title} {remote}")
    return out


def _span(seconds: float) -> str:
    return f"{round(seconds / 60)} min" if seconds >= 60 else f"{int(seconds)} s"


def read(summary: dict, system: dict, sensors: dict, version: dict, blocking: dict, dns: dict | None, now: float) -> Node:
    """One poll's answers as a tile. `dns` is the last lookup ({"ok", "ms", "text"}), or None when lookups are off."""
    m, checks, rows = {}, [], []
    s = system.get("system") or {}
    queries, clients, lists = summary.get("queries") or {}, summary.get("clients") or {}, summary.get("gravity") or {}

    for key, value in (("cpu_pct", number((s.get("cpu") or {}).get("%cpu"))),
                       ("mem_pct", number(((s.get("memory") or {}).get("ram") or {}).get("%used"))),
                       ("temp_c", temperature(sensors))):
        if value is not None:
            m[key] = round(value, 1)
    if (up := number(s.get("uptime"))) is not None:
        m["uptime_s"] = int(up)

    total, blocked, pct = number(queries.get("total")), number(queries.get("blocked")), number(queries.get("percent_blocked"))
    if total is not None:
        m["dns_queries"] = int(total)
        rows.append(["Queries", f"{int(total):,}"])
    if pct is not None:
        m["blocked_pct"] = round(pct, 1)
        rows.append(["Blocked", f"{int(blocked):,} ({pct:.1f}%)" if blocked is not None else f"{pct:.1f}%"])
    if total and (cached := number(queries.get("cached"))) is not None:
        rows.append(["Answered from cache", f"{100 * cached / total:.0f}%"])
    if (active := number(clients.get("active"))) is not None:
        m["clients"] = int(active)
        rows.append(["Clients", f"{int(active)} active"])
    if (domains := number(lists.get("domains_being_blocked"))) is not None:
        rows.append(["Domains on lists", f"{int(domains):,}"])

    if dns is not None:
        if dns["ok"]:
            m["dns_ms"] = dns["ms"]
            checks.append(Check("dns", "ok", f"DNS lookups are answered in {dns['ms']:.0f} ms", 120))
        else:
            checks.append(Check("dns", "crit", f"Pi-hole is not answering DNS lookups: {dns['text']}", 120))

    state = blocking.get("blocking")
    if state == "enabled":
        checks.append(Check("blocking", "ok", "Blocking is on"))
    elif state:
        timer = number(blocking.get("timer"))
        if state == "disabled" and timer:
            checks.append(Check("blocking", "notice", f"Blocking is turned off, and turns itself back on in {_span(timer)}"))
        elif state == "disabled":
            checks.append(Check("blocking", "warn", "Blocking is turned off: nothing is being filtered", BLOCKING_HOLD))
        else:
            checks.append(Check("blocking", "warn", f"Pi-hole reports its blocking as '{state}'", BLOCKING_HOLD))

    if (updated := number(lists.get("last_update"))) is not None and updated > 0:
        age = ago(now - updated)
        rows.append(["Lists updated", age])
        old = now - updated > LISTS_OLD
        checks.append(Check("gravity", "notice", f"The block lists were last updated {age}. Pi-hole normally updates them weekly.") if old
                      else Check("gravity", "ok", f"The block lists were updated {age}"))
    if state:
        rows.append(["Blocking", "On" if state == "enabled" else "Off" if state == "disabled" else state])
    if dns is not None:
        rows.append(["DNS lookup", f"{dns['ms']:.0f} ms" if dns["ok"] else dns["text"]])

    if new := updates(version):
        checks.append(Check("update", "notice", f"Pi-hole has an update: {', '.join(new)}"))

    sections = [Section("LAST 24 HOURS", "kv", rows=rows)] if rows else []
    if parts := versions(version):
        sections.append(Section("VERSIONS", "table", ["Part", "Installed", "Available"], parts))

    if state and state != "enabled":
        headline = "Blocking is off"
    else:
        headline = f"{pct:.1f}% blocked" if pct is not None else "Connected"
    return Node(headline=headline, metrics=m, checks=checks, sections=sections)


# ---- The module ------------------------------------------------------------


class PiHole(Module):
    type, name, icon, hotkey, order = "pihole", "PI-HOLE", "pihole", "I", 40
    about = "DNS filtering and the resolver behind it"
    fields = [
        Field("url", "Address", required=True, help="Example: http://192.168.1.201"),
        Field("password", "Password", "password", help="An app password is best. Leave empty if your Pi-hole has no password."),
        Field("verify", "Check certificate", "bool", False, help="Leave off for Pi-hole's own self-signed certificate."),
        Field("lookup", "Test DNS lookups", "bool", True,
              help="Every five minutes, ask the address above on port 53 for a name it cannot have cached. Turn off if DNS is not reachable there."),
    ]
    connect = """Argus reads Pi-hole through its web API. It needs Pi-hole 6 or later, and it never changes a setting.

**If your Pi-hole has no password,** enter its address under SETUP and press SAVE AND TEST. That is all.

**If it has one,** give Argus an app password, so your own password stays out of it and two-factor sign-in keeps working:

1. In Pi-hole, open **Settings > Web interface / API** and switch the page to **Expert**.
2. Press **Configure app password**, copy the password shown, and press **Enable new app password**.
3. Back here, enter the address and that password under SETUP and press SAVE AND TEST.

Argus signs in once and keeps that one session for as long as it runs. If Pi-hole ever reports that it has
no sessions left, some other tool is signing in over and over; the sessions free themselves within half an hour.

The DNS test sends an ordinary lookup for a made-up name under example.com to port 53 of the same address.
You will see these in Pi-hole's query log as `argus-xxxxxxxx.example.com`, about 290 a day."""

    def _client(self, ctx) -> httpx.Client:
        c = ctx.state.get("client")
        if c is None:
            c = ctx.state["client"] = client(ctx, address(ctx.cfg.get("url") or ""), verify=bool(ctx.cfg.get("verify")))
        return c

    def _sign_in(self, ctx) -> None:
        try:
            r = self._client(ctx).post("/api/auth", json={"password": ctx.cfg["password"]})
        except httpx.HTTPError as e:
            raise Problem(explain(e, "Pi-hole")) from None
        try:
            session = r.json().get("session") or {}
        except ValueError:
            session = {}
        if r.status_code == 429:
            raise Problem("Pi-hole has no free API sessions left. Another tool is using them up; they free themselves within half an hour.")
        if r.status_code == 404:
            raise Problem("This address has no Pi-hole 6 API. Argus needs Pi-hole 6 or later; check the address too.")
        if session.get("totp") and not session.get("valid"):
            raise Problem("Pi-hole asks for a two-factor code. Make an app password for Argus instead (see HOW TO CONNECT).")
        if r.status_code == 401:
            raise Problem("Pi-hole refused the password. Check it, or make a new app password (see HOW TO CONNECT).")
        if r.status_code != 200 or not session.get("valid"):
            raise Problem(f"Pi-hole did not accept the sign-in (answer {r.status_code}): {session.get('message') or 'no reason given'}")
        ctx.state["sid"] = session.get("sid") or ""  # empty when the Pi-hole has no password and needs no session
        ctx.debug("Signed in to Pi-hole; this session is kept")

    def _get(self, ctx, path: str, optional: bool = False) -> dict:
        """One GET with the kept session. A session that ran out is replaced once. Optional answers may fail quietly."""
        for attempt in (1, 2):
            if ctx.cfg.get("password") and "sid" not in ctx.state:
                self._sign_in(ctx)
            sid = ctx.state.get("sid")
            try:
                r = self._client(ctx).get(path, headers={"X-FTL-SID": sid} if sid else {})
            except httpx.HTTPError as e:
                raise Problem(explain(e, "Pi-hole")) from None
            if r.status_code != 401:
                break
            if not ctx.cfg.get("password"):
                raise Problem("This Pi-hole asks for a password. Enter one under SETUP.")
            if attempt == 2:
                raise Problem("Pi-hole turned down the session it had just given out.")
            ctx.state.pop("sid", None)
            ctx.debug("The Pi-hole session ran out; signing in again")
        if r.status_code != 200:
            if optional:
                ctx.debug(f"Pi-hole answered {r.status_code} for {path}; going on without it")
                return {}
            if r.status_code == 404:
                raise Problem("This address has no Pi-hole 6 API. Argus needs Pi-hole 6 or later; check the address too.")
            raise Problem(f"Pi-hole answered {r.status_code} for {path}")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            if optional:
                return {}
            raise Problem("The answer was not understood: this does not look like a Pi-hole 6 API. Check the address.")
        return data

    def close(self, ctx):
        c, sid = ctx.state.pop("client", None), ctx.state.pop("sid", None)
        if c is None:
            return
        if sid:
            try:
                c.delete("/api/auth", headers={"X-FTL-SID": sid})  # hand the session back
            except httpx.HTTPError:
                pass
        c.close()

    def _lookup(self, ctx, now: float) -> dict | None:
        """The last DNS lookup. A good one is kept for five minutes; a failed one is tried again on every poll."""
        if not ctx.cfg.get("lookup", True):
            return None
        last = ctx.state.get("dns")
        if last and last["ok"] and 0 <= now - last["at"] < LOOKUP_EVERY:
            return last
        server = httpx.URL(address(ctx.cfg.get("url") or "")).host
        name = f"argus-{os.urandom(4).hex()}.example.com"
        try:
            code, ms = dns_lookup(server, name)
            ok = code in (0, 3)
            text = "" if ok else f"it answered {RCODES.get(code, f'code {code}')}" + (", its upstream resolver is not working" if code == 2 else "")
        except TimeoutError:
            ok, ms, text = False, None, "no answer on port 53 within 3 seconds"
        except (OSError, Problem) as e:
            ok, ms, text = False, None, str(e) or type(e).__name__
        ctx.debug(f"DNS lookup of {name} at {server}: " + (f"{RCODES[code]} in {ms:.0f} ms" if ok else text))
        result = ctx.state["dns"] = {"ok": ok, "ms": ms if ok else None, "text": text, "at": now}
        return result

    def test(self, ctx):
        try:
            summary, version = self._get(ctx, "/api/stats/summary"), self._get(ctx, "/api/info/version", optional=True)
        finally:
            self.close(ctx)
        queries = summary.get("queries") or {}
        if "total" not in queries:
            raise Problem("The answer was not understood: this does not look like a Pi-hole 6 API. Check the address.")
        core = next((row[1] for row in versions(version) if row[0] == "Core"), "")
        said = f"Connected to Pi-hole{' ' + core if core else ''}. {int(queries['total']):,} queries in the last 24 hours"
        if (pct := number(queries.get("percent_blocked"))) is not None:
            said += f", {pct:.1f}% blocked"
        dns = self._lookup(ctx, 0)
        if dns is None:
            return said + "."
        return said + (f". A DNS lookup took {dns['ms']:.0f} ms." if dns["ok"] else f". But the DNS test failed: {dns['text']}.")

    def collect(self, ctx):
        return self.collect_at(ctx, ctx.app.clock())

    def collect_at(self, ctx, now: float) -> list[Node]:
        summary = self._get(ctx, "/api/stats/summary")
        system = self._get(ctx, "/api/info/system", optional=True)
        sensors = self._get(ctx, "/api/info/sensors", optional=True)
        version = self._get(ctx, "/api/info/version", optional=True)
        blocking = self._get(ctx, "/api/dns/blocking", optional=True)
        return [read(summary, system, sensors, version, blocking, self._lookup(ctx, now), now)]
