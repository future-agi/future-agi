"""Unit tests for OME-181: AnnotationQueue hard_delete audit logging.

Verifies that POST /annotation-queues/<id>/hard-delete/ (AnnotationQueueViewSet.hard_delete)
records an AuditLog entry via tfc.utils.audit.log_audit atomically alongside permanent
deletion, and does not write an audit entry when validation/authorization fails.
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

import pytest

pytestmark = pytest.mark.unit


def _invoke_hard_delete(view_mod, *, queue, user, validated_data, is_manager=True):
    viewset = view_mod.AnnotationQueueViewSet.__new__(view_mod.AnnotationQueueViewSet)
    viewset.get_object = lambda: queue
    viewset._gm = SimpleNamespace(
        forbidden_response=lambda msg: SimpleNamespace(status_code=403, data={"error": msg}),
        bad_request=lambda msg: SimpleNamespace(status_code=400, data={"error": msg}),
        success_response=lambda payload: SimpleNamespace(status_code=200, data=payload),
    )

    request = SimpleNamespace(user=user, validated_data=validated_data)

    # Unwrap @validated_request decorator to call hard_delete directly with validated_data.
    fn = view_mod.AnnotationQueueViewSet.hard_delete
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__

    delete_calls = []
    mock_qs = MagicMock()
    mock_qs.delete.side_effect = lambda: (delete_calls.append(queue.pk), (1, {}))[1]
    mock_all_objects = MagicMock()
    mock_all_objects.filter.return_value = mock_qs

    audit_calls = []

    def _fake_log_audit(**kwargs):
        audit_calls.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), **kwargs)

    atomic_entered = []

    def _fake_atomic():
        atomic_entered.append(True)
        return nullcontext()

    with (
        patch.object(view_mod, "_is_queue_manager", return_value=is_manager),
        patch.object(view_mod.AnnotationQueue, "all_objects", mock_all_objects),
        patch.object(view_mod.transaction, "atomic", side_effect=_fake_atomic),
        patch("tfc.utils.audit.log_audit", side_effect=_fake_log_audit),
    ):
        resp = fn(viewset, request, pk=str(queue.pk))

    return resp, delete_calls, audit_calls, atomic_entered


def test_hard_delete_writes_audit_log_atomically_with_permanent_deletion():
    from model_hub.views import annotation_queues as view_mod

    queue_pk = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4(), name="Acme")
    user = SimpleNamespace(id=uuid.uuid4(), email="admin@acme.com")
    queue = SimpleNamespace(
        pk=queue_pk,
        id=queue_pk,
        name="Production Triage Queue",
        organization=org,
        workspace_id=uuid.uuid4(),
    )

    resp, delete_calls, audit_calls, atomic_entered = _invoke_hard_delete(
        view_mod,
        queue=queue,
        user=user,
        validated_data={"force": True, "confirm_name": "Production Triage Queue"},
        is_manager=True,
    )

    assert resp.status_code == 200
    assert resp.data == {
        "deleted": True,
        "hard_deleted": True,
        "queue_id": str(queue_pk),
    }
    assert atomic_entered == [True]
    assert delete_calls == [queue_pk]
    assert len(audit_calls) == 1
    assert audit_calls[0] == {
        "organization": org,
        "actor": user,
        "action": "annotation_queue.hard_delete",
        "scope": "workspace",
        "target_id": str(queue_pk),
        "metadata": {"name": "Production Triage Queue"},
    }


def test_hard_delete_org_scoped_queue_uses_organization_audit_scope():
    from model_hub.views import annotation_queues as view_mod

    queue_pk = uuid.uuid4()
    org = SimpleNamespace(id=uuid.uuid4(), name="Acme")
    user = SimpleNamespace(id=uuid.uuid4())
    queue = SimpleNamespace(
        pk=queue_pk,
        id=queue_pk,
        name="Org Queue",
        organization=org,
        workspace_id=None,
    )

    resp, delete_calls, audit_calls, _ = _invoke_hard_delete(
        view_mod,
        queue=queue,
        user=user,
        validated_data={"force": True, "confirm_name": "Org Queue"},
        is_manager=True,
    )

    assert resp.status_code == 200
    assert delete_calls == [queue_pk]
    assert len(audit_calls) == 1
    assert audit_calls[0]["scope"] == "organization"
    assert audit_calls[0]["action"] == "annotation_queue.hard_delete"


def test_hard_delete_forbidden_or_invalid_does_not_write_audit_log():
    from model_hub.views import annotation_queues as view_mod

    queue = SimpleNamespace(
        pk=uuid.uuid4(),
        name="Sensitive Queue",
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace_id=None,
    )
    user = SimpleNamespace(id=uuid.uuid4())

    resp_403, del_403, audit_403, _ = _invoke_hard_delete(
        view_mod,
        queue=queue,
        user=user,
        validated_data={"force": True, "confirm_name": "Sensitive Queue"},
        is_manager=False,
    )
    assert resp_403.status_code == 403
    assert del_403 == []
    assert audit_403 == []

    resp_400, del_400, audit_400, _ = _invoke_hard_delete(
        view_mod,
        queue=queue,
        user=user,
        validated_data={"force": True, "confirm_name": "Wrong Name"},
        is_manager=True,
    )
    assert resp_400.status_code == 400
    assert del_400 == []
    assert audit_400 == []
