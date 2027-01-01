"""What a code eval's sandbox refusal says must be what the sandbox enforces.

A code eval (custom_code_eval) runs on the code-executor service
(code-executor/server.py). There:

- Files: nsjail binds the container's root read only (server.py _jail_mounts,
  "-R /") and gives each run its own empty tmpfs /tmp and /dev/shm. Writing
  there works; writing anywhere else fails with EROFS.
- File permissions: the run is the unprivileged uid 65534, and the
  fa-code-executor AppArmor profile denies some kernel interfaces. Opening a
  file that uid may not open fails with EACCES, whether the code meant to
  read it or to write it; the error text does not say which.
- Network: none by default. With CODE_EXECUTOR_ALLOW_NETWORK=true,
  egress_guard.py's nftables policy lets the run resolve names and connect to
  public addresses on CODE_EXECUTOR_EGRESS_PORTS (80 and 443 by default) and
  rejects private, local and other non-public destinations.

So no message may say a code eval cannot write files or cannot use the
network, and a refused read is never called a file write.
"""

import re
from pathlib import Path
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_utils import exceptions, sandbox

CODE_EXECUTOR = Path(__file__).resolve().parents[4] / "code-executor"

READ_REFUSALS = [
    # open("/etc/shadow").read() as uid 65534.
    pytest.param(
        "Runtime error: [Errno 13] Permission denied: '/etc/shadow'", id="python-read"
    ),
    pytest.param(
        "Runtime error: [Errno 1] Operation not permitted: '/etc/shadow'",
        id="python-eperm",
    ),
    # fs.readFileSync("/etc/shadow").
    pytest.param(
        "Runtime error: EACCES: permission denied, open '/etc/shadow'",
        id="node-read",
    ),
]


def _refusal(data: str):
    return sandbox.sandbox_policy_refusal({"status": "error", "data": data})


@pytest.mark.parametrize("data", READ_REFUSALS)
def test_a_refused_file_read_is_not_called_a_file_write(data):
    assert _refusal(data) != sandbox.SANDBOX_POLICY_FILE_WRITE
    assert _refusal(data) == sandbox.SANDBOX_POLICY_FILE_ACCESS


def test_a_write_to_the_read_only_root_is_still_a_file_write():
    data = "Runtime error: [Errno 30] Read-only file system: '/app/out.txt'"

    assert _refusal(data) == sandbox.SANDBOX_POLICY_FILE_WRITE


def test_the_file_access_message_does_not_say_the_code_wrote_a_file():
    message = exceptions.SANDBOX_POLICY_MESSAGES[sandbox.SANDBOX_POLICY_FILE_ACCESS]

    assert "write a file" not in message
    assert "denied access to a file" in message


@pytest.mark.parametrize("kind", sorted(exceptions.SANDBOX_POLICY_MESSAGES))
def test_no_message_claims_more_than_the_sandbox_enforces(kind):
    message = exceptions.SANDBOX_POLICY_MESSAGES[kind]

    # /tmp is writable and public egress is allowed.
    assert "can't write files" not in message
    assert "make network calls" not in message
    assert "use the network, which" not in message
    assert "/tmp" in message or "public internet addresses" in message


@pytest.mark.parametrize("kind", sorted(exceptions.SANDBOX_POLICY_MESSAGES))
def test_every_message_is_one_line_the_frontend_shows(kind):
    # frontend/src/utils/errorUtils.js getSafeActionErrorMessage replaces a
    # longer or multi-line message with its "Please retry" fallback.
    message = exceptions.SANDBOX_POLICY_MESSAGES[kind]

    assert len(message) <= 240
    assert "\n" not in message and "\r" not in message


def test_every_kind_the_classifier_returns_has_a_message():
    kinds = {
        sandbox.SANDBOX_POLICY_FILE_WRITE,
        sandbox.SANDBOX_POLICY_FILE_ACCESS,
        sandbox.SANDBOX_POLICY_NETWORK,
    }

    assert kinds == set(exceptions.SANDBOX_POLICY_MESSAGES)
    for kind in kinds:
        assert (
            exceptions.CodeEvalSandboxPolicyError(kind).message
            == (exceptions.SANDBOX_POLICY_MESSAGES[kind])
        )


def test_a_refused_read_raises_the_file_access_refusal_without_the_path():
    from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval

    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value={
            "status": "error",
            "data": "Runtime error: [Errno 13] Permission denied: '/etc/shadow'",
        },
    ):
        with pytest.raises(exceptions.CodeEvalSandboxPolicyError) as raised:
            custom_code_eval(
                "def evaluate(output):\n    return open('/etc/shadow').read()\n",
                output="a",
            )

    assert raised.value.kind == "file_access"
    assert "/etc/shadow" not in str(raised.value)
    assert "Errno" not in str(raised.value)


# The messages' claims, checked against the executor that enforces them.


def test_the_executor_still_mounts_the_root_read_only_with_a_private_tmp():
    server = (CODE_EXECUTOR / "server.py").read_text(encoding="utf-8")
    mounts_match = re.search(r"def _jail_mounts\(.*?\n    \]\n", server, re.S)
    assert mounts_match is not None
    mounts_fn = mounts_match.group(0)

    assert '"-R",' in mounts_fn and '"/",' in mounts_fn
    assert '"none:/tmp:tmpfs:size=' in mounts_fn
    message = exceptions.SANDBOX_POLICY_MESSAGES["file_write"]
    assert "/tmp" in message and "read-only" in message


def test_the_executor_still_allows_public_egress_on_80_and_443_by_default():
    server = (CODE_EXECUTOR / "server.py").read_text(encoding="utf-8")

    assert 'os.environ.get("CODE_EXECUTOR_EGRESS_PORTS") or "80,443"' in server
    message = exceptions.SANDBOX_POLICY_MESSAGES["network"]
    assert "public internet addresses" in message
    assert "80 and 443" in message


def test_the_network_message_says_access_is_off_until_it_is_turned_on():
    server = (CODE_EXECUTOR / "server.py").read_text(encoding="utf-8")

    # Runs share the container's network (-N) only with the setting on. Without
    # it each run has a network namespace of its own, with loopback down too.
    assert '["-N"] if _allow_network_setting() else ["--iface_no_lo"]' in server
    message = exceptions.SANDBOX_POLICY_MESSAGES["network"]
    assert "only where this deployment turns it on" in message


def test_in_worker_fallback_is_completely_removed(monkeypatch):
    assert not hasattr(sandbox, "_local_fallback_allowed")
    monkeypatch.setattr(sandbox, "_call_executor_service", lambda *a, **kw: None)

    py_res = sandbox.execute_sandboxed_python(
        "def evaluate(output):\n    return True\n", {"output": "ok"}
    )
    assert py_res["status"] == "error"
    assert py_res["setup_error"] is True
    assert py_res["error_code"] == "EGRESS_POLICY_UNAVAILABLE"
    assert py_res["data"] == sandbox.EXECUTOR_UNAVAILABLE_MESSAGE

    js_res = sandbox.execute_sandboxed_javascript(
        "function evaluate(input) { return true; }", {"output": "ok"}
    )
    assert js_res["status"] == "error"
    assert js_res["setup_error"] is True
    assert js_res["error_code"] == "EGRESS_POLICY_UNAVAILABLE"
    assert js_res["data"] == sandbox.EXECUTOR_UNAVAILABLE_MESSAGE


@pytest.mark.parametrize(
    ("failure", "expected_fragment"),
    [
        (
            {"case": "private", "host": "169.254.169.254", "port": 80},
            "private/internal address",
        ),
        (
            {"case": "port", "host": "example.com", "port": 8443},
            "port 8443 is not allowed",
        ),
        (
            {"case": "resolve", "host": "nope.invalid", "port": None},
            "could not be resolved",
        ),
        (
            {"case": "unreachable", "host": "93.184.216.34", "port": 443},
            "could not be reached",
        ),
    ],
)
def test_typed_network_policy_refusals_raise_with_bounded_message(
    failure, expected_fragment
):
    from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval

    result = sandbox._typed_policy_refusal(
        {
            "status": "error",
            "data": "Runtime error: [Errno 111] Connection refused",
            "network_failure": failure,
        }
    )
    assert result["sandbox_policy"] == "network"
    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        return_value=result,
    ):
        with pytest.raises(exceptions.CodeEvalSandboxPolicyError) as raised:
            custom_code_eval("def evaluate(output):\n    return True\n", output="a")

    assert raised.value.kind == "network"
    assert raised.value.error_code == "sandbox_policy_blocked"
    assert expected_fragment in str(raised.value)
