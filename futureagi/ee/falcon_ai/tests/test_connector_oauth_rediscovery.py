import secrets

import pytest

from ee.falcon_ai.mcp_tools import load_mcp_tools
from ee.falcon_ai.tests import (
    test_connector_answers_that_are_not_a_connector as answers,
)
from ee.falcon_ai.tests import test_connector_calls_through_the_address_check as calls

pytestmark = pytest.mark.django_db
_environment = calls._environment
self_hosted = calls.self_hosted
names = calls.names
connects = calls.connects
persistent_test_key = calls.persistent_test_key


@pytest.mark.parametrize("status", [200, 503])
def test_oauth_rediscovery_keeps_working_tools(
    status, self_hosted, names, connects, user, workspace
):
    state = secrets.token_urlsafe(16)

    def unavailable(request):
        return status, {"Content-Type": "text/plain"}, b"Unavailable"

    routed = answers.token_address_answers(answers.an_access_token, unavailable)
    with calls.connector_server(names, routed) as (_, base):
        record = calls.saved_connector(
            user,
            workspace,
            f"{base}/mcp",
            is_verified=True,
            discovered_tools=[calls.TOOL],
            enabled_tool_names=["lookup"],
            **calls.oauth_fields(
                f"{base}/token",
                oauth_state=state,
                oauth_code_verifier=secrets.token_urlsafe(48),
            ),
        )
        assert len(load_mcp_tools(user.organization, workspace)) == 1
        response = calls.callback(record, state)
    assert b"Connected successfully" not in response.content
    stored = answers.row(record)
    assert stored.last_error and stored.oauth_access_token
    assert len(load_mcp_tools(user.organization, workspace)) == 1
