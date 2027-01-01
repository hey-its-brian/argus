from pathlib import Path

import pytest

from argus.modules import mac
from argus.modules.base import script_parts
from argus.net import Problem
from tests.helpers import FakeSsh, fake_ctx

SAMPLE = (Path(__file__).parent / "samples" / "mac" / "poll.txt").read_text()  # captured from the Mac mini itself
PARTS = script_parts(SAMPLE)
CFG = {"host": "192.168.1.98", "port": 22, "user": "brian", "password": "", "power": False}
NOW = 1798119348 + 9 * 86400  # nine days after the sample's boot time
POWER_LINE = "Combined Power (CPU + GPU + ANE): 6312 mW"


@pytest.fixture
def wire(monkeypatch):
    return FakeSsh(monkeypatch, SAMPLE)


def poll(ctx, now=NOW):
    (node,) = mac.Mac().collect_at(ctx, now)
    return node


def check(node, key):
    return next(c for c in node.checks if c.key == key)


# ---- Reading text: one test for each reader --------------------------------


def test_system():
    assert mac.system(PARTS["sys"]) == {"cores": 10, "memory": 25769803776, "boot": 1798119348.0, "model": "Mac16,10", "chip": "Apple M4"}
    assert mac.system("sysctl: unknown oid 'hw.nothing'") == {}


def test_cpu_is_the_second_reading():
    assert mac.cpu(PARTS["cpu"]) == 14.7  # 100 minus 85.34 idle; the first line is the average since boot
    assert mac.cpu("CPU usage: 9.24% user, 12.42% sys, 78.32% idle") is None  # a single reading is not a measurement
    assert mac.cpu("") is None


def test_memory():
    assert mac.memory(PARTS["mem"]) == 59.0
    assert mac.memory("nothing") is None


def test_disk():
    assert mac.disk(PARTS["disk"]) == 62.0
    assert mac.disk("df: /System/Volumes/Data: No such file or directory") is None


def test_interfaces_use_the_link_rows_only():
    found = mac.interfaces(PARTS["net"])
    assert found["en0"] == (29261557449, 1816809283)
    assert found["lo0"] == (374293945, 374293945)  # a row with no hardware address has one column fewer
    assert "nan0" in found and "nan0*" not in found
    assert all(isinstance(rx, int) and isinstance(tx, int) for rx, tx in found.values())


def test_route():
    assert mac.route(PARTS["route"]) == "en0"
    assert mac.route("route: writing to routing socket: not in table") == ""


def test_thermal():
    assert mac.thermal(PARTS["therm"]) is None  # nothing recorded: the Mac is not being slowed down
    assert mac.thermal("CPU_Scheduler_Limit \t= 100\nCPU_Available_CPUs \t= 10\nCPU_Speed_Limit \t= 100") == 100
    assert mac.thermal("CPU_Speed_Limit = 62") == 62


def test_processes():
    rows = mac.processes(PARTS["ps"])
    assert rows[0] == ["WindowServer", "27.0", "0.5"]
    assert rows[2] == ["Claude Helper (Renderer)", "14.9", "3.2"]  # a name with spaces stays whole
    assert len(rows) == 5


def test_power():
    assert mac.power(POWER_LINE) == 6.3
    assert mac.power("sudo: a password is required") is None
    assert mac.power("") is None


# ---- The module ------------------------------------------------------------


def test_reads_the_sample(wire):
    ctx = fake_ctx(CFG)
    node = poll(ctx)
    assert node.metrics == {"cpu_pct": 14.7, "mem_pct": 59.0, "disk_pct": 62.0, "uptime_s": 9 * 86400}
    assert "temp_c" not in node.metrics and node.power_source == ""
    assert node.headline == "Apple M4, macOS 27.0.1"
    assert check(node, "thermal").status == "ok"
    system = dict(node.sections[0].rows)
    assert node.sections[0].title == "SYSTEM"
    assert system == {"Model": "Mac16,10", "Chip": "Apple M4", "macOS": "27.0.1", "Cores": "10", "Memory": "24 GB", "Network": "en0", "Thermal state": "Nominal"}
    top = node.sections[1]
    assert (top.title, top.columns) == ("TOP PROCESSES", ["Process", "CPU %", "RAM %"])
    assert top.rows[1] == ["BambuStudio", "25.4", "0.7"]


def test_network_rate_comes_from_two_polls_of_the_default_interface(wire):
    ctx = fake_ctx(CFG)
    poll(ctx)
    wire.output = SAMPLE.replace("29261557449  9969783     0 1816809283", "29299057449  9969783     0 1820559283")
    node = poll(ctx, NOW + 30)
    assert node.metrics["net_rx_bps"] == 10_000_000  # 37.5 MB in 30 s
    assert node.metrics["net_tx_bps"] == 1_000_000


def test_one_connection_and_one_fixed_command(wire):
    ctx = fake_ctx(CFG)
    poll(ctx)
    poll(ctx, NOW + 30)
    assert wire.connects == 1 and len(wire.runs) == 2
    assert wire.runs[0] == wire.runs[1] == mac.script(False)
    assert "sudo" not in wire.runs[0]


def test_thermal_limit_is_warn(wire):
    a, b = SAMPLE.index("@@therm"), SAMPLE.index("@@ps")
    wire.output = SAMPLE[:a] + "@@therm\nCPU_Scheduler_Limit \t= 100\nCPU_Available_CPUs \t= 10\nCPU_Speed_Limit \t= 62\n" + SAMPLE[b:]
    node = poll(fake_ctx(CFG))
    c = check(node, "thermal")
    assert (c.status, c.hold) == ("warn", 120)
    assert "62%" in c.message
    assert node.headline == "Slowed down by heat to 62% speed"


def test_power_is_read_when_turned_on(wire):
    wire.output = SAMPLE.replace("sudo: a password is required", POWER_LINE)
    ctx = fake_ctx({**CFG, "power": True})
    node = poll(ctx)
    assert node.metrics["power_w"] == 6.3
    assert node.power_source == "chip"
    assert "sudo -n powermetrics" in wire.runs[0]
    assert ctx.app.log.of("notice") == []


def test_sudo_refusal_gives_no_power_and_one_notice(wire):
    ctx = fake_ctx({**CFG, "power": True})
    for step in range(3):
        node = poll(ctx, NOW + step * 30)
        assert "power_w" not in node.metrics and node.power_source == ""
    notices = ctx.app.log.of("notice")
    assert len(notices) == 1
    assert "sudo" in notices[0]


def test_missing_fields_do_not_crash(wire):
    wire.output = "@@sys\n@@os\n@@cpu\n@@mem\n@@disk\n@@net\n@@route\n@@therm\n@@ps\n"
    node = poll(fake_ctx(CFG))
    assert node.metrics == {}
    assert node.headline == "Connected"


def test_not_a_mac_is_a_problem(wire):
    wire.output = "@@sys\nsysctl: cannot stat /proc/sys/hw/ncpu: No such file or directory\n@@os\nsh: sw_vers: not found\n@@cpu\n@@net\n"
    with pytest.raises(Problem, match="does not look like a Mac"):
        poll(fake_ctx(CFG))


def test_refused_login_is_a_problem(wire):
    wire.refuse = True
    with pytest.raises(Problem, match="refused the SSH login"):
        poll(fake_ctx(CFG))


def test_lost_connection_is_replaced_once(wire):
    ctx = fake_ctx(CFG)
    poll(ctx)
    wire.fail_next = 1
    poll(ctx, NOW + 30)
    assert wire.connects == 2


def test_test_names_the_mac_and_closes(wire):
    ctx = fake_ctx(CFG)
    said = mac.Mac().test(ctx)
    assert "Mac16,10" in said and "27.0.1" in said
    assert "ssh" not in ctx.state
