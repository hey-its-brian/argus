import copy
import json
from pathlib import Path

import httpx
import pytest

from argus.modules import docker
from argus.net import Problem
from tests.helpers import fake_ctx

S = Path(__file__).parent / "samples" / "docker"
LIST = json.loads((S / "containers.json").read_text())
STATS = json.loads((S / "stats.json").read_text())


class Daemon:
    """A pretend Docker that answers the three GET requests the module makes, and notes anything else."""

    def __init__(self):
        self.listing = copy.deepcopy(LIST)
        self.inspect = {c["Id"]: {"RestartCount": 0, "State": {"Status": c["State"], "ExitCode": 137 if c["State"] == "exited" else 0,
                                                                "StartedAt": "2026-12-29T10:00:00.5Z"}} for c in self.listing}
        self.inspect["aaa111"]["State"]["Health"] = {"Status": "healthy"}
        self.cpu_ns = {"aaa111": 500_000_000_000, "bbb222": 100_000_000_000}
        self.calls, self.refuse = [], None

    def by_name(self, name):
        return next(c for c in self.listing if c["Names"] == [f"/{name}"])

    def stop(self, name, code=1):
        c = self.by_name(name)
        c["State"] = "exited"
        self.inspect[c["Id"]]["State"].update(Status="exited", ExitCode=code)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.refuse:
            return httpx.Response(self.refuse, text="Forbidden")
        path = request.url.path
        if path == "/version":
            return httpx.Response(200, json={"Version": "27.5.1", "ApiVersion": "1.47"})
        if path == "/info":
            return httpx.Response(200, json={"NCPU": 8, "Name": "Tower"})
        if path == "/containers/json":
            return httpx.Response(200, json=self.listing)
        cid = path.split("/")[2]
        if path.endswith("/stats"):
            s = copy.deepcopy(STATS)
            s["cpu_stats"]["cpu_usage"]["total_usage"] = self.cpu_ns[cid]
            return httpx.Response(200, json=s)
        if path.endswith("/json"):
            return httpx.Response(200, json=self.inspect[cid])
        return httpx.Response(404, json={"message": "no such thing"})


@pytest.fixture
def daemon(monkeypatch):
    d = Daemon()
    monkeypatch.setattr(docker, "transport", lambda cfg: httpx.MockTransport(d.handle))
    return d


def ctx_for(**cfg):
    return fake_ctx({"source": "socket", "socket": "/var/run/docker.sock", "url": "", "expected_stopped": []} | cfg, system="docker")


def poll(ctx, now):
    return docker.Docker().collect_at(ctx, now)[0]


def keys(node):
    return {c.key: c for c in node.checks}


def test_counts_cpu_and_memory(daemon):
    ctx = ctx_for()
    first = poll(ctx, 1000.0)
    assert first.headline == "2 of 3 running" and first.metrics["running"] == 2 and first.metrics["total"] == 3
    assert "cpu_pct" not in first.metrics  # a rate needs two readings
    assert first.metrics["mem_used"] == 2 * (2147483648 - 1073741824)  # the file cache is not counted
    daemon.cpu_ns["aaa111"] += 24_000_000_000  # 24 CPU-seconds in 30 s: 0.8 of one core, 10% of eight
    second = poll(ctx, 1030.0)
    assert second.metrics["cpu_pct"] == 10.0
    table = second.sections[0]
    assert table.columns == ["Name", "State", "CPU", "RAM", "Restarts", "Up", "Image"]
    assert [r[0] for r in table.rows] == ["tdarr", "pihole", "plex"]  # stopped first, then by name
    plex = next(r for r in table.rows if r[0] == "plex")
    assert plex[1] == "running (healthy)" and plex[2] == "10.0%" and plex[3] == "1.0 GB" and plex[5] == "3 days"


def test_container_never_seen_running_does_not_alert(daemon):
    node = poll(ctx_for(), 1000.0)
    assert "stopped:tdarr" not in keys(node)


def test_stopped_container_is_warn_with_900_hold(daemon):
    ctx = ctx_for()
    poll(ctx, 1000.0)
    daemon.stop("pihole", code=1)
    c = keys(poll(ctx, 1030.0))["stopped:pihole"]
    assert c.status == "warn" and c.hold == 900 and c.message == "pihole stopped (exit code 1)"


def test_what_was_running_is_remembered_across_a_restart(daemon):
    first = ctx_for()
    poll(first, 1000.0)
    daemon.stop("pihole")
    fresh = ctx_for()
    fresh.app.db = first.app.db
    fresh.db = first.db
    assert "stopped:pihole" in keys(poll(fresh, 1030.0))


def test_removed_container_is_forgotten(daemon):
    ctx = ctx_for()
    poll(ctx, 1000.0)
    daemon.listing = [c for c in daemon.listing if c["Names"] != ["/pihole"]]
    node = poll(ctx, 1030.0)
    assert not [k for k in keys(node) if "pihole" in k] and node.headline == "1 of 2 running"
    assert ctx.db.get("docker_running:docker") == ["plex"]


def test_expected_stopped_is_silent(daemon):
    ctx = ctx_for(expected_stopped=["pihole"])
    poll(ctx, 1000.0)
    daemon.stop("pihole")
    daemon.inspect["bbb222"]["State"]["Health"] = {"Status": "unhealthy"}
    assert not [k for k in keys(poll(ctx, 1030.0)) if "pihole" in k]


def test_unhealthy_is_warn(daemon):
    daemon.inspect["aaa111"]["State"]["Health"] = {"Status": "unhealthy"}
    node = poll(ctx_for(), 1000.0)
    c = keys(node)["health:plex"]
    assert c.status == "warn" and "health check" in c.message
    assert node.sections[0].rows[0][:2] == ["plex", "running (unhealthy)"]


def test_restart_loop_is_warn(daemon):
    ctx = ctx_for()
    poll(ctx, 1000.0)
    daemon.inspect["bbb222"]["RestartCount"] = 2
    assert "restarts:pihole" not in keys(poll(ctx, 1030.0))
    daemon.inspect["bbb222"]["RestartCount"] = 4
    c = keys(poll(ctx, 1060.0))["restarts:pihole"]
    assert c.status == "warn" and "4 times" in c.message
    assert "restarts:pihole" not in keys(poll(ctx, 1060.0 + 700))  # ten quiet minutes later it has settled


def test_only_get_requests_are_sent(daemon):
    ctx = ctx_for()
    docker.Docker().test(ctx)
    poll(ctx, 1000.0)
    poll(ctx, 1030.0)
    assert daemon.calls and {m for m, _ in daemon.calls} == {"GET"}
    assert not [p for _, p in daemon.calls if p.endswith("/stats") and "ccc333" in p]  # no statistics asked of a stopped container


def test_test_says_what_it_found(daemon):
    assert docker.Docker().test(ctx_for()) == "Connected to Docker 27.5.1 on Tower: 2 of 3 containers running."


def test_missing_fields_do_not_crash(daemon):
    daemon.listing = [{"Id": "aaa111", "Names": ["/plex"], "State": "running"}, {"Id": "zzz", "State": "created"}]
    daemon.inspect = {"aaa111": {}, "zzz": {}}
    ctx = ctx_for()
    poll(ctx, 1000.0)
    node = poll(ctx, 1030.0)
    assert node.headline == "1 of 2 running"
    assert docker.container_row({"Id": "x", "State": "running"}, None, None, None, 0)["name"] == "x"
    assert docker.container_row({"Id": "x", "Names": ["/a"], "State": "running"}, {}, {"memory_stats": {}}, None, 8)["mem"] is None


def test_refused_login_is_a_problem(daemon):
    daemon.refuse = 403
    with pytest.raises(Problem, match="CONTAINERS"):
        poll(ctx_for(source="address", url="tcp://192.168.1.155:2375"), 1000.0)


def test_missing_socket_is_a_problem():
    with pytest.raises(Problem, match="not mapped"):
        poll(ctx_for(socket="/nonexistent/docker.sock"), 1000.0)


def test_address_forms():
    assert docker.address("tcp://192.168.1.155:2375") == "http://192.168.1.155:2375"
    assert docker.address("192.168.1.155:2375/") == "http://192.168.1.155:2375"
    assert docker.address("https://proxy.lan") == "https://proxy.lan"
