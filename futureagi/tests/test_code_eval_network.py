"""Code evals run with network access only when the deployment and the
organization allow it (CODE_EXECUTOR_NETWORK on the executor, CODE_EVAL_NETWORK
and its per-organization lists on the backend). On by default, as before."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import socket
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CODE_EXECUTOR = ROOT / "futureagi" / "code-executor" / "server.py"


def _load_executor(monkeypatch):
    # server.py imports falcon at module level; the backend venv lacks it.
    falcon = types.ModuleType("falcon")

    class App:
        def add_route(self, *args):
            pass

    falcon.App = App
    monkeypatch.setitem(sys.modules, "falcon", falcon)
    spec = importlib.util.spec_from_file_location("code_executor_server", CODE_EXECUTOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def executor(monkeypatch):
    monkeypatch.delenv("CODE_EXECUTOR_NETWORK", raising=False)
    monkeypatch.delenv("CODE_EXECUTOR_EGRESS_PORTS", raising=False)
    return _load_executor(monkeypatch)


def _landlock_abi() -> int:
    if not sys.platform.startswith("linux"):
        return 0
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc.syscall(ctypes.c_long(444), None, ctypes.c_long(0), ctypes.c_long(1))


CONNECT_PROBE = """
import errno, socket
def evaluate(port, **kwargs):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
        outcome = "connected"
    except OSError as e:
        outcome = errno.errorcode.get(e.errno, str(e))
    return {"result": 1.0, "reason": outcome}
"""


class _Request:
    def __init__(self, body: dict):
        self.bounded_stream = types.SimpleNamespace(
            read=lambda: json.dumps(body).encode()
        )


class _Response:
    media = None


# --- the executor -------------------------------------------------------------


def test_network_is_on_by_default(executor):
    assert executor.NETWORK_ALLOWED is True
    response = _Response()
    executor.HealthResource().on_get(None, response)
    assert response.media["network"] is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", " FALSE "])
def test_the_server_setting_turns_network_off(monkeypatch, value):
    monkeypatch.setenv("CODE_EXECUTOR_NETWORK", value)
    assert _load_executor(monkeypatch).NETWORK_ALLOWED is False


@pytest.mark.parametrize("language", ["python", "javascript"])
@pytest.mark.parametrize(("network", "flagged"), [(True, True), (False, False)])
def test_nsjail_shares_the_network_only_when_allowed(
    executor, monkeypatch, language, network, flagged
):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return types.SimpleNamespace(
            stdout='{"status": "success", "data": 1}', stderr="", returncode=0
        )

    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", True)
    monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/bin/nsjail")
    monkeypatch.setattr(executor, "NODE_PATH", "/usr/bin/node")
    monkeypatch.setattr(executor.subprocess, "run", run)
    monkeypatch.setattr(executor.os, "makedirs", lambda *a, **k: None)
    # The module looks up open() in its own globals first.
    monkeypatch.setattr(executor, "open", lambda *a, **k: _NullFile(), raising=False)
    monkeypatch.setattr(executor.os, "remove", lambda path: None)

    if language == "python":
        executor._execute_python_nsjail("def evaluate(): return 1", {}, 5, network)
    else:
        executor._execute_javascript("function evaluate(){return 1}", {}, 5, network)

    [cmd] = commands
    assert ("-N" in cmd) is flagged


class _NullFile:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def write(self, data):
        return len(data)


@pytest.mark.parametrize(
    ("server", "requested", "expected"),
    [
        (True, None, True),
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, None, False),
    ],
)
def test_the_request_can_only_narrow_the_server_setting(
    executor, monkeypatch, server, requested, expected
):
    seen = []
    monkeypatch.setattr(executor, "NETWORK_ALLOWED", server)
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)
    monkeypatch.setattr(
        executor,
        "_execute_python_fallback",
        lambda code, data, timeout, network: (
            seen.append(network) or {"status": "success", "data": 1}
        ),
    )
    body = {"code": "def evaluate(): return 1"}
    if requested is not None:
        body["network"] = requested
    response = _Response()

    executor.ExecuteResource().on_post(_Request(body), response)

    assert seen == [expected]
    assert response.media["network"] is expected


def test_a_fallback_without_landlock_refuses_a_run_with_network_off(
    executor, monkeypatch
):
    monkeypatch.setattr(executor, "LANDLOCK_TCP_RULES", False)
    result = executor._execute_python_fallback(
        "def evaluate(): return 1", {}, 5, network=False
    )
    assert result == {"status": "error", "data": executor.NETWORK_OFF_UNENFORCEABLE}


@pytest.mark.parametrize(
    ("network", "landlock", "expected"),
    [
        (True, True, "80,443"),
        (True, False, "-"),
        (False, True, "none"),
        (False, False, None),
    ],
)
def test_the_fallback_launcher_gets_the_right_port_list(
    executor, monkeypatch, network, landlock, expected
):
    monkeypatch.setattr(executor, "LANDLOCK_TCP_RULES", landlock)
    assert executor._launcher_ports(network) == expected


@pytest.mark.skipif(
    _landlock_abi() < 4, reason="needs Landlock's TCP rules (Linux 6.7+)"
)
def test_a_socket_connect_fails_with_network_off_and_works_with_it_on(monkeypatch):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        monkeypatch.setenv("CODE_EXECUTOR_EGRESS_PORTS", str(port))
        monkeypatch.delenv("CODE_EXECUTOR_NETWORK", raising=False)
        executor = _load_executor(monkeypatch)

        on = executor._execute_python_fallback(CONNECT_PROBE, {"port": port}, 10, True)
        off = executor._execute_python_fallback(
            CONNECT_PROBE, {"port": port}, 10, False
        )

    assert on["status"] == "success", on
    assert on["data"]["reason"] == "connected"
    assert off["status"] == "success", off
    assert off["data"]["reason"] == "EACCES"


# --- the backend --------------------------------------------------------------


@pytest.mark.parametrize(
    ("default", "enabled", "disabled", "org", "expected"),
    [
        (True, "", "", "org-1", True),
        (True, "", "org-1", "org-1", False),
        (True, "", "org-2", "org-1", True),
        (False, "", "", "org-1", False),
        (False, "org-1", "", "org-1", True),
        (False, " org-9 , org-1 ", "", "org-1", True),
        (False, "org-1", "org-1", "org-1", False),
        (True, "", "org-1", None, True),
    ],
)
def test_backend_setting_and_per_organization_overrides(
    settings, default, enabled, disabled, org, expected
):
    from agentic_eval.core_evals.fi_utils.sandbox import code_eval_network_allowed

    settings.CODE_EVAL_NETWORK = default
    settings.CODE_EVAL_NETWORK_ENABLED_ORGS = enabled
    settings.CODE_EVAL_NETWORK_DISABLED_ORGS = disabled
    if org is None:
        from tfc.middleware.workspace_context import clear_workspace_context

        clear_workspace_context()
    assert code_eval_network_allowed(org) is expected


def test_the_backend_sends_the_organizations_setting_and_explains_failures(
    settings, monkeypatch
):
    from agentic_eval.core_evals.fi_utils import sandbox

    settings.CODE_EVAL_NETWORK = False
    sent = []

    class _Answer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json.dumps(
                {"status": "error", "data": "Runtime error: URLError", "network": False}
            ).encode()

    def urlopen(request, timeout):
        sent.append(json.loads(request.data))
        return _Answer()

    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://executor.test")
    monkeypatch.setattr(sandbox.urllib.request, "urlopen", urlopen)

    result = sandbox._call_executor_service("def evaluate(): ...", {}, "python", 5)

    assert sent[0]["network"] is False
    assert result["data"].startswith("Runtime error: URLError")
    assert sandbox.NETWORK_OFF_NOTICE in result["data"]


def test_the_notice_is_not_added_when_network_is_on(settings, monkeypatch):
    from agentic_eval.core_evals.fi_utils import sandbox

    class _Answer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json.dumps(
                {"status": "error", "data": "Runtime error", "network": True}
            ).encode()

    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://executor.test")
    monkeypatch.setattr(sandbox.urllib.request, "urlopen", lambda r, timeout: _Answer())

    result = sandbox._call_executor_service("def evaluate(): ...", {}, "python", 5)

    assert result["data"] == "Runtime error"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("1", True),
        (" YES ", True),
        ("on", True),
        ("", True),
        ("false", False),
        ("0", False),
        ("No", False),
        ("off", False),
    ],
)
def test_the_backend_setting_is_read_strictly(settings, value, expected):
    from agentic_eval.core_evals.fi_utils.sandbox import code_eval_network_allowed

    settings.CODE_EVAL_NETWORK = value
    settings.CODE_EVAL_NETWORK_ENABLED_ORGS = ""
    settings.CODE_EVAL_NETWORK_DISABLED_ORGS = ""
    assert code_eval_network_allowed("org-1") is expected


@pytest.mark.parametrize("value", ["flase", "disabled", "true,", "none"])
def test_an_unknown_backend_setting_turns_network_off(settings, value):
    from structlog.testing import capture_logs

    from agentic_eval.core_evals.fi_utils.sandbox import code_eval_network_allowed

    settings.CODE_EVAL_NETWORK = value
    settings.CODE_EVAL_NETWORK_ENABLED_ORGS = ""
    settings.CODE_EVAL_NETWORK_DISABLED_ORGS = ""
    with capture_logs() as logs:
        allowed = code_eval_network_allowed("org-1")

    assert allowed is False
    assert "code_eval_network_setting_invalid" in [
        entry["event"] for entry in logs if entry["log_level"] == "warning"
    ]


def test_the_backend_knows_the_executors_network_off_text(executor):
    # custom_code_eval shows a setup error only when it knows its exact text.
    from agentic_eval.core_evals.fi_utils import sandbox

    assert (
        executor.NETWORK_OFF_UNENFORCEABLE == sandbox.EXECUTOR_NETWORK_OFF_UNENFORCEABLE
    )
    assert sandbox.EXECUTOR_NETWORK_OFF_UNENFORCEABLE in sandbox.SETUP_ERROR_MESSAGES
