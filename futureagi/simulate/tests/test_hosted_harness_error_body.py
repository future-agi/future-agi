"""L12 tests: HostedHarnessError spread order and details= static safety audit."""

from __future__ import annotations

import ast
from pathlib import Path

from simulate.services.hosted_harness import HostedHarnessError


def test_details_cannot_override_standard_error_keys():
    exc = HostedHarnessError(
        "real_code",
        "Real message",
        status_code=400,
        retryable=False,
        details={
            "error": "x",
            "message": "y",
            "retryable": True,
            "field": "agent",
        },
    )
    body = exc.as_dict()
    assert body["error"] == "real_code"
    assert body["message"] == "Real message"
    assert body["retryable"] is False
    assert body["field"] == "agent"


def test_no_hosted_harness_error_details_caller_passes_traceback_or_exception_class():
    simulate_root = Path(__file__).resolve().parents[1]
    forbidden_patterns = (
        "format_exc",
        "format_exception",
        "traceback",
        "__traceback__",
        "__class__.__name__",
        "type(",
    )
    offenders: list[str] = []
    for path in sorted(simulate_root.rglob("*.py")):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "HostedHarnessError"
            ):
                for kw in node.keywords:
                    if kw.arg == "details":
                        expr = ast.unparse(kw.value)
                        if any(pat in expr for pat in forbidden_patterns):
                            offenders.append(f"{path}:{node.lineno}: {expr}")
    assert offenders == [], f"Forbidden exception/traceback in details=: {offenders}"
