"""Behavioral tests for experiment endpoint workspace scoping and dataset add-eval guards."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from model_hub.models.experiments import ExperimentsTable
from model_hub.views.develop_dataset import AddUserEvalView
from model_hub.views.experiments import (
    ExperimentDerivedVariablesView,
    ExperimentEvaluationStatsView,
    ExperimentJsonSchemaView,
    ExperimentStatsV2View,
    ExperimentStatsView,
)


def _fake_request(org_id=None, ws_id=None, data=None):
    org = SimpleNamespace(id=org_id or uuid.uuid4())
    ws = (
        SimpleNamespace(id=ws_id, is_default=False, organization=org) if ws_id else None
    )
    req = MagicMock()
    req.organization = org
    req.workspace = ws
    req.user = SimpleNamespace(organization=org, id=uuid.uuid4())
    req.data = data or {}
    req.validated_data = dict(data or {})
    return req


@pytest.mark.parametrize(
    ("view_cls", "extra_args"),
    [
        (ExperimentStatsView, ()),
        (ExperimentStatsV2View, ()),
        (ExperimentEvaluationStatsView, (uuid.uuid4(),)),
        (ExperimentJsonSchemaView, ()),
        (ExperimentDerivedVariablesView, ()),
    ],
)
def test_experiment_endpoints_use_workspace_scoped_queryset(view_cls, extra_args):
    """Experiment stats, eval stats, schema, and derived-variables endpoints scope to workspace."""
    request = _fake_request(ws_id=uuid.uuid4())
    exp_id = uuid.uuid4()

    scoped_qs = MagicMock()
    scoped_qs.prefetch_related.return_value = scoped_qs
    scoped_qs.select_related.return_value = scoped_qs
    scoped_qs.get.side_effect = ExperimentsTable.DoesNotExist()

    with patch(
        "model_hub.views.experiments._scoped_experiment_queryset",
        return_value=scoped_qs,
    ) as mock_scoped:
        response = view_cls().get(request, exp_id, *extra_args)

    mock_scoped.assert_called_once_with(request, request.organization)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_add_user_eval_scopes_knowledge_base_to_request_workspace():
    """AddUserEvalView rejects a knowledge base outside the caller's workspace."""
    ws_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    payload = {
        "name": "kb-eval",
        "template_id": str(uuid.uuid4()),
        "kb_id": str(kb_id),
        "config": {"mapping": {"output": "col1"}},
    }
    request = _fake_request(ws_id=ws_id, data=payload)

    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = dict(payload)

    kb_qs = MagicMock()
    kb_qs.exists.return_value = False

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset",
        ) as mock_ds_qs,
        patch(
            "model_hub.views.develop_dataset.UserEvalSerializer",
            return_value=fake_serializer,
        ),
        patch(
            "model_hub.views.develop_dataset.KnowledgeBaseFile.no_workspace_objects.filter",
            return_value=kb_qs,
        ) as mock_kb_filter,
        patch(
            "model_hub.utils.workspace_scope.workspace_filter",
            return_value="WS_Q_SENTINEL",
        ) as mock_ws_filter,
    ):
        mock_ds_qs.return_value.filter.return_value.first.return_value = (
            SimpleNamespace(id=dataset_id)
        )
        response = AddUserEvalView().post(request, dataset_id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_ws_filter.assert_called_once_with(request.workspace)
    mock_kb_filter.assert_called_once_with(
        "WS_Q_SENTINEL", id=str(kb_id), organization=request.organization
    )


def test_add_user_eval_save_as_template_does_not_create_template_on_mapping_refusal():
    """When required mapping keys are missing, save_as_template does not persist an EvalTemplate."""
    ws_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    tpl_id = uuid.uuid4()
    payload = {
        "name": "retryable-eval",
        "template_id": str(tpl_id),
        "save_as_template": True,
        "config": {"mapping": {}},
    }
    request = _fake_request(ws_id=ws_id, data=payload)

    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = dict(payload)

    source_template = SimpleNamespace(
        id=tpl_id,
        description="desc",
        config={"eval_type_id": "CustomPromptEvaluator"},
        eval_tags=[],
        criteria=None,
        choices=[],
        multi_choice=False,
        error_localizer_enabled=False,
        output_type_normalized="pass_fail",
        choice_scores=None,
        pass_threshold=0.5,
        template_type="single",
    )

    with (
        patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset"
        ) as mock_ds_qs,
        patch(
            "model_hub.views.develop_dataset.UserEvalSerializer",
            return_value=fake_serializer,
        ),
        patch(
            "model_hub.views.develop_dataset.UserEvalMetric.objects.filter"
        ) as mock_uem,
        patch(
            "model_hub.views.develop_dataset._request_eval_template_queryset"
        ) as mock_tpl_qs,
        patch("model_hub.utils.jev_templates.validate_jev_binding", return_value=None),
        patch(
            "model_hub.utils.eval_validators.get_required_mapping_keys_for_template",
            return_value=["output"],
        ),
        patch(
            "model_hub.utils.eval_validators.validate_required_key_mapping",
            return_value=["output"],
        ),
        patch("model_hub.views.develop_dataset.EvalTemplate") as mock_eval_template_cls,
    ):
        mock_ds_qs.return_value.filter.return_value.first.return_value = (
            SimpleNamespace(id=dataset_id)
        )
        mock_uem.return_value.exists.return_value = False
        mock_tpl_qs.return_value.filter.return_value.first.return_value = (
            source_template
        )
        mock_eval_template_cls.objects.filter.return_value.exists.return_value = False
        mock_eval_template_cls.no_workspace_objects.filter.return_value.exists.return_value = False

        response = AddUserEvalView().post(request, dataset_id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Missing required mapping keys" in str(response.data)
    mock_eval_template_cls.assert_not_called()
