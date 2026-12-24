"""Regression tests for telemetry body exclusion and dataset/prompt log hygiene."""

import json
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from django.http import JsonResponse
from django.test import RequestFactory
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tasks.develop_dataset import generate_new_rows
from tfc.telemetry.middleware import OTelContextMiddleware, is_sensitive_body_path

KEY_CANARY = "SYNTHETIC_PROVIDER_CREDENTIAL_CANARY_4821"
WEBHOOK_CANARY = "https://hooks.slack.com/services/T00000000/B00000000/CANARYSECRET991"
CELL_CANARY = "SYNTHETIC_EXISTING_CELL_CANARY_9911"
UNUSED_COL_CANARY = "UNUSED_COLUMN_CELL_CANARY_7744"


def _span_attributes(span) -> dict:
    return dict(call.args for call in span.set_attribute.call_args_list)


@pytest.mark.parametrize(
    "method,path,body",
    [
        (
            "post",
            "/model-hub/api-keys/",
            {
                "provider": "vertex_ai",
                "config_json": json.dumps({"private_key": KEY_CANARY}),
            },
        ),
        (
            "put",
            "/model-hub/api-keys/11111111-1111-4111-8111-111111111111/",
            {"provider": "vertex_ai", "config_json": {"private_key": KEY_CANARY}},
        ),
        (
            "patch",
            "/model-hub/api-keys/22222222-2222-4222-8222-222222222222/",
            {"provider": "openai", "key": KEY_CANARY},
        ),
        (
            "post",
            "/tracer/alerts/",
            {"kind": "metric", "webhook_url": WEBHOOK_CANARY},
        ),
        (
            "patch",
            "/tracer/alerts/metric/33333333-3333-4333-8333-333333333333/",
            {"webhook_url": WEBHOOK_CANARY},
        ),
        (
            "post",
            "/tracer/user-alerts/",
            {"slack_webhook_url": WEBHOOK_CANARY},
        ),
    ],
)
def test_credential_and_alert_write_bodies_excluded_from_otel_spans(
    settings, method, path, body
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    assert is_sensitive_body_path(path, method.upper()) is True

    rf = RequestFactory()
    request = getattr(rf, method)(
        path,
        data=json.dumps(body),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda req: JsonResponse({"ok": True}))
    middleware._capture_request(span, request)

    attrs = _span_attributes(span)
    assert "http.request.body" not in attrs
    serialized = json.dumps(attrs, default=str)
    assert KEY_CANARY not in serialized
    assert WEBHOOK_CANARY not in serialized


@pytest.mark.django_db
def test_generate_new_rows_does_not_log_existing_cell_values():
    org = Organization.objects.create(name="SynthLogOrg")
    ws = Workspace.objects.create(name="SynthLogWS", organization=org, is_default=True)
    dataset = Dataset.objects.create(
        name="SynthLogDataset",
        organization=org,
        workspace=ws,
    )
    col = Column.objects.create(
        name="customer_notes",
        data_type="text",
        source="OTHERS",
        dataset=dataset,
    )
    existing_row = Row.objects.create(
        dataset=dataset,
        order=1,
    )
    Cell.objects.create(
        dataset=dataset,
        column=col,
        row=existing_row,
        value=CELL_CANARY,
    )
    new_row = Row.objects.create(
        dataset=dataset,
        order=2,
    )

    mock_agent = MagicMock()
    mock_agent.generate_and_validate.return_value = pd.DataFrame(
        [{"customer_notes": "generated_safe_value"}]
    )

    validated_data = {
        "dataset": {
            "description": "Test description",
            "objective": "Test objective",
            "patterns": [],
        },
        "num_rows": 1,
    }
    gen_columns = [
        {"name": "customer_notes", "data_type": "text", "description": "Notes"}
    ]

    with (
        patch(
            "model_hub.tasks.develop_dataset.SyntheticDataAgent",
            return_value=mock_agent,
        ),
        patch("model_hub.tasks.develop_dataset.logger") as mock_logger,
    ):
        generate_new_rows.__wrapped__(
            dataset_id=dataset.id,
            validated_data=validated_data,
            gen_columns=gen_columns,
            new_rows_id=[new_row.id],
        )

    all_log_text = " ".join(str(call) for call in mock_logger.mock_calls)
    assert CELL_CANARY not in all_log_text
    mock_logger.info.assert_called()
    event, kwargs = mock_logger.info.call_args
    assert event == ("synthetic_row_generation_completed",)
    assert kwargs["dataset_id"] == str(dataset.id)
    assert kwargs["num_rows"] == 1
    assert kwargs["gen_columns_count"] == 1
    assert kwargs["reference_rows_count"] == 1
    assert isinstance(kwargs["duration_ms"], (int, float))


@pytest.mark.django_db
def test_prompt_preview_does_not_log_unused_column_cell_values():
    org = Organization.objects.create(name="PreviewLogOrg")
    ws = Workspace.objects.create(
        name="PreviewLogWS", organization=org, is_default=True
    )
    user = User.objects.create_user(
        email="preview-log-test@example.com",
        password="testpassword123",
        organization=org,
    )
    dataset = Dataset.objects.create(
        name="PreviewLogDataset",
        organization=org,
        workspace=ws,
    )
    used_col = Column.objects.create(
        name="topic",
        data_type="text",
        source="OTHERS",
        dataset=dataset,
    )
    unused_col = Column.objects.create(
        name="private_notes",
        data_type="text",
        source="OTHERS",
        dataset=dataset,
    )
    dataset.column_order = [str(used_col.id), str(unused_col.id)]
    dataset.save(update_fields=["column_order"])

    row = Row.objects.create(
        dataset=dataset,
        order=1,
    )
    Cell.objects.create(
        dataset=dataset,
        column=used_col,
        row=row,
        value="public topic",
    )
    Cell.objects.create(
        dataset=dataset,
        column=unused_col,
        row=row,
        value=UNUSED_COL_CANARY,
    )

    client = APIClient()
    client.force_authenticate(user=user)
    with (
        patch(
            "model_hub.views.run_prompt.request_organization",
            return_value=org,
        ),
        patch("model_hub.views.run_prompt.LiteLLMModelManager") as mock_mgr,
        patch(
            "model_hub.views.run_prompt.RunPrompt.litellm_response",
            return_value=("preview reply", {"metadata": {"usage": {}, "cost": {}}}),
        ),
        patch("model_hub.views.run_prompt.logger") as mock_logger,
    ):
        mock_mgr.return_value.get_provider.return_value = "openai"
        mock_mgr.return_value.get_api_key.return_value = "sk-test-placeholder"
        response = client.post(
            "/model-hub/develops/preview_run_prompt_column/",
            data={
                "name": "preview_output",
                "dataset_id": str(dataset.id),
                "first_n_rows": 1,
                "config": {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Summarize {{topic}}"}],
                },
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

    assert response.status_code == 200, response.content
    all_log_text = " ".join(str(call) for call in mock_logger.mock_calls)
    assert UNUSED_COL_CANARY not in all_log_text
