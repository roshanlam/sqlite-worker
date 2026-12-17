import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlite_worker import SqliteWorker  # noqa: E402


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def db(db_path):
    worker = SqliteWorker(db_path)
    worker.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
    yield worker
    worker.close()


@pytest.fixture(params=["file", "memory"])
def any_db(request, tmp_path):
    """The same behaviour is expected with and without the WAL read pool."""
    name = str(tmp_path / "any.db") if request.param == "file" else ":memory:"
    worker = SqliteWorker(name)
    worker.run("CREATE TABLE t (id INTEGER PRIMARY KEY, v)")
    yield worker
    worker.close()
