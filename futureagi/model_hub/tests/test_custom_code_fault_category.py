"""Producer-owned fault categories and selected-code provenance for code evals.

Covers both the HTTP code-executor service path and the local fallback path:
- supervisor-owned fault categories independent of child stdout;
- process/resource status (including parseable stdout with nonzero exit);
- wrapper, preparation, serialization, timeout, OOM, transport and malformed
  failures staying at ERROR;
- selected-code provenance keeping copied-system templates at ERROR;
- confirmed user script faults (compile, runtime, skip, bad-return envelopes)
  logging at WARNING with failed-call persistence, narrow public errors, and
  no raw payload leakage;
- valid False and 0 results succeeding cleanly.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import signal
import subprocess
import sys
import types
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml
from rest_framework import status
from structlog.testing import capture_logs

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval
from agentic_eval.core_evals.fi_utils import sandbox
from agentic_eval.core_evals.fi_utils.exceptions import (
    CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE,
    CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
    CODE_EVAL_USER_SCRIPT_SKIP_PUBLIC_MESSAGE,
    CodeEvalUserScriptError,
)
from agentic_eval.core_evals.fi_utils.fi_code_execution import CodeExecution
from evaluations.engine.instance import (
    create_eval_instance,
    resolve_custom_code_spec,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.utils import evals as evals_module
from tfc.constants.api_calls import APICallStatusChoices

ROOT = Path(__file__).resolve().parents[3]
EXECUTOR_SERVER = ROOT / "futureagi" / "code-executor" / "server.py"
CONTAINS_YAML = (
    ROOT / "futureagi" / "model_hub" / "system_evals" / "function" / "contains.yaml"
)

PAYLOAD_MARKER = "synthetic-sensitive-payload-marker-7391"
ERROR_MARKER = "synthetic-script-error-secret-4821"
USER_PY_CODE = (
    "def evaluate(output, **kwargs):\n"
    f"    raise ValueError('bad user input: {ERROR_MARKER}')\n"
)
USER_JS_CODE = (
    "function evaluate(d) {\n"
    f"    throw new Error('js user boom: {ERROR_MARKER}');\n"
    "}\n"
)


def _load_executor_server():
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    falcon.HTTP_503 = "503 Service Unavailable"
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", EXECUTOR_SERVER.parent / "egress_guard.py"
    )
    assert guard_spec is not None and guard_spec.loader is not None
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}):
        spec = importlib.util.spec_from_file_location(
            "code_executor_fault_category_server", EXECUTOR_SERVER
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._prepare_network = lambda: None
    module._network_command = lambda argv: argv
    module.FALLBACK_ALLOWED = True
    module.EVAL_UID = os.getuid()
    return module


def _call_execute_resource(executor, body: bytes):
    token = executor.API_TOKEN or "test-executor-token"

    class Request:
        @staticmethod
        def get_header(name: str) -> str | None:
            if name.lower() == "authorization":
                return f"Bearer {token}"
            return None

        class bounded_stream:
            @staticmethod
            def read():
                return body

    class Response:
        def __init__(self):
            self.media = None
            self.headers: dict[str, str] = {}

        def set_header(self, name: str, value: str) -> None:
            self.headers[name] = value

    resp = Response()
    previous_token = executor.API_TOKEN
    executor.API_TOKEN = token
    try:
        executor.ExecuteResource().on_post(Request, resp)
    finally:
        executor.API_TOKEN = previous_token
    return resp


def _mock_service_response(
    monkeypatch,
    settings,
    payload: dict,
    *,
    fault_category: str | None = None,
    language: str | None = None,
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = False
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor:8060")
    opener = mock.MagicMock()
    body = json.dumps(payload).encode()
    headers: dict[str, str] = {}
    if fault_category is not None:
        headers[sandbox.FAULT_CATEGORY_HEADER] = fault_category
    if language is not None:
        headers[sandbox.FAULT_LANGUAGE_HEADER] = language
    resp = opener.return_value.__enter__.return_value
    resp.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]
    resp.headers = headers
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    return opener


def _record_call_rows(monkeypatch):
    rows: list[SimpleNamespace] = []

    def _record(organization, api_call_type, config=None, **_kwargs):
        row = SimpleNamespace(
            log_id="log-code-eval",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=mock.MagicMock(),
        )
        rows.append(row)
        return row

    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", _record)
    return rows


def _make_template(
    user,
    workspace,
    *,
    name: str,
    owner: str = OwnerChoices.USER.value,
    code: str | None = USER_PY_CODE,
    language: str | None = None,
    extra_config: dict | None = None,
):
    cfg: dict = {
        "output": "Pass/Fail",
        "eval_type_id": "CustomCodeEval",
        "required_keys": ["output"],
    }
    if code is not None:
        cfg["code"] = code
    if language is not None:
        cfg["language"] = language
    if extra_config:
        cfg.update(extra_config)
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=None if owner == OwnerChoices.SYSTEM.value else user.organization,
        workspace=None if owner == OwnerChoices.SYSTEM.value else workspace,
        owner=owner,
        eval_type="code",
        config=cfg,
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _post_playground(auth_client, template):
    return auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"output": PAYLOAD_MARKER},
            "config": {"params": {}},
        },
        format="json",
    )


def _post_test_evaluation(auth_client, template, *, override_code: str = USER_PY_CODE):
    return auth_client.post(
        "/model-hub/test-evaluation/",
        {
            "name": f"{template.name}-test",
            "template_type": "Function",
            "template_id": str(template.id),
            "eval_type_id": "CustomCodeEval",
            "model": "",
            "output_type": "Pass/Fail",
            "required_keys": ["output"],
            "input_data_types": {"output": "text"},
            "config": {
                "mapping": {"output": PAYLOAD_MARKER},
                "config": {"code": override_code},
            },
        },
        format="json",
    )


def _assert_no_raw_payload_in_logs(logs):
    rendered = repr(logs)
    assert PAYLOAD_MARKER not in rendered
    assert ERROR_MARKER not in rendered
    assert not [
        entry
        for entry in logs
        if entry.get("log_level") in {"error", "exception", "critical"}
        and entry.get("exc_info")
    ]


# ---------------------------------------------------------------------------
# 1. Producer contract parity and code-executor/server.py supervisor tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reader", ["executor", "local"])
@pytest.mark.parametrize("status_bytes", [b"", b'{"outcome":"success"}'])
def test_completed_child_status_read_never_waits_for_eof(
    monkeypatch, reader, status_bytes
):
    module = _load_executor_server() if reader == "executor" else sandbox
    read_fd, write_fd = os.pipe()
    original_read = os.read

    def checked_read(fd, length):
        # Fail immediately on a blocking read so a regression cannot hang CI.
        if fd == read_fd:
            assert not os.get_blocking(fd)
        return original_read(fd, length)

    try:
        if status_bytes:
            os.write(write_fd, status_bytes)
        with monkeypatch.context() as patch:
            patch.setattr(os, "read", checked_read)
            assert module._read_status_fd(read_fd) == status_bytes.decode()
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_executor_and_sandbox_fault_category_constants_match():
    executor = _load_executor_server()
    assert executor.FAULT_CATEGORY_HEADER == sandbox.FAULT_CATEGORY_HEADER
    assert executor.FAULT_LANGUAGE_HEADER == sandbox.FAULT_LANGUAGE_HEADER
    assert executor.FAULT_CATEGORY_NONE == sandbox.FAULT_CATEGORY_NONE
    assert executor.FAULT_CATEGORY_SCRIPT == sandbox.FAULT_CATEGORY_SCRIPT
    assert executor.FAULT_CATEGORY_WRAPPER == sandbox.FAULT_CATEGORY_WRAPPER
    assert executor.FAULT_CATEGORY_TIMEOUT == sandbox.FAULT_CATEGORY_TIMEOUT
    assert executor.FAULT_CATEGORY_RESOURCE == sandbox.FAULT_CATEGORY_RESOURCE
    assert executor.FAULT_CATEGORY_MALFORMED == sandbox.FAULT_CATEGORY_MALFORMED
    assert executor.FAULT_CATEGORY_SETUP == sandbox.FAULT_CATEGORY_SETUP


@pytest.mark.parametrize(
    "code, expected_status",
    [
        pytest.param("def evaluate(:\n    pass\n", "error", id="syntax-error"),
        pytest.param(
            "def evaluate(**kwargs):\n    return 1 / 0\n",
            "error",
            id="runtime-error",
        ),
        pytest.param("x = 1\n", "error", id="missing-entrypoint"),
        pytest.param(
            "def evaluate(**kwargs):\n    return None\n",
            "skip",
            id="return-none-skip",
        ),
    ],
)
def test_executor_fallback_python_emits_supervisor_script_category(
    monkeypatch, code, expected_status
):
    executor = _load_executor_server()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)

    resp = _call_execute_resource(
        executor,
        json.dumps(
            {"code": code, "input_data": {"output": "x"}, "language": "python"}
        ).encode(),
    )

    assert resp.media["status"] == expected_status
    assert "fault_category" not in resp.media
    assert resp.headers[executor.FAULT_CATEGORY_HEADER] == "script"
    assert resp.headers[executor.FAULT_LANGUAGE_HEADER] == "python"


def test_executor_rejects_parseable_stdout_with_nonzero_exit(monkeypatch):
    executor = _load_executor_server()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)

    # A script prints a parseable error envelope carrying a spoofed
    # fault_category and exits nonzero: supervisor must reject it as non-script.
    spoof_error = (
        "import json, sys\n"
        "def evaluate(**kwargs):\n"
        "    print(json.dumps({'status': 'error', 'data': 'Runtime error: fake', "
        "'fault_category': 'script'}))\n"
        "    sys.stdout.flush()\n"
        "    sys.exit(1)\n"
    )
    req_err = json.dumps(
        {"code": spoof_error, "input_data": {}, "language": "python"}
    ).encode()
    resp_err = _call_execute_resource(executor, req_err)
    assert resp_err.media["status"] == "error"
    assert resp_err.headers[executor.FAULT_CATEGORY_HEADER] == "resource"

    # Parseable success envelope followed by nonzero exit must also fail closed.
    spoof_ok = (
        "import json, sys\n"
        "def evaluate(**kwargs):\n"
        "    print(json.dumps({'status': 'success', 'data': {'result': 1.0}}))\n"
        "    sys.stdout.flush()\n"
        "    sys.exit(1)\n"
    )
    req_ok = json.dumps(
        {"code": spoof_ok, "input_data": {}, "language": "python"}
    ).encode()
    resp_ok = _call_execute_resource(executor, req_ok)
    assert resp_ok.media["status"] == "error"
    assert resp_ok.headers[executor.FAULT_CATEGORY_HEADER] == "resource"


def test_executor_rejects_stdout_spoof_with_zero_exit_and_no_status_pipe(monkeypatch):
    executor = _load_executor_server()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)

    # Bypassing the wrapper with os._exit(0) leaves the supervisor status pipe
    # empty; stdout's spoofed fault_category must never be trusted.
    code = (
        "import json, os, sys\n"
        "def evaluate(**kwargs):\n"
        "    print(json.dumps({'status': 'error', 'data': 'Runtime error: spoof', "
        "'fault_category': 'script'}))\n"
        "    sys.stdout.flush()\n"
        "    os._exit(0)\n"
    )
    resp = _call_execute_resource(
        executor,
        json.dumps({"code": code, "input_data": {}, "language": "python"}).encode(),
    )
    assert resp.media["status"] == "error"
    assert "fault_category" not in resp.media
    assert resp.headers[executor.FAULT_CATEGORY_HEADER] == "malformed"


def test_executor_distinguishes_serialization_oom_and_wrapper_faults(monkeypatch):
    executor = _load_executor_server()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)

    # Serialization failure during wrapper result encoding -> wrapper fault.
    bad_str = (
        "class Broken:\n"
        "    def __str__(self):\n"
        "        raise RuntimeError('cannot serialize')\n"
        "def evaluate(**kwargs):\n"
        "    return {'result': 1.0, 'reason': Broken()}\n"
    )
    req_ser = json.dumps(
        {"code": bad_str, "input_data": {}, "language": "python"}
    ).encode()
    resp_ser = _call_execute_resource(executor, req_ser)
    assert resp_ser.media["status"] == "error"
    assert resp_ser.media["data"].startswith("Serialization error:")
    assert resp_ser.headers[executor.FAULT_CATEGORY_HEADER] == "wrapper"

    # MemoryError inside evaluate() -> resource (OOM) fault, not script fault.
    oom_code = "def evaluate(**kwargs):\n    raise MemoryError('oom')\n"
    req_oom = json.dumps(
        {"code": oom_code, "input_data": {}, "language": "python"}
    ).encode()
    resp_oom = _call_execute_resource(executor, req_oom)
    assert resp_oom.media["status"] == "error"
    assert resp_oom.media["data"].startswith("Runtime error:")
    assert resp_oom.headers[executor.FAULT_CATEGORY_HEADER] == "resource"

    # Unsupported language -> wrapper fault (never falls through to Python).
    resp_lang = _call_execute_resource(
        executor,
        json.dumps(
            {
                "code": "def evaluate(**kwargs): return True",
                "input_data": {},
                "language": "ruby",
            }
        ).encode(),
    )
    assert resp_lang.media["status"] == "error"
    assert resp_lang.headers[executor.FAULT_CATEGORY_HEADER] == "wrapper"

    # Process signals with parseable stdout honour resource/timeout status.
    killed = executor._finalize_child_result(
        -signal.SIGKILL,
        '{"status": "error", "data": "Runtime error: x"}',
        "",
        '{"outcome": "script_error"}',
        10,
    )
    assert killed["status"] == "error"
    assert killed.fault_category == "resource"

    cpu_limit = executor._finalize_child_result(
        -signal.SIGXCPU,
        '{"status": "error", "data": "Runtime error: x"}',
        "",
        '{"outcome": "script_error"}',
        10,
    )
    assert cpu_limit["status"] == "error"
    assert cpu_limit.fault_category == "timeout"


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("def evaluate(**kwargs):\n    return False\n", id="bool-false"),
        pytest.param("def evaluate(**kwargs):\n    return 0\n", id="int-zero"),
        pytest.param(
            "def evaluate(**kwargs):\n    return {'result': False, 'reason': 'no'}\n",
            id="dict-result-false",
        ),
        pytest.param(
            "def evaluate(**kwargs):\n    return {'score': 0, 'reason': 'zero'}\n",
            id="dict-score-zero",
        ),
    ],
)
def test_executor_valid_false_and_zero_results_succeed(monkeypatch, code):
    executor = _load_executor_server()
    monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)

    resp = _call_execute_resource(
        executor,
        json.dumps({"code": code, "input_data": {}, "language": "python"}).encode(),
    )
    assert resp.media["status"] == "success"
    assert resp.headers[executor.FAULT_CATEGORY_HEADER] == "none"
    assert resp.media["data"]["result"] == 0.0


# ---------------------------------------------------------------------------
# 2. sandbox.py service & local fallback paths + CodeExecution language checks
# ---------------------------------------------------------------------------


def test_sandbox_service_path_trusts_only_header_never_body_category(
    monkeypatch, settings
):
    # Body claims fault_category='script', but no supervisor header is present
    # (e.g. older executor passing stdout through): must remain ambiguous (None).
    _mock_service_response(
        monkeypatch,
        settings,
        {
            "status": "error",
            "data": "Runtime error: spoof",
            "fault_category": "script",
        },
        fault_category=None,
    )
    res = sandbox.execute_sandboxed_python("def evaluate(**kw): pass", {}, timeout=5)
    assert res["status"] == "error"
    assert "fault_category" not in res
    assert isinstance(res, sandbox.SandboxResponse)
    assert res.fault_category is None

    # With supervisor HTTP header present, SandboxResponse carries it out-of-band.
    _mock_service_response(
        monkeypatch,
        settings,
        {"status": "error", "data": "Runtime error: boom"},
        fault_category="script",
        language="python",
    )
    confirmed = sandbox.execute_sandboxed_python(
        "def evaluate(**kw): pass", {}, timeout=5
    )
    assert confirmed["status"] == "error"
    assert "fault_category" not in confirmed
    assert isinstance(confirmed, sandbox.SandboxResponse)
    assert confirmed.fault_category == "script"
    assert confirmed.actual_language == "python"

    # Contradictory header on success envelope fails closed as malformed.
    _mock_service_response(
        monkeypatch,
        settings,
        {"status": "success", "data": {"result": 1.0}},
        fault_category="script",
    )
    contradictory = sandbox.execute_sandboxed_python(
        "def evaluate(**kw): pass", {}, timeout=5
    )
    assert contradictory["status"] == "error"
    assert contradictory.fault_category == "malformed"

    # HTTP error -> transport; timeout -> timeout.
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = False
    opener = mock.MagicMock()
    opener.side_effect = urllib.error.HTTPError(
        sandbox.CODE_EXECUTOR_URL, 502, "bad gateway", Message(), BytesIO(b"")
    )
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    http_err = sandbox.execute_sandboxed_python("def evaluate(**kw): pass", {})
    assert http_err.fault_category == "transport"

    opener.side_effect = TimeoutError("read timed out")
    timeout_err = sandbox.execute_sandboxed_python("def evaluate(**kw): pass", {})
    assert timeout_err.fault_category == "timeout"


def test_local_fallback_python_classifies_script_skip_bad_return_and_valid_falsy(
    monkeypatch, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)

    # Runtime exception -> confirmed script fault.
    res_err = sandbox.execute_sandboxed_python(
        "def evaluate(**kwargs):\n    return 1 / 0\n", {}, timeout=5
    )
    assert res_err["status"] == "error"
    assert res_err.fault_category == "script"
    assert res_err.actual_language == "python"

    # Compilation error -> confirmed script fault.
    res_compile = sandbox.execute_sandboxed_python(
        "def evaluate(:\n    pass\n", {}, timeout=5
    )
    assert res_compile["status"] == "error"
    assert res_compile.fault_category == "script"

    # Returning None -> status="skip" (not wrapped in success) + script fault.
    res_skip = sandbox.execute_sandboxed_python(
        "def evaluate(**kwargs):\n    return None\n", {}, timeout=5
    )
    assert res_skip == {"status": "skip", "data": None}
    assert res_skip.fault_category == "script"

    # Bad return dict -> clean supervisor outcome ('none'), then user script error.
    with pytest.raises(CodeEvalUserScriptError) as bad_dict:
        custom_code_eval(
            "def evaluate(**kwargs):\n    return {'unexpected': 'shape'}\n",
            language="python",
            _code_provenance=sandbox.CODE_PROVENANCE_USER,
        )
    assert bad_dict.value.fault_category == "script"
    expected_return_msg = CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE
    assert bad_dict.value.public_message == expected_return_msg

    # Valid False / 0 / dict false / dict 0 all return score 0.0 cleanly.
    for body in (
        "def evaluate(**kwargs):\n    return False\n",
        "def evaluate(**kwargs):\n    return 0\n",
        "def evaluate(**kwargs):\n    return {'result': False}\n",
        "def evaluate(**kwargs):\n    return {'score': 0}\n",
    ):
        outcome = custom_code_eval(
            body,
            language="python",
            _code_provenance=sandbox.CODE_PROVENANCE_USER,
        )
        assert outcome["result"] == 0.0


def test_local_fallback_javascript_honours_status_pipe_and_nonzero_exit(
    monkeypatch, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    monkeypatch.setattr(
        sandbox.os.path, "isfile", lambda path: path == "/usr/local/bin/node"
    )

    def _run_with(returncode: int, stdout: str, outcome: str | None):
        def _fake_run(cmd, **kwargs):
            (status_fd,) = kwargs["pass_fds"]
            if outcome is not None:
                os.write(status_fd, json.dumps({"outcome": outcome}).encode())
            return subprocess.CompletedProcess(
                args=cmd, returncode=returncode, stdout=stdout, stderr=""
            )

        monkeypatch.setattr(subprocess, "run", _fake_run)
        return sandbox.execute_sandboxed_javascript(USER_JS_CODE, {}, timeout=5)

    # Confirmed JS script error.
    js_script = _run_with(
        0, '{"status": "error", "data": "Runtime error: bad"}', "script_error"
    )
    assert js_script["status"] == "error"
    assert js_script.fault_category == "script"
    assert js_script.actual_language == "javascript"

    # JS serialization error -> wrapper fault (not script).
    js_ser = _run_with(
        0,
        '{"status": "error", "data": "Serialization error: circular"}',
        "wrapper_error",
    )
    assert js_ser["status"] == "error"
    assert js_ser.fault_category == "wrapper"

    # Parseable stdout with nonzero exit -> resource fault (never script).
    js_nonzero = _run_with(
        1,
        '{"status": "error", "data": "Runtime error: fake", '
        '"fault_category": "script"}',
        "script_error",
    )
    assert js_nonzero["status"] == "error"
    assert js_nonzero.fault_category == "resource"

    # Valid JS false / 0 returns succeed with score 0.0.
    for raw_data in ("false", "0"):
        stdout_json = f'{{"status": "success", "data": {raw_data}}}'
        js_valid = _run_with(0, stdout_json, "success")
        assert js_valid["status"] == "success"
        assert js_valid.fault_category == "none"


def test_unsupported_language_and_input_language_isolation(monkeypatch, settings):
    unsupported = CodeExecution(
        code="def evaluate(**kwargs): return True", language="ruby"
    ).execute({})
    assert isinstance(unsupported, sandbox.SandboxResponse)
    assert unsupported["status"] == "error"
    assert unsupported.fault_category == "wrapper"

    # An eval whose input mapping has a key named "language" (like
    # syntax_validation) must keep it inside input_data without overriding
    # the execution language.
    _mock_service_response(
        monkeypatch,
        settings,
        {"status": "success", "data": {"result": 1.0, "reason": "ok"}},
        fault_category="none",
        language="python",
    )
    evaluator = CustomCodeEval(
        code="def evaluate(**kwargs): return True",
        language="python",
        code_provenance=sandbox.CODE_PROVENANCE_USER,
    )
    with mock.patch.object(
        sandbox,
        "_call_executor_service",
        wraps=sandbox._call_executor_service,
    ) as called:
        res = evaluator._evaluate(text='{"a": 1}', language="json")
    assert res["metrics"][0]["value"] == 1.0
    assert called.call_args.args[2] == "python"
    assert called.call_args.args[1]["language"] == "json"


# ---------------------------------------------------------------------------
# 3. Selected-code provenance tests (copied system templates stay 'system')
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_selected_code_provenance_handles_copied_system_and_shell_templates(
    user, workspace
):
    yaml_system_code = yaml.safe_load(CONTAINS_YAML.read_text())["config"]["code"]

    # (a) USER row holding copied system YAML code (even without function_eval)
    copied_yaml_user = _make_template(
        user,
        workspace,
        name="copied-yaml-system",
        owner=OwnerChoices.USER.value,
        code=yaml_system_code,
    )
    _, _, prov = resolve_custom_code_spec(copied_yaml_user, {})
    assert prov == sandbox.CODE_PROVENANCE_SYSTEM

    # (b) USER row holding copied DB SYSTEM template code (not in YAML on disk)
    synthetic_sys_code = "def evaluate(output, **kwargs):\n    return output == 'sys'\n"
    _make_template(
        user,
        workspace,
        name="synthetic-sys-source",
        owner=OwnerChoices.SYSTEM.value,
        code=synthetic_sys_code,
    )
    copied_db_user = _make_template(
        user,
        workspace,
        name="copied-db-system",
        owner=OwnerChoices.USER.value,
        code=synthetic_sys_code,
    )
    _, _, prov = resolve_custom_code_spec(copied_db_user, {})
    assert prov == sandbox.CODE_PROVENANCE_SYSTEM

    # (c) USER row with function_eval=True flag -> system provenance
    flagged_user = _make_template(
        user,
        workspace,
        name="flagged-function-eval",
        owner=OwnerChoices.USER.value,
        code="def evaluate(output, **kwargs):\n    return bool(output)\n",
        extra_config={"function_eval": True},
    )
    _, _, prov = resolve_custom_code_spec(flagged_user, {})
    assert prov == sandbox.CODE_PROVENANCE_SYSTEM

    # (d) SYSTEM shell template with NO template code + user override code -> user
    system_shell = _make_template(
        user,
        workspace,
        name="system-custom-code-shell",
        owner=OwnerChoices.SYSTEM.value,
        code=None,
    )
    code, lang, prov = resolve_custom_code_spec(
        system_shell, {"code": USER_JS_CODE, "language": "javascript"}
    )
    assert code == USER_JS_CODE
    assert lang == "javascript"
    assert prov == sandbox.CODE_PROVENANCE_USER

    # (e) SYSTEM template WITH template code ignores caller override -> system
    system_with_code = _make_template(
        user,
        workspace,
        name="system-with-code",
        owner=OwnerChoices.SYSTEM.value,
        code=synthetic_sys_code,
    )
    code, _, prov = resolve_custom_code_spec(system_with_code, {"code": USER_PY_CODE})
    assert code == synthetic_sys_code
    assert prov == sandbox.CODE_PROVENANCE_SYSTEM

    # (f) Genuine USER custom-code template with explicit language -> user + language
    user_js = _make_template(
        user,
        workspace,
        name="genuine-user-js",
        owner=OwnerChoices.USER.value,
        code=USER_JS_CODE,
        language="javascript",
    )
    instance, _ = create_eval_instance(CustomCodeEval, user_js)
    assert isinstance(instance, CustomCodeEval)
    assert instance._language == "javascript"
    assert instance._code_provenance == sandbox.CODE_PROVENANCE_USER


@pytest.mark.parametrize(
    ("code", "stored", "expected"),
    [
        # The stored setting names the other language ("python" is its default).
        (USER_JS_CODE, "python", "javascript"),
        (USER_PY_CODE, "javascript", "python"),
        ("const evaluate = (d) => true;\n", "python", "javascript"),
        (USER_JS_CODE, None, "javascript"),
        (USER_PY_CODE, None, "python"),
        # Code that could be either: the setting decides.
        ("evaluate = pick(1)\n", "javascript", "javascript"),
        ("evaluate = pick(1)\n", "python", "python"),
        ("evaluate = pick(1)\n", None, None),
    ],
    ids=[
        "js-stored-python",
        "python-stored-js",
        "js-const-stored-python",
        "js-not-stored",
        "python-not-stored",
        "unclear-stored-js",
        "unclear-stored-python",
        "unclear-not-stored",
    ],
)
def test_code_decides_the_language_and_the_setting_only_when_unclear(
    code, stored, expected
):
    config = {"eval_type_id": "CustomCodeEval", "code": code}
    if stored is not None:
        config["language"] = stored
    template = SimpleNamespace(owner=OwnerChoices.USER.value, config=config)

    assert resolve_custom_code_spec(template, {})[1] == expected
    # The same for code the caller supplies to a template without any.
    shell = SimpleNamespace(owner=OwnerChoices.SYSTEM.value, config={})
    assert resolve_custom_code_spec(shell, config)[1] == expected


@pytest.mark.parametrize("checked", ["python", "json", "javascript"])
def test_language_input_of_syntax_validation_does_not_pick_the_sandbox(checked):
    # The built-in's own "language" input names the text it checks.
    path = CONTAINS_YAML.with_name("syntax_validation.yaml")
    template = SimpleNamespace(
        owner=OwnerChoices.SYSTEM.value,
        config=yaml.safe_load(path.read_text())["config"],
    )

    assert resolve_custom_code_spec(template, {"language": checked})[1] == "python"


@pytest.mark.django_db
def test_javascript_eval_stored_as_python_runs_as_javascript(
    user, workspace, monkeypatch, settings
):
    _mock_service_response(
        monkeypatch,
        settings,
        {"status": "success", "data": {"result": 1.0, "reason": "ok"}},
        fault_category="none",
        language="javascript",
    )
    template = _make_template(
        user,
        workspace,
        name="js-stored-as-python",
        code=USER_JS_CODE,
        language="python",
    )
    instance, _ = create_eval_instance(CustomCodeEval, template)
    with mock.patch.object(
        sandbox,
        "_call_executor_service",
        wraps=sandbox._call_executor_service,
    ) as called:
        result = instance._evaluate(output="x")

    assert called.call_args.args[2] == "javascript"
    assert result["metrics"][0]["value"] == 1.0


# ---------------------------------------------------------------------------
# 4. End-to-end consumer logging, persistence, and narrow public error tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", ["playground", "test-evaluation"])
@pytest.mark.parametrize(
    "payload, fault_category, expected_public",
    [
        pytest.param(
            {"status": "error", "data": f"Runtime error: {ERROR_MARKER}"},
            "script",
            CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE,
            id="runtime-error",
        ),
        pytest.param(
            {"status": "skip", "data": None},
            "script",
            CODE_EVAL_USER_SCRIPT_SKIP_PUBLIC_MESSAGE,
            id="skip-return-none",
        ),
        pytest.param(
            {"status": "success", "data": {"unexpected": ERROR_MARKER}},
            "none",
            CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
            id="bad-return-dict",
        ),
        pytest.param(
            {"status": "success", "data": f"bad-str-{ERROR_MARKER}"},
            "none",
            CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE,
            id="bad-return-non-dict",
        ),
    ],
)
def test_confirmed_user_script_fault_on_service_path_logs_warning_and_persists(
    auth_client,
    user,
    workspace,
    monkeypatch,
    settings,
    endpoint,
    payload,
    fault_category,
    expected_public,
):
    rows = _record_call_rows(monkeypatch)
    _mock_service_response(
        monkeypatch,
        settings,
        payload,
        fault_category=fault_category,
        language="python",
    )
    clean_code = "def evaluate(output, **kwargs):\n    return True\n"
    template = _make_template(
        user,
        workspace,
        name=f"user-script-{endpoint}-{fault_category}",
        code=clean_code,
        language="python",
    )

    with capture_logs() as logs:
        response = (
            _post_playground(auth_client, template)
            if endpoint == "playground"
            else _post_test_evaluation(auth_client, template, override_code=clean_code)
        )

    body = response.content.decode()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert expected_public in body
    assert ERROR_MARKER not in body
    assert PAYLOAD_MARKER not in body

    # Failed call row is still persisted with ERROR status and narrow reason.
    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.ERROR.value
    rows[0].save.assert_called_once()
    stored_output = json.loads(rows[0].config)["output"]
    assert stored_output["reason"] == expected_public
    assert ERROR_MARKER not in rows[0].config
    assert ERROR_MARKER not in json.dumps(stored_output)
    assert PAYLOAD_MARKER not in json.dumps(stored_output)

    # Logged at WARNING only — zero ERROR logs, zero raw payloads.
    error_logs = [
        e for e in logs if e.get("log_level") in {"error", "exception", "critical"}
    ]
    assert error_logs == []
    [warn] = [e for e in logs if e.get("event") == "evaluation_user_code_failed"]
    assert warn["log_level"] == "warning"
    assert warn["fault_category"] == "script"
    assert warn["language"] == "python"
    _assert_no_raw_payload_in_logs(logs)


@pytest.mark.django_db
def test_confirmed_user_script_fault_on_fallback_path_logs_warning_and_persists(
    auth_client, user, workspace, monkeypatch, settings
):
    rows = _record_call_rows(monkeypatch)
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor:8060")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        mock.MagicMock(
            side_effect=urllib.error.URLError(
                ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
            )
        ),
    )
    template = _make_template(
        user,
        workspace,
        name="user-fallback-script-fault",
        code=USER_PY_CODE,
        language="python",
    )

    with capture_logs() as logs:
        response = _post_playground(auth_client, template)

    body = response.content.decode()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE in body
    assert ERROR_MARKER not in body
    assert PAYLOAD_MARKER not in body

    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.ERROR.value
    rows[0].save.assert_called_once()
    stored_output = json.loads(rows[0].config)["output"]
    assert stored_output["reason"] == CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE
    assert ERROR_MARKER not in rows[0].config
    assert PAYLOAD_MARKER not in json.dumps(stored_output)
    assert [
        e for e in logs if e.get("log_level") in {"error", "exception", "critical"}
    ] == []
    [warn] = [e for e in logs if e.get("event") == "evaluation_user_code_failed"]
    assert warn["fault_category"] == "script"
    assert warn["language"] == "python"
    _assert_no_raw_payload_in_logs(logs)


@pytest.mark.django_db
def test_copied_system_template_fault_stays_error_even_with_script_category(
    auth_client, user, workspace, monkeypatch, settings
):
    rows = _record_call_rows(monkeypatch)
    _mock_service_response(
        monkeypatch,
        settings,
        {"status": "error", "data": f"Runtime error: {ERROR_MARKER}"},
        fault_category="script",
        language="python",
    )
    yaml_system_code = yaml.safe_load(CONTAINS_YAML.read_text())["config"]["code"]
    copied_user_row = _make_template(
        user,
        workspace,
        name="user-copied-contains-system-code",
        owner=OwnerChoices.USER.value,
        code=yaml_system_code,
    )

    with capture_logs() as logs:
        response = _post_playground(auth_client, copied_user_row)

    body = response.content.decode()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert evals_module.EVALUATION_FAILED_REASON in body
    assert ERROR_MARKER not in body
    assert PAYLOAD_MARKER not in body

    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.ERROR.value
    stored_output = json.loads(rows[0].config)["output"]
    assert stored_output["reason"] == evals_module.EVALUATION_FAILED_REASON
    assert ERROR_MARKER not in rows[0].config

    error_events = {e.get("event") for e in logs if e.get("log_level") == "error"}
    assert "evaluation_run_failed" in error_events
    assert "eval_playground_execution_failed" in error_events
    assert not [e for e in logs if e.get("event") == "evaluation_user_code_failed"]
    _assert_no_raw_payload_in_logs(logs)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload, fault_category",
    [
        pytest.param(
            {"status": "error", "data": f"Wrapper error: {ERROR_MARKER}"},
            "wrapper",
            id="wrapper-fault",
        ),
        pytest.param(
            {"status": "error", "data": "Execution timed out (30s)"},
            "timeout",
            id="timeout-fault",
        ),
        pytest.param(
            {"status": "error", "data": "Process killed (exit -9)"},
            "resource",
            id="oom-resource-fault",
        ),
        pytest.param(
            {"status": "error", "data": "Invalid JSON"},
            "malformed",
            id="malformed-fault",
        ),
        pytest.param(
            {
                "status": "error",
                "data": f"Runtime error: {ERROR_MARKER}",
                "fault_category": "script",
            },
            None,
            id="unconfirmed-spoofed-body-no-header",
        ),
        pytest.param(
            {"status": "success", "data": {"missing_score": ERROR_MARKER}},
            None,
            id="unconfirmed-bad-return-no-header",
        ),
    ],
)
def test_ambiguous_and_non_script_faults_stay_error(
    auth_client,
    user,
    workspace,
    monkeypatch,
    settings,
    payload,
    fault_category,
):
    rows = _record_call_rows(monkeypatch)
    _mock_service_response(
        monkeypatch,
        settings,
        payload,
        fault_category=fault_category,
        language="python",
    )
    template = _make_template(
        user,
        workspace,
        name=f"non-script-{fault_category or 'none'}",
        code=USER_PY_CODE,
        language="python",
    )

    with capture_logs() as logs:
        response = _post_playground(auth_client, template)

    body = response.content.decode()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert evals_module.EVALUATION_FAILED_REASON in body
    assert ERROR_MARKER not in body
    assert PAYLOAD_MARKER not in body

    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.ERROR.value
    stored_output = json.loads(rows[0].config)["output"]
    assert stored_output["reason"] == evals_module.EVALUATION_FAILED_REASON
    assert ERROR_MARKER not in rows[0].config

    error_events = {e.get("event") for e in logs if e.get("log_level") == "error"}
    assert "evaluation_run_failed" in error_events
    assert "eval_playground_execution_failed" in error_events
    assert not [e for e in logs if e.get("event") == "evaluation_user_code_failed"]
    _assert_no_raw_payload_in_logs(logs)


@pytest.mark.django_db
def test_nonzero_exit_with_parseable_stdout_on_fallback_stays_error(
    auth_client, user, workspace, monkeypatch, settings
):
    rows = _record_call_rows(monkeypatch)
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor:8060")

    def _nonzero_run(cmd, **kwargs):
        (status_fd,) = kwargs["pass_fds"]
        os.write(status_fd, json.dumps({"outcome": "script_error"}).encode())
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout=json.dumps(
                {
                    "status": "error",
                    "data": f"Runtime error: {ERROR_MARKER}",
                    "fault_category": "script",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _nonzero_run)
    template = _make_template(
        user,
        workspace,
        name="fallback-nonzero-parseable",
        code=USER_PY_CODE,
        language="python",
    )

    with capture_logs() as logs:
        response = _post_playground(auth_client, template)

    body = response.content.decode()
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert evals_module.EVALUATION_FAILED_REASON in body
    assert ERROR_MARKER not in body
    assert PAYLOAD_MARKER not in body
    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.ERROR.value
    error_events = {e.get("event") for e in logs if e.get("log_level") == "error"}
    assert "evaluation_run_failed" in error_events
    assert "eval_playground_execution_failed" in error_events
    _assert_no_raw_payload_in_logs(logs)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "code",
    [
        pytest.param("def evaluate(**kwargs):\n    return False\n", id="false"),
        pytest.param("def evaluate(**kwargs):\n    return 0\n", id="zero"),
        pytest.param(
            "def evaluate(**kwargs):\n    return {'result': False, 'reason': 'ok'}\n",
            id="dict-false",
        ),
        pytest.param(
            "def evaluate(**kwargs):\n    return {'score': 0, 'reason': 'ok'}\n",
            id="dict-zero",
        ),
    ],
)
def test_valid_false_and_zero_user_code_evals_succeed_end_to_end(
    auth_client, user, workspace, monkeypatch, settings, code
):
    rows = _record_call_rows(monkeypatch)
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor:8060")

    template = _make_template(
        user,
        workspace,
        name="valid-falsy-user-eval",
        code=code,
        language="python",
    )
    with capture_logs() as logs:
        response = _post_playground(auth_client, template)

    assert response.status_code == status.HTTP_200_OK
    assert len(rows) == 1
    assert rows[0].status == APICallStatusChoices.SUCCESS.value
    assert not [
        e
        for e in logs
        if e.get("event") in {"evaluation_run_failed", "evaluation_user_code_failed"}
    ]
