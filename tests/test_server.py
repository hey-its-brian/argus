import json

import pytest
from fastapi.testclient import TestClient

from argus.engine import App
from argus.modules.base import Check, Field, Node, Problem, Section
from argus.server import create

from .helpers import FakeModule

H = {"X-Argus": "1"}
PASSWORD = "correct horse"


class Login(FakeModule):
    type = "login"
    name = "LOGIN"
    connect = "Turn on the **API**."
    fields = [
        Field("url", "Address", required=True),
        Field("password", "Password", "password"),
        Field("port", "Port", "number", 22),
        Field("verify", "Check certificate", "bool", False),
        Field("names", "Names", "lines", []),
    ]

    def test(self, ctx):
        if ctx.cfg["url"] == "http://bad":
            raise Problem("LOGIN refused the connection.")
        return f"Connected to {ctx.cfg['url']}"


class Firewall(FakeModule):
    type = "firewall"
    name = "FIREWALL"


@pytest.fixture
def core(app_dir):
    app = App(app_dir, modules={m.type: m for m in (FakeModule(), Login(), Firewall())})
    yield app
    app.stop()


@pytest.fixture
def anon(core):
    return TestClient(create(core))


@pytest.fixture
def web(anon):
    assert anon.post("/api/setup", json={"password": PASSWORD}, headers=H).status_code == 200
    return anon


def test_everything_but_health_and_session_needs_sign_in(anon):
    assert anon.get("/api/health").json() == {"status": "ok"}
    assert anon.get("/api/session").json()["setup"] is True
    for path in ("/api/overview", "/api/types", "/api/systems/fake", "/api/nodes/fake/history?metric=cpu_pct&range=1h",
                 "/api/log", "/api/settings", "/api/power-sensors"):
        assert anon.get(path).status_code == 401, path
    assert anon.post("/api/systems", json={"type": "fake"}, headers=H).status_code == 401
    assert anon.put("/api/systems/fake", json={"enabled": True}, headers=H).status_code == 401
    assert anon.delete("/api/systems/fake", headers=H).status_code == 401


def test_posts_without_header_are_refused(web):
    assert web.post("/api/systems", json={"type": "fake"}).status_code == 403
    assert web.put("/api/systems/fake", json={"enabled": True}).status_code == 403


def test_five_wrong_passwords_lock_out(web):
    web.post("/api/logout", headers=H)
    for _ in range(5):
        assert web.post("/api/login", json={"password": "wrong"}, headers=H).status_code == 401
    assert web.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 429


def test_sign_in_again_after_sign_out(web):
    web.post("/api/logout", headers=H)
    assert web.get("/api/overview").status_code == 401
    assert web.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    assert web.get("/api/overview").status_code == 200


def test_overview_shape(web, core):
    core.save("fake", enabled=True)
    core.modules["fake"].result = [
        Node(headline="fine", metrics={"cpu_pct": 12.0, "power_w": 40.0}, power_source="cpu", checks=[Check("fan", "crit", "The fan stopped")]),
        Node(key="aa", name="AP OFFICE", icon="ap", metrics={"power_w": 7.0}, power_source="poe"),
    ]
    core.poll("fake")
    o = web.get("/api/overview").json()
    assert set(o) == {"now", "version", "status", "demo", "accent", "problems", "systems", "internet", "power", "recent"}
    assert o["status"] == "crit" and o["internet"] is None and o["demo"] is False
    assert o["accent"] == 0  # the menu bar app takes its colors from here
    assert [(s["id"], s["state"]) for s in o["systems"]] == [("fake", "crit"), ("firewall", "off"), ("login", "off")]
    fake = o["systems"][0]
    assert set(fake) == {"id", "type", "name", "icon", "hotkey", "enabled", "state", "nodes"}
    assert [n["id"] for n in fake["nodes"]] == ["fake", "fake:aa"]
    node = fake["nodes"][0]
    assert set(node) == {"id", "name", "icon", "state", "headline", "ts", "stale", "metrics", "power_source", "spark"}
    assert node["stale"] is False and len(node["spark"]["cpu_pct"]) == 30 and node["spark"]["cpu_pct"][-1] == 12.0
    assert o["problems"] == [{"id": 1, "system": "fake", "node": "fake", "name": "FAKE", "key": "fan", "status": "crit",
                              "message": "The fan stopped", "opened": o["problems"][0]["opened"]}]
    assert o["power"] == {"watts": 47.0, "parts": [{"name": "FAKE", "watts": 40.0, "source": "cpu"}, {"name": "AP OFFICE", "watts": 7.0, "source": "poe"}]}
    assert o["recent"][0]["message"] == "FAKE: The fan stopped" and o["recent"][0]["level"] == "warning"


def test_overview_internet_comes_from_the_gateway_node(web, core):
    core.save("firewall", enabled=True)
    core.modules["firewall"].result = [Node(metrics={"gw_latency_ms": 11.0, "gw_loss_pct": 0.0, "net_rx_bps": 8e6, "net_tx_bps": 1e6})]
    core.poll("firewall")
    assert web.get("/api/overview").json()["internet"] == {"latency_ms": 11.0, "loss_pct": 0.0, "rx_bps": 8e6, "tx_bps": 1e6}


def test_overview_marks_old_numbers_stale(web, core):
    core.save("fake", enabled=True)
    core.poll("fake")
    core.db.run("UPDATE nodes SET ts = ts - 91")
    assert web.get("/api/overview").json()["systems"][0]["nodes"][0]["stale"] is True


def test_system_detail_never_returns_secrets(web, core):
    r = web.put("/api/systems/login", json={"config": {"url": "http://x", "password": "hunter22"}, "enabled": True}, headers=H)
    assert r.status_code == 200
    core.log.warning("a module mentioned hunter22 in an error", "login")
    detail = web.get("/api/systems/login")
    for text in (detail.text, web.get("/api/overview").text, web.get("/api/log?level=debug").text, r.text):
        assert "hunter22" not in text
    d = detail.json()
    assert d["config"]["password"] == "" and d["config"]["password__set"] is True and d["config"]["url"] == "http://x"
    assert core.config("login")["password"] == "hunter22"


def test_system_detail_shape(web, core):
    core.save("fake", enabled=True)
    core.modules["fake"].result = [Node(metrics={"dns_queries": 5, "uptime_s": 60, "cpu_pct": 3.0}, sections=[Section("X", "kv", rows=[["a", "b"]])])]
    core.poll("fake")
    d = web.get("/api/systems/fake").json()
    assert set(d) == {"id", "type", "name", "icon", "about", "enabled", "interval", "state", "fields", "config", "thresholds",
                      "power_entity", "connect", "missing", "nodes"}
    assert d["thresholds"]["disk_warn"] == 85 and d["interval"] == 30
    assert d["nodes"][0]["graphs"] == ["cpu_pct", "dns_queries"]
    assert d["nodes"][0]["sections"][0]["rows"] == [["a", "b"]]
    assert web.get("/api/systems/login").json()["connect"] == "Turn on the **API**."
    assert web.get("/api/systems/nope").status_code == 404


def test_empty_password_keeps_saved_one(web, core):
    web.put("/api/systems/login", json={"config": {"url": "http://x", "password": "hunter22"}}, headers=H)
    web.put("/api/systems/login", json={"config": {"url": "http://y", "password": ""}}, headers=H)
    assert core.config("login")["url"] == "http://y" and core.config("login")["password"] == "hunter22"


def test_form_values_are_stored_in_their_own_type(web, core):
    web.put("/api/systems/login", json={"config": {"url": " http://x ", "port": "2222", "verify": True, "names": "a\n\n b \n"}}, headers=H)
    cfg = core.config("login")
    assert (cfg["url"], cfg["port"], cfg["verify"], cfg["names"]) == ("http://x", 2222, True, ["a", "b"])
    assert web.put("/api/systems/login", json={"config": {"port": "abc"}}, headers=H).status_code == 400


def test_save_name_interval_thresholds_and_power_sensor(web, core):
    body = {"name": "NAS", "interval": 60, "thresholds": {"disk_warn": 70, "bogus": 1}, "power_entity": "sensor.plug", "enabled": True}
    assert web.put("/api/systems/fake", json=body, headers=H).status_code == 200
    d = web.get("/api/systems/fake").json()
    assert (d["name"], d["interval"], d["thresholds"]["disk_warn"], d["power_entity"], d["enabled"]) == ("NAS", 60, 70, "sensor.plug", True)
    assert "bogus" not in d["thresholds"]


def test_test_endpoint_returns_problem_text(web):
    r = web.post("/api/systems/login/test", json={"config": {"url": "http://bad"}}, headers=H)
    assert r.status_code == 400 and r.json() == {"detail": "LOGIN refused the connection."}
    r = web.post("/api/systems/login/test", json={"config": {"url": "http://good"}}, headers=H)
    assert r.json() == {"message": "Connected to http://good"}
    r = web.post("/api/systems/login/test", json={"config": {"url": ""}}, headers=H)
    assert r.status_code == 400 and "Address" in r.json()["detail"]


def test_history_ranges(web, core):
    core.save("fake", enabled=True)
    core.poll("fake")
    r = web.get("/api/nodes/fake/history?metric=cpu_pct&range=1h")
    assert r.status_code == 200 and r.json()["points"][0][1:] == [5.0, 5.0, 5.0]
    assert web.get("/api/nodes/fake/history?metric=cpu_pct&range=30d").json() == {"points": []}


def test_history_rejects_unknown_range(web):
    assert web.get("/api/nodes/fake/history?metric=cpu_pct&range=1y").status_code == 400


def test_add_and_delete_system(web, core):
    assert [t["type"] for t in web.get("/api/types").json()] == ["fake", "firewall", "login"]
    r = web.post("/api/systems", json={"type": "fake"}, headers=H)
    assert r.json() == {"id": "fake-2"}
    assert web.post("/api/systems", json={"type": "nope"}, headers=H).status_code == 404
    assert web.delete("/api/systems/fake-2", headers=H).json() == {"ok": True}
    assert web.get("/api/systems/fake-2").status_code == 404


def test_settings_roundtrip_and_validation(web, core):
    s = web.get("/api/settings").json()
    assert s["alerts"] == {"kind": "off", "url": "", "min_level": "warn"} and s["quiet"] == [] and s["raw_hours"] == 24
    assert s["ssh_key"].startswith("ssh-ed25519 ") and s["ssh_key"].endswith(" argus")
    body = {"alerts": {"kind": "ntfy", "url": "https://ntfy.sh/topic", "min_level": "crit"}, "alert_token": "tk_secret99",
            "quiet": [{"days": [6], "start": "02:30", "end": "04:30"}], "raw_hours": 48, "accent": 2}
    r = web.put("/api/settings", json=body, headers=H)
    assert r.status_code == 200 and "tk_secret99" not in r.text
    s = r.json()
    assert s["alerts"]["min_level"] == "crit" and s["alert_token"] is True and s["quiet"][0]["start"] == "02:30" and s["raw_hours"] == 48
    for bad in ({"alerts": {"kind": "ntfy", "url": "ftp://x", "min_level": "warn"}}, {"quiet": [{"days": [9], "start": "02:30", "end": "04:30"}]},
                {"quiet": [{"days": [1], "start": "2am", "end": "04:30"}]}, {"raw_hours": 0}, {"accent": 9}):
        assert web.put("/api/settings", json=bad, headers=H).status_code == 400, bad


def test_log_filters(web, core):
    core.log.info("one", "fake")
    core.log.warning("two", "login")
    core.log.debug("three", "fake")
    assert [r["message"] for r in web.get("/api/log?level=warning").json()] == ["two"]
    assert [r["message"] for r in web.get("/api/log?level=debug&system=fake").json()] == ["three", "one"]
    rows = web.get("/api/log").json()
    assert set(rows[0]) == {"id", "ts", "level", "system", "message"} and all(r["level"] != "debug" for r in rows)


def test_power_sensors_list(web, core):
    core.power_sensors["sensor.plug_power"] = (96.04, core.clock())
    assert web.get("/api/power-sensors").json() == [{"entity": "sensor.plug_power", "watts": 96.0}]


def test_pages_carry_the_security_headers(web):
    r = web.get("/api/health")
    assert "default-src 'self'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"


def test_overview_is_plain_json(web):
    json.loads(web.get("/api/overview").text)
