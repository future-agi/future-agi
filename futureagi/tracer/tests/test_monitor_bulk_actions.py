"""Unit tests for UserAlertMonitorView bulk delete/mute on annotated querysets."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.exceptions import FieldError
from rest_framework.test import APIRequestFactory

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.views.monitor import UserAlertMonitorView


class _AnnotatedQuerySetStub:
    """Mimics Django's QuerySet behavior when aggregate annotations are present.

    Django raises FieldError if ``.update()`` is called directly on a queryset
    carrying ``Count``/``Max`` annotations, while ``.values_list('id', flat=True)``
    succeeds.
    """

    def __init__(self, ids):
        self._ids = list(ids)
        self.filters = []
        self.excludes = []

    def filter(self, *args, **kwargs):
        self.filters.append((args, kwargs))
        if "id__in" in kwargs:
            allowed = set(kwargs["id__in"])
            self._ids = [i for i in self._ids if i in allowed]
        return self

    def exclude(self, *args, **kwargs):
        self.excludes.append((args, kwargs))
        if "id__in" in kwargs:
            blocked = set(kwargs["id__in"])
            self._ids = [i for i in self._ids if i not in blocked]
        return self

    def exists(self):
        return bool(self._ids)

    def values_list(self, field, flat=False):
        assert field == "id" and flat is True
        return list(self._ids)

    def update(self, **kwargs):
        raise FieldError("Cannot update when aggregates are used")


class _UnannotatedQuerySetStub:
    """Plain base queryset returned by ``super().get_queryset()``."""

    def __init__(self):
        self.filtered_ids = None
        self.update_calls = []

    def filter(self, **kwargs):
        self.filtered_ids = list(kwargs["id__in"])
        return self

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return len(self.filtered_ids or [])


def _make_view_and_request(method: str, path: str, body: dict):
    factory = APIRequestFactory()
    django_request = getattr(factory, method)(path, body, format="json")
    view = UserAlertMonitorView()
    view.action_map = {}
    request = view.initialize_request(django_request)
    request.validated_data = dict(body)
    view.request = request
    view.format_kwarg = None
    return view, request


def test_bulk_delete_updates_unannotated_queryset_by_ids():
    id_a = str(uuid.uuid4())
    id_b = str(uuid.uuid4())
    annotated = _AnnotatedQuerySetStub([id_a, id_b])
    unannotated = _UnannotatedQuerySetStub()

    view, request = _make_view_and_request(
        "delete",
        "/tracer/user-alerts/",
        {"ids": [id_a]},
    )

    with (
        patch.object(view, "_base_monitor_queryset", return_value=annotated),
        patch(
            "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
            return_value=unannotated,
        ),
    ):
        response = view.delete(request)

    assert response.status_code == 200
    assert unannotated.filtered_ids == [id_a]
    assert len(unannotated.update_calls) == 1
    assert unannotated.update_calls[0]["deleted"] is True
    assert "deleted_at" in unannotated.update_calls[0]


def test_bulk_delete_select_all_with_exclude_ids_and_status_filter():
    id_a = str(uuid.uuid4())
    id_b = str(uuid.uuid4())
    annotated = _AnnotatedQuerySetStub([id_a, id_b])
    unannotated = _UnannotatedQuerySetStub()

    view, request = _make_view_and_request(
        "delete",
        "/tracer/user-alerts/",
        {
            "select_all": True,
            "exclude_ids": [id_b],
            "status": ["triggered"],
        },
    )

    with (
        patch.object(view, "_base_monitor_queryset", return_value=annotated),
        patch(
            "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
            return_value=unannotated,
        ),
    ):
        response = view.delete(request)

    assert response.status_code == 200
    assert unannotated.filtered_ids == [id_a]
    assert len(unannotated.update_calls) == 1
    assert unannotated.update_calls[0]["deleted"] is True


def test_bulk_mute_and_unmute_update_unannotated_queryset():
    id_a = str(uuid.uuid4())
    id_b = str(uuid.uuid4())

    for is_mute in (True, False):
        annotated = _AnnotatedQuerySetStub([id_a, id_b])
        unannotated = _UnannotatedQuerySetStub()
        view, request = _make_view_and_request(
            "post",
            "/tracer/user-alerts/bulk-mute/",
            {"ids": [id_a, id_b], "is_mute": is_mute},
        )

        with (
            patch.object(view, "_base_monitor_queryset", return_value=annotated),
            patch(
                "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
                return_value=unannotated,
            ),
        ):
            response = view.bulk_mute(request)

        assert response.status_code == 200
        assert unannotated.filtered_ids == [id_a, id_b]
        assert unannotated.update_calls == [{"is_mute": is_mute}]


def test_bulk_mute_select_all_with_exclude_ids():
    id_a = str(uuid.uuid4())
    id_b = str(uuid.uuid4())
    annotated = _AnnotatedQuerySetStub([id_a, id_b])
    unannotated = _UnannotatedQuerySetStub()

    view, request = _make_view_and_request(
        "post",
        "/tracer/user-alerts/bulk-mute/",
        {"select_all": True, "exclude_ids": [id_a], "is_mute": True},
    )

    with (
        patch.object(view, "_base_monitor_queryset", return_value=annotated),
        patch(
            "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
            return_value=unannotated,
        ),
    ):
        response = view.bulk_mute(request)

    assert response.status_code == 200
    assert unannotated.filtered_ids == [id_b]
    assert unannotated.update_calls == [{"is_mute": True}]


def test_derived_metric_choice_present_and_excluded_from_system_metric_options():
    assert MonitorMetricTypeChoices.DERIVED_METRIC.value == "derived_metric"

    factory = APIRequestFactory()
    project_id = str(uuid.uuid4())
    django_request = factory.get(
        f"/tracer/user-alerts/metric-options/?project_id={project_id}"
    )
    view = UserAlertMonitorView()
    view.action_map = {}
    request = view.initialize_request(django_request)
    org = SimpleNamespace(id=uuid.uuid4())
    request.organization = org
    request.user = SimpleNamespace(organization=org)
    view.request = request
    view.format_kwarg = None

    project_qs = MagicMock()
    project_qs.filter.return_value.first.return_value = SimpleNamespace(id=project_id)

    eval_qs = MagicMock()
    eval_qs.filter.return_value = []

    with (
        patch.object(view, "_visible_observe_projects", return_value=project_qs),
        patch(
            "tracer.views.monitor.CustomEvalConfig.objects.select_related",
            return_value=eval_qs,
        ),
        patch("tracer.views.monitor.alert_labels", return_value=[]),
    ):
        response = view.metric_options(request)

    assert response.status_code == 200
    metric_types = {item["metric_type"] for item in response.data["result"]}
    # A feedback score is only offered with the label it watches.
    assert MonitorMetricTypeChoices.ANNOTATION_SCORE.value not in metric_types
    assert MonitorMetricTypeChoices.DERIVED_METRIC.value not in metric_types
    assert MonitorMetricTypeChoices.EVALUATION_METRICS.value not in metric_types
    assert MonitorMetricTypeChoices.ANNOTATION_SCORE.value not in metric_types
    assert MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value in metric_types
