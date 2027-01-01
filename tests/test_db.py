import stat

from argus.logs import Log
from argus.secrets import Box

TABLES = {"settings", "systems", "nodes", "samples", "rollups", "problems", "outbox", "logs", "sessions", "ssh_hosts"}


def test_schema_creates_every_table(db):
    found = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert TABLES <= found


def test_settings_roundtrip(db):
    assert db.get("k") is None
    assert db.get("k", 7) == 7
    db.set("k", {"a": 1})
    db.set("k", {"a": 2})
    assert db.get("k") == {"a": 2}


def test_box_roundtrip_and_key_mode(app_dir):
    box = Box(app_dir / "secret.key")
    assert box.open(box.seal("hunter22")) == "hunter22"
    assert "hunter22" not in box.seal("hunter22")
    assert stat.S_IMODE((app_dir / "secret.key").stat().st_mode) == 0o600
    assert Box(app_dir / "secret.key").open(box.seal("again")) == "again"


def test_log_hides_registered_secret(db, capsys):
    log = Log(db)
    log.hide("hunter22")
    log.warning("login with hunter22 refused", "pihole")
    row = db.one("SELECT * FROM logs")
    assert "hunter22" not in row["message"] and "[hidden]" in row["message"]
    assert row["system"] == "pihole"
    assert "hunter22" not in capsys.readouterr().out
