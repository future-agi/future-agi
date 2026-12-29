"""Test-only local subprocess runner for offline code-eval unit tests.

Production code in ``sandbox.py`` has no in-worker fallback and always fails
closed with ``EGRESS_POLICY_UNAVAILABLE`` when ``code-executor`` is unreachable.
Offline unit tests that verify RestrictedPython / Node script builders without a
live ``code-executor`` container call ``patch_local_executor(monkeypatch)`` to
route ``sandbox._call_executor_service`` to this test-only harness.
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import tempfile

from agentic_eval.core_evals.fi_utils import sandbox


def run_local_python_for_test(
    code: str, input_data: dict, timeout: int = sandbox.DEFAULT_TIMEOUT_SECONDS
) -> sandbox.SandboxResponse:
    status_r, status_w = os.pipe()
    status_w_open = True
    script_path = None
    try:
        script = sandbox._build_python_sandbox_script(
            code, input_data, status_fd=status_w
        )
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, prefix="sandbox_"
        ) as f:
            f.write(script)
            script_path = f.name

        try:
            proc = subprocess.run(
                [sys.executable, "-I", script_path],
                capture_output=True,
                text=True,
                timeout=timeout,
                preexec_fn=functools.partial(
                    sandbox._set_resource_limits, keep_fd=status_w
                ),
                pass_fds=(status_w,),
                env={
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "OMP_NUM_THREADS": "1",
                    "MKL_NUM_THREADS": "1",
                    "NUMEXPR_NUM_THREADS": "1",
                },
                cwd="/tmp",
            )
        finally:
            os.close(status_w)
            status_w_open = False

        status_raw = sandbox._read_status_fd(status_r)
        return sandbox._finalize_local_subprocess_result(
            proc.returncode,
            proc.stdout.strip(),
            proc.stderr.strip()[:500],
            status_raw,
            timeout,
            "python",
        )
    except subprocess.TimeoutExpired:
        return sandbox.SandboxResponse(
            {"status": "error", "data": f"Execution timed out ({timeout}s)"},
            fault_category=sandbox.FAULT_CATEGORY_TIMEOUT,
            actual_language="python",
        )
    except Exception as e:
        return sandbox.SandboxResponse(
            {"status": "error", "data": f"Sandbox error: {e}"},
            fault_category=sandbox.FAULT_CATEGORY_WRAPPER,
            actual_language="python",
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass


def run_local_javascript_for_test(
    code: str, input_data: dict, timeout: int = sandbox.DEFAULT_TIMEOUT_SECONDS
) -> sandbox.SandboxResponse:
    node_path = None
    for candidate in ("/usr/local/bin/node", "/usr/bin/node"):
        if sandbox.os.path.isfile(candidate):
            node_path = candidate
            break
    if not node_path:
        return sandbox.SandboxResponse(
            {
                "status": "error",
                "data": sandbox.LOCAL_NO_NODE_MESSAGE,
                "setup_error": True,
            },
            fault_category=sandbox.FAULT_CATEGORY_SETUP,
            actual_language="javascript",
        )

    status_r, status_w = os.pipe()
    status_w_open = True
    script_path = None
    try:
        script = sandbox._build_js_sandbox_single_file(
            code, input_data, status_fd=status_w
        )
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".js", delete=False, prefix="sandbox_"
        ) as f:
            f.write(script)
            script_path = f.name

        cmd = [
            node_path,
            "--no-warnings",
            "--max-old-space-size=64",
            "--stack-size=1024",
            script_path,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                pass_fds=(status_w,),
                env={"PATH": os.path.dirname(node_path)},
                cwd="/tmp",
            )
        finally:
            os.close(status_w)
            status_w_open = False

        status_raw = sandbox._read_status_fd(status_r)
        return sandbox._finalize_local_subprocess_result(
            proc.returncode,
            proc.stdout.strip(),
            proc.stderr.strip()[:500],
            status_raw,
            timeout,
            "javascript",
        )
    except subprocess.TimeoutExpired:
        return sandbox.SandboxResponse(
            {
                "status": "error",
                "data": f"JavaScript execution timed out ({timeout}s)",
            },
            fault_category=sandbox.FAULT_CATEGORY_TIMEOUT,
            actual_language="javascript",
        )
    except Exception as e:
        return sandbox.SandboxResponse(
            {"status": "error", "data": f"JavaScript sandbox error: {e}"},
            fault_category=sandbox.FAULT_CATEGORY_WRAPPER,
            actual_language="javascript",
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass


def patch_local_executor(monkeypatch) -> None:
    """Route sandbox._call_executor_service to the test-only local subprocess runner."""

    def _call(code: str, input_data: dict, language: str, timeout: int, **_kwargs):
        if language == "javascript":
            return run_local_javascript_for_test(code, input_data, timeout)
        return run_local_python_for_test(code, input_data, timeout)

    monkeypatch.setattr(sandbox, "_call_executor_service", _call)
