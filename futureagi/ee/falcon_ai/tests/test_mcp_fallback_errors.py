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


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "Sign in"),
        (403, "denied access"),
        (503, "HTTP 503"),
        (404, answers.NOT_A_CONNECTOR),
    ],
)
def test_web_page_does_not_hide_connector_failure(
    status, reason, self_hosted, names, connects, user, workspace
):
    def failed(request):
        return status, calls.JSON_HEADERS, b"{}"

    _, response = answers.run_view(
        views_connectors.MCPConnectorDiscoverView,
        answers.two_addresses(answers.web_page, failed),
        names,
        user,
        workspace,
        path="/api",
    )
    assert response.status_code == 502
    assert reason in response.data["detail"]


@pytest.mark.parametrize("method", answers.CALLS)
@pytest.mark.parametrize("read_only", [True, False])
def test_web_page_preserves_safe_retries(
    method, read_only, self_hosted, names, connects
):
    attempts = []

    def once(request):
        attempts.append(request.target)
        if len(attempts) == 1:
            return 503, calls.JSON_HEADERS, b"{}"
        return calls.tool_answer(request)

    tool = {**calls.TOOL, "annotations": {"readOnlyHint": read_only}}
    with calls.connector_server(
        names, answers.two_addresses(answers.web_page, once)
    ) as (_, base):
        connector = calls.connector(
            f"{base}/api", discovered_tools=[tool], enabled_tool_names=["lookup"]
        )
        result = answers.call_tool(method, connector)
    if read_only:
        assert result == calls.TOOL_ANSWERED
        assert len(attempts) == 2
    else:
        assert "outcome is unknown" in result["content"]
        assert len(attempts) == 1
