"""Shared pytest fixtures for Temporal workflow tests."""

import os
from pathlib import Path

import pytest


@pytest.fixture
def temporal_test_server_options():
    """Use CI's verified binary; preserve the SDK default for local test runs."""
    path = os.environ.get("TEMPORAL_TEST_SERVER")
    if path is None:
        return {}
    if not Path(path).is_file() or not os.access(path, os.X_OK):
        raise pytest.UsageError(
            f"TEMPORAL_TEST_SERVER is not an executable file: {path!r}"
        )
    # The SDK guarantees that existing_path never attempts a download.
    return {"test_server_existing_path": path}
