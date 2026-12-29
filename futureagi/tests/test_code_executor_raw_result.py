"""The code-executor returns a Python column's own value in raw-result mode.

Dataset Python-code columns send raw_result: true and store main()'s return
value. Eval runs (no raw_result) keep the {result, reason} score envelope. Only
the supervisor confirms raw mode, in a response header; nothing the run prints
can set it.

server.py imports falcon at module level and the backend venv lacks it, so it
is loaded with a stand-in falcon, as tests/test_default_install_packaging.py
does. The fallback runner (no nsjail) runs real, tiny subprocesses.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

CODE_EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor" / "server.py"
TOKEN = "synthetic-raw-result-token-" + "0" * 32


def _load_executor(monkeypatch):
    falcon = types.ModuleType("falcon")

    class App:
        def add_route(self, *args):
            pass

    falcon.App = App
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", CODE_EXECUTOR.parent / "egress_guard.py"
    )
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    monkeypatch.setitem(sys.modules, "falcon", falcon)
    monkeypatch.setitem(sys.modules, "egress_guard", guard)
    monkeypatch.delenv("CODE_EXECUTOR_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("CODE_EXECUTOR_API_TOKEN", TOKEN)
    spec = importlib.util.spec_from_file_location(
        "code_executor_raw_result", CODE_EXECUTOR
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_prepare_network", lambda: None)
    monkeypatch.setattr(module, "_network_command", lambda argv: argv)
    monkeypatch.setattr(module, "FALLBACK_ALLOWED", True)
    monkeypatch.setattr(module, "EVAL_UID", os.getuid())
    monkeypatch.setattr(module, "NSJAIL_AVAILABLE", False)
    return module


@pytest.fixture()
def executor(monkeypatch):
    monkeypatch.delenv("CODE_EXECUTOR_EGRESS_PORTS", raising=False)
    return _load_executor(monkeypatch)


class _Request:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode()
        self.bounded_stream = types.SimpleNamespace(read=lambda: self._raw)

    def get_header(self, name, default=None):
        if name.lower() == "authorization":
            return f"Bearer {TOKEN}"
        return default


class _Response:
    def __init__(self):
        self.status = "200 OK"
        self.media = None
        self.headers: dict[str, str] = {}

    def set_header(self, name, value):
        self.headers[name] = value


def _post(executor, body: dict) -> _Response:
    resp = _Response()
    executor.ExecuteResource().on_post(_Request(body), resp)
    return resp


@pytest.mark.parametrize(
    ("returned", "expected"),
    [
        ("'HI THERE'", "HI THERE"),
        ("42", 42),
        ("{'score': 42, 'label': 'answer'}", {"score": 42, "label": "answer"}),
        ("None", None),
    ],
    ids=["string", "number", "dict", "none"],
)
def test_fallback_raw_result_keeps_the_returned_value(executor, returned, expected):
    result = executor._execute_python_fallback(
        f"def main(**kwargs):\n    return {returned}\n", {}, 10, raw_result=True
    )

    assert dict(result) == {"status": "success", "data": expected}, result
    assert result.fault_category == executor.FAULT_CATEGORY_NONE


def test_fallback_eval_score_contract_unchanged(executor):
    result = executor._execute_python_fallback(
        "def main(**kwargs):\n    return 42\n", {}, 10
    )

    assert dict(result) == {
        "status": "success",
        "data": {"result": 1.0, "reason": "numeric"},
    }, result


def test_raw_mode_without_main_is_a_script_error(executor):
    result = executor._execute_python_fallback("x = 1 + 1\n", {}, 10, raw_result=True)

    assert result["status"] == "error"
    assert result["data"] == "Must define evaluate() or main()"
    assert result.fault_category == executor.FAULT_CATEGORY_SCRIPT


def test_execute_confirms_raw_mode_in_a_header(executor):
    resp = _post(
        executor,
        {
            "code": "def main(**kwargs):\n    return kwargs['question'].upper()\n",
            "input_data": {"question": "hi there"},
            "language": "python",
            "timeout": 10,
            "raw_result": True,
        },
    )

    assert resp.media["status"] == "success", resp.media
    assert resp.media["data"] == "HI THERE"
    assert resp.headers[executor.RESULT_MODE_HEADER] == executor.RESULT_MODE_RAW
    assert "raw_result" not in resp.media


def test_execute_eval_request_gets_no_raw_confirmation(executor):
    resp = _post(
        executor,
        {
            "code": "def main(**kwargs):\n    return 42\n",
            "input_data": {},
            "language": "python",
            "timeout": 10,
        },
    )

    assert resp.media["status"] == "success", resp.media
    assert resp.media["data"] == {"result": 1.0, "reason": "numeric"}
    assert executor.RESULT_MODE_HEADER not in resp.headers


def test_run_output_cannot_forge_the_raw_confirmation(executor):
    # Eval mode: the user's dict lands in data, never in the envelope or headers.
    forged = (
        "def main(**kwargs):\n"
        f"    return {{'score': 1, '{executor.RESULT_MODE_HEADER}': 'raw',"
        " 'raw_result': True}\n"
    )
    resp = _post(
        executor,
        {"code": forged, "input_data": {}, "language": "python", "timeout": 10},
    )

    assert resp.media["status"] == "success", resp.media
    assert executor.RESULT_MODE_HEADER not in resp.headers
    assert "raw_result" not in resp.media


def test_execute_raw_error_gets_no_raw_confirmation(executor):
    resp = _post(
        executor,
        {
            "code": "def main(**kwargs):\n    raise ValueError('boom')\n",
            "input_data": {},
            "language": "python",
            "timeout": 10,
            "raw_result": True,
        },
    )

    assert resp.media["status"] == "error"
    assert "boom" in resp.media["data"]
    assert executor.RESULT_MODE_HEADER not in resp.headers


def test_javascript_code_is_given_the_names_node_gives_a_script_file(executor):
    script = executor._build_js_script("function evaluate() { return 1; }", {})

    names = "require, module, exports, __filename, __dirname"
    assert f"inputData, _MARKER, {names}" in script
    declared = script.split("new Function(", 1)[1].split("'\"use strict\"", 1)[0]
    assert "".join(declared.split()) == (
        "'inputData','__marker','require','module','exports','__filename','__dirname',"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    "code",
    [
        "const crypto = require('crypto');\n"
        "function evaluate(i) {\n"
        "  return crypto.createHash('md5').update(i.text).digest('hex').length === 32;\n"
        "}\n",
        "function evaluate(i) { return i.text === 'a'; }\n"
        "module.exports = { evaluate };\n",
    ],
    ids=["require", "module-exports"],
)
def test_javascript_evaluator_can_use_a_node_module(executor, tmp_path, code):
    # The script itself, as node runs it in the jail. The fallback runner's
    # process limit counts every process of a shared test machine's user.
    script = tmp_path / "run.js"
    script.write_text(executor._build_js_script(code, {"text": "a"}), encoding="utf-8")

    run = subprocess.run(
        [shutil.which("node"), str(script)], capture_output=True, text=True, timeout=30
    )

    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"status": "success", "data": True}


def test_javascript_ignores_raw_result(executor):
    with mock.patch.object(
        executor,
        "_execute_javascript",
        return_value=executor.ExecutorResult(
            {"status": "success", "data": {"result": 1.0, "reason": "bool"}},
            fault_category=executor.FAULT_CATEGORY_NONE,
        ),
    ) as run_js:
        resp = _post(
            executor,
            {
                "code": "function main() { return true; }",
                "input_data": {},
                "language": "javascript",
                "raw_result": True,
            },
        )

    run_js.assert_called_once()
    assert executor.RESULT_MODE_HEADER not in resp.headers
