import uuid
from unittest.mock import patch

import pytest

from agentcc.models import AgentccRequestLog
from agentcc.views.request_log import AgentccRequestLogViewSet


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogNotFoundHandling:
    def test_retrieve_unknown_id_returns_404_without_logging_exception(
        self, auth_client
    ):
        with patch("agentcc.views.request_log.logger.exception") as mock_exc:
            response = auth_client.get(f"/agentcc/request-logs/{uuid.uuid4()}/")

        assert response.status_code == 404
        mock_exc.assert_not_called()

    @pytest.mark.parametrize(
        "url",
        [
            "/agentcc/request-logs/?page=999",
            "/agentcc/request-logs/search/?q=gpt&page=999",
            "/agentcc/request-logs/sessions/?page=999",
        ],
    )
    def test_paginated_out_of_range_page_returns_404_without_logging_exception(
        self, auth_client, url
    ):
        with patch("agentcc.views.request_log.logger.exception") as mock_exc:
            response = auth_client.get(url)

        assert response.status_code == 404
        mock_exc.assert_not_called()

    def test_session_detail_out_of_range_page_returns_404_without_logging_exception(
        self, auth_client, organization, workspace
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-session-page",
            session_id="sess-page-test",
            model="gpt-4",
            status_code=200,
        )
        with patch("agentcc.views.request_log.logger.exception") as mock_exc:
            response = auth_client.get(
                "/agentcc/request-logs/sessions/sess-page-test/?page=999"
            )

        assert response.status_code == 404
        mock_exc.assert_not_called()

    def test_unexpected_retrieve_error_still_logs_exception(self, auth_client):
        with (
            patch.object(
                AgentccRequestLogViewSet,
                "get_object",
                side_effect=RuntimeError("unexpected failure"),
            ),
            patch("agentcc.views.request_log.logger.exception") as mock_exc,
        ):
            response = auth_client.get(f"/agentcc/request-logs/{uuid.uuid4()}/")

        assert response.status_code == 404
        mock_exc.assert_called_once()
