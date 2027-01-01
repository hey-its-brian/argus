import copy
import json
import socket
import threading
from pathlib import Path

import httpx
import pytest

from argus import net
from argus.modules import pihole
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "pihole"
ANSWERS = {
    "/api/stats/summary": json.loads((S / "stats_summary.json").read_text()),
    "/api/info/system": json.loads((S / "info_system.json").read_text()),
    "/api/info/sensors": json.loads((S / "info_sensors.json").read_text()),
    "/api/info/version": json.loads((S / "info_version.json").read_text()),
    "/api/dns/blocking": json.loads((S / "dns_blocking.json").read_text()),
}
CFG = {"url": "http://192.168.1.201", "password": "secret", "verify": False, "lookup": True}
NOW = 1798359572 + 4 * 86400 + 3600  # four days and an hour after the sample's block lists were updated


class Hole:
    """A pretend Pi-hole 6: hands out sessions, answers the five GET requests, and notes every request."""

    def __init__(self):
        self.answers = copy.deepcopy(ANSWERS)
        self.password, self.sids, self.issued, self.full, self.calls = "secret", set(), 0, False, []

    def count(self, method, path="/api/auth"):
        return self.calls.count((method, path))

    def session(self, valid, sid, message):
        return {"session": {"valid": valid, "totp": False, "sid": sid, "validity": 1800 if sid else -1, "message": message}}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/api/auth":
            if request.method == "DELETE":
                self.sids.discard(request.headers.get("X-FTL-SID"))
                return httpx.Response(204)
            if self.full:
                return httpx.Response(429, json={"error": {"key": "api_seats_exceeded", "message": "API seats exceeded",
                                                           "hint": "increase webserver.api.max_sessions"}})
            if not self.password:
                return httpx.Response(200, json=self.session(True, None, "no password set"))
            if json.loads(request.content)["password"] != self.password:
                return httpx.Response(401, json=self.session(False, None, "password incorrect"))
            self.issued += 1
            self.sids.add(f"sid-{self.issued}")
            return httpx.Response(200, json=self.session(True, f"sid-{self.issued}", "password correct"))
        if self.password and request.headers.get("X-FTL-SID") not in self.sids:
            return httpx.Response(401, json={"error": {"key": "unauthorized", "message": "Unauthorized", "hint": None}})
        if path in self.answers:
            return httpx.Response(200, json=self.answers[path])
        return httpx.Response(404, json={"error": {"key": "not_found", "message": "Not found", "hint": path}})


class Resolver:
    """Stands in for net.dns_lookup: notes what was asked and answers with `code`, or raises `error`."""

    def __init__(self):
        self.asked, self.code, self.ms, self.error = [], 3, 21.4, None

    def __call__(self, server, name, timeout=3.0):
        self.asked.append((server, name))
        if self.error:
            raise self.error
        return self.code, self.ms


@pytest.fixture
def hole(monkeypatch):
    h = Hole()
    monkeypatch.setattr(pihole, "client", lambda ctx, base, verify=True, **kw: httpx.Client(base_url=base, transport=httpx.MockTransport(h.handle)))
    return h


@pytest.fixture
def dns(monkeypatch):
    r = Resolver()
    monkeypatch.setattr(pihole, "dns_lookup", r)
    return r


def poll(ctx, now=NOW):
    (node,) = pihole.PiHole().collect_at(ctx, now)
    return node


def check(node, key):
    return next(c for c in node.checks if c.key == key)


# ---- The numbers -----------------------------------------------------------


def test_reads_the_sample(hole, dns):
    node = poll(fake_ctx(CFG))
    assert node.metrics == {"cpu_pct": 0.6, "mem_pct": 2.3, "temp_c": 39.9, "uptime_s": 13781469, "dns_queries": 79953,
                            "blocked_pct": 15.9, "clients": 40, "dns_ms": 21.4}
    assert node.headline == "15.9% blocked"
    today = dict(node.sections[0].rows)
    assert node.sections[0].title == "LAST 24 HOURS"
    assert today["Queries"] == "79,953"
    assert today["Blocked"] == "12,684 (15.9%)"
    assert today["Domains on lists"] == "1,264,884"
    assert today["Lists updated"] == "4 d ago"
    assert today["Blocking"] == "On"
    assert ["Core", "v6.4.3", "v6.7"] in node.sections[1].rows


def test_healthy_checks(hole, dns):
    node = poll(fake_ctx(CFG))
    assert (check(node, "dns").status, check(node, "dns").hold) == ("ok", 120)
    assert check(node, "blocking").status == "ok"
    assert check(node, "gravity").status == "ok"


def test_only_reads(hole, dns):
    ctx = fake_ctx(CFG)
    poll(ctx)
    pihole.PiHole().close(ctx)
    assert {(m, p) for m, p in hole.calls if m != "GET"} == {("POST", "/api/auth"), ("DELETE", "/api/auth")}


def test_temperature_in_fahrenheit_is_converted():
    assert pihole.temperature({"sensors": {"cpu_temp": 104.0, "unit": "F"}}) == 40.0
    assert pihole.temperature({"sensors": {"cpu_temp": 313.15, "unit": "K"}}) == 40.0
    assert pihole.temperature({"sensors": {"cpu_temp": None, "unit": "C"}}) is None
    assert pihole.temperature({}) is None


def test_address_is_tidied():
    assert pihole.address(" 192.168.1.201/admin/ ") == "http://192.168.1.201"
    assert pihole.address("https://pi.hole:8443/") == "https://pi.hole:8443"


def test_missing_fields_do_not_crash(hole, dns):
    for path in hole.answers:
        hole.answers[path] = {}
    node = poll(fake_ctx(CFG))
    assert node.metrics == {"dns_ms": 21.4}
    assert node.headline == "Connected"
    assert [c.key for c in node.checks] == ["dns"]


def test_a_failing_side_request_does_not_lose_the_poll(hole, dns):
    del hole.answers["/api/info/sensors"]
    node = poll(fake_ctx(CFG))
    assert "temp_c" not in node.metrics
    assert node.metrics["cpu_pct"] == 0.6


def test_pihole_5_is_named(hole, dns):
    del hole.answers["/api/stats/summary"]
    with pytest.raises(Problem, match="Pi-hole 6"):
        poll(fake_ctx(CFG))


# ---- Sessions --------------------------------------------------------------


def test_session_is_reused(hole, dns):
    ctx = fake_ctx(CFG)
    poll(ctx)
    poll(ctx, NOW + 30)
    assert hole.count("POST") == 1
    assert hole.count("GET", "/api/stats/summary") == 2


def test_expired_session_signs_in_again_once(hole, dns):
    ctx = fake_ctx(CFG)
    poll(ctx)
    hole.sids.clear()
    node = poll(ctx, NOW + 30)
    assert node.metrics["dns_queries"] == 79953
    assert hole.count("POST") == 2
    assert ctx.state["sid"] == "sid-2"


def test_429_is_a_problem_about_sessions(hole, dns):
    hole.full = True
    with pytest.raises(Problem, match="sessions"):
        poll(fake_ctx(CFG))
    assert hole.count("POST") == 1


def test_refused_login_is_a_problem(hole, dns):
    with pytest.raises(Problem, match="refused the password"):
        poll(fake_ctx({**CFG, "password": "wrong"}))
    assert hole.count("POST") == 1


def test_no_password_never_signs_in(hole, dns):
    hole.password = ""
    ctx = fake_ctx({**CFG, "password": ""})
    assert poll(ctx).metrics["clients"] == 40
    pihole.PiHole().close(ctx)
    assert hole.count("POST") == 0 and hole.count("DELETE") == 0


def test_missing_password_is_asked_for(hole, dns):
    with pytest.raises(Problem, match="asks for a password"):
        poll(fake_ctx({**CFG, "password": ""}))


def test_a_password_the_pihole_does_not_need_still_works(hole, dns):
    hole.password = ""
    ctx = fake_ctx(CFG)
    assert poll(ctx).metrics["clients"] == 40
    poll(ctx, NOW + 30)
    assert hole.count("POST") == 1


def test_close_signs_out(hole, dns):
    ctx = fake_ctx(CFG)
    poll(ctx)
    pihole.PiHole().close(ctx)
    assert hole.sids == set()
    assert "client" not in ctx.state and "sid" not in ctx.state


def test_test_reports_and_leaves_no_session(hole, dns):
    ctx = fake_ctx(CFG)
    said = pihole.PiHole().test(ctx)
    assert "v6.4.3" in said and "79,953" in said
    assert hole.sids == set()


# ---- Checks ----------------------------------------------------------------


def test_blocking_off_is_warn(hole, dns):
    hole.answers["/api/dns/blocking"] = {"blocking": "disabled", "timer": None}
    node = poll(fake_ctx(CFG))
    c = check(node, "blocking")
    assert (c.status, c.hold) == ("warn", 600)
    assert node.headline == "Blocking is off"


def test_blocking_off_with_a_timer_is_a_notice(hole, dns):
    hole.answers["/api/dns/blocking"] = {"blocking": "disabled", "timer": 240.0}
    c = check(poll(fake_ctx(CFG)), "blocking")
    assert c.status == "notice"
    assert "4 min" in c.message


def test_old_lists_are_a_notice(hole, dns):
    c = check(poll(fake_ctx(CFG), NOW + 11 * 86400), "gravity")
    assert c.status == "notice"
    assert "15 d ago" in c.message


def test_update_is_a_notice(hole, dns):
    c = check(poll(fake_ctx(CFG)), "update")
    assert c.status == "notice"
    assert "Core v6.7" in c.message and "FTL v6.9.1" in c.message


def test_same_or_newer_version_is_not_an_update():
    v = {"version": {"core": {"local": {"version": "v6.7"}, "remote": {"version": "v6.7"}},
                     "ftl": {"local": {"version": "v6.10"}, "remote": {"version": "v6.9.1"}},
                     "web": {"local": {"version": "vDev-1a2b3c"}, "remote": {"version": "v6.6.2"}},
                     "docker": {"local": None, "remote": None}}}
    assert pihole.updates(v) == []


# ---- The DNS lookup --------------------------------------------------------


def test_nxdomain_is_healthy(hole, dns):
    node = poll(fake_ctx(CFG))
    assert check(node, "dns").status == "ok"
    server, name = dns.asked[0]
    assert server == "192.168.1.201"
    assert name.startswith("argus-") and name.endswith(".example.com")


def test_servfail_is_crit(hole, dns):
    dns.code = 2
    node = poll(fake_ctx(CFG))
    c = check(node, "dns")
    assert (c.status, c.hold) == ("crit", 120)
    assert "not answering DNS lookups" in c.message and "SERVFAIL" in c.message
    assert "dns_ms" not in node.metrics


def test_no_answer_is_crit(hole, dns):
    dns.error = TimeoutError("timed out")
    c = check(poll(fake_ctx(CFG)), "dns")
    assert c.status == "crit"
    assert "no answer" in c.message


def test_lookup_runs_every_five_minutes_not_every_poll(hole, dns):
    ctx = fake_ctx(CFG)
    for step in range(11):  # 0 to 300 seconds
        node = poll(ctx, NOW + step * 30)
        assert node.metrics["dns_ms"] == 21.4
    assert len(dns.asked) == 2
    assert dns.asked[0][1] != dns.asked[1][1]


def test_failed_lookup_is_tried_again_on_the_next_poll(hole, dns):
    ctx = fake_ctx(CFG)
    dns.code = 2
    poll(ctx)
    dns.code = 0
    assert check(poll(ctx, NOW + 30), "dns").status == "ok"
    assert len(dns.asked) == 2


def test_lookup_can_be_turned_off(hole, dns):
    node = poll(fake_ctx({**CFG, "lookup": False}))
    assert dns.asked == []
    assert "dns" not in [c.key for c in node.checks]


def test_dns_packet_roundtrip():
    q = net.dns_query("argus-1a2b3c4d.example.com", 0xBEEF)
    assert q[:2] == b"\xbe\xef"
    assert q[2:4] == b"\x01\x00"  # a standard question, recursion wanted
    assert q[12:] == b"\x0eargus-1a2b3c4d\x07example\x03com\x00\x00\x01\x00\x01"
    answer = b"\xbe\xef\x81\x83" + q[4:]  # a reply, recursion available, NXDOMAIN
    assert net.dns_rcode(answer, 0xBEEF) == 3
    with pytest.raises(Problem):
        net.dns_rcode(answer, 0x1234)  # an answer to another question
    with pytest.raises(Problem):
        net.dns_rcode(q, 0xBEEF)  # a question is not an answer
    with pytest.raises(Problem):
        net.dns_rcode(b"\xbe\xef\x81", 0xBEEF)


def test_dns_lookup_over_a_real_socket():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(5)

    def answer_once():
        packet, sender = server.recvfrom(512)
        server.sendto(packet[:2] + b"\x81\x82" + packet[4:], sender)  # SERVFAIL

    t = threading.Thread(target=answer_once)
    t.start()
    try:
        code, ms = net.dns_lookup("127.0.0.1", "argus-test.example.com", port=server.getsockname()[1])
    finally:
        t.join()
        server.close()
    assert code == 2
    assert 0 <= ms < 5000
