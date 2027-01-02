"""Tests for the code-node execution helper, wrapper programs and runner."""

# ruff: noqa: F811

from __future__ import annotations

import errno
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import types
import urllib.error
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import structlog.testing

from agent_playground.services.engine import node_runner
from agent_playground.services.engine.runners.code_execution import CodeExecutionRunner
from agent_playground.services.engine.utils import (
    code_execution as code_execution_module,
)
from agent_playground.services.engine.utils.code_execution import (
    LOG_TRUNCATED_MARKER,
    MAX_INPUT_BYTES,
    MAX_LOG_CHARS,
    MAX_RESULT_BYTES,
    MAX_TIMEOUT_SECONDS,
    CodeNodeDisabledError,
    code_config_errors,
    resolve_code_inputs,
    run_code,
)
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE_NAME,
    CODE_NODE_DISABLED_MESSAGE,
)
from agent_playground.tests.code_node_helpers import (  # noqa: F401
    PY_CODE,
    VALID_CONFIG,
    code_off,
    code_on,
    envelope,
    respond,
    sent,
    urlopen,
)
from agentic_eval.core_evals.fi_utils import sandbox
from tfc.temporal.agent_playground.activities import _execute_node_standalone_sync

CODE_EXECUTOR = Path(__file__).resolve().parents[3] / "code-executor" / "server.py"

UNREACHABLE = [
    pytest.param(
        urllib.error.URLError(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        ),
        id="refused",
    ),
    pytest.param(
        urllib.error.URLError(
            socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        ),
        id="dns",
    ),
    pytest.param(
        urllib.error.URLError(OSError(errno.EHOSTUNREACH, "No route to host")),
        id="no-route",
    ),
]


def _load_executor(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    # server.py imports falcon at module level; the backend venv lacks it.
    falcon = types.ModuleType("falcon")

    class App:
        def add_route(self, *args: Any) -> None:
            pass

    falcon.App = App  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "falcon", falcon)
    # server.py imports its sibling egress_guard, which is not on the backend path.
    guard_spec = importlib.util.spec_from_file_location(
        "egress_guard", CODE_EXECUTOR.parent / "egress_guard.py"
    )
    assert guard_spec is not None and guard_spec.loader is not None
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    monkeypatch.setitem(sys.modules, "egress_guard", guard)
    spec = importlib.util.spec_from_file_location("code_executor_server", CODE_EXECUTOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
class TestCodeConfigErrors:
    def test_partial_accepts_empty(self) -> None:
        assert code_config_errors({}, partial=True) == []

    @pytest.mark.parametrize("bad", [[], None, "x"])
    def test_non_object_config(self, bad: Any) -> None:
        assert code_config_errors(bad, partial=True) == [
            "Code node config must be an object"
        ]

    @pytest.mark.parametrize(
        "config,expected",
        [
            ({"language": "ts"}, ["language must be one of ['python', 'javascript']"]),
            ({"code": 5}, ["code must be a string"]),
            (
                {"code": "x" * 100_001},
                ["code is longer than 100000 characters"],
            ),
            (
                {"timeout_seconds": 0},
                ["timeout_seconds must be an integer from 1 to 45"],
            ),
            (
                {"timeout_seconds": 61},
                ["timeout_seconds must be an integer from 1 to 45"],
            ),
            (
                {"timeout_seconds": 30.0},
                ["timeout_seconds must be an integer from 1 to 45"],
            ),
            (
                {"timeout_seconds": True},
                ["timeout_seconds must be an integer from 1 to 45"],
            ),
            ({"env": {}}, ["Unknown code node config key 'env'"]),
        ],
    )
    def test_partial_checks_present_keys(
        self, config: dict[str, Any], expected: list[str]
    ) -> None:
        assert code_config_errors(config, partial=True) == expected

    def test_full_requires_language_and_code(self) -> None:
        assert code_config_errors({}, partial=False) == [
            "language is required",
            "code is required",
        ]
        assert code_config_errors(
            {"language": "python", "code": "  "}, partial=False
        ) == ["code is required"]
        assert code_config_errors(VALID_CONFIG, partial=False) == []


@pytest.mark.unit
class TestResolveCodeInputs:
    def test_plain_and_port_names_pass_through(self) -> None:
        data = {"q": 1, "Node1.response": {"a": 1}}
        assert resolve_code_inputs(data) == data

    def test_path_after_port_is_applied(self) -> None:
        assert resolve_code_inputs({"Node1.response.data[1]": {"data": [5, 6]}}) == {
            "Node1.response.data[1]": 6
        }

    def test_bad_path_raises(self) -> None:
        with pytest.raises(ValueError, match=r"^Input 'Node1\.response\.missing':"):
            resolve_code_inputs({"Node1.response.missing": {"a": 1}})


@pytest.mark.unit
class TestRunCode:
    @pytest.fixture
    def local_run(self, monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
        run = mock.Mock()
        monkeypatch.setattr(subprocess, "run", run)
        return run

    def test_flag_off_raises_before_any_call(
        self, code_off, urlopen, local_run
    ) -> None:
        with pytest.raises(
            CodeNodeDisabledError, match=re.escape(CODE_NODE_DISABLED_MESSAGE)
        ):
            run_code(
                VALID_CONFIG,
                {},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
        urlopen.assert_not_called()
        local_run.assert_not_called()

    def test_organization_not_listed_raises_before_any_call(
        self, code_on, urlopen, local_run
    ) -> None:
        code_on.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"other"})
        with pytest.raises(CodeNodeDisabledError):
            run_code(
                VALID_CONFIG,
                {},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
        urlopen.assert_not_called()
        local_run.assert_not_called()

    def test_sends_wrapped_python_program(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value={"q": 1}))
        result = run_code(
            VALID_CONFIG,
            {"q": 1},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is True
        assert result.value == {"q": 1}
        body = sent(urlopen)
        assert body["language"] == "python"
        assert body["timeout"] == 30
        assert body["input_data"] == {"q": 1}
        assert body["code"].startswith("_FI_SOURCE = ")
        assert repr(PY_CODE) in body["code"]
        assert "def evaluate(**kwargs):" in body["code"]
        assert urlopen.call_args.kwargs["timeout"] == 40

    def test_sends_wrapped_javascript_program(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=1))
        config = {
            "language": "javascript",
            "code": "function main(inputs) { return 1; }",
            "timeout_seconds": 5,
        }
        result = run_code(
            config,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is True
        body = sent(urlopen)
        assert body["language"] == "javascript"
        assert body["timeout"] == 5
        assert body["code"].startswith("const __fiSource = ")

    @pytest.mark.parametrize("failure", UNREACHABLE)
    def test_unreachable_executor_never_runs_locally(
        self, failure, code_on, urlopen, local_run
    ) -> None:
        urlopen.side_effect = failure
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.executor_failed is True
        assert result.error == sandbox.EXECUTOR_UNAVAILABLE_MESSAGE
        local_run.assert_not_called()

    def test_empty_executor_url_never_runs_locally(
        self, code_on, urlopen, local_run, monkeypatch
    ) -> None:
        monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "")
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.executor_failed is True
        urlopen.assert_not_called()
        local_run.assert_not_called()

    def test_http_error_is_executor_failure(self, code_on, urlopen) -> None:
        urlopen.side_effect = urllib.error.HTTPError(
            sandbox.CODE_EXECUTOR_URL, 502, "error", Message(), BytesIO(b"")
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.executor_failed is True
        assert result.error == "Code executor error: HTTP 502"

    def test_user_error_keeps_line_and_logs(self, code_on, urlopen) -> None:
        respond(
            urlopen,
            envelope(ok=False, error="ValueError: bad", line=3, stdout="o", stderr="e"),
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.executor_failed is False
        assert result.error == "ValueError: bad (line 3)"
        assert result.stdout == "o"
        assert result.stderr == "e"

    def test_line_not_repeated(self, code_on, urlopen) -> None:
        respond(
            urlopen,
            envelope(ok=False, error="SyntaxError: x (<code>, line 1)", line=1),
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.error == "SyntaxError: x (<code>, line 1)"

    def test_wall_clock_kill_reads_as_timeout(self, code_on, urlopen) -> None:
        respond(
            urlopen,
            {
                "status": "error",
                "data": "No output. Exit code: 137.",
                "execution_time": 30.2,
            },
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.error == "Code timed out after 30s"
        assert result.executor_failed is False

    def test_process_failure_is_code_failure(self, code_on, urlopen) -> None:
        respond(
            urlopen,
            {
                "status": "error",
                "data": "Invalid JSON: junk",
                "execution_time": 0.1,
            },
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.error == "Code execution failed: Invalid JSON: junk"
        assert result.executor_failed is False

    def test_setup_message_is_executor_failure(self, code_on, urlopen) -> None:
        respond(
            urlopen,
            {
                "status": "error",
                "data": sandbox.EXECUTOR_NO_NODE_MESSAGE,
                "setup_error": True,
            },
        )
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.executor_failed is True

    def test_non_envelope_rejected(self, code_on, urlopen) -> None:
        respond(urlopen, {"status": "success", "data": {"result": 1.0, "reason": "x"}})
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.startswith("Code produced no result")

    def test_oversize_result_rejected(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value="y" * (MAX_RESULT_BYTES + 1)))
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.startswith("Result too large (")

    def test_nan_result_rejected(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=float("nan")))
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is False
        assert result.error == "Result is not valid JSON"

    def test_logs_capped_and_typed(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=1, stdout="z" * 20_000, stderr=5))
        result = run_code(
            VALID_CONFIG,
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert result.ok is True
        assert len(result.stdout) == MAX_LOG_CHARS
        assert result.stderr == ""

    @pytest.mark.parametrize(
        "bad_config",
        [
            {"language": "ruby", "code": "x"},
            {"language": "python"},
            {"language": "python", "code": "  "},
            {**VALID_CONFIG, "timeout_seconds": 61},
            {**VALID_CONFIG, "env": {"K": "V"}},
        ],
    )
    def test_invalid_config_raises_without_call(
        self, bad_config: dict[str, Any], code_on, urlopen
    ) -> None:
        with pytest.raises(ValueError, match=r"^Invalid code node config: "):
            run_code(
                bad_config,
                {},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
        urlopen.assert_not_called()

    def test_inputs_are_resolved_before_sending(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=1))
        run_code(
            VALID_CONFIG,
            {"N.r.data": {"data": [1]}, "q": "x"},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert sent(urlopen)["input_data"] == {"N.r.data": [1], "q": "x"}

    def test_inputs_too_large_raise_without_call(self, code_on, urlopen) -> None:
        with pytest.raises(ValueError, match=r"^Inputs too large"):
            run_code(
                VALID_CONFIG,
                {"q": "x" * MAX_INPUT_BYTES},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
        urlopen.assert_not_called()

    def test_log_has_tenancy_and_no_code(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=1))
        with structlog.testing.capture_logs() as logs:
            run_code(
                VALID_CONFIG,
                {"q": "x"},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
        entries = [entry for entry in logs if entry.get("event") == "code_node_run"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["organization_id"] == "o"
        assert entry["workspace_id"] == "w"
        assert entry["node_id"] == "n"
        assert entry["language"] == "python"
        assert entry["ok"] is True
        assert PY_CODE not in str(entry)
        assert "input_data" not in entry


@pytest.mark.unit
class TestProgramsOnExecutorScript:
    @pytest.fixture
    def via_executor(
        self, code_on, monkeypatch: pytest.MonkeyPatch
    ) -> types.ModuleType:
        monkeypatch.delenv("CODE_EXECUTOR_EGRESS_PORTS", raising=False)
        executor = _load_executor(monkeypatch)

        monkeypatch.setattr(executor, "NSJAIL_AVAILABLE", False)
        # Checks the script contract, not the host limits: RLIMIT_NPROC counts
        # every thread of this uid on a shared test host, and V8 reserves more
        # address space than the fallback allows, so Node could not start.
        monkeypatch.setattr(executor, "FALLBACK_MAX_PROCESSES", 4096)
        monkeypatch.setattr(executor, "FALLBACK_NODE_AS_MB", 64 * 1024)
        # /execute refuses callers without the deployment's bearer token.
        monkeypatch.setattr(executor, "API_TOKEN", "test-token")
        # The egress policy needs root and nftables; the script contract does not.
        monkeypatch.setattr(executor, "_prepare_network", lambda: None)
        monkeypatch.setattr(executor, "_network_command", lambda argv: argv)
        # The fallback drops to EVAL_UID; run as the test user instead of root.
        monkeypatch.setattr(executor, "FALLBACK_ALLOWED", True)
        monkeypatch.setattr(executor, "EVAL_UID", os.getuid())

        def call(
            code: str, input_data: dict[str, Any], language: str, timeout: int
        ) -> dict[str, Any]:
            """The executor's own POST /execute handler, without HTTP."""
            body = {
                "code": code,
                "input_data": input_data,
                "language": language,
                "timeout": timeout,
            }
            request = types.SimpleNamespace(
                bounded_stream=BytesIO(json.dumps(body).encode()),
                get_header=lambda name: (
                    "Bearer test-token" if name == "Authorization" else None
                ),
            )
            response = types.SimpleNamespace(media=None)
            executor.ExecuteResource().on_post(request, response)
            return response.media

        monkeypatch.setattr(code_execution_module, "_call_executor_service", call)
        return executor

    def test_timeout_limit_is_below_executor_limit(self, via_executor) -> None:
        assert MAX_TIMEOUT_SECONDS == 45
        assert MAX_TIMEOUT_SECONDS < via_executor.MAX_TIMEOUT

    def test_python_value_is_not_normalised(self, via_executor) -> None:
        cases = [
            ('{"score": 5, "n": 42, "s": "hi"}', {"score": 5, "n": 42, "s": "hi"}),
            ("42", 42),
            ('"hello"', "hello"),
            ("None", None),
        ]
        for expr, expected in cases:
            res = run_code(
                {
                    "language": "python",
                    "code": f"def main(**inputs):\n    return {expr}\n",
                },
                {},
                organization_id="o",
                workspace_id="w",
                node_id="n",
            )
            assert res.ok is True, res.error
            assert res.value == expected

    def test_python_print_is_a_log_not_the_result(self, via_executor) -> None:
        code = 'print("dbg")\ndef main(**inputs):\n    print("dbg")\n    return 1\n'
        res = run_code(
            {"language": "python", "code": code},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is True, res.error
        assert res.value == 1
        assert res.stdout == "dbg\ndbg\n"

    def test_python_inputs_reach_main_as_kwargs(self, via_executor) -> None:
        code = (
            'def main(**inputs):\n    return [inputs["Node1.response"], inputs["q"]]\n'
        )
        res = run_code(
            {"language": "python", "code": code},
            {"Node1.response": "r", "q": 2},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is True, res.error
        assert res.value == ["r", 2]

    def test_python_error_has_line(self, via_executor) -> None:
        code = 'def main(**inputs):\n    x = 1\n    raise ValueError("bad")\n'
        res = run_code(
            {"language": "python", "code": code},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is False
        assert res.error == "ValueError: bad (line 3)"

    def test_python_bad_results(self, via_executor) -> None:
        non_json = run_code(
            {"language": "python", "code": "def main(**inputs):\n    return {1, 2}\n"},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert non_json.ok is False
        assert non_json.error is not None
        assert non_json.error.startswith("main() must return a JSON-serializable value")

        no_main = run_code(
            {"language": "python", "code": "x = 1\n"},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert no_main.ok is False
        assert no_main.error is not None
        assert "must define a function named main" in no_main.error

        async_main = run_code(
            {
                "language": "python",
                "code": "async def main(**inputs):\n    return 1\n",
            },
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert async_main.ok is False
        assert async_main.error is not None
        assert "async functions are not supported" in async_main.error

    def test_python_timeout(self, via_executor) -> None:
        res = run_code(
            {
                "language": "python",
                "code": "import time\ndef main(**inputs):\n    time.sleep(5)\n",
                "timeout_seconds": 1,
            },
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is False
        assert res.error == "Code timed out after 1s"

    def test_javascript_value_and_logs(self, via_executor) -> None:
        if via_executor.NODE_PATH is None:
            pytest.skip("node is not installed")
        code = (
            "function main(inputs) {"
            " console.log('dbg');"
            " return {score: 5, q: inputs.q};"
            " }"
        )
        res = run_code(
            {"language": "javascript", "code": code},
            {"q": 2},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is True, res.error
        assert res.value == {"score": 5, "q": 2}
        assert res.stdout == "dbg\n"

    def test_python_long_output_keeps_truncation_marker(self, via_executor) -> None:
        code = f"def main(**inputs):\n    print('x' * {MAX_LOG_CHARS + 50})\n"
        res = run_code(
            {"language": "python", "code": code},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is True, res.error
        assert res.stdout.endswith(LOG_TRUNCATED_MARKER)
        assert len(res.stdout) == MAX_LOG_CHARS

    def test_javascript_long_output_keeps_truncation_marker(self, via_executor) -> None:
        if via_executor.NODE_PATH is None:
            pytest.skip("node is not installed")
        code = (
            "function main(inputs) {"
            f" console.log('x'.repeat({MAX_LOG_CHARS + 50}));"
            " return 1;"
            " }"
        )
        res = run_code(
            {"language": "javascript", "code": code},
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert res.ok is True, res.error
        assert res.stdout.endswith(LOG_TRUNCATED_MARKER)
        assert len(res.stdout) == MAX_LOG_CHARS

    def test_javascript_bad_results(self, via_executor) -> None:
        if via_executor.NODE_PATH is None:
            pytest.skip("node is not installed")
        async_res = run_code(
            {
                "language": "javascript",
                "code": "async function main(inputs) { return 1; }",
            },
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert async_res.ok is False
        assert async_res.error is not None
        assert "async functions are not supported" in async_res.error

        throw_res = run_code(
            {
                "language": "javascript",
                "code": "function main(inputs) { throw new Error('bad'); }",
            },
            {},
            organization_id="o",
            workspace_id="w",
            node_id="n",
        )
        assert throw_res.ok is False
        assert throw_res.error == "Error: bad"


@pytest.mark.unit
class TestCodeExecutionRunner:
    def test_returns_result_port(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(value=[1]))
        output = CodeExecutionRunner().run(
            VALID_CONFIG,
            {},
            {"organization_id": "o", "workspace_id": None, "node_id": "n"},
        )
        assert output == {"result": [1]}

    def test_failure_raises_with_stderr_tail(self, code_on, urlopen) -> None:
        respond(urlopen, envelope(ok=False, error="KeyError: 'k'", stderr="boom"))
        with pytest.raises(ValueError) as exc_info:
            CodeExecutionRunner().run(VALID_CONFIG, {}, {"organization_id": "o"})
        assert str(exc_info.value) == "KeyError: 'k'\nstderr:\nboom"

    def test_flag_off_refuses(self, code_off, urlopen) -> None:
        with pytest.raises(CodeNodeDisabledError):
            CodeExecutionRunner().run(VALID_CONFIG, {}, {})
        urlopen.assert_not_called()

    @pytest.mark.django_db
    def test_standalone_activity_flag_off_fails_without_call(
        self, code_off, urlopen, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(
            node_runner._runners, CODE_EXECUTION_TEMPLATE_NAME, CodeExecutionRunner()
        )
        result = _execute_node_standalone_sync(
            template_name=CODE_EXECUTION_TEMPLATE_NAME,
            config=VALID_CONFIG,
            inputs={},
            organization_id="o",
        )
        assert result["status"] == "FAILED"
        assert result["error"] == CODE_NODE_DISABLED_MESSAGE
        urlopen.assert_not_called()
