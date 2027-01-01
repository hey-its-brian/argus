from datetime import datetime

import pytest

from argus.alerts import Outbox
from argus.modules.base import Check
from argus.rules import Tracker

from .helpers import FakeLog

NOON = datetime(2027, 1, 6, 12, 0)  # a Wednesday
NIGHT = datetime(2027, 1, 3, 3, 0)  # a Sunday, inside the quiet window below
QUIET = [{"days": [6], "start": "02:30", "end": "04:30"}]


class Sent(list):
    """Stands in for notify.send. Fails while `failures` is above zero."""

    failures = 0

    def __call__(self, cfg, token, title, message, level):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("HTTP 503")
        self.append((title, message, level))


@pytest.fixture
def box(db):
    db.set("alerts", {"kind": "webhook", "url": "http://example.invalid/hook", "min_level": "warn"})
    sent = Sent()
    return Outbox(db, FakeLog(), send=sent), sent, Tracker(db)


def open_problem(tracker, status="crit", message="Camera door sends no video", node="frigate"):
    return tracker.update(node, [Check("camera:door", status, message)], 0.0)[1][0]


def test_opened_queues_one_alert_and_marks_alerted(db, box):
    out, sent, tracker = box
    p = open_problem(tracker)
    out.problem_opened(p, "FRIGATE", NOON)
    out.flush(1.0)
    assert sent == [("FRIGATE: Camera door sends no video", "Critical since 12:00", "warning")]
    assert db.one("SELECT alerted FROM problems")["alerted"] > 0
    out.flush(2.0)
    assert len(sent) == 1


def test_resolved_only_alerts_if_opening_was_alerted(db, box):
    out, sent, tracker = box
    p = open_problem(tracker)
    out.problem_resolved(p, "FRIGATE", NOON)
    out.flush(1.0)
    assert sent == []
    out.problem_opened(p, "FRIGATE", NOON)
    out.problem_resolved(db.one("SELECT * FROM problems"), "FRIGATE", NOON)
    out.flush(2.0)
    assert sent[-1] == ("FRIGATE is back to normal", "Camera door sends no video", "info")


def test_below_min_level_is_not_sent(db, box):
    out, sent, tracker = box
    db.set("alerts", db.get("alerts") | {"min_level": "crit"})
    out.problem_opened(open_problem(tracker, "warn"), "FRIGATE", NOON)
    out.flush(1.0)
    assert sent == []


def test_warn_that_becomes_crit_is_sent_when_it_reaches_the_level(db, box):
    out, sent, tracker = box
    db.set("alerts", db.get("alerts") | {"min_level": "crit"})
    out.problem_opened(open_problem(tracker, "warn", "6% loss"), "PFSENSE", NOON)
    worse = tracker.update("frigate", [Check("camera:door", "crit", "WAN is down")], 30.0)[1][0]
    out.problem_opened(worse, "PFSENSE", NOON)
    out.problem_opened(worse, "PFSENSE", NOON)
    out.flush(1.0)
    assert [s[0] for s in sent] == ["PFSENSE: WAN is down"]


def test_alerts_off_sends_nothing(db, box):
    out, sent, tracker = box
    db.set("alerts", {"kind": "off", "url": ""})
    out.problem_opened(open_problem(tracker), "FRIGATE", NOON)
    out.flush(1.0)
    assert sent == [] and db.all("SELECT * FROM outbox") == []


def test_quiet_window_holds_alert_until_it_ends(db, box):
    out, sent, tracker = box
    db.set("quiet", QUIET)
    out.problem_opened(open_problem(tracker), "FRIGATE", NIGHT)
    out.flush(1.0)
    assert sent == []
    out.window_closed(tracker.open(), {"frigate": "FRIGATE"}, NOON)
    out.flush(2.0)
    assert [s[0] for s in sent] == ["FRIGATE: Camera door sends no video"]
    out.window_closed(tracker.open(), {"frigate": "FRIGATE"}, NOON)
    out.flush(3.0)
    assert len(sent) == 1


def test_problem_that_ends_inside_the_window_never_alerts(db, box):
    out, sent, tracker = box
    db.set("quiet", QUIET)
    p = open_problem(tracker)
    out.problem_opened(p, "FRIGATE", NIGHT)
    _, _, resolved = tracker.update("frigate", [], 60.0)
    out.problem_resolved(resolved[0], "FRIGATE", NIGHT)
    out.window_closed(tracker.open(), {"frigate": "FRIGATE"}, NOON)
    out.flush(100.0)
    assert sent == []


def test_failed_send_is_retried_with_backoff(db, box):
    out, sent, tracker = box
    sent.failures = 2
    out.problem_opened(open_problem(tracker), "FRIGATE", NOON)
    out.flush(0.0)
    out.flush(10.0)  # too soon: the first retry is due at 30 s
    assert sent == [] and db.one("SELECT tries FROM outbox")["tries"] == 1
    out.flush(30.0)
    assert sent == [] and db.one("SELECT tries FROM outbox")["tries"] == 2
    out.flush(89.0)
    assert sent == []
    out.flush(90.0)
    assert len(sent) == 1 and db.all("SELECT * FROM outbox") == []
    assert len(out.log.of("warning")) == 1


def test_alert_that_cannot_be_sent_for_a_day_is_dropped(db, box):
    out, sent, tracker = box
    sent.failures = 10**6
    out.problem_opened(open_problem(tracker), "FRIGATE", NOON)
    created = db.one("SELECT created FROM outbox")["created"]
    out.flush(created + 86401)
    assert db.all("SELECT * FROM outbox") == []


def test_restart_does_not_resend(db, box):
    out, sent, tracker = box
    p = open_problem(tracker)
    out.problem_opened(p, "FRIGATE", NOON)
    out.flush(1.0)
    again = Outbox(db, FakeLog(), send=sent)
    again.problem_opened(db.one("SELECT * FROM problems"), "FRIGATE", NOON)
    again.window_closed(Tracker(db).open(), {"frigate": "FRIGATE"}, NOON)
    again.flush(2.0)
    assert len(sent) == 1
