import pytest

from argus import modules
from argus.modules.base import Field, Module

from .helpers import FakeModule, fake_ctx


def test_rate_needs_two_readings():
    ctx = fake_ctx()
    assert ctx.rate("rx", 1000, 10.0) is None


def test_rate_is_per_second():
    ctx = fake_ctx()
    ctx.rate("rx", 1000, 10.0)
    assert ctx.rate("rx", 4000, 40.0) == 100.0


def test_rate_ignores_counter_going_backwards():
    ctx = fake_ctx()
    ctx.rate("rx", 1000, 10.0)
    ctx.rate("rx", 4000, 40.0)
    assert ctx.rate("rx", 50, 70.0) is None
    assert ctx.rate("rx", 350, 100.0) == 10.0


def test_rate_ignores_zero_elapsed():
    ctx = fake_ctx()
    ctx.rate("rx", 1000, 10.0)
    assert ctx.rate("rx", 2000, 10.0) is None


def test_rate_keeps_keys_apart():
    ctx = fake_ctx()
    ctx.rate("rx", 0, 0.0)
    ctx.rate("tx", 0, 0.0)
    assert ctx.rate("rx", 300, 30.0) == 10.0
    assert ctx.rate("tx", 30, 30.0) == 1.0


def test_missing_lists_required_empty_fields():
    class M(Module):
        type = "m"
        fields = [
            Field("url", "Address", required=True),
            Field("user", "User name", required=True, when={"auth": True}),
            Field("note", "Note"),
        ]

    assert M().missing({"url": "", "auth": False}) == ["Address"]
    assert M().missing({"url": "http://x", "auth": True, "user": ""}) == ["User name"]
    assert M().missing({"url": "http://x", "auth": False}) == []


def test_load_finds_no_duplicate_types_in_the_real_modules():
    found = modules.load()
    assert all(m.type == key for key, m in found.items())


def test_index_rejects_duplicate_type():
    with pytest.raises(RuntimeError, match="fake"):
        modules.index([FakeModule(), FakeModule()])
