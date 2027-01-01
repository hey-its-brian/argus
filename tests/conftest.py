import pytest

from argus.db import DB


@pytest.fixture
def app_dir(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    return d


@pytest.fixture
def db(app_dir):
    d = DB(app_dir / "argus.db")
    yield d
    d.close()
