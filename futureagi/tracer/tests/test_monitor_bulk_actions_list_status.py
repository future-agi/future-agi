"""Regression tests for Monitors bulk actions and list status.

Verifies that:
- ``_monitor_list_status`` returns ``healthy``, ``triggered``, and ``needs_project``.
- ``UserAlertMonitorView.delete`` and ``bulk_mute`` materialize matching IDs from
  the annotated ``_base_monitor_queryset()`` and run ``.update(...)`` on the
  clean un-annotated ``super().get_queryset()`` (avoiding Django's FieldError
  when calling ``.update()`` on a queryset with ``Count``/``Max`` annotations).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from rest_framework.test import APIRequestFactory

from tracer.views.monitor import UserAlertMonitorView, _monitor_list_status


class _AnnotatedQuerysetStub:
    """Simulates Django raising when .update() is called on an annotated queryset."""

    def __init__(self, ids):
        self._ids = list(ids)
        self.filtered_ids = None
        self.excluded_ids = None

    def filter(self, **kwargs):
        if "id__in" in kwargs:
            self.filtered_ids = list(kwargs["id__in"])
            self._ids = [i for i in self._ids if i in self.filtered_ids]
        return self

    def exclude(self, **kwargs):
        if "id__in" in kwargs:
            self.excluded_ids = list(kwargs["id__in"])
            self._ids = [i for i in self._ids if i not in self.excluded_ids]
        return self

    def values_list(self, field, flat=False):
        assert field == "id" and flat is True
        return list(self._ids)

    def update(self, **kwargs):
        raise AssertionError(
            "Aggregate functions are not allowed in UPDATE; must update clean queryset"
        )


def test_monitor_list_status_covers_all_states():
    assert (
        _monitor_list_status(
            SimpleNamespace(project_id=None, has_unresolved_logs=False)
        )
        == "needs_project"
    )
    assert (
        _monitor_list_status(
            SimpleNamespace(project_id=uuid4(), has_unresolved_logs=True)
        )
        == "triggered"
    )
    assert (
        _monitor_list_status(
            SimpleNamespace(project_id=uuid4(), has_unresolved_logs=False)
        )
        == "healthy"
    )


def test_bulk_mute_updates_unannotated_queryset_by_ids_and_select_all():
    id_a, id_b = uuid4(), uuid4()
    factory = APIRequestFactory()

    for payload, expected_ids in [
        ({"ids": [id_a], "is_mute": True, "select_all": False}, [id_a]),
        ({"select_all": True, "exclude_ids": [id_b], "is_mute": False}, [id_a]),
    ]:
        annotated_qs = _AnnotatedQuerysetStub([id_a, id_b])
        clean_qs = MagicMock()
        clean_qs.filter.return_value.update.return_value = len(expected_ids)

        view = UserAlertMonitorView()
        request = factory.post("/tracer/user-alerts/bulk-mute/", payload, format="json")
        request.data = payload
        request.validated_data = {
            "ids": payload.get("ids", []),
            "is_mute": payload["is_mute"],
            "select_all": payload["select_all"],
            "exclude_ids": payload.get("exclude_ids", []),
            "search_text": "",
            "project_id": [],
            "status": [],
            "metric_type": [],
        }

        with (
            patch.object(
                UserAlertMonitorView,
                "_base_monitor_queryset",
                return_value=annotated_qs,
            ),
            patch(
                "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
                return_value=clean_qs,
            ),
        ):
            # Call the underlying unbound method past @validated_request decorator
            resp = UserAlertMonitorView.bulk_mute.__wrapped__(view, request)

        assert resp.status_code == 200
        clean_qs.filter.assert_called_once()
        clean_qs.filter.return_value.update.assert_called_once_with(
            is_mute=payload["is_mute"]
        )


def test_bulk_delete_updates_unannotated_queryset_by_ids_and_select_all():
    id_a, id_b = uuid4(), uuid4()
    factory = APIRequestFactory()

    for payload in [
        {"ids": [id_a]},
        {"select_all": True, "exclude_ids": [id_b]},
    ]:
        annotated_qs = _AnnotatedQuerysetStub([id_a, id_b])
        clean_qs = MagicMock()
        clean_qs.filter.return_value.update.return_value = 1

        view = UserAlertMonitorView()
        request = factory.delete("/tracer/user-alerts/", payload, format="json")
        request.data = payload

        with (
            patch.object(
                UserAlertMonitorView,
                "_base_monitor_queryset",
                return_value=annotated_qs,
            ),
            patch(
                "tracer.views.monitor.BaseModelViewSetMixinWithUserOrg.get_queryset",
                return_value=clean_qs,
            ),
        ):
            resp = view.delete(request)

        assert resp.status_code == 200
        clean_qs.filter.assert_called_once()
        update_kwargs = clean_qs.filter.return_value.update.call_args.kwargs
        assert update_kwargs["deleted"] is True
        assert update_kwargs["deleted_at"] is not None
