"""Contract tests for the minimal code-executor /health response payload."""

import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"
TOKEN = "unit-test-health-payload-token-0123456789"


def _load_executor(monkeypatch, *, token=None):
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN_FILE", raising=False)
    if token is not None:
        monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", token)
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", SERVER.parent / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}):
        spec = importlib.util.spec_from_file_location("health_payload_executor", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._prepare_network = lambda: None
    return module


class _Response:
    def __init__(self):
        self.status = "200 OK"
        self.media = None


OMITTED = ("nsjail", "python", "egress_ports", "network_isolated")


@pytest.mark.parametrize(
    ("node_path", "node"), [(None, False), ("/usr/local/bin/node", True)]
)
def test_health_returns_status_token_and_node_flag(monkeypatch, node_path, node):
    configured = _load_executor(monkeypatch, token=TOKEN)
    monkeypatch.setattr(configured, "NODE_PATH", node_path)
    resp = _Response()
    configured.HealthResource().on_get(None, resp)

    assert resp.status == "200 OK"
    assert resp.media == {"status": "ok", "node": node, "token_configured": True}
    assert isinstance(resp.media["node"], bool)
    for omitted in OMITTED:
        assert omitted not in resp.media
    assert "/" not in json.dumps(resp.media)


def test_health_without_token_returns_minimal_payload(monkeypatch):
    unconfigured = _load_executor(monkeypatch, token=None)
    monkeypatch.setattr(unconfigured, "NODE_PATH", "/usr/bin/node")
    resp = _Response()
    unconfigured.HealthResource().on_get(None, resp)

    assert resp.status == "200 OK"
    assert resp.media == {"status": "ok", "node": True, "token_configured": False}
    assert set(resp.media) == {"status", "node", "token_configured"}
