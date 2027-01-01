"""Saving what a system really answers, with the private parts taken out.

    python -m argus sample <system-id>

runs one poll of that system and writes every raw answer to <config>/samples/<system-id>/. The files are
for turning a real answer into a test, or for sending along with a bug report, so each one goes through
`redact` first. Read them before sharing them anyway: redaction is a net, not a guarantee.
"""

import re
from ipaddress import ip_address
from pathlib import Path

from . import net
from .modules.base import Context

GONE = "[removed]"
# A name that means "what follows is private", as a header, a JSON field, a cookie or a setting.
PRIVATE = (r"access_?token|refresh_?token|frigate_token|token|x-ftl-sid|sid|csrf|password|passwd|client_?secret|secret|api_?key"
           r"|sn|serial\w*|omadacid")
FIELD = re.compile(rf'(?i)(["\']?\b(?:{PRIVATE})\b["\']?\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,;}}&]+)')
HEADER = re.compile(r"(?im)^((?:authorization|cookie|set-cookie|x-ftl-sid)\s*:\s*).*$")
BEARER = re.compile(r"(?i)\b(bearer\s+|accesstoken=)[\w.+/=-]+")
SERIAL_LINE = re.compile(r"(?im)^(\s*serial number\s*:\s*)\S+")
DISK_ID = re.compile(r'(?m)^(id(?:Sb)?=")[^"]*(")')  # Unraid names a disk by its model and serial number
MAC = re.compile(r"(?<![0-9A-Fa-f:-])((?:[0-9A-Fa-f]{2}([:-]))(?:[0-9A-Fa-f]{2}\2){4}[0-9A-Fa-f]{2})(?![0-9A-Fa-f:-])")
IPV4 = re.compile(r'(?<![\d.])(?<!ver": ")(?<!version": ")((?:\d{1,3}\.){3}\d{1,3})(?![\d.])')
VERSION_BEFORE = re.compile(r"(?i)ver\w*[\"']?\s*[:=]\s*[\"']?$")


class Redactor:
    """Takes private values out of text. One Redactor gives the same stand-in for the same address in every file."""

    def __init__(self, secrets=()):
        self.secrets = sorted({str(s) for s in secrets if len(str(s)) >= 4}, key=len, reverse=True)
        self.macs: dict[str, int] = {}
        self.ips: dict[str, int] = {}

    def _mac(self, m: re.Match) -> str:
        n = self.macs.setdefault(re.sub(r"[:-]", "", m[1]).lower(), len(self.macs) + 1)
        return m[2].join(["AA", "BB", "CC", f"{n >> 16 & 255:02X}", f"{n >> 8 & 255:02X}", f"{n & 255:02X}"])

    def _ip(self, m: re.Match) -> str:
        try:
            ip = ip_address(m[1])
        except ValueError:
            return m[1]
        if not ip.is_global or VERSION_BEFORE.search(m.string[max(0, m.start() - 30):m.start()]):
            return m[1]  # private, loopback and the like say nothing about where the lab is; a version number is not an address
        return f"203.0.113.{self.ips.setdefault(m[1], len(self.ips) + 1)}"

    def __call__(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, GONE)
        text = HEADER.sub(rf"\g<1>{GONE}", text)
        text = BEARER.sub(rf"\g<1>{GONE}", text)
        text = FIELD.sub(lambda m: m[1] + (f'"{GONE}"' if m[2][:1] in "\"'" else GONE), text)
        text = SERIAL_LINE.sub(rf"\g<1>{GONE}", text)
        text = DISK_ID.sub(rf"\g<1>{GONE}\g<2>", text)
        text = MAC.sub(self._mac, text)
        return IPV4.sub(self._ip, text)


def redact(text: str, secrets=()) -> str:
    return Redactor(secrets)(text)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "answer"


def take(app, sid: str) -> list[Path]:
    """Poll one system once and save its raw answers. A failing poll still saves what was answered, then raises."""
    module, cfg = app.module(sid), app.config(sid)
    secrets = [cfg[f.key] for f in module.fields if f.type == "password" and cfg.get(f.key)]
    got, ctx, problem = [], Context(app, sid, cfg, {}), None
    net._recorder = lambda name, text: got.append((name, text))
    try:
        module.collect(ctx)
    except Exception as e:  # noqa: BLE001 - the answers so far are worth keeping whatever went wrong
        problem = e
    finally:
        net._recorder = None
        try:
            module.close(ctx)
        except Exception:  # noqa: BLE001
            pass

    folder = Path(app.config_dir) / "samples" / sid
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.txt"):
        old.unlink()
    clean, paths = Redactor(secrets), []
    for n, (name, text) in enumerate(got, 1):
        path = folder / f"{n:02d}-{_slug(name)}.txt"
        path.write_text(clean(text))
        paths.append(path)
    if problem is not None:
        raise problem
    return paths
