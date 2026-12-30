from types import SimpleNamespace

import pytest

from conftest import _xdist_base_nodeid
from tfc.settings.xdist_isolation import (
    ISOLATED_WORKER_VARIABLE,
    MAX_XDIST_WORKERS,
    TRAJECTDB_URL_TEMPLATE_VARIABLE,
    isolate_xdist_worker,
    worker_scoped_name,
)
from tfc.tests import trajectdb_schema
from tfc.tests.trajectdb_schema import (
    ALLOW_NONLOCAL_VARIABLE,
    DEFAULT_URL,
    SKIP_VARIABLE,
    STRICT_VARIABLE,
    UnsafeTrajectDbTestTarget,
    apply_schema_for_tests,
)

SERIAL_ENV = {
    "REDIS_URL": "redis://localhost:16379/0",
    "REDIS_LOCK_URL": "redis://localhost:16379/2",
    "TRAJECTDB_URL": "http://localhost:14318",
}


def test_without_a_worker_nothing_changes():
    environ = dict(SERIAL_ENV)

    assert isolate_xdist_worker(environ) is None
    assert environ == SERIAL_ENV
    assert worker_scoped_name("test_x", environ) == "test_x"


def test_a_worker_gets_its_own_redis_db():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": "gw3"}

    assert isolate_xdist_worker(environ) == "gw3"
    assert environ[ISOLATED_WORKER_VARIABLE] == "gw3"
    assert environ["REDIS_URL"] == "redis://localhost:16379/5"
    assert environ["REDIS_LOCK_URL"] == "redis://localhost:16379/5"
    assert worker_scoped_name("test_x", environ) == "test_x_gw3"


def test_workers_share_the_trajectdb_server_unless_the_run_has_one_for_each():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": "gw3"}
    isolate_xdist_worker(environ)
    assert environ["TRAJECTDB_URL"] == SERIAL_ENV["TRAJECTDB_URL"]

    environ = {
        **SERIAL_ENV,
        "PYTEST_XDIST_WORKER": "gw3",
        # As .ci/prepare-trajectdb.sh writes it.
        TRAJECTDB_URL_TEMPLATE_VARIABLE: "http://127.0.0.1:146{index:02}",
    }
    isolate_xdist_worker(environ)
    assert environ["TRAJECTDB_URL"] == "http://127.0.0.1:14603"


def test_isolation_is_applied_once():
    environ = {**SERIAL_ENV, "PYTEST_XDIST_WORKER": "gw0"}
    isolate_xdist_worker(environ)
    # A child process of the worker starts with the worker's environment.
    environ["REDIS_URL"] = "redis://localhost:16379/9"

    assert isolate_xdist_worker(environ) == "gw0"
    assert environ["REDIS_URL"] == "redis://localhost:16379/9"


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


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:14318",
        "http://127.0.0.1:14603",
        "http://[::1]:14318",
        "http://[::ffff:127.0.0.1]:14318",
    ],
)
def test_a_server_on_this_machine_is_a_test_target(url):
    assert trajectdb_schema.test_target({"TRAJECTDB_URL": url}) == url


def test_the_default_target_is_the_test_stacks_server():
    from django.conf import settings

    assert trajectdb_schema.test_target({}) == DEFAULT_URL
    assert DEFAULT_URL == "http://localhost:14318"
    assert "TRAJECTDB_URL" in settings.TRAJECTDB


@pytest.mark.parametrize(
    "url",
    [
        "http://trajectdb:4318",
        "https://trajectdb.example.com",
        "http://10.0.0.4:4318",
        "http://127.0.0.1.example.com:4318",
        "http://localhost.example.com",
        "http://localhost@db.example.com:4318",
        "not a url",
    ],
)
def test_another_host_is_refused_before_anything_is_sent(monkeypatch, url):
    monkeypatch.setattr(trajectdb_schema, "_is_ready", pytest.fail)

    with pytest.raises(UnsafeTrajectDbTestTarget):
        apply_schema_for_tests({"TRAJECTDB_URL": url, STRICT_VARIABLE: "1"})


def test_a_disposable_server_on_another_host_can_be_allowed():
    url = "http://test-trajectdb:4318"

    assert (
        trajectdb_schema.test_target({"TRAJECTDB_URL": url, ALLOW_NONLOCAL_VARIABLE: "1"})
        == url
    )


def test_a_run_without_a_server_goes_on_unless_it_must_have_one(monkeypatch, capsys):
    monkeypatch.setattr(trajectdb_schema, "_is_ready", lambda url: False)

    assert apply_schema_for_tests({}) is False
    assert "no server answers" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="no server answers"):
        apply_schema_for_tests({STRICT_VARIABLE: "true"})


def test_a_failed_apply_is_an_error_only_in_a_strict_run(monkeypatch, capsys):
    from tracer.services.trajectdb import apply_schema

    monkeypatch.setattr(trajectdb_schema, "_is_ready", lambda url: True)

    def refuse(self, **kwargs):
        raise apply_schema.TrajectDBError("schema drift for 002_core_tables.sql")

    monkeypatch.setattr(apply_schema.SchemaApplier, "apply", refuse)

    assert apply_schema_for_tests({}) is False
    assert "schema drift" in capsys.readouterr().err
    with pytest.raises(apply_schema.TrajectDBError):
        apply_schema_for_tests({STRICT_VARIABLE: "1"})


def test_the_apply_can_be_left_out(monkeypatch):
    monkeypatch.setattr(trajectdb_schema, "_is_ready", pytest.fail)

    assert apply_schema_for_tests({SKIP_VARIABLE: "1"}) is False
