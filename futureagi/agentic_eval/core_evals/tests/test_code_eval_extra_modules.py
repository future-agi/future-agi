"""Tests for CODE_EVAL_EXTRA_MODULES allowlist extension and executor health check."""

import importlib
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_utils import sandbox

SANDBOX_MODULE = "agentic_eval.core_evals.fi_utils.sandbox"
EXECUTOR_SERVER_PATH = (
    Path(__file__).resolve().parents[3] / "code-executor" / "server.py"
)


def _load_executor_server(monkeypatch, *, extra_modules: str = ""):
    if extra_modules:
        monkeypatch.setenv("CODE_EVAL_EXTRA_MODULES", extra_modules)
    else:
        monkeypatch.delenv("CODE_EVAL_EXTRA_MODULES", raising=False)
    stubs = {
        "falcon": SimpleNamespace(
            HTTP_503="503 Service Unavailable",
            App=lambda *args, **kwargs: SimpleNamespace(
                add_route=lambda *a, **kw: None
            ),
        ),
        "egress_guard": SimpleNamespace(
            EVAL_UID=65534,
            verify_egress=lambda *args, **kwargs: None,
        ),
    }
    spec = importlib.util.spec_from_file_location(
        "code_executor_server_extra_modules_test", EXECUTOR_SERVER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


def test_sandbox_real_import_with_and_without_extra_modules(monkeypatch):
    """Importing the real sandbox module works without NameError and applies extra modules."""
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    try:
        monkeypatch.delenv("CODE_EVAL_EXTRA_MODULES", raising=False)
        reloaded = importlib.reload(importlib.import_module(SANDBOX_MODULE))
        assert reloaded.CODE_EVAL_EXTRA_MODULES == ()
        assert "yaml" not in reloaded.SAFE_MODULES

        monkeypatch.setenv("CODE_EVAL_EXTRA_MODULES", "yaml")
        reloaded = importlib.reload(reloaded)
        assert reloaded.CODE_EVAL_EXTRA_MODULES == ("yaml",)
        assert "yaml" in reloaded.SAFE_MODULES
    finally:
        monkeypatch.delenv("CODE_EVAL_EXTRA_MODULES", raising=False)
        importlib.reload(importlib.import_module(SANDBOX_MODULE))


def test_parse_empty_or_none(monkeypatch):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    assert sandbox.parse_extra_safe_modules(None) == ()
    assert sandbox.parse_extra_safe_modules("") == ()
    assert sandbox.parse_extra_safe_modules("   ,  ") == ()


def test_parse_valid_modules_and_logs_warning(monkeypatch):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    with mock.patch.object(sandbox.logger, "warning") as warn_mock:
        res = sandbox.parse_extra_safe_modules("yaml, bs4.builder, yaml")
    assert res == ("yaml", "bs4.builder")
    warn_mock.assert_called_once_with(
        "code_eval_extra_modules_enabled", modules=["yaml", "bs4.builder"]
    )


@pytest.mark.parametrize(
    "bad_name",
    [
        "_private",
        "_thread",
        "_posixsubprocess",
        ".leading_dot",
        "mod.*",
        "123numeric",
        "a..b",
        "a-b",
        "foo bar",
    ],
)
def test_parse_rejects_invalid_module_names(monkeypatch, bad_name):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    with pytest.raises(ValueError, match="Invalid module name"):
        sandbox.parse_extra_safe_modules(bad_name)


def test_every_denied_root_and_dotted_child_is_refused(monkeypatch):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    for root in sandbox._DENIED_EXTRA_MODULE_ROOTS:
        with pytest.raises(ValueError, match="deny-list"):
            sandbox.parse_extra_safe_modules(root)
        with pytest.raises(ValueError, match="deny-list"):
            sandbox.parse_extra_safe_modules(f"{root}.submodule")


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV", "dev", " us "])
def test_cloud_deployment_refuses_extra_modules(monkeypatch, deployment):
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)
    with pytest.raises(ValueError, match="self-hosted"):
        sandbox.parse_extra_safe_modules("yaml")


@pytest.mark.parametrize("deployment", ["", "false", "self-hosted"])
def test_self_hosted_deployment_allows_extra_modules(monkeypatch, deployment):
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)
    assert sandbox.parse_extra_safe_modules("yaml") == ("yaml",)


def test_executor_check_extra_modules_handles_missing_dotted_and_invalid(monkeypatch):
    server = _load_executor_server(
        monkeypatch,
        extra_modules="json, nonexistent_pkg_xyz, nonexistent_pkg_xyz.sub, bad-name",
    )
    assert server._MISSING_EXTRA_MODULES == [
        "nonexistent_pkg_xyz",
        "nonexistent_pkg_xyz.sub",
        "bad-name",
    ]


def test_executor_health_preserves_network_refusal_and_reports_missing_modules(
    monkeypatch,
):
    server = _load_executor_server(monkeypatch, extra_modules="nonexistent_pkg_xyz.sub")
    health = server.HealthResource()

    # Network refusal takes precedence and returns 503.
    resp_net = SimpleNamespace(status=None, media=None)
    monkeypatch.setattr(
        server, "_prepare_network", lambda: {"status": "error", "code": "egress_failed"}
    )
    health.on_get(None, resp_net)
    assert resp_net.status == "503 Service Unavailable"
    assert resp_net.media == {"status": "error", "code": "egress_failed"}

    # When network policy succeeds, missing extra modules returns 503.
    resp_mod = SimpleNamespace(status=None, media=None)
    monkeypatch.setattr(server, "_prepare_network", lambda: None)
    health.on_get(None, resp_mod)
    assert resp_mod.status == "503 Service Unavailable"
    assert resp_mod.media == {
        "status": "error",
        "missing_extra_modules": ["nonexistent_pkg_xyz.sub"],
    }
