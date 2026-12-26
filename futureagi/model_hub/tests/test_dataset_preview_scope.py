"""Behavioral unit tests for dataset preview and compare-datasets evaluation scope propagation."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest import mock

from rest_framework.request import Request as DRFRequest
from rest_framework.test import APIRequestFactory

from model_hub.views import develop_dataset as dd


def _make_post_request(path: str, payload: dict, *, org, workspace, user) -> DRFRequest:
    factory = APIRequestFactory()
    django_req = factory.post(path, payload, format="json")
    request = DRFRequest(django_req)
    request._full_data = payload
    request.organization = org
    request.workspace = workspace
    request._user = user
    return request


def test_preview_run_eval_passes_dataset_organization_and_workspace_to_runner() -> None:
    """PreviewRunEvalView must pass the dataset's org and workspace IDs to EvaluationRunner."""
    org = SimpleNamespace(id=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())
    user = SimpleNamespace(id=uuid.uuid4(), organization=org, is_authenticated=True)
    ds_id = str(uuid.uuid4())
    tpl_id = str(uuid.uuid4())
    dataset = SimpleNamespace(
        id=ds_id,
        organization=org,
        organization_id=org.id,
        workspace_id=ws.id,
        source="ui",
    )
    eval_template = SimpleNamespace(
        id=tpl_id,
        config={"eval_type_id": "custom_eval", "run_prompt_column": False},
    )
    row = SimpleNamespace(id=uuid.uuid4(), order=1)

    captured_runner_kwargs: dict = {}

    class _FakeRunner:
        def __init__(self, *args, **kwargs) -> None:
            captured_runner_kwargs.update(kwargs)

    rows_qs = mock.MagicMock()
    rows_qs.order_by.return_value = [row]

    tpl_qs = mock.MagicMock()
    tpl_qs.filter.return_value.first.return_value = eval_template

    ds_qs = mock.MagicMock()
    ds_qs.filter.return_value.first.return_value = dataset

    payload = {
        "template_id": tpl_id,
        "config": {"mapping": {}, "config": {}},
        "model": "gpt-4o-mini",
    }
    request = _make_post_request(
        f"/model-hub/develops/preview-run-eval/{ds_id}/",
        payload,
        org=org,
        workspace=ws,
        user=user,
    )

    with (
        mock.patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        mock.patch.object(dd, "_request_dataset_queryset", return_value=ds_qs),
        mock.patch.object(
            dd,
            "Row",
            SimpleNamespace(objects=mock.MagicMock(filter=lambda **kw: rows_qs)),
        ),
        mock.patch.object(dd, "_request_eval_template_queryset", return_value=tpl_qs),
        mock.patch(
            "evaluations.engine.version_switch.build_from_version_enabled",
            return_value=False,
        ),
        mock.patch(
            "model_hub.utils.jev_templates.validate_jev_binding", return_value=None
        ),
        mock.patch.object(dd, "EvaluationRunner", _FakeRunner),
        mock.patch.object(
            dd, "normalize_eval_runtime_config", side_effect=lambda _t, cfg: cfg
        ),
        mock.patch.object(dd, "wrap_for_thread", side_effect=lambda fn: fn),
        mock.patch.object(
            dd,
            "process_eval_for_single_row",
            return_value={"row_id": str(row.id), "score": 1.0},
        ),
    ):
        response = dd.PreviewRunEvalView().post(request, ds_id)

    assert response.status_code == 200, getattr(response, "data", None)
    assert captured_runner_kwargs["organization_id"] == org.id
    assert captured_runner_kwargs["workspace_id"] == ws.id


def test_compare_preview_run_eval_passes_scope_to_runner_and_row_worker() -> None:
    """ComparePreviewRunEvalView must pass org/workspace to EvaluationRunner and organization to row worker."""
    org = SimpleNamespace(id=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())
    user = SimpleNamespace(id=uuid.uuid4(), organization=org, is_authenticated=True)
    ds_id = str(uuid.uuid4())
    tpl_id = str(uuid.uuid4())
    row_id = str(uuid.uuid4())
    dataset = SimpleNamespace(
        id=ds_id,
        organization=org,
        organization_id=org.id,
        workspace_id=ws.id,
        source="ui",
    )
    eval_template = SimpleNamespace(
        id=tpl_id,
        config={"eval_type_id": "custom_eval", "run_prompt_column": False},
    )
    row = SimpleNamespace(id=row_id, dataset_id=ds_id, dataset=dataset, order=1)

    captured_runner_kwargs: dict = {}
    captured_worker_kwargs: list[dict] = []

    class _FakeRunner:
        def __init__(self, *args, **kwargs) -> None:
            captured_runner_kwargs.update(kwargs)

    def _fake_worker(*args, **kwargs):
        captured_worker_kwargs.append(kwargs)
        return {"row_id": row_id, "score": 1.0}

    tpl_qs = mock.MagicMock()
    tpl_qs.filter.return_value.first.return_value = eval_template

    rows_qs = mock.MagicMock()
    rows_qs.filter.return_value = rows_qs
    rows_qs.select_related.return_value = [row]
    rows_qs.order_by.return_value = [row]
    rows_qs.__iter__.return_value = iter([row])

    payload = {
        "dataset_ids": [ds_id],
        "template_id": tpl_id,
        "dataset_info": {"base_1": {ds_id: row_id}},
        "config": {"mapping": {}, "config": {}},
        "model": "gpt-4o-mini",
    }
    request = _make_post_request(
        "/model-hub/develops/compare-preview-run-eval/",
        payload,
        org=org,
        workspace=ws,
        user=user,
    )

    with (
        mock.patch.object(dd, "_request_lacks_compare_scope", return_value=False),
        mock.patch.object(dd, "_request_eval_template_queryset", return_value=tpl_qs),
        mock.patch.object(
            dd, "_scoped_compare_selection", return_value={ds_id: dataset}
        ),
        mock.patch(
            "evaluations.engine.version_switch.build_from_version_enabled",
            return_value=False,
        ),
        mock.patch.object(dd, "EvaluationRunner", _FakeRunner),
        mock.patch.object(dd, "_request_row_queryset", return_value=rows_qs),
        mock.patch.object(
            dd,
            "_request_column_queryset",
            return_value=mock.MagicMock(filter=lambda **kw: []),
        ),
        mock.patch.object(dd, "wrap_for_thread", side_effect=lambda fn: fn),
        mock.patch.object(dd, "process_eval_for_single_row", side_effect=_fake_worker),
    ):
        response = dd.ComparePreviewRunEvalView().post(request)

    assert response.status_code == 200, getattr(response, "data", None)
    assert captured_runner_kwargs["organization_id"] == org.id
    assert captured_runner_kwargs["workspace_id"] == ws.id
    assert len(captured_worker_kwargs) == 1
    assert captured_worker_kwargs[0]["organization"] is org
