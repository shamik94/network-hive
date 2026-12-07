import pytest

from app import store


@pytest.fixture
def conn(tmp_path):
    c = store.connect(str(tmp_path / "test.db"))
    store.init_db(c)
    yield c
    c.close()
