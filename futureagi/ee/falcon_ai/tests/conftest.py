import pytest

from ai_tools.base import ToolContext

# AGENT_ENGINE_TEST=python|python_v2|omega runs the tests of this folder on that loop.
from ee.agent_runtime.tests.engine_under_test import (  # noqa: F401
    agent_engine_under_test,
    no_custom_models_without_a_database,
    no_mark_around_inputs,
    pytest_collection_modifyitems,
    pytest_terminal_summary,
    tools_without_a_database,
)
from ee.falcon_ai.models import Conversation, Message
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture(autouse=True)
def _allow_falcon_ai_in_falcon_tests(monkeypatch):
    """Allow FALCON_AI through tfc.ee_gating for Falcon AI unit tests.

    Tests that exercise the license gate itself override or patch
    ``check_ee_feature`` / ``service.check`` explicitly.
    """
    from tfc import ee_gating

    real_check = ee_gating.check_ee_feature

    def _check(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == ee_gating.EEFeature.FALCON_AI.value:
            return None
        return real_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", _check)


@pytest.fixture
def conversation(user, workspace):
    """Create a test conversation."""
    return Conversation.objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        title="Test Conversation",
    )


@pytest.fixture
def message(conversation):
    """Create a test assistant message."""
    return Message.objects.create(
        conversation=conversation,
        role="assistant",
        content="Hello, I am Falcon AI.",
    )


@pytest.fixture
def user_message(conversation):
    """Create a test user message."""
    return Message.objects.create(
        conversation=conversation,
        role="user",
        content="Help me analyze my data",
    )


@pytest.fixture
def falcon_context(user, workspace):
    """ToolContext for Falcon AI tests."""
    org = user.organization
    set_workspace_context(workspace=workspace, organization=org, user=user)
    ctx = ToolContext(
        user=user, organization=org, workspace=workspace, support_session=False
    )
    yield ctx
    clear_workspace_context()


from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (
    socket_harness as socket_harness,
)
