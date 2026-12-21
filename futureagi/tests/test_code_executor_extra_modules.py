"""CODE_EVAL_EXTRA_MODULES on the code-executor: /health reports listed modules missing from the image.

The variable does not widen what an eval may import (the jail is the boundary and
anything installed in the image is importable). It names the modules an operator's
evals depend on, so a missing one turns /health into a 503 instead of failing evals
one by one later. These tests load the real server.py with falcon stubbed.
"""

import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor"
FALCON = SimpleNamespace(App=mock.Mock, HTTP_503="503 Service Unavailable")


def load_server(monkeypatch, extra_modules=None):
    if extra_modules is None:
        monkeypatch.delenv("CODE_EVAL_EXTRA_MODULES", raising=False)
    else:
        monkeypatch.setenv("CODE_EVAL_EXTRA_MODULES", extra_modules)
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", EXECUTOR / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    spec = importlib.util.spec_from_file_location(
        "executor_extra_modules_under_test", EXECUTOR / "server.py"
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"falcon": FALCON, "egress_guard": guard}):
        spec.loader.exec_module(module)
    return module


def health(server):
    resp = SimpleNamespace(status="200 OK", media=None)
    server.HealthResource().on_get(None, resp)
    return resp


@pytest.fixture
def network_ok(monkeypatch):
    def apply(server):
        monkeypatch.setattr(server, "_prepare_network", lambda: None)
        return server

    return apply


def test_unset_or_blank_reports_nothing_and_health_is_ok(monkeypatch, network_ok):
    for value in (None, "", "  ,  "):
        server = network_ok(load_server(monkeypatch, value))
        assert server._MISSING_EXTRA_MODULES == []
        resp = health(server)
        assert resp.status == "200 OK"
        assert resp.media["status"] == "ok"


def test_installed_modules_keep_health_ok(monkeypatch, network_ok):
    server = network_ok(load_server(monkeypatch, "json, email.mime, json"))
    assert server._MISSING_EXTRA_MODULES == []
    assert health(server).media["status"] == "ok"


def test_missing_dotted_and_invalid_names_are_reported(monkeypatch):
    server = load_server(
        monkeypatch,
        "json, nonexistent_pkg_xyz, nonexistent_pkg_xyz.sub, bad-name, _thread, a..b",
    )
    assert server._MISSING_EXTRA_MODULES == [
        "nonexistent_pkg_xyz",
        "nonexistent_pkg_xyz.sub",
        "bad-name",
        "_thread",
        "a..b",
    ]


def test_parent_package_that_fails_to_import_is_missing_not_a_boot_crash(
    monkeypatch, tmp_path
):
    pkg = tmp_path / "broken_parent_pkg_xyz"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise RuntimeError('broken on import')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "broken_parent_pkg_xyz", raising=False)

    server = load_server(monkeypatch, "broken_parent_pkg_xyz.sub")

    assert server._MISSING_EXTRA_MODULES == ["broken_parent_pkg_xyz.sub"]


def test_missing_module_makes_health_503(monkeypatch, network_ok):
    server = network_ok(load_server(monkeypatch, "json, nonexistent_pkg_xyz.sub"))
    resp = health(server)
    assert resp.status == "503 Service Unavailable"
    assert resp.media == {
        "status": "error",
        "missing_extra_modules": ["nonexistent_pkg_xyz.sub"],
    }


def test_network_refusal_still_answers_first(monkeypatch):
    server = load_server(monkeypatch, "nonexistent_pkg_xyz")
    refusal = {"status": "error", "code": "egress_failed"}
    monkeypatch.setattr(server, "_prepare_network", lambda: refusal)
    resp = health(server)
    assert resp.status == "503 Service Unavailable"
    assert resp.media == refusal


def test_boot_logs_the_missing_modules(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="gunicorn.error"):
        load_server(monkeypatch, "json, nonexistent_pkg_xyz")
    lines = [r.getMessage() for r in caplog.records if r.name == "gunicorn.error"]
    assert any(
        "CODE_EVAL_EXTRA_MODULES" in line and "image: nonexistent_pkg_xyz;" in line
        for line in lines
    )


def test_boot_logs_nothing_when_all_modules_are_installed(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="gunicorn.error"):
        load_server(monkeypatch, "json")
    assert not any("CODE_EVAL_EXTRA_MODULES" in r.getMessage() for r in caplog.records)


def test_executor_init_passes_extra_modules_setting():
    source = (EXECUTOR / "executor_init.c").read_text(encoding="utf-8")
    assert 'setting("CODE_EVAL_EXTRA_MODULES", "")' in source


@pytest.mark.parametrize(
    "compose_relpath",
    [
        "docker-compose.yml",
        "docker-compose.distributed.yml",
        "futureagi/docker-compose.yml",
    ],
)
def test_compose_forwards_extra_modules_to_code_executor(compose_relpath):
    doc = yaml.safe_load((ROOT / compose_relpath).read_text(encoding="utf-8"))
    env = doc["services"]["code-executor"].get("environment") or {}
    if isinstance(env, dict):
        assert env.get("CODE_EVAL_EXTRA_MODULES") == "${CODE_EVAL_EXTRA_MODULES:-}"
    else:
        assert "CODE_EVAL_EXTRA_MODULES=${CODE_EVAL_EXTRA_MODULES:-}" in env
