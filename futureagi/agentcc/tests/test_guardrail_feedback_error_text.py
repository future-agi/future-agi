"""An unexpected failure in the guardrail feedback API answers with a plain
sentence, never with the text of the error."""

from unittest.mock import patch

import pytest

from agentcc.views.guardrail_feedback import AgentccGuardrailFeedbackViewSet

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

URL = "/agentcc/guardrail-feedback/"
INTERNAL = 'relation "internal_table" does not exist'


@pytest.mark.parametrize(
    "path, message",
    [
        (URL, "Failed to load guardrail feedback."),
        (f"{URL}summary/", "Failed to load guardrail feedback summary."),
    ],
)
def test_a_failed_read_does_not_answer_with_the_error_text(auth_client, path, message):
    with (
        patch.object(
            AgentccGuardrailFeedbackViewSet,
            "get_queryset",
            side_effect=RuntimeError(INTERNAL),
        ),
        patch.object(
            AgentccGuardrailFeedbackViewSet,
            "_workspace_scoped_queryset",
            side_effect=RuntimeError(INTERNAL),
        ),
    ):
        response = auth_client.get(path)

    assert response.status_code == 400
    body = response.content.decode()
    assert INTERNAL not in body and "internal_table" not in body
    assert message in body


def test_a_failed_save_does_not_answer_with_the_error_text(auth_client):
    with patch(
        "agentcc.views.guardrail_feedback.AgentccGuardrailFeedbackSerializer",
        side_effect=RuntimeError(INTERNAL),
    ):
        response = auth_client.post(URL, {}, format="json")

    assert response.status_code == 400
    body = response.content.decode()
    assert "internal_table" not in body
    assert "Failed to save guardrail feedback." in body
