import pytest

from argus.engine import App
from argus.modules.base import STANDARD

TYPES = ["unraid", "docker", "pfsense", "pihole", "omada", "frigate", "mac", "homeassistant"]


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def demo(app_dir):
    clock = Clock()
    app = App(app_dir, demo=True, clock=clock)
    app.clock_for_tests = clock
    yield app
    app.stop()


def test_demo_app_has_eight_enabled_systems(demo):
    assert [(s["id"], s["enabled"]) for s in demo.systems()] == [(t, 1) for t in TYPES]
    assert all(demo.state(t) == "waiting" for t in TYPES)


def test_demo_poll_gives_every_standard_metric_somewhere(demo):
    seen = set()
    for t in TYPES:
        demo.poll(t)
        for node in demo.nodes(t):
            seen |= set(node["metrics"])
    assert set(STANDARD) <= seen
    assert {n["name"] for n in demo.nodes("omada")} == {"OMADA", "SWITCH", "AP OFFICE"}
    assert demo.overview()["internet"]["latency_ms"] > 0


def test_demo_values_move(demo):
    demo.poll("unraid")
    before = demo.nodes("unraid")[0]["metrics"]["cpu_pct"]
    demo.clock_for_tests.now += 600
    demo.poll("unraid")
    assert demo.nodes("unraid")[0]["metrics"]["cpu_pct"] != before


def test_demo_backfill_gives_24_hours_of_history(demo):
    now = demo.clock()
    day = demo.history.series("unraid", "cpu_pct", now - 86400, now, now=now)
    assert len(day) >= 700 and now - day[0][0] > 86000 and now - day[-1][0] < 300
    assert len(demo.history.series("unraid", "cpu_pct", now - 7 * 86400, now, now=now)) >= 280  # rollups
    assert len(demo.history.series("omada:ap-office", "power_w", now - 3600, now, now=now)) >= 25


def test_demo_backfill_happens_once(demo, app_dir):
    rows = demo.db.one("SELECT COUNT(*) AS n FROM samples")["n"]
    demo.stop()
    again = App(app_dir, demo=True, clock=demo.clock)
    assert again.db.one("SELECT COUNT(*) AS n FROM samples")["n"] == rows
    again.stop()


def test_demo_shows_at_least_one_open_problem_after_hold(demo):
    demo.poll("frigate")
    assert demo.tracker.open() == []
    demo.clock_for_tests.now += 121
    demo.poll("frigate")
    (problem,) = demo.tracker.open()
    assert problem["status"] == "crit" and "no video" in problem["message"]
    assert demo.overview()["status"] == "crit"


def test_demo_rates_are_never_negative(demo):
    for module in demo.modules.values():
        for minute in range(0, 24 * 60, 7):
            for node in module.at(1_800_000_000 + minute * 60):
                bad = {k: v for k, v in node.metrics.items() if k.endswith(("_bps", "_pct", "_w")) and v < 0}
                assert not bad, f"{node.name} at minute {minute}: {bad}"
