import math

from argus.history import BUCKET, History

DAY = 86400.0
T0 = 1_800_000_000.0 - 1_800_000_000.0 % BUCKET  # the start of a bucket


def test_record_skips_none_and_nan(db):
    History(db).record("n", {"cpu_pct": 5.0, "temp_c": None, "power_w": math.nan, "up": True}, T0)
    assert [(r["metric"], r["value"]) for r in db.all("SELECT * FROM samples ORDER BY metric")] == [("cpu_pct", 5.0), ("up", 1.0)]


def test_rollup_averages_one_bucket(db):
    h = History(db)
    for i, v in enumerate((10.0, 20.0, 30.0)):
        h.record("n", {"cpu_pct": v}, T0 + i * 30)
    h.rollup(T0 + BUCKET + 1)
    assert db.all("SELECT * FROM rollups") == [{"node": "n", "metric": "cpu_pct", "ts": T0, "avg": 20.0, "min": 10.0, "max": 30.0}]


def test_rollup_is_idempotent(db):
    h = History(db)
    h.record("n", {"cpu_pct": 10.0}, T0)
    h.rollup(T0 + BUCKET + 1)
    h.rollup(T0 + BUCKET + 2)
    h.rollup(T0 + 3 * BUCKET)
    assert len(db.all("SELECT * FROM rollups")) == 1


def test_rollup_leaves_the_current_bucket(db):
    h = History(db)
    h.record("n", {"cpu_pct": 10.0}, T0 + 10)
    h.rollup(T0 + 200)
    assert db.all("SELECT * FROM rollups") == []


def test_rollup_catches_up_after_downtime(db):
    h = History(db)
    h.record("n", {"cpu_pct": 10.0}, T0)
    h.rollup(T0 + BUCKET)
    h.record("n", {"cpu_pct": 30.0}, T0 + 4 * BUCKET + 5)
    h.rollup(T0 + 6 * BUCKET)
    assert [(r["ts"], r["avg"]) for r in db.all("SELECT * FROM rollups ORDER BY ts")] == [(T0, 10.0), (T0 + 4 * BUCKET, 30.0)]


def test_series_uses_raw_samples_inside_24_hours(db):
    h = History(db)
    h.record("n", {"cpu_pct": 10.0}, T0)
    h.record("n", {"cpu_pct": 20.0}, T0 + 30)
    h.record("other", {"cpu_pct": 99.0}, T0 + 30)
    assert h.series("n", "cpu_pct", T0 - 60, T0 + 60, now=T0 + 60) == [[T0, 10.0, 10.0, 10.0], [T0 + 30, 20.0, 20.0, 20.0]]


def test_series_switches_to_rollups_past_24_hours(db):
    h = History(db)
    for i, v in enumerate((10.0, 30.0)):
        h.record("n", {"cpu_pct": v}, T0 + i * 30)
    h.rollup(T0 + BUCKET)
    now = T0 + 3 * DAY
    assert h.series("n", "cpu_pct", now - 7 * DAY, now, now=now) == [[T0, 20.0, 10.0, 30.0]]


def test_spark_marks_gaps_as_none(db):
    h = History(db)
    now = T0 + 3600
    h.record("n", {"cpu_pct": 10.0}, now - 3590)
    h.record("n", {"cpu_pct": 30.0}, now - 3580)
    h.record("n", {"cpu_pct": 50.0}, now - 10)
    s = h.spark("n", "cpu_pct", now, minutes=60, points=30)
    assert len(s) == 30 and s[0] == 20.0 and s[-1] == 50.0 and s[1:-1] == [None] * 28


def test_sparks_reads_several_nodes_at_once(db):
    h = History(db)
    now = T0 + 3600
    h.record("a", {"cpu_pct": 10.0, "mem_pct": 40.0}, now - 10)
    h.record("b", {"cpu_pct": 70.0}, now - 10)
    out = h.sparks(["cpu_pct", "mem_pct"], now)
    assert out["a"]["cpu_pct"][-1] == 10.0 and out["a"]["mem_pct"][-1] == 40.0 and out["b"]["cpu_pct"][-1] == 70.0
    assert "mem_pct" not in out["b"]


def test_prune_drops_old_rows_only(db):
    h = History(db)
    now = T0 + 40 * DAY
    h.record("n", {"cpu_pct": 1.0}, now - 2 * DAY)
    h.record("n", {"cpu_pct": 2.0}, now - 3600)
    db.run("INSERT INTO rollups VALUES ('n', 'cpu_pct', ?, 1, 1, 1)", now - 31 * DAY)
    db.run("INSERT INTO rollups VALUES ('n', 'cpu_pct', ?, 2, 2, 2)", now - 29 * DAY)
    h.prune(now)
    assert [r["value"] for r in db.all("SELECT value FROM samples")] == [2.0]
    assert [r["avg"] for r in db.all("SELECT avg FROM rollups")] == [2.0]


def test_forget_drops_a_system_and_its_devices(db):
    h = History(db)
    for node in ("omada", "omada:aa", "omada-2"):
        h.record(node, {"cpu_pct": 1.0}, T0)
    h.rollup(T0 + BUCKET)
    h.forget("omada")
    assert {r["node"] for r in db.all("SELECT node FROM samples")} == {"omada-2"}
    assert {r["node"] for r in db.all("SELECT node FROM rollups")} == {"omada-2"}
