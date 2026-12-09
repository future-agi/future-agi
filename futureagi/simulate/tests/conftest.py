"""
Conftest for simulate app tests.
Provides fixtures specific to simulate models and test data.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

TEST_INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")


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


@pytest.fixture(autouse=True)
def set_integration_encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = TEST_INTEGRATION_ENCRYPTION_KEY


@pytest.fixture(autouse=True)
def stored_values_not_probed(monkeypatch):
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions._probe_values", lambda values: []
    )


@pytest.fixture(autouse=True)
def enable_harness_actors(settings):
    """Actors on, as the tests of the actors feature expect; a test of the off switch turns it off itself."""
    settings.HARNESS_ACTORS_ENABLED = True


@pytest.fixture(autouse=True)
def harness_public_base_url(settings):
    """A configured public URL, as hosted runs require; a test of the unset or plain
    HTTP case sets its own value."""
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"


@pytest.fixture(autouse=True)
def set_workspace_context_fixture(request):
    """Ensure workspace context is set for each test via thread-local storage.

    Only applies to tests that use the workspace and organization fixtures.
    """
    if "workspace" in request.fixturenames and "organization" in request.fixturenames:
        workspace = request.getfixturevalue("workspace")
        organization = request.getfixturevalue("organization")
        set_workspace_context(workspace=workspace, organization=organization)
        yield
        clear_workspace_context()
    else:
        yield


@pytest.fixture
def prompt_chat_usage_stream(monkeypatch):
    from ee.usage.services import emitter

    key = f"test:prompt-chat-usage:{uuid4()}"
    monkeypatch.setattr(emitter, "STREAM_KEY", key)
    client = emitter.get_redis()

    def acknowledge(event):
        client.xadd(key, {"event": event.model_dump_json()})

    def event_ids():
        return [
            json.loads(fields.get("event", fields.get(b"event")))["event_id"]
            for _, fields in client.xrange(key)
        ]

    try:
        yield SimpleNamespace(acknowledge=acknowledge, event_ids=event_ids)
    finally:
        client.delete(key)
