"""code-executor runs code only for callers with its bearer token.

Every POST /execute must carry `Authorization: Bearer <CODE_EXECUTOR_API_TOKEN>`.
A missing or wrong token gets 401, and a server with no token configured runs
nothing (503). The token never stays in the environment runs could inherit.

server.py imports falcon at module level and the backend venv lacks it, so
the tests load it with a stand-in falcon and drive the resources with small
request/response doubles. (A test that needs the real falcon would only skip
here, and CI refuses unexpected runtime skips.)
"""

import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "futureagi" / "code-executor" / "server.py"
TOKEN = "unit-test-executor-token-0123456789"
RAN = {"status": "success", "data": {"result": 1.0}}


def load_executor(monkeypatch, *, token=None, token_file=None):
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN", raising=False)
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN_FILE", raising=False)
    if token is not None:
        monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", token)
    if token_file is not None:
        monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN_FILE", str(token_file))
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", SERVER.parent / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}):
        spec = importlib.util.spec_from_file_location("api_token_executor", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._prepare_network = lambda: None
    module.threading = types.SimpleNamespace(
        Thread=lambda *a, **k: types.SimpleNamespace(start=lambda: None)
    )
    module._read_self_test = lambda: {
        "failure": None,
        "finished_at": module.time.monotonic(),
    }
    return module


class Request:
    def __init__(self, authorization=None, body=None):
        self.headers = {} if authorization is None else {"AUTHORIZATION": authorization}
        payload = {"code": "def evaluate(**kw): return 1", "input_data": {}}
        self.bounded_stream = mock.Mock()
        self.bounded_stream.read.return_value = json.dumps(body or payload).encode()

    def get_header(self, name):
        return self.headers.get(name.upper())


class Response:
    def __init__(self):
        self.status = "200 OK"
        self.media = None
        self.headers = {}

    def set_header(self, name, value):
        self.headers[name] = value


@pytest.fixture
def runs(monkeypatch):
    """Stand-ins for the launchers: record whether any code was run."""
    started = mock.Mock(return_value=dict(RAN))

    def patch(module):
        for name in (
            "_execute_python_nsjail",
            "_execute_python_fallback",
            "_execute_javascript",
        ):
            monkeypatch.setattr(module, name, started)
        return module

    started.patch = patch
    return started


def post(module, authorization=None):
    resp = Response()
    module.ExecuteResource().on_post(Request(authorization), resp)
    return resp


def test_without_a_configured_token_nothing_runs(monkeypatch, runs):
    executor = runs.patch(load_executor(monkeypatch))

    for header in (None, f"Bearer {TOKEN}", "Bearer "):
        resp = post(executor, header)
        assert resp.status.startswith("503")
        assert resp.media["error"] == "executor_token_unconfigured"
        assert resp.media["status"] == "error"
    runs.assert_not_called()


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer wrong-token",
        f"Bearer {TOKEN}x",
        f"Bearer {TOKEN[:-1]}",
        f"Basic {TOKEN}",
        TOKEN,
        "Bearer töken-☃",
    ],
)
def test_a_missing_or_wrong_token_is_refused(monkeypatch, runs, header):
    executor = runs.patch(load_executor(monkeypatch, token=TOKEN))

    resp = post(executor, header)

    assert resp.status.startswith("401")
    assert resp.media["error"] == "executor_token_invalid"
    assert resp.headers.get("WWW-Authenticate") == "Bearer"
    # The refusal never echoes the configured token.
    assert TOKEN not in json.dumps(resp.media)
    runs.assert_not_called()


@pytest.mark.parametrize(
    "header", [f"Bearer {TOKEN}", f"bearer {TOKEN}", f"  Bearer   {TOKEN}  "]
)
def test_the_right_token_runs_the_code(monkeypatch, runs, header):
    executor = runs.patch(load_executor(monkeypatch, token=TOKEN))

    resp = post(executor, header)

    assert resp.status == "200 OK"
    assert resp.media["status"] == "success"
    assert runs.call_count == 1


def test_the_token_is_compared_in_constant_time(monkeypatch, runs):
    executor = runs.patch(load_executor(monkeypatch, token=TOKEN))
    compare = mock.Mock(wraps=executor.hmac.compare_digest)
    monkeypatch.setattr(executor.hmac, "compare_digest", compare)

    post(executor, f"Bearer {TOKEN}")

    compare.assert_called_once_with(TOKEN.encode(), TOKEN.encode())


def test_the_token_leaves_the_environment(monkeypatch, tmp_path):
    import os

    token_file = tmp_path / "token"
    token_file.write_text("from-file\n")
    executor = load_executor(monkeypatch, token=TOKEN, token_file=token_file)

    # The environment variable wins over the file, and neither is left for a
    # run (nsjail or a fallback child) to inherit.
    assert executor.API_TOKEN == TOKEN
    assert "CODE_EXECUTOR_API_TOKEN" not in os.environ
    assert "CODE_EXECUTOR_API_TOKEN_FILE" not in os.environ
    assert TOKEN not in executor.FALLBACK_ENV.values()


def test_the_token_file_serves_a_scrubbed_environment(monkeypatch, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text(f"{TOKEN}\n")

    assert load_executor(monkeypatch, token_file=token_file).API_TOKEN == TOKEN
    # Unreadable or empty: no token, so the server refuses every run.
    assert load_executor(monkeypatch, token_file=tmp_path / "missing").API_TOKEN == ""
    (tmp_path / "empty").write_text("  \n")
    assert load_executor(monkeypatch, token_file=tmp_path / "empty").API_TOKEN == ""
    assert load_executor(monkeypatch, token="   ").API_TOKEN == ""


def test_health_and_readiness_need_no_token(monkeypatch):
    configured = load_executor(monkeypatch, token=TOKEN)
    resp = Response()
    configured.ReadyResource().on_get(Request(), resp)
    assert resp.status == "200 OK"
    assert resp.media == {"status": "ok", "token_configured": True}
    resp = Response()
    configured.HealthResource().on_get(Request(), resp)
    assert resp.media["status"] == "ok"
    assert resp.media["token_configured"] is True
    assert TOKEN not in json.dumps(resp.media)

    unconfigured = load_executor(monkeypatch)
    resp = Response()
    unconfigured.ReadyResource().on_get(Request(), resp)
    assert resp.status.startswith("503")
    assert resp.media == {
        "status": "executor_token_unconfigured",
        "token_configured": False,
    }
    resp = Response()
    unconfigured.HealthResource().on_get(Request(), resp)
    assert resp.status == "200 OK"
    assert resp.media["token_configured"] is False


def test_the_routes(monkeypatch):
    executor = load_executor(monkeypatch, token=TOKEN)
    routes = {
        call.args[0]: type(call.args[1]).__name__
        for call in executor.app.add_route.call_args_list
    }
    assert routes == {
        "/execute": "ExecuteResource",
        "/health": "HealthResource",
        "/healthz": "HealthResource",
        "/readyz": "ReadyResource",
    }
