"""Regression tests for default workspace bootstrap error logging."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from accounts import authentication as auth_module
from accounts.authentication import APIKeyAuthentication
from tfc.constants.levels import Level


def test_default_workspace_create_failure_logs_only_error_type():
    """Bootstrap failures log the exception type without raw exception text."""
    auth = APIKeyAuthentication()
    user = SimpleNamespace(id="user-1")
    organization = SimpleNamespace(id="org-1")
    locked_membership = SimpleNamespace(
        is_active=True,
        level_or_legacy=Level.ADMIN,
    )
    marker_detail = "internal-db-detail-sentinel-9f3a"
    mock_logger = MagicMock()

    with (
        patch.object(auth_module.transaction, "atomic", return_value=nullcontext()),
        patch.object(
            auth_module,
            "get_or_create_default_workspace",
            side_effect=RuntimeError(marker_detail),
        ),
        patch.object(auth_module, "logger", mock_logger),
    ):
        result = auth._get_or_create_default_workspace(
            user,
            organization,
            locked_membership=locked_membership,
        )

    assert result is None
    mock_logger.error.assert_called_once_with(
        "default_workspace_create_failed",
        error_type="RuntimeError",
    )
    logged_args, logged_kwargs = mock_logger.error.call_args
    assert marker_detail not in repr((logged_args, logged_kwargs))
