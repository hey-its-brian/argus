from pathlib import Path

import paramiko
import pytest

from argus.modules import pfsense
from argus.net import Problem
from tests.helpers import fake_ctx

SAMPLE = (Path(__file__).parent / "samples" / "pfsense" / "poll.txt").read_text()
PARTS = pfsense.split(SAMPLE)
CFG = {"host": "192.168.1.1", "port": 22, "user": "admin", "password": "", "wan": "", "watch": ["dpinger", "unbound"]}


class Wire:
    """Stands in for net.ssh and net.ssh_run: counts connections and answers with the sample."""

    def __init__(self, monkeypatch):
        self.connects, self.runs, self.output, self.fail_next, self.refuse = 0, [], SAMPLE, 0, False
        monkeypatch.setattr(pfsense, "ssh", self.ssh)
        monkeypatch.setattr(pfsense, "ssh_run", self.run)

    def ssh(self, ctx, host, port, user, password=""):
        if self.refuse:
            raise Problem(f"{host} refused the SSH login for {user}. Add Argus's public key (SETTINGS > SSH) to that account.")
        self.connects += 1
        return type("Conn", (), {"close": lambda self: None})()

    def run(self, ctx, c, command, timeout=60):
        self.runs.append(command)
        if self.fail_next:
            self.fail_next -= 1
            raise paramiko.SSHException("SSH session not active")
        return self.output.encode()


@pytest.fixture
def wire(monkeypatch):
    return Wire(monkeypatch)


def poll(ctx, now):
    return pfsense.PfSense().collect_at(ctx, now)[0]


def keys(node):
    return {c.key: c for c in node.checks}


def test_split_names_each_part():
    assert list(PARTS) == ["cpu", "mem", "boot", "temp", "disk", "net", "route", "pfinfo", "pflimits", "gateways", "services", "wg"]
    assert PARTS["cpu"] == "184467 1200 96333 8000 9710000"
    assert pfsense.split("noise before\n@@a\n1\n@@b\n") == {"a": "1", "b": ""}


def test_cp_time():
    assert pfsense.cp_time(PARTS["cpu"]) == (290000, 10000000)
    assert pfsense.cp_time("sysctl: unknown oid") is None


def test_memory_counts_free_inactive_and_cache_as_available():
    assert pfsense.memory(PARTS["mem"]) == 23.0  # 2,000,000 pages, 1,300,000 free and 240,000 inactive
    assert pfsense.memory("") is None


def test_boottime():
    assert pfsense.boottime(PARTS["boot"]) == 1789123456.0
    assert pfsense.boottime("garbage") is None


def test_temperature_prefers_the_processor():
    assert pfsense.temperature(PARTS["temp"]) == 53.0
    assert pfsense.temperature("hw.acpi.thermal.tz0.temperature: 27.9C") == 27.9
    assert pfsense.temperature("") is None


def test_disk():
    assert pfsense.disk(PARTS["disk"]) == 11.0


def test_interfaces():
    i = pfsense.interfaces(PARTS["net"])
    assert i["igb0"] == (61000000000, 9000000000) and i["igb1.20"] == (700000000, 2100000000)
    assert i["igb2"] == (0, 0)  # the star that marks a link that is down is not part of the name
    assert i["enc0"] == (0, 0) and i["pflog0"] == (0, 50000000)  # rows without a hardware address still line up


def test_ipv6_and_ipv4_netstat_rows_are_not_double_counted():
    i = pfsense.interfaces(PARTS["net"])
    assert i["igb0"][0] == 61000000000 and i["igb1"] == (9500000000, 62000000000)
    assert len(i) == 8


def test_default_route_interface():
    assert pfsense.route(PARTS["route"]) == "igb0" and pfsense.route("route: writing to routing socket: No such process") == ""


def test_pf_states():
    assert pfsense.pf_states(PARTS["pfinfo"], PARTS["pflimits"]) == (3945, 400000)
    assert pfsense.pf_states("pfctl: /dev/pf: Permission denied", "") == (None, None)


def test_gateways():
    assert pfsense.gateways(PARTS["gateways"]) == [
        {"name": "WAN_DHCP", "latency_ms": 10.4, "deviation_ms": 0.8, "loss_pct": 0.0},
        {"name": "WAN_DHCP6", "latency_ms": 18.2, "deviation_ms": 1.5, "loss_pct": 2.0},
    ]
    assert pfsense.gateways("nc: /var/run/dpinger_*.sock: No such file or directory\n\n") == []


def test_services():
    assert pfsense.services(PARTS["services"]) == {"unbound", "dpinger", "dhcpd", "ntpd"}


def test_wireguard():
    peers = pfsense.wireguard(PARTS["wg"], 1798816041.0)
    assert peers == [["tun_wg0", "AbCdEfGh...", "41 s ago"], ["tun_wg0", "ZyXwVuTs...", "never"]]
    assert pfsense.wireguard("sh: wg: not found", 0) == []


def test_a_whole_poll(wire):
    ctx = fake_ctx(dict(CFG))
    first = poll(ctx, 1798816041.0)
    assert first.headline == "WAN_DHCP6 18 ms, 2% loss"
    m = first.metrics
    assert m["mem_pct"] == 23.0 and m["temp_c"] == 53.0 and m["disk_pct"] == 11.0 and m["uptime_s"] == 1798816041 - 1789123456
    assert m["gw_latency_ms"] == 18.2 and m["gw_loss_pct"] == 2.0 and m["pf_states"] == 3945  # the worst gateway is the one reported
    assert "cpu_pct" not in m and "net_rx_bps" not in m
    wire.output = SAMPLE.replace("184467 1200 96333 8000 9710000", "190467 1200 100333 8000 9800000").replace(
        "52000000     0     0 61000000000 31000000     0 9000000000", "52000000     0     0 61000300000 31000000     0 9000150000")
    second = poll(ctx, 1798816071.0).metrics
    assert second["cpu_pct"] == 10.0  # 10,000 busy ticks out of 100,000
    assert second["net_rx_bps"] == 80000.0 and second["net_tx_bps"] == 40000.0  # WAN only, found from the default route
    k = keys(first)
    assert k["gateway:WAN_DHCP"].status == "ok" and k["gateway:WAN_DHCP"].hold == 120
    assert k["states"].status == "ok" and k["service:unbound"].status == "ok" and k["service:dpinger"].status == "ok"
    titles = [s.title for s in first.sections]
    assert titles == ["GATEWAYS", "INTERFACES", "SERVICES", "VPN"]
    names = [r[0] for r in first.sections[1].rows]
    assert names[0] == "igb0 (WAN)" and "lo0" not in names and "enc0" not in names and "pflog0" not in names


def test_gateway_loss_is_warn_then_crit(wire):
    wire.output = SAMPLE.replace("WAN_DHCP 10423 812 0", "WAN_DHCP 90000 40000 12")
    assert keys(poll(fake_ctx(dict(CFG)), 1000.0))["gateway:WAN_DHCP"].status == "warn"
    wire.output = SAMPLE.replace("WAN_DHCP 10423 812 0", "WAN_DHCP 0 0 100")
    c = keys(poll(fake_ctx(dict(CFG)), 1000.0))["gateway:WAN_DHCP"]
    assert c.status == "crit" and "down" in c.message


def test_full_state_table_is_warn(wire):
    wire.output = SAMPLE.replace("current entries                     3945", "current entries                     350000")
    assert keys(poll(fake_ctx(dict(CFG)), 1000.0))["states"].status == "warn"


def test_stopped_service_is_warn_only_when_watched(wire):
    wire.output = SAMPLE.replace("1234 /usr/local/sbin/unbound -c /var/unbound/unbound.conf\n", "")
    assert keys(poll(fake_ctx(dict(CFG)), 1000.0))["service:unbound"].status == "warn"
    assert "service:unbound" not in keys(poll(fake_ctx(dict(CFG) | {"watch": ["dpinger"]}), 1000.0))


def test_refused_pfctl_leaves_the_rest_working(wire):
    a, b = SAMPLE.index("@@pfinfo"), SAMPLE.index("@@gateways")
    wire.output = SAMPLE[:a] + "@@pfinfo\npfctl: /dev/pf: Permission denied\n@@pflimits\npfctl: /dev/pf: Permission denied\n" + SAMPLE[b:]
    node = poll(fake_ctx(dict(CFG)), 1000.0)
    assert "pf_states" not in node.metrics and "states" not in keys(node)
    assert node.metrics["mem_pct"] == 23.0 and node.metrics["gw_latency_ms"] == 18.2


def test_ssh_connection_is_reused_between_polls(wire):
    ctx = fake_ctx(dict(CFG))
    poll(ctx, 1000.0)
    poll(ctx, 1030.0)
    assert wire.connects == 1 and len(wire.runs) == 2
    assert wire.runs[0] == wire.runs[1] == pfsense.SCRIPT  # only ever the one fixed command


def test_dropped_connection_reconnects_once(wire):
    ctx = fake_ctx(dict(CFG))
    poll(ctx, 1000.0)
    wire.fail_next = 1
    assert poll(ctx, 1030.0).metrics["mem_pct"] == 23.0
    assert wire.connects == 2
    wire.fail_next = 2
    with pytest.raises(Problem, match="pfSense"):
        poll(ctx, 1060.0)
    assert wire.connects == 3 and "ssh" not in ctx.state  # it gave up after one retry and kept no dead connection


def test_chosen_wan_interface_wins(wire):
    ctx = fake_ctx(dict(CFG) | {"wan": "igb1"})
    node = poll(ctx, 1000.0)
    assert node.sections[1].rows[0][0] == "igb1 (WAN)"


def test_missing_fields_do_not_crash(wire):
    wire.output = "@@cpu\n@@mem\n@@boot\n@@net\n@@gateways\n"
    node = poll(fake_ctx(dict(CFG)), 1000.0)
    assert node.metrics == {} and node.headline == "Connected, no gateway is being watched"
    assert keys(node)["service:dpinger"].status == "warn"


def test_not_a_pfsense_answer_is_a_problem(wire):
    wire.output = "Last login: Tue\nWelcome to Ubuntu\n"
    with pytest.raises(Problem, match="not understood"):
        poll(fake_ctx(dict(CFG)), 1000.0)


def test_refused_login_is_a_problem(wire):
    wire.refuse = True
    with pytest.raises(Problem, match="public key"):
        pfsense.PfSense().test(fake_ctx(dict(CFG)))


def test_test_says_what_it_found(wire):
    assert pfsense.PfSense().test(fake_ctx(dict(CFG))) == "Connected to pfSense over SSH. WAN is igb0, 2 gateways watched, 3945 firewall states."
    assert wire.connects == 1
