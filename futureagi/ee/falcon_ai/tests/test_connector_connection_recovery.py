import pytest

from ee.falcon_ai import views_connectors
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


@pytest.mark.parametrize("initially_verified", [True, False])
def test_connection_recovers_after_maintenance_page(
    initially_verified, self_hosted, names, connects, user, workspace
):
    answer = answers.web_page
    with calls.connector_server(names, lambda request: answer(request)) as (_, base):
        record = answers.verified_connector(user, workspace, f"{base}/mcp")
        if not initially_verified:
            record.is_verified = False
            record.last_error = answers.NOT_A_CONNECTOR
            record.save()
        view = views_connectors.MCPConnectorTestView
        response = calls.post_view(view, user, record)
        assert response.data["detail"] == answers.NOT_A_CONNECTOR
        assert answers.row(record).is_verified is initially_verified
        answer = calls.tool_answer
        assert calls.post_view(view, user, record).status_code == 200
        stored = answers.row(record)
        assert stored.is_verified and stored.last_error == ""
        assert stored.enabled_tool_names == ["lookup"]
