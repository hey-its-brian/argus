import shutil
from pathlib import Path

import pytest

from argus.modules import unraid
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "unraid"


def sample(name: str) -> str:
    return (S / name).read_text()


def host(tmp_path, stat="stat1.txt", rapl: int | None = 1_000_000) -> dict:
    """Lay the samples out the way the three mapped folders look inside the container."""
    proc, sys_, em = tmp_path / "proc", tmp_path / "sys", tmp_path / "emhttp"
    (proc / "1" / "net").mkdir(parents=True, exist_ok=True)
    shutil.copy(S / stat, proc / "stat")
    shutil.copy(S / "meminfo.txt", proc / "meminfo")
    shutil.copy(S / "net_dev.txt", proc / "1" / "net" / "dev")
    (proc / "loadavg").write_text("1.25 0.90 0.70 2/900 12345\n")
    (proc / "uptime").write_text("3542400.55 28000000.10\n")
    for name, real in (("lo", False), ("eth0", True), ("eth1", True), ("bond0", False), ("br0", False), ("docker0", False), ("vethabc", False)):
        (sys_ / "class" / "net" / name).mkdir(parents=True, exist_ok=True)
        if real:
            (sys_ / "class" / "net" / name / "device").mkdir(exist_ok=True)
    for i, (chip, temps) in enumerate((("acpitz", [27800]), ("coretemp", [44000, 47000, 45000]), ("nvme", [41850]))):
        d = sys_ / "class" / "hwmon" / f"hwmon{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "name").write_text(chip + "\n")
        for n, t in enumerate(temps, 1):
            (d / f"temp{n}_input").write_text(f"{t}\n")
    if rapl is not None:
        d = sys_ / "class" / "powercap" / "intel-rapl:0"
        d.mkdir(parents=True, exist_ok=True)
        (d / "energy_uj").write_text(f"{rapl}\n")
    em.mkdir(exist_ok=True)
    shutil.copy(S / "var.ini", em / "var.ini")
    shutil.copy(S / "disks.ini", em / "disks.ini")
    return {"proc": str(proc), "sys": str(sys_), "emhttp": str(em)}


def poll(ctx, now):
    return unraid.Unraid().collect_at(ctx, now, gpu_csv=None)[0]


def checks(node):
    return {c.key: c for c in node.checks}


def test_cpu_percent_from_two_stat_readings():
    a, b = unraid.cpu_busy_total(sample("stat1.txt")), unraid.cpu_busy_total(sample("stat2.txt"))
    assert a == (1700, 10000) and b == (2150, 11000)
    assert unraid.cpu_pct(a, b) == 45.0
    assert unraid.cpu_pct(None, a) is None
    assert unraid.cpu_pct(b, a) is None  # the counters went backwards: a reboot


def test_mem_uses_memavailable():
    m = unraid.meminfo(sample("meminfo.txt"))
    assert m["MemTotal"] == 32768000 and m["MemAvailable"] == 19660800
    assert unraid.mem_pct(m) == 40.0  # not the 96.9% that MemFree alone would give


def test_net_sums_physical_interfaces_only(tmp_path):
    counters = unraid.net_counters(sample("net_dev.txt"))
    assert counters["eth0"] == (900000000, 300000000) and counters["bond0"][0] == 1000000000
    ctx = fake_ctx(host(tmp_path))
    first = poll(ctx, 1000.0)
    assert "net_rx_bps" not in first.metrics  # a rate needs two readings
    dev = Path(ctx.cfg["proc"]) / "1" / "net" / "dev"
    dev.write_text(dev.read_text().replace("eth0: 900000000", "eth0: 900300000").replace("bond0: 1000000000", "bond0: 1999999999"))
    second = poll(ctx, 1030.0)
    assert second.metrics["net_rx_bps"] == 80000.0  # 300000 bytes in 30 s on eth0, times 8; bond0 is not counted again
    assert second.metrics["net_tx_bps"] == 0.0


def test_ini_parses_quoted_sections():
    d = unraid.ini(sample("disks.ini"))
    assert list(d)[:2] == ["parity", "disk1"] and d["disk1"]["device"] == "sdc" and d["disk2"]["temp"] == "*"
    v = unraid.ini(sample("var.ini"))
    assert v[""]["mdState"] == "STARTED" and v[""]["NAME"] == "Tower"
    assert unraid.ini('[plain]\nkey=bare value\nother="with = sign"\n') == {"plain": {"key": "bare value", "other": "with = sign"}}


def test_disabled_disk_is_crit(tmp_path):
    cfg = host(tmp_path)
    p = Path(cfg["emhttp"]) / "disks.ini"
    p.write_text(p.read_text().replace('device="sdc"\nid="WDC_WD80EFAX_SERIAL1"\nsize="7814026532"\nstatus="DISK_OK"', 'device="sdc"\nid="WDC_WD80EFAX_SERIAL1"\nsize="7814026532"\nstatus="DISK_DSBL"'))
    c = checks(poll(fake_ctx(cfg), 1000.0))
    assert c["disk:disk1"].status == "crit" and "disabled" in c["disk:disk1"].message
    assert c["disk:parity"].status == "ok"


def test_disk_with_errors_is_warn(tmp_path):
    cfg = host(tmp_path)
    p = Path(cfg["emhttp"]) / "disks.ini"
    p.write_text(p.read_text().replace('temp="34"\nnumErrors="0"', 'temp="34"\nnumErrors="12"'))
    c = checks(poll(fake_ctx(cfg), 1000.0))
    assert c["disk:disk1"].status == "warn" and "12" in c["disk:disk1"].message


def test_empty_slot_is_ignored(tmp_path):
    node = poll(fake_ctx(host(tmp_path)), 1000.0)
    assert not any(k.endswith(":disk3") for k in checks(node))
    table = next(s for s in node.sections if s.title == "DISKS")
    assert [r[0] for r in table.rows] == ["parity", "disk1", "disk2", "cache"]  # no empty slot, no flash drive
    assert node.headline == "Array started, 4 disks"


def test_spun_down_disk_has_no_temperature_and_no_check(tmp_path):
    node = poll(fake_ctx(host(tmp_path)), 1000.0)
    c = checks(node)
    assert "disktemp:disk2" not in c and c["disktemp:disk1"].status == "ok" and c["disktemp:disk1"].hold == 300
    table = next(s for s in node.sections if s.title == "DISKS")
    assert next(r for r in table.rows if r[0] == "disk2")[2] == "asleep"


def test_hot_disk_is_warn_then_crit():
    d = unraid.disks(unraid.ini(sample("disks.ini").replace('temp="34"', 'temp="52"').replace('temp="41"', 'temp="61"')))
    c = {x.key: x for x in unraid.disk_checks(d)}
    assert c["disktemp:disk1"].status == "warn" and c["disktemp:cache"].status == "crit"


def test_stopped_array_is_crit(tmp_path):
    cfg = host(tmp_path)
    p = Path(cfg["emhttp"]) / "var.ini"
    p.write_text(p.read_text().replace('mdState="STARTED"', 'mdState="STOPPED"'))
    node = poll(fake_ctx(cfg), 1000.0)
    assert checks(node)["array"].status == "crit" and node.headline.startswith("Array stopped")


def test_parity_check_progress_is_a_notice(tmp_path):
    cfg = host(tmp_path)
    p = Path(cfg["emhttp"]) / "var.ini"
    p.write_text(p.read_text().replace('mdResyncPos="0"', 'mdResyncPos="1953506633"').replace('mdResync="0"', 'mdResync="7814026532"'))
    c = checks(poll(fake_ctx(cfg), 1000.0))
    assert c["paritycheck"].status == "notice" and "25.0%" in c["paritycheck"].message
    assert c["parity"].status == "ok"
    p.write_text(p.read_text().replace('sbSyncErrs="0"', 'sbSyncErrs="3"'))
    assert checks(poll(fake_ctx(cfg), 1000.0))["parity"].status == "warn"


def test_standard_metrics_from_the_folders(tmp_path):
    cfg = host(tmp_path)
    ctx = fake_ctx(cfg)
    first = poll(ctx, 1000.0)
    assert "cpu_pct" not in first.metrics and "power_w" not in first.metrics
    assert first.metrics["mem_pct"] == 40.0 and first.metrics["temp_c"] == 47.0 and first.metrics["uptime_s"] == 3542400
    assert first.metrics["load1"] == 1.25
    assert first.metrics["disk_pct"] == 41.5  # used over size across the two data disks
    shutil.copy(S / "stat2.txt", Path(cfg["proc"]) / "stat")
    (Path(cfg["sys"]) / "class" / "powercap" / "intel-rapl:0" / "energy_uj").write_text("901000000\n")
    second = poll(ctx, 1030.0)
    assert second.metrics["cpu_pct"] == 45.0
    assert second.metrics["power_w"] == 30.0 and second.power_source == "cpu"  # 900 joules in 30 seconds


def test_gpu_numbers_join_in(tmp_path):
    assert unraid.gpu(sample("nvidia.csv")) == {"gpu_pct": 37.0, "gpu_temp_c": 58.0, "gpu_w": 41.25, "fan_pct": 45.0, "mem_used": 1620.0, "mem_total": 4096.0}
    assert unraid.gpu("[N/A], 51, [N/A], [N/A], 100, 4096\n") == {"gpu_temp_c": 51.0, "mem_used": 100.0, "mem_total": 4096.0}
    assert unraid.gpu("") == {} and unraid.gpu("NVIDIA-SMI has failed because it couldn't communicate\n") == {}
    cfg = host(tmp_path)
    ctx = fake_ctx(cfg)
    unraid.Unraid().collect_at(ctx, 1000.0, gpu_csv=sample("nvidia.csv"))
    (Path(cfg["sys"]) / "class" / "powercap" / "intel-rapl:0" / "energy_uj").write_text("901000000\n")
    node = unraid.Unraid().collect_at(ctx, 1030.0, gpu_csv=sample("nvidia.csv"))[0]
    assert node.metrics["power_w"] == 71.2 and node.power_source == "cpu+gpu"
    assert node.metrics["gpu_pct"] == 37.0 and node.metrics["gpu_temp_c"] == 58.0
    assert any(s.title == "GPU" for s in node.sections)


def test_unreadable_rapl_gives_no_power(tmp_path):
    ctx = fake_ctx(host(tmp_path, rapl=None))
    poll(ctx, 1000.0)
    node = poll(ctx, 1030.0)
    assert "power_w" not in node.metrics and node.power_source == ""


def test_rapl_counter_wrap_gives_a_gap_not_a_spike(tmp_path):
    cfg = host(tmp_path, rapl=262_143_000_000)
    ctx = fake_ctx(cfg)
    poll(ctx, 1000.0)
    (Path(cfg["sys"]) / "class" / "powercap" / "intel-rapl:0" / "energy_uj").write_text("5000000\n")
    assert "power_w" not in poll(ctx, 1030.0).metrics


def test_missing_fields_do_not_crash(tmp_path):
    cfg = host(tmp_path, rapl=None)
    shutil.rmtree(Path(cfg["sys"]) / "class" / "hwmon")
    (Path(cfg["proc"]) / "1" / "net" / "dev").unlink()
    (Path(cfg["emhttp"]) / "disks.ini").write_text('["disk1"]\nname="disk1"\nstatus="DISK_OK"\ntype="Data"\n')
    (Path(cfg["emhttp"]) / "var.ini").write_text('mdState="STARTED"\n')
    node = poll(fake_ctx(cfg), 1000.0)
    assert node.metrics["mem_pct"] == 40.0
    assert "temp_c" not in node.metrics and "disk_pct" not in node.metrics and "net_rx_bps" not in node.metrics
    assert checks(node)["array"].status == "ok"


def test_unmapped_folder_is_a_problem(tmp_path):
    cfg = host(tmp_path)
    shutil.rmtree(cfg["emhttp"])
    with pytest.raises(Problem, match="emhttp.*not mapped"):
        unraid.Unraid().test(fake_ctx(cfg))
    with pytest.raises(Problem, match="not mapped"):
        poll(fake_ctx(cfg), 1000.0)


def test_test_says_what_it_found(tmp_path):
    assert unraid.Unraid().test(fake_ctx(host(tmp_path))) == "Reading Tower, Unraid 7.1.4. The array is started with 4 disks."
