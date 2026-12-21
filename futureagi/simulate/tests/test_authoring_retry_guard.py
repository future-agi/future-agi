"""Unit tests for authoring retry guards against budget timeouts and refusals."""

from __future__ import annotations

import pytest

from simulate.services.hosted_harness_gateway import (
    _authoring_budget_exhausted,
    _has_non_retryable_authoring_marker,
    _should_stop_authoring_retry,
)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("sealing refused: bundle_secret_material_detected: foo.py:1", True),
        ("error: bundle_secret_file_forbidden (.env)", True),
        ("generated_runtime_secret_material_detected in runtime.py", True),
        ("automatic run stopped: environment failed", True),
        ("No world was saved.", True),
        ("\x01bundle_secret_material_detected: agent/config.py:4", True),
        ("transient websocket disconnect during model turn", False),
        ("", False),
        (None, False),
    ],
)
def test_has_non_retryable_authoring_marker(output, expected):
    assert _has_non_retryable_authoring_marker(output) is expected


@pytest.mark.parametrize(
    ("elapsed", "max_duration", "exit_code", "output", "expected"),
    [
        (3600.0, 3600, 1, "stopped", True),
        (3720.5, 3600, 137, "", True),
        (120.0, 3600, 124, "", True),
        (45.0, 3600, 1, "hit ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", True),
        (45.0, 3600, 1, "authoring_timed_out after budget", True),
        (45.0, 3600, 1, "build_timed_out", True),
        (45.0, 3600, 1, "transient model session drop", False),
        (None, 3600, 1, "transient model session drop", False),
        (3599.9, 3600, 1, "transient model session drop", False),
    ],
)
def test_authoring_budget_exhausted(
    elapsed, max_duration, exit_code, output, expected
):
    assert (
        _authoring_budget_exhausted(
            elapsed_seconds=elapsed,
            max_duration_seconds=max_duration,
            exit_code=exit_code,
            output=output,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("exit_code", "output", "elapsed", "expected"),
    [
        # Deterministic refusals must stop retries immediately.
        (1, "bundle_secret_material_detected: config.py:12", 120.0, True),
        (78, "runtime validation failed", 30.0, True),
        (1, "No world was saved.", 90.0, True),
        # Exhausting the authoring time cap must stop retries immediately.
        (1, "process terminated", 3600.0, True),
        (124, "", 60.0, True),
        # Early transient session drops remain retryable.
        (1, "transient model session drop", 45.0, False),
        (137, "killed by remote transport reset", 120.0, False),
    ],
)
def test_should_stop_authoring_retry(exit_code, output, elapsed, expected):
    assert (
        _should_stop_authoring_retry(
            exit_code,
            output,
            elapsed_seconds=elapsed,
            max_duration_seconds=3600,
        )
        is expected
    )
