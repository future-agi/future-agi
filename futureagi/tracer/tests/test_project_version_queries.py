"""Unit tests for ProjectVersionView query filtering and batched winner updates."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from rest_framework.test import APIRequestFactory

from tracer.views.project_version import ProjectVersionView


def _make_view(query_string: str = "") -> ProjectVersionView:
    factory = APIRequestFactory()
    drf_request = factory.get(f"/tracer/project-versions/{query_string}")
    drf_request.query_params = drf_request.GET
    drf_request.organization = SimpleNamespace(id=uuid.uuid4())
    drf_request.workspace = SimpleNamespace(id=uuid.uuid4())
    drf_request.user = SimpleNamespace(organization=drf_request.organization)
    view = ProjectVersionView()
    view.request = drf_request
    view.kwargs = {}
    return view


def test_get_queryset_defaults_to_non_deleted_and_parses_boolean_param() -> None:
    for query_string, expected_deleted in [
        ("", False),
        ("?deleted=false", False),
        ("?deleted=FALSE", False),
        ("?deleted=true", True),
        ("?deleted=True", True),
    ]:
        view = _make_view(query_string)
        base_qs = MagicMock()
        base_qs.filter.return_value = base_qs

        with patch(
            "tracer.views.project_version.BaseModelViewSetMixin.get_queryset",
            return_value=base_qs,
        ):
            view.get_queryset()

        deleted_calls = [
            call.kwargs["deleted"]
            for call in base_qs.filter.call_args_list
            if "deleted" in call.kwargs
        ]
        assert deleted_calls == [expected_deleted]


def test_project_version_winner_excludes_null_version_and_uses_bulk_update() -> None:
    org = SimpleNamespace(id=uuid.uuid4())
    project = SimpleNamespace(
        id=uuid.uuid4(),
        organization=org,
        config=[{"id": "rank", "is_visible": False}],
        save=MagicMock(),
    )
    pv1_id = uuid.uuid4()
    pv2_id = uuid.uuid4()
    pv1 = SimpleNamespace(id=pv1_id, avg_eval_score=None)
    pv2 = SimpleNamespace(id=pv2_id, avg_eval_score=None)

    factory = APIRequestFactory()
    req = factory.post(
        "/tracer/project-versions/project_version_winner/",
        {"project_id": str(project.id), "config": {"avg_cost": 2.0}},
        format="json",
    )
    req.data = {"project_id": str(project.id), "config": {"avg_cost": 2.0}}
    req.organization = org
    req.workspace = SimpleNamespace(id=uuid.uuid4())
    req.user = SimpleNamespace(organization=org)

    view = ProjectVersionView()
    view.request = req
    view.kwargs = {}

    span_qs = MagicMock()
    span_qs.using.return_value = span_qs
    span_qs.filter.return_value = span_qs
    span_qs.exclude.return_value = span_qs
    span_qs.values.return_value = span_qs
    span_qs.annotate.return_value = span_qs
    span_qs.__iter__.return_value = iter(
        [
            {"project_version_id": pv1_id, "avg_cost": 1.5, "avg_latency_ms": 10.0},
            {"project_version_id": pv2_id, "avg_cost": 3.0, "avg_latency_ms": 20.0},
        ]
    )

    eval_config_qs = MagicMock()
    eval_config_qs.using.return_value = eval_config_qs
    eval_config_qs.filter.return_value = eval_config_qs
    eval_config_qs.select_related.return_value = []

    pv_qs = MagicMock()
    pv_qs.in_bulk.return_value = {pv1_id: pv1, pv2_id: pv2}

    winner_record = MagicMock()

    with (
        patch("tracer.views.project_version.Project.objects.get", return_value=project),
        patch("tracer.views.project_version.ObservationSpan.objects", span_qs),
        patch("tracer.views.project_version.EvalLogger.objects", MagicMock()),
        patch(
            "tracer.views.project_version.CustomEvalConfig.objects",
            eval_config_qs,
        ),
        patch(
            "tracer.views.project_version.ProjectVersion.objects.filter",
            return_value=pv_qs,
        ),
        patch(
            "tracer.views.project_version.ProjectVersion.objects.get",
            side_effect=AssertionError("per-row ProjectVersion.objects.get called"),
        ),
        patch(
            "tracer.views.project_version.ProjectVersion.objects.bulk_update"
        ) as mock_bulk_update,
        patch(
            "tracer.views.project_version.ProjectVersionWinner.objects.get",
            return_value=winner_record,
        ),
    ):
        response = view.project_version_winner(req)

    assert response.status_code == 200
    span_qs.exclude.assert_called_once_with(project_version_id__isnull=True)
    mock_bulk_update.assert_called_once_with([pv1, pv2], ["avg_eval_score"])
    assert pv1.avg_eval_score == 3.0
    assert pv2.avg_eval_score == 6.0
    assert winner_record.winner_version is pv2
    winner_record.save.assert_called_once_with()
    project.save.assert_called_once_with(update_fields=["config"])
