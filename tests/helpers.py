"""Shared test tools."""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import paramiko

from argus.db import DB
from argus.modules import base
from argus.modules.base import Context, Module, Node
from argus.net import Problem
from argus.secrets import Box


class FakeLog:
    def __init__(self):
        self.lines = []

    def hide(self, *values):
        pass

    def _add(self, level, message, system=None):
        self.lines.append((level, system, str(message)))

    def debug(self, message, system=None):
        self._add("debug", message, system)

    def info(self, message, system=None):
        self._add("info", message, system)

    def notice(self, message, system=None):
        self._add("notice", message, system)

    def warning(self, message, system=None):
        self._add("warning", message, system)

    def of(self, level):
        return [m for lv, _, m in self.lines if lv == level]


def fake_ctx(cfg=None, state=None, system="test") -> Context:
    d = Path(tempfile.mkdtemp())
    app = SimpleNamespace(db=DB(d / "argus.db"), box=Box(d / "secret.key"), log=FakeLog(), power_sensors={})
    return Context(app, system, cfg or {}, state if state is not None else {})


class FakeModule(Module):
    """Returns what the test sets: `result` (a list of nodes) or `error` (raised)."""

    type = "fake"
    name = "FAKE"

    def __init__(self):
        self.result = [Node(metrics={"cpu_pct": 5.0})]
        self.error = None
        self.calls = 0
        self.closed = 0

    def test(self, ctx):
        return "Connected"

    def collect(self, ctx):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result

    def close(self, ctx):
        self.closed += 1


class FakeSsh:
    """Stands in for the SSH connection behind base.ssh_script: counts connections and answers with `output`."""

    def __init__(self, monkeypatch, output: str):
        self.connects, self.runs, self.output, self.fail_next, self.refuse = 0, [], output, 0, False
        monkeypatch.setattr(base, "ssh", self.ssh)
        monkeypatch.setattr(base, "ssh_run", self.run)

    def ssh(self, ctx, host, port, user, password=""):
        if self.refuse:
            raise Problem(f"{host} refused the SSH login for {user}. Add Argus's public key (SETTINGS > SSH) to that account.")
        self.connects += 1
        return type("Conn", (), {"close": lambda self: None})()

    def run(self, ctx, c, command, timeout=60):
        self.runs.append(command)
        if self.fail_next:
            self.fail_next -= 1
            raise paramiko.SSHException("SSH session not active")
        return self.output.encode()
