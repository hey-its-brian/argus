"""HTTP and SSH clients whose activity lands in the debug log."""

import base64
import io
import os
import socket
import struct
import time

import httpx
import paramiko


class Problem(Exception):
    """A failure with a message written for the person reading the log."""


_recorder = None  # set by `python -m argus sample`: a function taking (name, text) for every raw answer


def record(name: str, text: str) -> None:
    """Hand one raw answer to the sample command. Does nothing in normal running."""
    if _recorder is not None:
        _recorder(name, text)


def explain(e: Exception, what: str) -> str:
    """Turn a network exception into a sentence."""
    text = str(e)
    if isinstance(e, (httpx.UnsupportedProtocol, httpx.InvalidURL)):
        return f"The address for {what} is not valid. It should start with http:// or https://"
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return f"{what} uses a certificate that is not trusted. If it is self-signed, turn off 'Check certificate'."
    if isinstance(e, (httpx.TimeoutException, TimeoutError)):
        return f"{what} did not answer in time"
    if "Connection refused" in text:
        return f"{what} refused the connection. Check the address and port, and that it is running."
    if any(s in text for s in ("Name or service not known", "No address associated", "name resolution")):
        return f"The name in the address for {what} was not found. Try its IP address."
    if isinstance(e, (httpx.ConnectError, OSError)):
        return f"Could not connect to {what}: {text or type(e).__name__}"
    return f"{what}: {text or type(e).__name__}"


def client(ctx, base_url: str = "", verify: bool = True, **kw) -> httpx.Client:
    started = {}

    def on_request(r):
        started[id(r)] = time.monotonic()

    def on_response(r):
        ms = (time.monotonic() - started.pop(id(r.request), time.monotonic())) * 1000
        ctx.debug(f"{r.request.method} {r.request.url.copy_with(query=None)} -> {r.status_code} ({ms:.0f} ms)")
        if _recorder is not None:
            r.read()
            record(f"{r.request.method} {r.request.url.path}", r.text)

    return httpx.Client(
        base_url=base_url.strip().rstrip("/"),
        verify=verify,
        timeout=httpx.Timeout(10, connect=5),
        event_hooks={"request": [on_request], "response": [on_response]},
        **kw,
    )


# ---- SSH -------------------------------------------------------------------


def public_key(db, box) -> str:
    """Argus's own SSH key, made on first use. Returns the public half."""
    sealed = db.get("ssh_key")
    if not sealed:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
        sealed = box.seal(pem.decode())
        db.set("ssh_key", sealed)
    key = paramiko.Ed25519Key.from_private_key(io.StringIO(box.open(sealed)))
    return f"{key.get_name()} {key.get_base64()} argus"


class _RememberHost(paramiko.MissingHostKeyPolicy):
    """Trust a server the first time, then insist on the same key."""

    def __init__(self, ctx, name):
        self.ctx, self.name = ctx, name

    def missing_host_key(self, _client, _hostname, key):
        db = self.ctx.db
        known = db.one("SELECT * FROM ssh_hosts WHERE host = ?", self.name)
        if known is None:
            db.run("INSERT INTO ssh_hosts VALUES (?, ?, ?)", self.name, key.get_name(), key.get_base64())
            self.ctx.notice(f"First connection to {self.name}: its SSH host key is now remembered")
        elif known["key"] != key.get_base64():
            raise Problem(
                f"The SSH host key of {self.name} has changed. If you reinstalled that machine, "
                "forget the old key in SETTINGS > SSH and try again."
            )


def ssh(ctx, host: str, port: int, user: str, password: str = "") -> paramiko.SSHClient:
    name = f"{host}:{port}"
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(_RememberHost(ctx, name))
    known = ctx.db.one("SELECT * FROM ssh_hosts WHERE host = ?", name)
    kw = {}
    if known:
        # Ask the server for the kind of key we already know.
        kw["disabled_algorithms"] = {"keys": [k for k in paramiko.Transport._preferred_keys if not _same_kind(k, known["keytype"])]}
    if password:
        kw["password"] = password
    else:
        public_key(ctx.db, ctx.box)
        kw["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(ctx.box.open(ctx.db.get("ssh_key"))))
    ctx.debug(f"SSH to {user}@{name} using {'a password' if password else 'the Argus key'}")
    try:
        c.connect(
            host, port=port, username=user, timeout=15, banner_timeout=15, auth_timeout=20,
            allow_agent=False, look_for_keys=False, **kw,
        )
    except paramiko.AuthenticationException:
        c.close()
        hint = "Check the user name and password." if password else "Add Argus's public key (SETTINGS > SSH) to that account."
        raise Problem(f"{host} refused the SSH login for {user}. {hint}") from None
    except (paramiko.SSHException, OSError) as e:
        c.close()
        raise Problem(explain(e, f"{host} over SSH")) from None
    except Problem:
        c.close()
        raise
    c.get_transport().set_keepalive(20)
    return c


def _same_kind(offered: str, known: str) -> bool:
    rsa = ("ssh-rsa", "rsa-sha2-256", "rsa-sha2-512")
    return offered == known or (offered in rsa and known in rsa)


def ssh_run(ctx, c: paramiko.SSHClient, command: str, timeout: int = 60) -> bytes:
    ctx.debug(f"SSH command: {command}")
    _, out, err = c.exec_command(command, timeout=timeout)
    data = out.read()
    record("ssh", data.decode(errors="replace"))
    code = out.channel.recv_exit_status()
    if code != 0:
        raise Problem(f"The command '{command}' failed: {err.read().decode(errors='replace').strip() or f'exit code {code}'}")
    return data


# ---- DNS -------------------------------------------------------------------


def dns_query(name: str, ident: int) -> bytes:
    """A DNS question for the A record of a name, with recursion asked for."""
    labels = b"".join(bytes([len(part)]) + part for part in name.strip(".").encode("ascii").split(b"."))
    return struct.pack(">HHHHHH", ident, 0x0100, 1, 0, 0, 0) + labels + b"\0" + struct.pack(">HH", 1, 1)


def dns_rcode(packet: bytes, ident: int) -> int:
    """The response code of a DNS answer: 0 is NOERROR, 2 SERVFAIL, 3 NXDOMAIN, 5 REFUSED."""
    if len(packet) < 12:
        raise Problem("The DNS answer was cut short")
    got, flags = struct.unpack(">HH", packet[:4])
    if got != ident or not flags & 0x8000:
        raise Problem("The DNS answer does not belong to the question")
    return flags & 0x000F


def dns_lookup(server: str, name: str, timeout: float = 3.0, port: int = 53) -> tuple[int, float]:
    """Ask a DNS server for a name over UDP. Returns the response code and the milliseconds it took.

    Raises OSError (TimeoutError included) when there is no answer, and Problem when the answer is not one.
    """
    ident = int.from_bytes(os.urandom(2), "big")
    family, kind, proto, _, address = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, kind, proto) as s:
        s.settimeout(timeout)
        started = time.monotonic()
        s.connect(address)  # on UDP this only means: take answers from this server alone
        s.send(dns_query(name, ident))
        code = dns_rcode(s.recv(512), ident)
    return code, round((time.monotonic() - started) * 1000, 1)


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
