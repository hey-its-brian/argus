from datetime import datetime

from argus.modules.base import Check
from argus.rules import Tracker, in_quiet, standard_checks


def cpu(pct):
    return standard_checks({"cpu_pct": pct}, {})


def test_standard_checks_only_cover_metrics_present():
    assert [c.key for c in standard_checks({"cpu_pct": 5, "temp_c": 40}, {})] == ["cpu", "temp"]
    assert standard_checks({"dns_queries": 9}, {}) == []


def test_disk_over_95_is_crit_with_no_hold(db):
    (check,) = standard_checks({"disk_pct": 96.0}, {})
    assert (check.key, check.status, check.hold or 0) == ("disk", "crit", 0)
    state, opened, resolved = Tracker(db).update("unraid", [check], 0.0)
    assert state == "crit" and len(opened) == 1 and resolved == []


def test_disk_between_85_and_95_is_warn():
    assert standard_checks({"disk_pct": 90.0}, {})[0].status == "warn"
    assert standard_checks({"disk_pct": 85.0}, {})[0].status == "ok"


def test_thresholds_can_be_changed():
    assert standard_checks({"disk_pct": 90.0}, {"disk_warn": 92})[0].status == "ok"
    assert standard_checks({"cpu_pct": 60.0}, {"cpu_warn": 50, "cpu_hold": 60})[0].hold == 60


def test_cpu_needs_ten_minutes(db):
    t = Tracker(db)
    assert t.update("n", cpu(91), 0.0) == ("ok", [], [])
    assert t.update("n", cpu(91), 300.0) == ("ok", [], [])
    state, opened, resolved = t.update("n", cpu(91), 600.0)
    assert state == "warn" and [p["key"] for p in opened] == ["cpu"] and resolved == []
    assert t.update("n", cpu(91), 630.0) == ("warn", [], [])


def test_short_spike_never_opens(db):
    t = Tracker(db)
    t.update("n", cpu(99), 0.0)
    t.update("n", cpu(99), 300.0)
    t.update("n", cpu(10), 330.0)
    assert t.update("n", cpu(99), 620.0) == ("ok", [], [])
    assert t.open() == []


def test_open_problem_clears_only_after_hold(db):
    t = Tracker(db)
    for now in (0.0, 300.0, 600.0):
        t.update("n", cpu(91), now)
    assert t.update("n", cpu(10), 700.0) == ("warn", [], [])
    state, opened, resolved = t.update("n", cpu(10), 1300.0)
    assert state == "ok" and opened == [] and [p["key"] for p in resolved] == ["cpu"]
    assert t.open() == []


def test_relapse_before_clearing_restarts_the_clear_timer(db):
    t = Tracker(db)
    for now in (0.0, 300.0, 600.0):
        t.update("n", cpu(91), now)
    t.update("n", cpu(10), 900.0)
    t.update("n", cpu(91), 1100.0)
    assert t.update("n", cpu(10), 1300.0) == ("warn", [], [])


def test_flapping_check_alerts_once(db):
    t = Tracker(db)
    opened = resolved = 0
    for i in range(120):
        _, o, r = t.update("n", cpu(95 if i % 2 == 0 else 10), i * 30.0)
        opened, resolved = opened + len(o), resolved + len(r)
    assert opened <= 1 and resolved == 0


def test_check_that_disappears_counts_as_passing(db):
    t = Tracker(db)
    t.update("n", [Check("camera:door", "crit", "no video")], 0.0)
    state, _, resolved = t.update("n", [], 30.0)
    assert state == "ok" and len(resolved) == 1


def test_warn_that_becomes_crit_is_announced_again(db):
    t = Tracker(db)
    t.update("n", [Check("gw", "warn", "6% loss")], 0.0)
    state, opened, _ = t.update("n", [Check("gw", "crit", "WAN is down")], 30.0)
    assert state == "crit" and [p["message"] for p in opened] == ["WAN is down"]
    assert len(t.open()) == 1


def test_down_after_two_misses(db):
    t = Tracker(db)
    t.update("n", cpu(5), 0.0)
    assert t.missed("n", 30.0, "no answer") == ("ok", [], [])
    state, opened, _ = t.missed("n", 60.0, "no answer")
    assert state == "down" and [(p["key"], p["status"], p["message"]) for p in opened] == [("reachable", "crit", "no answer")]
    assert t.missed("n", 90.0, "no answer") == ("down", [], [])


def test_reachable_resolves_on_first_good_poll(db):
    t = Tracker(db)
    t.missed("n", 0.0, "x")
    t.missed("n", 30.0, "x")
    state, _, resolved = t.update("n", cpu(5), 60.0)
    assert state == "ok" and [p["key"] for p in resolved] == ["reachable"]


def test_a_good_poll_resets_the_miss_count(db):
    t = Tracker(db)
    t.missed("n", 0.0, "x")
    t.update("n", cpu(5), 30.0)
    assert t.missed("n", 60.0, "x")[0] == "ok"


def test_other_problems_stay_open_while_down(db):
    t = Tracker(db)
    t.update("n", [Check("disk:1", "crit", "disabled")], 0.0)
    t.missed("n", 30.0, "x")
    t.missed("n", 60.0, "x")
    assert {p["key"] for p in t.open()} == {"disk:1", "reachable"}


def test_restart_keeps_open_problems_and_timers(db):
    t = Tracker(db)
    t.update("n", cpu(91), 0.0)
    t.update("n", [Check("disk:1", "crit", "disabled")], 30.0)
    t = Tracker(db)
    assert [p["key"] for p in t.open()] == ["disk:1"]
    assert t.update("n", [Check("disk:1", "crit", "disabled")], 60.0) == ("crit", [], [])


def test_restart_keeps_a_pending_timer(db):
    Tracker(db).update("n", cpu(91), 0.0)
    state, opened, _ = Tracker(db).update("n", cpu(91), 600.0)
    assert state == "warn" and len(opened) == 1


def test_notice_never_opens(db):
    t = Tracker(db)
    assert t.update("n", [Check("update", "notice", "6.7 is available")], 0.0) == ("ok", [], [])
    assert t.open() == []


def test_nodes_are_tracked_apart(db):
    t = Tracker(db)
    t.update("omada:aa", [Check("connected", "crit", "gone")], 0.0)
    assert t.update("omada:bb", [Check("connected", "ok", "fine")], 0.0)[0] == "ok"


def test_forget_drops_a_system_and_its_devices(db):
    t = Tracker(db)
    t.update("omada", [Check("a", "crit", "x")], 0.0)
    t.update("omada:aa", [Check("a", "crit", "x")], 0.0)
    t.update("omada-2", [Check("a", "crit", "x")], 0.0)
    t.forget("omada")
    assert [p["node"] for p in t.open()] == ["omada-2"]


SUNDAY_NIGHT = [{"days": [6], "start": "02:30", "end": "04:30"}]
LATE = [{"days": [5], "start": "23:00", "end": "01:00"}]


def test_in_quiet_inside_and_outside():
    assert in_quiet(SUNDAY_NIGHT, datetime(2027, 1, 3, 3, 0))  # a Sunday
    assert not in_quiet(SUNDAY_NIGHT, datetime(2027, 1, 3, 4, 30))
    assert not in_quiet(SUNDAY_NIGHT, datetime(2027, 1, 4, 3, 0))
    assert not in_quiet([], datetime(2027, 1, 3, 3, 0))


def test_in_quiet_handles_window_over_midnight():
    assert in_quiet(LATE, datetime(2027, 1, 2, 23, 30))  # Saturday
    assert in_quiet(LATE, datetime(2027, 1, 3, 0, 30))  # into Sunday
    assert not in_quiet(LATE, datetime(2027, 1, 3, 23, 30))
    assert not in_quiet(LATE, datetime(2027, 1, 2, 0, 30))
