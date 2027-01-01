import httpx
import pytest

from argus import net, sample
from argus.engine import App
from argus.modules.base import Field, Node, Problem
from argus.sample import Redactor, redact

from .helpers import FakeModule, fake_ctx

# ---- Taking the private parts out ------------------------------------------


def test_redact_removes_stored_secrets():
    text = 'sid=abc; the password hunter2-long appears here, and again: "hunter2-long"'
    out = redact(text, ["hunter2-long", "", "ab"])  # empty and very short secrets are not searched for
    assert "hunter2-long" not in out
    assert out.count("[removed]") >= 2
    assert "appears here" in out


def test_redact_removes_auth_headers_and_cookies():
    text = "\n".join([
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "Authorization: AccessToken=AT-9f8e7d6c",
        "Set-Cookie: frigate_token=eyJhbGciOi; Path=/; HttpOnly",
        "Cookie: frigate_token=eyJhbGciOi",
        '{"accessToken": "AT-9f8e7d6c", "refreshToken": "RT-112233", "expiresIn": 7200}',
        '{"session": {"valid": true, "sid": "vFA+EP4MQ5JJvJg+3Q2Jnw=", "csrf": "Ux87YTIiMOf/GKCefVIOMw="}}',
        '{"password": "letmein", "client_secret": "s3cr3t", "name": "kept"}',
        "X-FTL-SID: vFA+EP4MQ5JJvJg+3Q2Jnw=",
    ])
    out = redact(text, [])
    for private in ("eyJhbGciOi", "AT-9f8e7d6c", "RT-112233", "vFA+EP4MQ5", "Ux87YTIi", "letmein", "s3cr3t"):
        assert private not in out, private
    assert '"expiresIn": 7200' in out and '"name": "kept"' in out and '"valid": true' in out


def test_redact_keeps_mac_relations():
    text = 'switch AA-BB-CC-12-34-56 feeds ap 11:22:33:44:55:66; "uplinkDeviceMac": "aa-bb-cc-12-34-56", again 11:22:33:44:55:66'
    out = redact(text, [])
    assert "12-34-56" not in out and "44:55:66" not in out
    assert out == 'switch AA-BB-CC-00-00-01 feeds ap AA:BB:CC:00:00:02; "uplinkDeviceMac": "AA-BB-CC-00-00-01", again AA:BB:CC:00:00:02'


def test_one_redactor_keeps_relations_across_files():
    clean = Redactor([])
    assert clean("mac 11:22:33:44:55:66") == "mac AA:BB:CC:00:00:01"
    assert clean("other DE:AD:BE:EF:00:01 and 11:22:33:44:55:66") == "other AA:BB:CC:00:00:02 and AA:BB:CC:00:00:01"


def test_redact_removes_serial_numbers():
    text = '{"sn": "2234567000123", "serialNumber": "ABC123", "model": "EAP610"}\nid="WDC_WD40EFRX-68N32N0_WD-WCC7K0AAAAAA"\nSerial Number:    S4EWNX0M123456'
    out = redact(text, [])
    for private in ("2234567000123", "ABC123", "WCC7K0AAAAAA", "S4EWNX0M123456"):
        assert private not in out, private
    assert '"model": "EAP610"' in out


def test_redact_replaces_public_addresses_and_keeps_private_ones_and_versions():
    text = 'gateway 73.162.10.44 via 192.168.1.1, dns 10.0.0.2, again 73.162.10.44, "controllerVer": "5.15.24.21", mask 255.255.255.0, lo 127.0.0.1'
    out = redact(text, [])
    assert "73.162.10.44" not in out
    assert out.count("203.0.113.1") == 2
    for kept in ("192.168.1.1", "10.0.0.2", '"controllerVer": "5.15.24.21"', "255.255.255.0", "127.0.0.1"):
        assert kept in out, kept


# ---- The recording hooks ---------------------------------------------------


@pytest.fixture
def recorded(monkeypatch):
    got = []
    monkeypatch.setattr(net, "_recorder", lambda name, text: got.append((name, text)))
    return got


def test_nothing_is_recorded_unless_asked():
    net.record("GET /x", "body")  # no recorder set: must simply do nothing
    assert net._recorder is None


def test_http_answers_are_recorded(recorded):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"hello": "world"}))
    with net.client(fake_ctx(), "http://example.test", transport=transport) as c:
        assert c.get("/api/thing", params={"page": 1}).json() == {"hello": "world"}  # the answer is still readable afterwards
    assert recorded == [("GET /api/thing", '{"hello":"world"}')]


def test_ssh_output_is_recorded(recorded):
    class Channel:
        def recv_exit_status(self):
            return 0

    class Out:
        channel = Channel()

        def read(self):
            return b"@@cpu\n1 2 3\n"

    class Conn:
        def exec_command(self, command, timeout=60):
            return None, Out(), Out()

    assert net.ssh_run(fake_ctx(), Conn(), "echo @@cpu; sysctl x") == b"@@cpu\n1 2 3\n"
    assert recorded == [("ssh", "@@cpu\n1 2 3\n")]


# ---- The command -----------------------------------------------------------


class Chatty(FakeModule):
    type = "chatty"
    name = "CHATTY"
    fields = [Field("url", "Address"), Field("password", "Password", "password")]

    def collect(self, ctx):
        self.calls += 1
        net.record("GET /api/auth", '{"sid": "abcdef123456", "note": "pw was ' + ctx.cfg["password"] + '"}')
        net.record("GET /api/devices?page=1", '{"mac": "11:22:33:44:55:66"}')
        if self.error:
            raise self.error
        return [Node()]


@pytest.fixture
def app(app_dir):
    a = App(app_dir, modules={"chatty": Chatty()})
    a.save("chatty", config={"url": "http://x", "password": "swordfish"})
    yield a
    a.stop()


def test_sample_writes_one_cleaned_file_for_each_answer(app):
    (app.config_dir / "samples" / "chatty").mkdir(parents=True)
    (app.config_dir / "samples" / "chatty" / "09-left-over.txt").write_text("old")
    paths = sample.take(app, "chatty")
    assert [p.name for p in paths] == ["01-get-api-auth.txt", "02-get-api-devices-page-1.txt"]
    assert sorted(p.name for p in (app.config_dir / "samples" / "chatty").iterdir()) == [p.name for p in paths]
    first, second = (p.read_text() for p in paths)
    assert "swordfish" not in first and "abcdef123456" not in first
    assert second == '{"mac": "AA:BB:CC:00:00:01"}'
    assert net._recorder is None
    assert app.modules["chatty"].closed == 1


def test_sample_of_a_failing_poll_keeps_what_was_answered(app):
    app.modules["chatty"].error = Problem("The answer was not understood")
    with pytest.raises(Problem, match="not understood"):
        sample.take(app, "chatty")
    assert len(list((app.config_dir / "samples" / "chatty").iterdir())) == 2
    assert net._recorder is None


def test_sample_of_an_unknown_system(app):
    with pytest.raises(KeyError):
        sample.take(app, "nothing")
