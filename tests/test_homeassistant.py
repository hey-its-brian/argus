import copy
import json
from pathlib import Path

import httpx
import pytest

from argus.modules import homeassistant as ha
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "homeassistant"
SAMPLE = {p.stem: json.loads(p.read_text()) for p in S.glob("*.json")}
CFG = {"url": "http://192.168.1.220:8123", "token": "long-lived-token", "verify": False}
NOW = 1797573600.0 + 14 * 86400  # fourteen days after the sample's boot time
VSCODE = "a0d7b954_vscode"


def state(entity_id, value, **attributes):
    return {"entity_id": entity_id, "state": value, "attributes": attributes}


def node(**changes):
    parts = {"config": SAMPLE["config"], "states": SAMPLE["states"], "host": SAMPLE["host"], "core": SAMPLE["core_stats"],
             "addons": SAMPLE["addons"]["addons"], "resolution": SAMPLE["resolution"], **changes}
    return ha.summary(parts["config"], parts["states"], parts["host"], parts["core"], parts["addons"], parts["resolution"], NOW)


def check(n, key):
    return next(c for c in n.checks if c.key == key)


def section(n, title):
    return next(s for s in n.sections if s.title == title)


# ---- Reading answers: pure -------------------------------------------------


def test_power_sensor_in_kw_is_converted():
    found = ha.power_sensors(SAMPLE["states"])
    assert found["sensor.solar_power"] == 1250.0
    assert found["sensor.rack_plug_power"] == 86.4
    assert ha.power_sensors([state("sensor.x", "450", device_class="power", unit_of_measurement="mW")]) == {"sensor.x": 0.45}


def test_unavailable_power_sensor_is_skipped():
    found = ha.power_sensors(SAMPLE["states"])
    assert set(found) == {"sensor.rack_plug_power", "sensor.solar_power"}  # not the unavailable plug, not the energy meter
    assert ha.power_sensors([state("sensor.x", "unknown", device_class="power", unit_of_measurement="W"), {"entity_id": "sensor.y"}, "junk"]) == {}


def test_system_monitor_old_and_new_entity_names():
    new = ha.system_monitor(SAMPLE["states"])
    assert new == {"cpu_pct": 7.0, "mem_pct": 43.5, "temp_c": 51.2, "boot": 1797573600.0}
    old = ha.system_monitor([state("sensor.processor_use", "12"), state("sensor.memory_use_percent", "61.5"),
                             state("sensor.processor_temperature", "48"), state("sensor.last_boot", "2026-12-18T06:00:00+00:00"),
                             state("sensor.disk_use_percent", "37.0")])
    assert old == {"cpu_pct": 12.0, "mem_pct": 61.5, "temp_c": 48.0, "boot": 1797573600.0, "disk_pct": 37.0}
    assert ha.system_monitor([state("sensor.system_monitor_processor_use", "unavailable")]) == {}


def test_summary_of_the_sample():
    n = node()
    assert n.metrics == {"cpu_pct": 7.0, "mem_pct": 43.5, "temp_c": 51.2, "disk_pct": 26.1, "uptime_s": 14 * 86400, "unavailable": 4, "updates": 2}
    assert n.headline == "2 updates, 4 unavailable"
    assert check(n, "core").status == "ok" and "2026.12.3" in check(n, "core").message
    assert check(n, "health").status == "ok"
    assert (check(n, "update").status, check(n, "update").message) == ("notice", "2 updates are waiting")
    assert section(n, "ADD-ONS").rows[0] == ["ESPHome", "started", "2026.12.0", "2026.12.2"]
    assert section(n, "ADD-ONS").rows[1] == ["Mosquitto broker", "started", "6.5.1", ""]
    assert section(n, "UPDATES").rows == [["ESPHome", "2026.12.0", "2026.12.2"], ["Home Assistant Core", "2026.12.3", "2027.1.0"]]
    assert section(n, "UNAVAILABLE").rows == [["light.garage_bench"], ["sensor.attic_temperature"], ["sensor.printer_plug_power"], ["switch.printer_plug"]]
    assert dict(section(n, "SYSTEM").rows) == {"Version": "2026.12.3", "Operating system": "Home Assistant OS 14.1", "Hostname": "homeassistant", "Entities": "16"}


def test_without_system_monitor_the_core_statistics_are_used():
    plain = [s for s in SAMPLE["states"] if "system_monitor" not in s["entity_id"]]
    n = node(states=plain)
    assert n.metrics["cpu_pct"] == 2.4 and n.metrics["mem_pct"] == 22.7
    assert "temp_c" not in n.metrics
    assert n.metrics["uptime_s"] == 14 * 86400  # from the host's boot time


def test_nothing_waiting_and_nothing_unavailable():
    fine = [s for s in SAMPLE["states"] if s["state"] != "unavailable" and not s["entity_id"].startswith("update.")]
    n = node(states=fine)
    assert n.headline == "All entities available"
    assert "update" not in [c.key for c in n.checks]
    assert [s.title for s in n.sections] == ["SYSTEM", "ADD-ONS"]


def test_long_unavailable_list_is_cut_at_twenty():
    many = [state(f"sensor.gone_{i:02d}", "unavailable") for i in range(34)]
    n = node(states=many)
    rows = section(n, "UNAVAILABLE").rows
    assert len(rows) == 21 and rows[-1] == ["and 14 more"]
    assert n.metrics["unavailable"] == 34


def test_core_not_running_is_warn():
    c = check(node(config={**SAMPLE["config"], "state": "NOT_RUNNING"}), "core")
    assert (c.status, c.hold) == ("warn", 300)
    assert check(node(config={**SAMPLE["config"], "recovery_mode": True}), "core").status == "warn"


def test_unhealthy_or_issues_are_warn():
    c = check(node(resolution={**SAMPLE["resolution"], "unhealthy": ["docker"]}), "health")
    assert c.status == "warn" and "docker" in c.message
    c = check(node(resolution={**SAMPLE["resolution"], "issues": [{"type": "free_space", "context": "system"}]}), "health")
    assert c.status == "warn" and "free_space" in c.message
    assert check(node(resolution={**SAMPLE["resolution"], "unsupported": ["os"]}), "health").status == "notice"
    assert "health" not in [c.key for c in node(resolution=None).checks]


def test_stopped_boot_addon_is_warn():
    addons = copy.deepcopy(SAMPLE["addons"]["addons"])
    assert "addon:" not in " ".join(c.key for c in node(addons=addons).checks)  # boot setting unknown: say nothing
    addons[3]["boot"] = "manual"
    assert "addon:" not in " ".join(c.key for c in node(addons=addons).checks)
    addons[3]["boot"] = "auto"
    c = check(node(addons=addons), f"addon:{VSCODE}")
    assert (c.status, c.hold) == ("warn", 300)
    assert "Studio Code Server" in c.message and "stopped" in c.message


def test_missing_fields_do_not_crash():
    n = ha.summary({}, [], None, None, None, None, NOW)
    assert n.metrics == {"unavailable": 0, "updates": 0}
    assert n.checks == [] and n.sections == []
    n = ha.summary({"state": "RUNNING"}, [{"entity_id": "update.x", "state": "on"}, {}, None], {}, {}, [{}], {}, NOW)
    assert n.metrics["updates"] == 1


# ---- Talking to Home Assistant ---------------------------------------------


class Hub:
    """A pretend Home Assistant: the two HTTP answers, and the Supervisor behind a pretend WebSocket."""

    def __init__(self, monkeypatch):
        self.a = copy.deepcopy(SAMPLE)
        self.calls, self.sockets, self.asked, self.lose_next, self.refuse, self.boot = [], 0, [], 0, None, {VSCODE: "manual"}
        hub = self

        class FakeSocket:
            def __init__(self, ctx):
                hub.sockets += 1

            def call(self, kind, **kw):
                assert kind == "supervisor/api" and kw["method"] == "get"
                hub.asked.append(kw["endpoint"])
                if hub.lose_next:
                    hub.lose_next -= 1
                    raise ha.Lost("The connection to Home Assistant was lost")
                if hub.refuse:
                    raise ha.Refused(hub.refuse, "Unauthorized")
                fixed = {"/host/info": hub.a["host"], "/core/stats": hub.a["core_stats"], "/addons": hub.a["addons"], "/resolution/info": hub.a["resolution"]}
                if kw["endpoint"] in fixed:
                    return fixed[kw["endpoint"]]
                slug = kw["endpoint"].split("/")[2]
                return {"slug": slug, "boot": hub.boot[slug], "state": "stopped"}

            def close(self):
                pass

        monkeypatch.setattr(ha, "Socket", FakeSocket)
        monkeypatch.setattr(ha, "client", lambda ctx, base, verify=True, **kw: httpx.Client(
            base_url=base, headers=kw.get("headers"), transport=httpx.MockTransport(self.handle)))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.headers.get("Authorization") != "Bearer long-lived-token":
            return httpx.Response(401, text="401: Unauthorized")
        if request.url.path == "/api/config":
            return httpx.Response(200, json=self.a["config"])
        if request.url.path == "/api/states":
            return httpx.Response(200, json=self.a["states"])
        return httpx.Response(404, text="404: Not Found")


@pytest.fixture
def hub(monkeypatch):
    return Hub(monkeypatch)


def poll(ctx, now=NOW):
    (n,) = ha.HomeAssistant().collect_at(ctx, now)
    return n


def test_reads_the_sample(hub):
    n = poll(fake_ctx(CFG))
    assert n.headline == "2 updates, 4 unavailable"
    assert n.metrics["disk_pct"] == 26.1
    assert hub.asked == ["/host/info", "/core/stats", "/addons", "/resolution/info", f"/addons/{VSCODE}/info"]


def test_power_sensors_are_handed_to_the_app(hub):
    ctx = fake_ctx(CFG)
    ctx.app.power_sensors["sensor.rack_plug_power"] = (12.0, NOW - 600)
    poll(ctx)
    assert ctx.app.power_sensors == {"sensor.rack_plug_power": (86.4, NOW), "sensor.solar_power": (1250.0, NOW)}


def test_socket_is_reused(hub):
    ctx = fake_ctx(CFG)
    poll(ctx)
    poll(ctx, NOW + 60)
    assert hub.sockets == 1
    assert hub.asked.count("/host/info") == 2


def test_lost_socket_is_replaced_once(hub):
    ctx = fake_ctx(CFG)
    poll(ctx)
    hub.lose_next = 1
    assert poll(ctx, NOW + 60).metrics["disk_pct"] == 26.1
    assert hub.sockets == 2
    hub.lose_next = 2
    with pytest.raises(Problem, match="lost"):
        poll(ctx, NOW + 120)
    assert "socket" not in ctx.state


def test_container_install_skips_supervisor_with_one_notice(hub):
    hub.a["config"]["components"].remove("hassio")
    ctx = fake_ctx(CFG)
    for step in range(3):
        n = poll(ctx, NOW + step * 60)
    assert hub.sockets == 0 and hub.asked == []
    assert n.metrics["cpu_pct"] == 7.0 and "disk_pct" not in n.metrics
    assert [s.title for s in n.sections] == ["SYSTEM", "UPDATES", "UNAVAILABLE"]
    notices = ctx.app.log.of("notice")
    assert len(notices) == 1 and "Supervisor" in notices[0]


def test_token_without_admin_rights_gives_one_notice_and_the_rest(hub):
    hub.refuse = "unauthorized"
    ctx = fake_ctx(CFG)
    poll(ctx)
    n = poll(ctx, NOW + 60)
    assert n.metrics["cpu_pct"] == 7.0
    assert len(hub.asked) == 1  # asked once, then left alone
    notices = ctx.app.log.of("notice")
    assert len(notices) == 1 and "administrator" in notices[0]


def test_stopped_boot_addon_is_asked_about_and_reported(hub):
    hub.boot[VSCODE] = "auto"
    c = check(poll(fake_ctx(CFG)), f"addon:{VSCODE}")
    assert c.status == "warn"


def test_refused_login_is_a_problem(hub):
    with pytest.raises(Problem, match="refused the access token"):
        poll(fake_ctx({**CFG, "token": "wrong"}))


def test_not_home_assistant_is_a_problem(hub):
    hub.a["config"] = ["hello"]
    with pytest.raises(Problem, match="does not look like Home Assistant"):
        poll(fake_ctx(CFG))


def test_only_reads(hub):
    ctx = fake_ctx(CFG)
    poll(ctx)
    ha.HomeAssistant().close(ctx)
    assert {m for m, _ in hub.calls} == {"GET"}
    assert "client" not in ctx.state and "socket" not in ctx.state


def test_test_names_the_version(hub):
    said = ha.HomeAssistant().test(fake_ctx(CFG))
    assert "2026.12.3" in said and "16 entities" in said and "4 add-ons" in said


# ---- The real WebSocket class, against a local server ----------------------


@pytest.fixture
def ws_server():
    """A tiny Home Assistant WebSocket: the sign-in exchange, then one answer for each command."""
    import threading

    from websockets.sync.server import serve

    def handler(ws):
        ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.12.3"}))
        if json.loads(ws.recv()).get("access_token") != "long-lived-token":
            ws.send(json.dumps({"type": "auth_invalid", "message": "Invalid access token or password"}))
            return
        ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.12.3"}))
        for raw in ws:
            m = json.loads(raw)
            ws.send(json.dumps({"id": 999, "type": "event", "event": {}}))  # something unrelated arrives first
            if m.get("endpoint") == "/host/info":
                ws.send(json.dumps({"id": m["id"], "type": "result", "success": True, "result": {"hostname": "homeassistant"}}))
            elif m.get("endpoint") == "/hang":
                ws.close()
            else:
                ws.send(json.dumps({"id": m["id"], "type": "result", "success": False, "error": {"code": "unauthorized", "message": "Unauthorized"}}))

    server = serve(handler, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.socket.getsockname()[1]}"
    server.shutdown()
    thread.join(timeout=5)


def test_real_socket_signs_in_and_reads(ws_server):
    s = ha.Socket(fake_ctx({**CFG, "url": ws_server}))
    try:
        assert s.call("supervisor/api", endpoint="/host/info", method="get") == {"hostname": "homeassistant"}
        assert s.call("supervisor/api", endpoint="/host/info", method="get") == {"hostname": "homeassistant"}
        with pytest.raises(ha.Refused) as refused:
            s.call("supervisor/api", endpoint="/addons", method="get")
        assert refused.value.code == "unauthorized"
        with pytest.raises(ha.Lost):
            s.call("supervisor/api", endpoint="/hang", method="get")
    finally:
        s.close()


def test_real_socket_with_a_wrong_token_is_a_problem_not_a_lost_connection(ws_server):
    with pytest.raises(Problem, match="refused the access token") as e:
        ha.Socket(fake_ctx({**CFG, "url": ws_server, "token": "wrong"}))
    assert not isinstance(e.value, ha.Lost)


def test_real_socket_to_nothing_is_lost():
    with pytest.raises(ha.Lost):
        ha.Socket(fake_ctx({**CFG, "url": "http://127.0.0.1:9"}))
