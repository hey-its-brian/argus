import json
import threading
import time

import pytest

from argus.engine import App
from argus.modules.base import Check, Field, Node, Problem, Section

from .helpers import FakeModule


class Other(FakeModule):
    type = "other"
    name = "OTHER"


class WithLogin(FakeModule):
    type = "login"
    name = "LOGIN"
    fields = [Field("url", "Address", required=True), Field("password", "Password", "password")]


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def make(app_dir, clock):
    made = []

    def build(*modules):
        mods = {m.type: m for m in (modules or (FakeModule(),))}
        app = App(app_dir, clock=clock, modules=mods)
        made.append(app)
        return app

    yield build
    for app in made:
        app.stop()


def on(app, sid="fake"):
    app.save(sid, enabled=True)
    return app.modules[app.system(sid)["type"]]


def test_first_start_seeds_one_disabled_system_per_type(make):
    app = make(FakeModule(), Other())
    assert [(s["id"], s["type"], s["name"], s["enabled"]) for s in app.systems()] == [("fake", "fake", "FAKE", 0), ("other", "other", "OTHER", 0)]
    assert app.state("fake") == "off"


def test_second_start_does_not_seed_again(make, app_dir, clock):
    app = make()
    app.remove("fake")
    app.stop()
    assert App(app_dir, clock=clock, modules={"fake": FakeModule()}).systems() == []


def test_add_gives_second_instance_its_own_id(make):
    app = make()
    assert app.add("fake") == "fake-2"
    assert app.add("fake", "SPARE") == "fake-3"
    assert [s["name"] for s in app.systems()] == ["FAKE", "FAKE 2", "SPARE"]
    with pytest.raises(KeyError):
        app.add("nope")


def test_poll_stores_node_and_history(make, clock):
    app = make()
    m = on(app)
    m.result = [Node(headline="fine", metrics={"cpu_pct": 12.0, "dns_queries": 9}, sections=[Section("INFO", "kv", rows=[["a", "b"]])])]
    app.poll("fake")
    (node,) = app.nodes("fake")
    assert (node["id"], node["name"], node["state"], node["headline"], node["ts"]) == ("fake", "FAKE", "ok", "fine", clock.now)
    assert node["metrics"] == {"cpu_pct": 12.0, "dns_queries": 9}
    assert node["sections"] == [{"title": "INFO", "kind": "kv", "columns": [], "rows": [["a", "b"]]}]
    assert [c["key"] for c in node["checks"]] == ["cpu"]
    assert app.history.series("fake", "cpu_pct", clock.now - 1, clock.now + 1) == [[clock.now, 12.0, 12.0, 12.0]]
    assert app.state("fake") == "ok"


def test_state_before_first_poll_and_without_settings(make):
    app = make(WithLogin())
    app.save("login", enabled=True)
    assert app.state("login") == "setup"
    app.save("login", config={"url": "http://x"})
    assert app.state("login") == "waiting"


def test_secret_fields_are_sealed_at_rest(make):
    app = make(WithLogin())
    app.save("login", config={"url": "http://x", "password": "hunter22"})
    raw = app.db.one("SELECT config FROM systems WHERE id = 'login'")["config"]
    assert "hunter22" not in raw and "http://x" in raw
    assert app.config("login") == {"url": "http://x", "password": "hunter22"}
    app.save("login", config={"url": "http://y", "password": ""})
    assert app.config("login") == {"url": "http://y", "password": "hunter22"}
    app.log.warning("tried hunter22")
    assert "hunter22" not in app.db.one("SELECT message FROM logs ORDER BY id DESC")["message"]


def test_sub_device_gets_its_own_node(make):
    app = make()
    m = on(app)
    m.result = [Node(metrics={}), Node(key="aa", name="AP OFFICE", icon="ap", metrics={"cpu_pct": 9.0})]
    app.poll("fake")
    assert [(n["id"], n["name"], n["icon"]) for n in app.nodes("fake")] == [("fake", "FAKE", "server"), ("fake:aa", "AP OFFICE", "ap")]


def test_module_check_opens_a_problem_and_sets_state(make):
    app = make()
    m = on(app)
    m.result = [Node(checks=[Check("array", "crit", "The array is not started")])]
    app.poll("fake")
    assert app.state("fake") == "crit"
    assert [(p["node"], p["message"]) for p in app.tracker.open()] == [("fake", "The array is not started")]


def test_thresholds_are_applied_per_system(make):
    app = make()
    m = on(app)
    app.save("fake", thresholds={"disk_warn": 50})
    m.result = [Node(metrics={"disk_pct": 60.0})]
    app.poll("fake")
    assert app.state("fake") == "warn"


def test_problem_text_is_kept_as_written(make, clock):
    app = make()
    m = on(app)
    m.error = Problem("Pi-hole refused the password")
    app.poll("fake")
    assert app.state("fake") == "waiting"
    clock.now += 30
    app.poll("fake")
    assert app.state("fake") == "down"
    assert app.tracker.open()[0]["message"] == "Pi-hole refused the password"
    assert m.closed == 2


def test_unexpected_answer_marks_down_and_names_the_error(make, clock):
    app = make()
    m = on(app)
    app.poll("fake")
    m.error = KeyError("cpuUtil")
    app.poll("fake")
    clock.now += 30
    app.poll("fake")
    assert app.state("fake") == "down"
    message = app.tracker.open()[0]["message"]
    assert "cpuUtil" in message and "not understood" in message and "FAKE" in message
    warnings = [r["message"] for r in app.db.all("SELECT message FROM logs WHERE level = 40")]
    assert sum("cpuUtil" in w for w in warnings) == 1  # said once, not on every poll


def test_recovery_after_down(make, clock):
    app = make()
    m = on(app)
    m.error = Problem("no answer")
    app.poll("fake")
    app.poll("fake")
    m.error = None
    app.poll("fake")
    assert app.state("fake") == "ok" and app.tracker.open() == []


def test_one_broken_system_does_not_stop_another(make):
    good, bad = FakeModule(), Other()
    app = make(good, bad)
    on(app, "fake"), on(app, "other")
    bad.error = RuntimeError("boom")
    app.poll("other")
    app.poll("fake")
    app.poll("other")
    assert app.state("fake") == "ok" and app.state("other") == "down"


def test_tick_polls_what_is_due(make, clock):
    app = make()
    m = on(app)
    app.tick()
    wait_for(lambda: m.calls == 1 and not app.busy("fake"))
    app.tick()
    assert m.calls == 1  # not due yet
    clock.now += 30
    app.tick()
    wait_for(lambda: m.calls == 2)


def test_tick_skips_systems_that_are_off_or_not_set_up(make):
    plain, login = FakeModule(), WithLogin()
    app = make(plain, login)
    app.save("login", enabled=True)
    app.tick()
    time.sleep(0.05)
    assert plain.calls == 0 and login.calls == 0


def test_hung_poll_is_not_started_twice(make, clock):
    app = make()
    m = on(app)
    gate = threading.Event()
    real = m.collect

    def blocked(ctx):
        gate.wait(10)
        return real(ctx)

    m.collect = blocked
    try:
        app.tick()
        clock.now += 30
        app.tick()
        assert app.busy("fake")
        clock.now += 21
        app.tick()
        assert app.state("fake") == "waiting"  # one miss so far
        clock.now += 21
        app.tick()
        assert app.state("fake") == "down"
        assert "did not answer" in app.tracker.open()[0]["message"]
    finally:
        gate.set()
    wait_for(lambda: not app.busy("fake"))
    assert m.calls == 1
    assert app.state("fake") == "ok"


def test_down_system_is_polled_less_often(make, clock):
    app = make()
    m = on(app)
    m.error = Problem("no answer")
    for _ in range(2):
        app.tick()
        wait_for(lambda: not app.busy("fake"))
        clock.now += 30
    assert m.calls == 2 and app.state("fake") == "down"
    app.tick()
    wait_for(lambda: not app.busy("fake"))
    assert m.calls == 2
    clock.now += 120
    app.tick()
    wait_for(lambda: m.calls == 3)


def test_power_sensor_replaces_component_power(make, clock):
    app = make()
    m = on(app)
    app.save("fake", power_entity="sensor.plug_power")
    app.power_sensors["sensor.plug_power"] = (96.0, clock.now - 60)
    m.result = [Node(metrics={"power_w": 41.0}, power_source="cpu")]
    app.poll("fake")
    (node,) = app.nodes("fake")
    assert node["metrics"]["power_w"] == 96.0 and node["power_source"] == "wall"


def test_stale_power_sensor_is_ignored(make, clock):
    app = make()
    m = on(app)
    app.save("fake", power_entity="sensor.plug_power")
    app.power_sensors["sensor.plug_power"] = (96.0, clock.now - 301)
    m.result = [Node(metrics={"power_w": 41.0}, power_source="cpu")]
    app.poll("fake")
    (node,) = app.nodes("fake")
    assert node["metrics"]["power_w"] == 41.0 and node["power_source"] == "cpu"


def test_remove_clears_history_and_problems(make):
    app = make()
    m = on(app)
    m.result = [Node(metrics={"cpu_pct": 1.0}, checks=[Check("x", "crit", "bad")])]
    app.poll("fake")
    app.remove("fake")
    assert app.systems() == [] and app.tracker.open() == []
    for table in ("nodes", "samples", "problems"):
        assert app.db.all(f"SELECT * FROM {table}") == []
    with pytest.raises(KeyError):
        app.system("fake")


def test_vanished_subdevice_goes_down_then_disappears(make, clock):
    app = make()
    m = on(app)
    m.result = [Node(), Node(key="aa", name="AP OFFICE")]
    app.poll("fake")
    m.result = [Node()]
    app.poll("fake")
    clock.now += 30
    app.poll("fake")
    states = {n["id"]: n["state"] for n in app.nodes("fake")}
    assert states == {"fake": "ok", "fake:aa": "down"}
    assert app.tracker.open()[0]["node"] == "fake:aa"
    clock.now += 86401
    app.poll("fake")
    assert [n["id"] for n in app.nodes("fake")] == ["fake"] and app.tracker.open() == []


def test_turning_a_system_off_closes_its_connections(make):
    app = make()
    m = on(app)
    app.poll("fake")
    app.save("fake", enabled=False)
    assert m.closed == 1 and app.state("fake") == "off"


def test_test_uses_unsaved_settings_and_keeps_saved_password(make):
    seen = {}

    class M(WithLogin):
        def test(self, ctx):
            seen.update(ctx.cfg)
            return "Connected"

    app = make(M())
    app.save("login", config={"url": "http://x", "password": "hunter22"})
    assert app.test("login", {"url": "http://new", "password": ""}) == "Connected"
    assert seen == {"url": "http://new", "password": "hunter22"}
    with pytest.raises(Problem, match="Address"):
        app.test("login", {"url": "", "password": ""})


def test_snapshot_survives_a_restart(make, app_dir, clock):
    app = make()
    on(app)
    app.poll("fake")
    app.stop()
    again = App(app_dir, clock=clock, modules={"fake": FakeModule()})
    assert again.state("fake") == "ok" and json.dumps(again.nodes("fake"))
    again.stop()


def wait_for(done, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if done():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting")
