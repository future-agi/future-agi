"""The generated agent tools and the observability switch.

``create_agent`` is generated from the MCP catalog and calls the real API view
in-process. These tests send every case through the path an MCP tool call takes
below the transport: the tool from the registry, the executor, the real DRF view,
the real switch and the database.
Only the two reads the switch makes about the agent and the provider list are
stood in, as in ``test_observability_switch``.

``catches:`` comments name the bug a test is there to catch.
"""

import uuid
from unittest.mock import patch

import pytest

from ai_tools import error_codes
from ai_tools.base import ToolContext
from ai_tools.registry import registry as tool_registry
from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    ensure_urlconf_loaded,
    executor,
)
from mcp_server.generated_registry import registry
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.services import observability_switch
from tracer.services.observability_switch import observability_is_on
from tracer.tests.test_observability_switch import (
    AGENT_ID_MESSAGE,
    _created,
    make_summary,
    seams,
)

REFUSAL_CODE = "observability_prerequisite_missing"
PROJECT_ERROR = "observability project could not be created"


@pytest.fixture
def mcp(auth_client, user, workspace):
    """The caller an MCP credential authenticated as, on a cold worker."""
    # The HTTP client of the fixture patches ``APIView.initial``; the MCP path
    # resolves the tenant from the request headers instead, so take it off.
    auth_client.stop_workspace_injection()
    clear_workspace_context()
    ensure_urlconf_loaded()
    return MCPRequestContext(
        user=user, organization=user.organization, workspace=workspace
    )


def _result(name, arguments, mcp):
    """Run the tool as the assistant does; return its ``ToolResult``."""
    context = ToolContext(
        user=mcp.user, organization=mcp.organization, workspace=mcp.workspace
    )
    return tool_registry.get(name).run(arguments, context)


def _body(name, arguments, mcp):
    """Run the tool as an MCP client does; return the view's answer."""
    return executor.execute_sync(registry.get(name), arguments, mcp)


def _create_arguments(name, **overrides):
    arguments = {
        "agent_name": name,
        "agent_type": "voice",
        "commit_message": "Initial version",
        "provider": "vapi",
        "contact_number": "+12345678901",
        "inbound": True,
        "languages": ["en"],
        "description": "An observed bot",
        "assistant_id": "assistant-1",
        "api_key": "test-key",
        "authentication_method": "api_key",
        "observability_enabled": True,
    }
    arguments.update(overrides)
    return arguments


def _assert_missing_assistant_id(result):
    """The tool answered with the switch's refusal, field by field."""
    assert result.is_error
    assert result.error_code == error_codes.VALIDATION_ERROR
    assert AGENT_ID_MESSAGE in result.content
    assert result.data["code"] == REFUSAL_CODE
    assert result.data["details"] == {"assistant_id": [AGENT_ID_MESSAGE]}


# ---------------------------------------------------------------------------
# The schemas
# ---------------------------------------------------------------------------


def test_retired_agent_edit_tools_are_not_generated():
    # catches: the legacy edit and version tools coming back, which make a version
    # outside the version engine that Build environment then refuses
    for name in ("update_agent", "create_agent_version"):
        assert registry.get(name) is None
        assert tool_registry.get(name) is None
    assert (
        "remove_names"
        in registry.get("change_agent_version").request["parameters"]["body"]
    )


# ---------------------------------------------------------------------------
# create_agent
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCreateAgentTool:
    def test_refusal_is_a_validation_error_and_leaves_no_agent(self, mcp):
        # catches: the switch's refusal coming back as a success, or as an
        # internal error, or the agent row surviving a refused create
        name = f"Refused {uuid.uuid4().hex[:8]}"
        created = _created()
        credentials = ProviderCredentials.no_workspace_objects.count()
        refusing = make_summary(missing=("provider_agent_id",))

        with seams(refusing):
            result = _result("create_agent", _create_arguments(name), mcp)

        _assert_missing_assistant_id(result)
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert not AgentVersion.objects.filter(
            agent_definition__agent_name=name
        ).exists()
        assert ProviderCredentials.no_workspace_objects.count() == credentials
        assert _created() == created

    def test_turn_on_links_the_new_agent(self, mcp):
        # catches: the create tool not passing observability_enabled to the view
        name = f"Observed {uuid.uuid4().hex[:8]}"

        with seams(make_summary()):
            result = _result("create_agent", _create_arguments(name), mcp)

        assert not result.is_error
        agent = AgentDefinition.no_workspace_objects.get(agent_name=name)
        assert observability_is_on(agent)

    def test_project_error_writes_nothing(self, mcp):
        # catches: a half-made agent left behind when the switch cannot make
        # its project (the view answers 500 and rolls its writes back)
        name = f"Broken {uuid.uuid4().hex[:8]}"
        created = _created()

        with (
            seams(make_summary()),
            patch.object(
                observability_switch,
                "create_observability_provider",
                return_value={"error": "Invalid data"},
            ),
            pytest.raises(APIExecutionError) as caught,
        ):
            _body("create_agent", _create_arguments(name), mcp)

        assert caught.value.status_code == 500
        assert PROJECT_ERROR in str(caught.value)
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert not AgentVersion.objects.filter(
            agent_definition__agent_name=name
        ).exists()
        assert _created() == created
