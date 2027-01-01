import copy
import json
from pathlib import Path

import httpx
import pytest

from argus.modules import omada
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "omada"
SAMPLE = {name: json.loads((S / f"{name}.json").read_text()) for name in ("info", "token", "sites", "devices", "clients", "ports")}
CID, SITE = "0123456789abcdef0123456789abcdef", "64f0aa00bb11cc22dd33ee44"
SW, AP = "AA-BB-CC-00-00-01", "AA-BB-CC-00-00-02"
CFG = {"url": "https://192.168.1.230", "client_id": "argus", "client_secret": "s3cret", "site": "", "verify": False}
NOW = 1798800000.0
EXPIRED = {"errorCode": -44112, "msg": "The access token has expired. Please re-initiate the refreshToken process to obtain the access token."}


class Controller:
    """A pretend Omada controller: hands out tokens, answers the Open API paths the module reads, and notes every request."""

    def __init__(self):
        self.a = copy.deepcopy(SAMPLE)
        self.secret, self.tokens, self.issued, self.calls, self.error, self.page_size, self.no_ports = "s3cret", set(), 0, [], None, None, False

    def count(self, method, path):
        return self.calls.count((method, path))

    @property
    def devices(self):
        return self.a["devices"]["result"]["data"]

    @property
    def ports(self):
        return self.a["ports"]["result"]

    def paged(self, doc, request):
        if not self.page_size:
            return doc
        rows, page = doc["result"]["data"], int(request.url.params["page"])
        part = rows[(page - 1) * self.page_size: page * self.page_size]
        return {"errorCode": 0, "msg": "Success.", "result": {"totalRows": len(rows), "currentPage": page, "currentSize": self.page_size, "data": part}}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/api/info":
            return httpx.Response(200, json=self.a["info"])
        if path == "/openapi/authorize/token":
            body = json.loads(request.content)
            if request.url.params.get("grant_type") != "client_credentials" or body.get("omadacId") != CID or body.get("client_secret") != self.secret:
                return httpx.Response(200, json={"errorCode": -44106, "msg": "The client id or client secret is invalid."})
            self.issued += 1
            self.tokens.add(f"AT-{self.issued}")
            doc = copy.deepcopy(self.a["token"])
            doc["result"]["accessToken"] = f"AT-{self.issued}"
            return httpx.Response(200, json=doc)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("AccessToken=") or auth[12:] not in self.tokens:
            return httpx.Response(200, json=EXPIRED)
        if self.error:
            return httpx.Response(200, json=self.error)
        base = f"/openapi/v1/{CID}/sites"
        if path == base:
            return httpx.Response(200, json=self.paged(self.a["sites"], request))
        if path == f"{base}/{SITE}/devices":
            return httpx.Response(200, json=self.paged(self.a["devices"], request))
        if path == f"{base}/{SITE}/clients":
            return httpx.Response(200, json=self.paged(self.a["clients"], request))
        if path == f"{base}/{SITE}/switches/{SW}/ports" and not self.no_ports:
            return httpx.Response(200, json=self.a["ports"])
        return httpx.Response(200, json={"errorCode": -1600, "msg": "Unsupported request path."})


@pytest.fixture
def ctl(monkeypatch):
    c = Controller()
    monkeypatch.setattr(omada, "client", lambda ctx, base, verify=True, **kw: httpx.Client(base_url=base, transport=httpx.MockTransport(c.handle)))
    return c


def poll(ctx, now=NOW):
    return {n.key: n for n in omada.Omada().collect_at(ctx, now)}


def check(node, key):
    return next(c for c in node.checks if c.key == key)


def section(node, title):
    return next(s for s in node.sections if s.title == title)


# ---- Tokens and errors -----------------------------------------------------


def test_token_is_reused_until_near_expiry(ctl):
    ctx = fake_ctx(CFG)
    poll(ctx)
    poll(ctx, NOW + 30)
    poll(ctx, NOW + 7200 - 61)
    assert ctl.count("POST", "/openapi/authorize/token") == 1
    poll(ctx, NOW + 7200 - 59)
    assert ctl.count("POST", "/openapi/authorize/token") == 2
    assert ctl.count("GET", "/api/info") == 1
    assert ctl.count("GET", f"/openapi/v1/{CID}/sites") == 1


def test_expired_token_is_replaced_once(ctl):
    ctx = fake_ctx(CFG)
    poll(ctx)
    ctl.tokens.clear()
    nodes = poll(ctx, NOW + 30)
    assert len(nodes) == 3
    assert ctl.count("POST", "/openapi/authorize/token") == 2


def test_nonzero_error_code_is_a_problem(ctl):
    ctl.error = {"errorCode": -1005, "msg": "Operation forbidden."}
    with pytest.raises(Problem, match="Operation forbidden"):
        poll(fake_ctx(CFG))


def test_refused_login_is_a_problem(ctl):
    with pytest.raises(Problem, match="client ID or secret"):
        poll(fake_ctx({**CFG, "client_secret": "wrong"}))
    assert ctl.count("POST", "/openapi/authorize/token") == 1


def test_only_reads(ctl):
    ctx = fake_ctx(CFG)
    poll(ctx)
    omada.Omada().close(ctx)
    assert {(m, p) for m, p in ctl.calls if m != "GET"} == {("POST", "/openapi/authorize/token")}


def test_not_a_controller_is_a_problem(ctl):
    ctl.a["info"] = {"errorCode": 0, "result": {}}
    with pytest.raises(Problem, match="does not look like an Omada controller"):
        poll(fake_ctx(CFG))


def test_test_names_the_controller_and_the_site(ctl):
    said = omada.Omada().test(fake_ctx(CFG))
    assert "5.15.24.21" in said and "Home" in said and "2 devices" in said and "5 clients" in said


def test_named_site_is_found_and_an_unknown_one_lists_the_choices(ctl):
    assert len(poll(fake_ctx({**CFG, "site": "home"}))) == 3
    with pytest.raises(Problem, match="Home"):
        poll(fake_ctx({**CFG, "site": "Cabin"}))


def test_long_lists_are_read_page_by_page(ctl):
    ctl.page_size = 2
    nodes = poll(fake_ctx(CFG))
    assert nodes[""].metrics["clients"] == 5
    assert ctl.count("GET", f"/openapi/v1/{CID}/sites/{SITE}/clients") == 3


# ---- Nodes -----------------------------------------------------------------


def test_each_device_becomes_a_node_keyed_by_mac(ctl):
    nodes = poll(fake_ctx(CFG))
    assert list(nodes) == ["", "aa-bb-cc-00-00-01", "aa-bb-cc-00-00-02"]
    sw, ap = nodes["aa-bb-cc-00-00-01"], nodes["aa-bb-cc-00-00-02"]
    assert (sw.name, sw.icon) == ("SWITCH", "switch")
    assert (ap.name, ap.icon) == ("AP OFFICE", "ap")
    assert sw.metrics["cpu_pct"] == 9.0 and sw.metrics["mem_pct"] == 46.0
    assert sw.metrics["uptime_s"] == 19 * 86400 + 4 * 3600 + 12 * 60 + 7
    assert check(sw, "connected").status == "ok"


def test_controller_node(ctl):
    top = poll(fake_ctx(CFG))[""]
    assert top.headline == "2 devices, 5 clients"
    assert top.metrics == {"devices": 2, "clients": 5}
    assert check(top, "devices").status == "ok"
    assert dict(section(top, "CONTROLLER").rows) == {"Version": "5.15.24.21", "Site": "Home", "Clients": "5 (3 wireless, 2 wired)"}
    assert section(top, "DEVICES").rows == [["SWITCH", "SG2008P", "connected", "3.20.1"], ["AP OFFICE", "EAP610", "connected", "1.6.0"]]


def test_disconnected_device_is_crit(ctl):
    ctl.devices[1]["status"] = 0
    nodes = poll(fake_ctx(CFG))
    ap = nodes["aa-bb-cc-00-00-02"]
    c = check(ap, "connected")
    assert (c.status, c.hold) == ("crit", 120)
    assert "AP OFFICE" in c.message
    assert ap.metrics == {} and ap.headline == "Not connected"
    assert nodes[""].headline == "1 of 2 devices connected"
    assert "devices" not in [c.key for c in nodes[""].checks]


def test_device_waiting_for_adoption_is_a_notice_not_a_tile(ctl):
    ctl.devices.append({"mac": "AA-BB-CC-00-00-09", "name": "AA-BB-CC-00-00-09", "type": "ap", "model": "EAP650", "status": 2})
    nodes = poll(fake_ctx(CFG))
    assert "aa-bb-cc-00-00-09" not in nodes
    assert check(nodes[""], "pending").status == "notice"
    assert nodes[""].metrics["devices"] == 2


def test_firmware_update_is_a_notice(ctl):
    nodes = poll(fake_ctx(CFG))
    c = check(nodes["aa-bb-cc-00-00-02"], "firmware")
    assert c.status == "notice" and "1.6.0" in c.message
    assert "firmware" not in [c.key for c in nodes["aa-bb-cc-00-00-01"].checks]


def test_missing_fields_do_not_crash(ctl):
    ctl.a["devices"]["result"]["data"] = [{"mac": SW, "type": "switch", "status": 1}, {"mac": AP, "status": 1}, {"name": "no mac"}]
    ctl.a["clients"]["result"] = {}
    ctl.a["ports"]["result"] = [{}, {"port": 2}]
    nodes = poll(fake_ctx(CFG))
    assert list(nodes) == ["", "aa-bb-cc-00-00-01", "aa-bb-cc-00-00-02"]
    assert nodes["aa-bb-cc-00-00-01"].name == "AA-BB-CC-00-00-01"
    assert nodes[""].metrics == {"devices": 2, "clients": 0}


# ---- The switch ------------------------------------------------------------


def test_switch_ports_and_poe(ctl):
    sw = poll(fake_ctx(CFG))["aa-bb-cc-00-00-01"]
    assert sw.headline == "4 of 5 ports up, 11.5 W PoE"
    assert sw.metrics["poe_w"] == 11.5
    assert "power_w" not in sw.metrics  # the access point reports these watts; counting them here too would double the total
    assert sw.metrics["clients"] == 2
    ports = section(sw, "PORTS")
    assert ports.columns == ["Port", "Name", "Link", "PoE W", "In", "Out"]
    assert ports.rows[0] == ["1", "", "1000 Mb", "", "", ""]
    assert ports.rows[1] == ["2", "AP OFFICE", "1000 Mb", "7.4", "", ""]
    assert ports.rows[2][:2] == ["3", "unraid"]
    assert ports.rows[3][:4] == ["4", "Door cam", "100 Mb", "4.1"]
    assert ports.rows[4] == ["5", "", "down", "", "", ""]


def test_switch_rates_come_from_two_polls(ctl):
    ctx = fake_ctx(CFG)
    assert "net_rx_bps" not in poll(ctx)["aa-bb-cc-00-00-01"].metrics
    ctl.ports[0]["portStatus"]["rx"] += 30 * 1_000_000 // 8 * 48  # 48 Mb/s into port 1 for 30 s
    ctl.ports[2]["portStatus"]["tx"] += 30 * 1_000_000 // 8 * 40
    sw = poll(ctx, NOW + 30)["aa-bb-cc-00-00-01"]
    assert sw.metrics["net_rx_bps"] == 48_000_000
    assert sw.metrics["net_tx_bps"] == 40_000_000
    assert section(sw, "PORTS").rows[0][4:] == ["48.0 Mb/s", "0 kb/s"]


def test_switch_without_poe_has_no_power(ctl):
    for p in ctl.ports:
        p["portStatus"].pop("poePower", None)
        p["portStatus"]["poe"] = False
    nodes = poll(fake_ctx(CFG))
    sw, ap = nodes["aa-bb-cc-00-00-01"], nodes["aa-bb-cc-00-00-02"]
    assert "poe_w" not in sw.metrics and "power_w" not in sw.metrics
    assert sw.headline == "4 of 5 ports up"
    assert "power_w" not in ap.metrics and ap.power_source == ""


def test_ports_that_cannot_be_read_leave_the_switch_standing(ctl):
    ctl.no_ports = True
    ctx = fake_ctx(CFG)
    sw = poll(ctx)["aa-bb-cc-00-00-01"]
    poll(ctx, NOW + 30)
    assert sw.headline == "2 clients"
    assert [s.title for s in sw.sections] == []
    assert len(ctx.app.log.of("notice")) == 1


def test_ports_are_found_in_other_shapes():
    flat = {"port": 3, "linkStatus": 1, "rx": 5}
    assert omada.flat_ports([{"port": 3, "portStatus": {"linkStatus": 1, "rx": 5}}]) == [{"port": 3, "portStatus": {"linkStatus": 1, "rx": 5}, "linkStatus": 1, "rx": 5}]
    assert omada.flat_ports({"data": [flat]}) == [flat]
    assert omada.flat_ports({"portList": [flat]}) == [flat]
    assert omada.flat_ports(None) == [] and omada.flat_ports({"data": "x"}) == []


# ---- The access point ------------------------------------------------------


def test_ap_power_comes_from_its_switch_port(ctl):
    ap = poll(fake_ctx(CFG))["aa-bb-cc-00-00-02"]
    assert ap.metrics["power_w"] == 7.4
    assert ap.power_source == "poe"
    assert ap.headline == "3 clients"
    assert ap.metrics["clients"] == 3


def test_ap_traffic_is_its_switch_port_seen_from_the_other_side(ctl):
    ctx = fake_ctx(CFG)
    poll(ctx)
    ctl.ports[1]["portStatus"]["tx"] += 30 * 1_000_000 // 8 * 21  # the switch sends 21 Mb/s to the access point
    ctl.ports[1]["portStatus"]["rx"] += 30 * 1_000_000 // 8 * 3
    ap = poll(ctx, NOW + 30)["aa-bb-cc-00-00-02"]
    assert ap.metrics["net_rx_bps"] == 21_000_000
    assert ap.metrics["net_tx_bps"] == 3_000_000


def test_ap_radios_and_clients(ctl):
    ap = poll(fake_ctx(CFG))["aa-bb-cc-00-00-02"]
    assert section(ap, "RADIOS").rows == [["2.4 GHz", "6", 2], ["5 GHz", "149", 1]]
    clients = section(ap, "CLIENTS")
    assert clients.columns == ["Client", "Network", "Band", "Signal"]
    assert clients.rows == [["esp-plug", "iot", "2.4 GHz", "-67 dBm"], ["phone", "home", "5 GHz", "-52 dBm"], ["thermostat", "iot", "2.4 GHz", "-71 dBm"]]


def test_ap_on_an_unmanaged_port_has_no_power(ctl):
    ctl.devices[1].pop("uplinkDeviceMac")
    ap = poll(fake_ctx(CFG))["aa-bb-cc-00-00-02"]
    assert "power_w" not in ap.metrics and ap.power_source == ""


# ---- Small readers ---------------------------------------------------------


def test_uptime_words_and_numbers():
    assert omada.uptime("19day(s) 4h 12m 7s") == 19 * 86400 + 4 * 3600 + 12 * 60 + 7
    assert omada.uptime("4h 12m 7s") == 4 * 3600 + 12 * 60 + 7
    assert omada.uptime("55s") == 55
    assert omada.uptime(3600) == 3600
    assert omada.uptime("") is None and omada.uptime(None) is None and omada.uptime("soon") is None


def test_mac_key():
    assert omada.key("AA-BB-CC-00-00-01") == "aa-bb-cc-00-00-01"
    assert omada.key("aa:bb:cc:00:00:01") == "aa-bb-cc-00-00-01"
    assert omada.key(None) == ""
