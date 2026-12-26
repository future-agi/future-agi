from types import SimpleNamespace

import pytest

from conftest import (
    UnsafeClickHouseTestTarget,
    _reset_xdist_worker_ch_database,
    _xdist_base_nodeid,
)
from tfc.settings.xdist_isolation import (
    BASE_CH_DATABASE_VARIABLE,
    MAX_XDIST_WORKERS,
    isolate_xdist_worker,
    worker_neutral_param_id,
    worker_scoped_name,
)

SERIAL_ENV = {
    "CH_DATABASE": "test_tfc",
    "CH25_DATABASE": "test_tfc",
    "REDIS_URL": "redis://localhost:16379/0",
    "REDIS_LOCK_URL": "redis://localhost:16379/2",
}


def test_without_a_worker_nothing_changes():
    environ = dict(SERIAL_ENV)

    assert isolate_xdist_worker(environ) is None
    assert environ == SERIAL_ENV
    assert worker_scoped_name("test_x", environ) == "test_x"


def test_a_worker_gets_its_own_clickhouse_database_and_redis_db():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": "gw3"}

    assert isolate_xdist_worker(environ) == "gw3"
    assert environ["CH_DATABASE"] == environ["CH25_DATABASE"] == "test_tfc_gw3"
    assert environ[BASE_CH_DATABASE_VARIABLE] == "test_tfc"
    assert environ["REDIS_URL"] == "redis://localhost:16379/5"
    assert environ["REDIS_LOCK_URL"] == "redis://localhost:16379/5"
    assert environ["CH_USE_REPLICATED_ENGINES"] == "false"
    assert worker_scoped_name("test_x", environ) == "test_x_gw3"


def test_isolation_is_applied_once():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": "gw0"}
    isolate_xdist_worker(environ)
    first = dict(environ)

    isolate_xdist_worker(environ)

    assert environ == first


@pytest.mark.parametrize(
    "worker,db", [("gw0", 1), ("gw1", 3), ("gw13", 15), ("gw14", 16), ("gw31", 33)]
)
def test_each_worker_has_its_own_redis_db(worker, db):
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": worker}

    isolate_xdist_worker(environ)

    assert environ["REDIS_URL"] == f"redis://localhost:16379/{db}"


def test_a_worker_past_the_redis_dbs_is_refused():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": f"gw{MAX_XDIST_WORKERS}"}

    with pytest.raises(RuntimeError, match="max-worker-restart"):
        isolate_xdist_worker(environ)


def test_param_ids_name_the_base_database_on_every_worker(monkeypatch):
    sql = "SOURCE(CLICKHOUSE(DB 'test_tfc_gw2'))"
    monkeypatch.delenv(BASE_CH_DATABASE_VARIABLE, raising=False)
    assert worker_neutral_param_id(sql) is None

    monkeypatch.setenv(BASE_CH_DATABASE_VARIABLE, "test_tfc")
    monkeypatch.setenv("CH_DATABASE", "test_tfc_gw2")
    assert worker_neutral_param_id(sql) == "SOURCE(CLICKHOUSE(DB 'test_tfc'))"
    assert worker_neutral_param_id(3) is None


def test_an_unknown_worker_id_is_refused():
    with pytest.raises(RuntimeError):
        isolate_xdist_worker({"PYTEST_XDIST_WORKER": "node-a"})


class _Item:
    def __init__(self, nodeid, *groups):
        self.nodeid = nodeid
        self._marks = [SimpleNamespace(args=(g,), kwargs={}) for g in groups]

    def iter_markers(self, name):
        return iter(self._marks)


@pytest.mark.parametrize(
    "item,base",
    [
        (_Item("a.py::test_x@serial", "serial"), "a.py::test_x"),
        (_Item("a.py::test_x[p@q]@serial", "serial"), "a.py::test_x[p@q]"),
        (_Item("a.py::test_x@serial_x", "x", "serial"), "a.py::test_x"),
        (_Item("dir@1/a.py::test_x"), "dir@1/a.py::test_x"),
    ],
)
def test_the_loadgroup_suffix_is_removed_from_node_ids(item, base):
    assert _xdist_base_nodeid(item) == base


def test_a_worker_never_resets_a_database_on_another_port(monkeypatch):
    monkeypatch.delenv("FI_SKIP_CH25_SCHEMA_APPLY", raising=False)
    monkeypatch.setenv("CH_DATABASE", "test_tfc_gw0")
    monkeypatch.setenv("CH25_DATABASE", "test_tfc_gw0")
    monkeypatch.setenv("CH25_HOST", "localhost")
    monkeypatch.setenv("FI_CH_TEST_SIDECAR_HTTP_PORT", "18123")
    monkeypatch.setenv("CH25_HTTP_PORT", "18233")

    with pytest.raises(UnsafeClickHouseTestTarget, match="port 18233"):
        _reset_xdist_worker_ch_database(recreate=False)
