import copy
import json
from pathlib import Path

import httpx
import pytest

from argus.modules import frigate
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "frigate"
STATS = json.loads((S / "stats.json").read_text())
CONFIG = json.loads((S / "config.json").read_text())
ALL = {"door", "driveway", "yard", "garage"}
OPEN = {"url": "http://192.168.1.155:5000", "user": "", "password": "", "verify": False}
LOCKED = {"url": "https://192.168.1.155:8971", "user": "argus", "password": "secret", "verify": False}
NOW = 1798800000.0


def stats():
    return copy.deepcopy(STATS)


def check(node, key):
    return next(c for c in node.checks if c.key == key)


def section(node, title):
    return next(s for s in node.sections if s.title == title)


# ---- Reading the statistics: pure ------------------------------------------


def test_reads_the_sample():
    node = frigate.read(STATS, "", ALL)
    assert node.headline == "4 of 4 cameras"
    assert node.metrics == {"cpu_pct": 14.2, "mem_pct": 11.5, "gpu_pct": 18.0, "disk_pct": 81.2, "uptime_s": 518400, "inference_ms": 11.8, "cameras_ok": 4}
    cams = section(node, "CAMERAS")
    assert cams.columns == ["Camera", "Camera FPS", "Detect FPS", "Process FPS", "Skipped"]
    assert cams.rows[0] == ["door", "5.0", "0.4", "5.0", "0.0"]
    assert dict(section(node, "DETECTORS").rows) == {"onnx": "11.8 ms", "Version": "0.16.2"}
    storage = section(node, "STORAGE")
    assert storage.kind == "bars"
    assert storage.rows[0] == ["recordings", 81.2, "1.62 TB of 2.00 TB"]
    assert [r[0] for r in storage.rows] == ["recordings", "clips", "cache", "shm"]
    assert check(node, "camera:door").status == "ok"
    assert check(node, "detector:onnx").status == "ok"


def test_camera_at_zero_fps_is_crit():
    s = stats()
    s["cameras"]["yard"]["camera_fps"] = 0.0
    node = frigate.read(s, "", ALL)
    c = check(node, "camera:yard")
    assert (c.status, c.hold) == ("crit", 120)
    assert c.message == "Camera yard sends no video"
    assert node.headline == "3 of 4 cameras"
    assert node.metrics["cameras_ok"] == 3


def test_disabled_camera_is_ignored():
    s = stats()
    s["cameras"]["yard"]["camera_fps"] = 0.0
    node = frigate.read(s, "", ALL - {"yard"})
    assert "camera:yard" not in [c.key for c in node.checks]
    assert node.headline == "3 of 3 cameras"
    assert ["yard", "off", "", "", ""] in section(node, "CAMERAS").rows


def test_without_the_config_every_camera_counts():
    s = stats()
    s["cameras"]["yard"]["camera_fps"] = 0.0
    assert check(frigate.read(s, "", None), "camera:yard").status == "crit"


def test_enabled_camera_missing_from_the_statistics_is_crit():
    s = stats()
    del s["cameras"]["garage"]
    node = frigate.read(s, "", ALL)
    assert check(node, "camera:garage").status == "crit"
    assert node.headline == "3 of 4 cameras"


def test_percent_strings_are_parsed():
    assert frigate.percent("12.5%") == 12.5
    assert frigate.percent("12.5") == 12.5
    assert frigate.percent("18 %") == 18.0
    assert frigate.percent(7) == 7.0
    assert frigate.percent("-%") is None
    assert frigate.percent("") is None and frigate.percent(None) is None


def test_slow_detector_is_warn():
    s = stats()
    s["detectors"]["onnx"]["inference_speed"] = 240.0
    c = check(frigate.read(s, "", ALL), "detector:onnx")
    assert (c.status, c.hold) == ("warn", 300)
    assert "240 ms" in c.message


def test_update_is_a_notice():
    c = check(frigate.read(STATS, "", ALL), "update")
    assert c.status == "notice"
    assert c.message == "Frigate 0.16.3 is available (this is 0.16.2)"


def test_unknown_latest_version_is_not_an_update():
    for latest in ("unknown", "", None, "0.16.2", "0.15.0"):
        s = stats()
        s["service"]["latest_version"] = latest
        assert "update" not in [c.key for c in frigate.read(s, "", ALL).checks], latest


def test_version_falls_back_to_the_version_request():
    s = stats()
    del s["service"]["version"]
    assert dict(section(frigate.read(s, "0.15.1-abc", ALL), "DETECTORS").rows)["Version"] == "0.15.1"


def test_stats_without_gpu():
    s = stats()
    s["gpu_usages"] = {}
    node = frigate.read(s, "", ALL)
    assert "gpu_pct" not in node.metrics
    assert "GPU" not in [x.title for x in node.sections]
    s["gpu_usages"] = {"intel-qsv": {"gpu": "-%", "mem": "-%"}}
    assert "gpu_pct" not in frigate.read(s, "", ALL).metrics


def test_gpu_section():
    rows = dict(section(frigate.read(STATS, "", ALL), "GPU").rows)
    assert rows == {"NVIDIA GeForce GTX 1050 Ti": "18% load, 32% memory, 44 C"}


def test_missing_fields_do_not_crash():
    node = frigate.read({}, "", None)
    assert node.metrics == {"cameras_ok": 0}
    assert node.headline == "No cameras"
    node = frigate.read({"cameras": {"door": {}, "yard": None}, "detectors": {"cpu": {}}, "service": {"storage": {"/x": {}}}, "cpu_usages": {"frigate.full_system": {}}}, "", None)
    assert node.headline == "0 of 2 cameras"


# ---- Talking to Frigate ----------------------------------------------------


class Nvr:
    """A pretend Frigate. With `locked` it wants a login, as on port 8971; without, it has none, as on port 5000."""

    def __init__(self, locked):
        self.locked, self.stats, self.config, self.calls, self.sessions, self.issued = locked, stats(), copy.deepcopy(CONFIG), [], set(), 0

    def count(self, method, path):
        return self.calls.count((method, path))

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/api/login":
            if not self.locked:
                return httpx.Response(404, json={"message": "Not found"})
            body = json.loads(request.content)
            if (body.get("user"), body.get("password")) != ("argus", "secret"):
                return httpx.Response(401, json={"message": "Login failed"})
            self.issued += 1
            self.sessions.add(f"jwt-{self.issued}")
            return httpx.Response(200, json={}, headers={"Set-Cookie": f"frigate_token=jwt-{self.issued}; Path=/; HttpOnly"})
        if self.locked and not any(f"frigate_token={s}" in request.headers.get("Cookie", "") for s in self.sessions):
            return httpx.Response(401, json={"message": "Unauthorized"})
        if path == "/api/stats":
            return httpx.Response(200, json=self.stats)
        if path == "/api/version":
            return httpx.Response(200, text="0.16.2-4d58206")
        if path == "/api/config":
            return httpx.Response(200, json=self.config)
        return httpx.Response(404, json={"message": "Not found"})


def wire(monkeypatch, locked):
    n = Nvr(locked)
    monkeypatch.setattr(frigate, "client", lambda ctx, base, verify=True, **kw: httpx.Client(base_url=base, transport=httpx.MockTransport(n.handle)))
    return n


@pytest.fixture
def nvr(monkeypatch):
    return wire(monkeypatch, locked=True)


@pytest.fixture
def open_nvr(monkeypatch):
    return wire(monkeypatch, locked=False)


def poll(ctx, now=NOW):
    (node,) = frigate.Frigate().collect_at(ctx, now)
    return node


def test_session_is_reused(nvr):
    ctx = fake_ctx(LOCKED)
    poll(ctx)
    assert poll(ctx, NOW + 30).headline == "4 of 4 cameras"
    assert nvr.count("POST", "/api/login") == 1
    assert nvr.count("GET", "/api/stats") == 2


def test_config_is_read_every_ten_minutes_not_every_poll(nvr):
    ctx = fake_ctx(LOCKED)
    for step in range(21):  # 0 to 600 seconds
        poll(ctx, NOW + step * 30)
    assert nvr.count("GET", "/api/config") == 2


def test_camera_turned_off_in_the_config_is_not_a_problem(nvr):
    nvr.config["cameras"]["yard"]["enabled"] = False
    nvr.stats["cameras"]["yard"]["camera_fps"] = 0.0
    node = poll(fake_ctx(LOCKED))
    assert node.headline == "3 of 3 cameras"


def test_expired_session_signs_in_again_once(nvr):
    ctx = fake_ctx(LOCKED)
    poll(ctx)
    nvr.sessions.clear()
    assert poll(ctx, NOW + 30).headline == "4 of 4 cameras"
    assert nvr.count("POST", "/api/login") == 2


def test_refused_login_is_a_problem(nvr):
    with pytest.raises(Problem, match="refused the login"):
        poll(fake_ctx({**LOCKED, "password": "wrong"}))
    assert nvr.count("POST", "/api/login") == 1


def test_login_wanted_but_none_given_is_a_problem(nvr):
    with pytest.raises(Problem, match="asks for a login"):
        poll(fake_ctx({**LOCKED, "user": "", "password": ""}))
    assert nvr.count("POST", "/api/login") == 0


def test_no_user_never_signs_in(open_nvr):
    assert poll(fake_ctx(OPEN)).headline == "4 of 4 cameras"
    assert open_nvr.count("POST", "/api/login") == 0


def test_a_user_on_the_port_without_login_still_works(open_nvr):
    ctx = fake_ctx({**OPEN, "user": "argus", "password": "secret"})
    assert poll(ctx).headline == "4 of 4 cameras"
    poll(ctx, NOW + 30)
    assert open_nvr.count("POST", "/api/login") == 1


def test_config_that_cannot_be_read_counts_every_camera(nvr):
    nvr.config = ["not", "a", "config"]
    assert poll(fake_ctx(LOCKED)).headline == "4 of 4 cameras"


def test_not_frigate_is_a_problem(open_nvr):
    open_nvr.stats = {"hello": "world"}
    with pytest.raises(Problem, match="does not look like Frigate"):
        poll(fake_ctx(OPEN))


def test_only_reads(nvr):
    ctx = fake_ctx(LOCKED)
    poll(ctx)
    frigate.Frigate().close(ctx)
    assert {(m, p) for m, p in nvr.calls if m != "GET"} == {("POST", "/api/login")}
    assert "client" not in ctx.state


def test_test_names_the_version_and_the_cameras(nvr):
    said = frigate.Frigate().test(fake_ctx(LOCKED))
    assert "0.16.2" in said and "4 cameras" in said
