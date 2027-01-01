"""Quiesced prompt job starts do not write usage, even with EE installed."""

from unittest.mock import patch

import pytest


@pytest.mark.django_db
@pytest.mark.parametrize(
    "action,data",
    [
        ("generate-prompt", {"statement": "Write a concise bug triage prompt."}),
        (
            "improve-prompt",
            {
                "existing_prompt": "Summarize this support ticket: {{ticket}}",
                "improvement_requirements": "Include severity and next action.",
            },
        ),
    ],
)
def test_quiesced_prompt_api_does_not_emit_usage(auth_client, action, data):
    with (
        patch("tfc.ee_gating.check_ee_feature"),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request"
        ) as charge,
        patch("model_hub.views.prompt_template.submit_with_retry") as submit,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        response = auth_client.post(
            f"/model-hub/prompt-templates/{action}/", data, format="json"
        )

    assert response.status_code == 503
    assert response.json() == {"code": "prompt_job_unavailable"}
    charge.assert_not_called()
    emit.assert_not_called()
    submit.assert_not_called()
