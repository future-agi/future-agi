"""Classify readiness reads without dispatching any environment actions."""

import pytest
from django.urls import resolve

from accounts.authentication import _is_workspace_write


@pytest.mark.parametrize(
    ("method", "action", "needs_write"),
    [
        ("get", "capabilities", False),
        ("post", "capabilities", False),
        ("post", "run", True),
    ],
    ids=["whole-suite-read", "selected-read", "run-mutation"],
)
def test_readiness_workspace_write_guard(rf, method, action, needs_write):
    path = f"/simulate/api/harness-environments/00000000-0000-4000-8000-000000000001/{action}/"
    request = getattr(rf, method)(path)
    request.resolver_match = resolve(path)

    assert _is_workspace_write(request) is needs_write
