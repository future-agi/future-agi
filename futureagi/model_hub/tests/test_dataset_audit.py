"""Audit reads use durable records and never cross the caller's tenant."""

from datetime import timedelta

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.row_activity import RowActivity
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.middleware.workspace_context import clear_workspace_context

URL = "/model-hub/audit/"
SCOPE_ERROR = "Give a scope: dataset:<id>, experiment:<id> or workspace:<id>."


@pytest.fixture
def tenants(db):
    a, b = _tenant("audit-a"), _tenant("audit-b")
    clients = {"a": _client(a), "b": _client(b)}
    # Isolate explicit history from the fixture's row insert triggers.
    RowActivity.objects.filter(row__dataset__in=[a["dataset"], b["dataset"]]).delete()
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def query(tenant, kind="dataset", **extra):
    return {"scope": f"{kind}:{tenant[kind].pk}", **extra}


def version(tenant, description="Saved snapshot"):
    return DatasetVersion.objects.create(
        dataset=tenant["dataset"], created_by=tenant["user"], description=description
    )


def read(client, params):
    response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


def test_audit_route_and_empty_flat_contract(tenants):
    a, _, clients = tenants
    body = read(clients["a"], query(a))
    # Import after the route assertion: tests-only BASE fails for missing route.
    from model_hub.serializers.dataset_audit import DatasetAuditResponseSerializer
    from model_hub.views.dataset_audit import DatasetAuditView

    assert resolve(URL).func.view_class is DatasetAuditView
    assert set(body) == {
        "entries",
        "next_cursor",
        "total",
        "page_size",
        "scope",
        "groups",
        "actors",
        "coverage",
    }
    assert body["entries"] == []
    assert body["next_cursor"] is None
    assert body["total"] == 0
    assert body["page_size"] == 50
    assert body["scope"] == {
        "kind": "dataset",
        "id": str(a["dataset"].pk),
        "name": a["dataset"].name,
    }
    assert body["actors"] == []
    assert [g["key"] for g in body["groups"]] == [
        "versions",
        "labels",
        "rows",
        "access",
        "sharing",
        "reviews",
        "runs",
        "evaluators",
    ]
    assert [g["count"] for g in body["groups"]] == [0] * 8
    serializer = DatasetAuditResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    schema = DatasetAuditView.get._swagger_auto_schema
    assert schema["responses"][200] is DatasetAuditResponseSerializer


def test_saved_version_is_read_back_with_exact_entry_fields(tenants):
    a, _, clients = tenants
    saved = clients["a"].post(
        f"/model-hub/datasets/{a['dataset'].pk}/versions/",
        {"items": [], "description": "Ready for review"},
        format="json",
    )
    assert saved.status_code == 201, saved.content
    record = DatasetVersion.no_workspace_objects.get(pk=saved.json()["result"]["id"])
    body = read(clients["a"], query(a))
    assert body["total"] == 1
    logged = AuditLog.objects.get(action="dataset.version_saved", target_id=record.pk)
    assert body["entries"] == [
        {
            "id": f"log:{logged.pk}",
            "at": logged.created_at.isoformat().replace("+00:00", "Z"),
            "action": "dataset.version_saved",
            "action_label": "saved a version",
            "actor": {"id": str(a["user"].pk), "name": a["user"].name, "kind": "user"},
            "scope": body["scope"],
            "target": {"kind": "version", "id": str(record.pk), "label": None},
            "summary": "Ready for review",
            "changes": {"after": {"description": "Ready for review"}},
            "diff": [
                {"field": "description", "before": "—", "after": "Ready for review"}
            ],
            "note": None,
            "source": "log",
        }
    ]
    assert body["groups"][0] == {
        "key": "versions",
        "label": "Versions",
        "actions": ["dataset.version_saved"],
        "count": 1,
    }
    assert body["actors"] == [{"id": str(a["user"].pk), "name": a["user"].name}]
    assert read(clients["a"], query(a))["entries"] == body["entries"]


def test_other_tenant_and_other_workspace_are_not_found(tenants):
    a, b, clients = tenants
    version(a)
    assert read(clients["a"], query(a))["total"] == 1
    for params in (query(a), query(a, "workspace")):
        response = clients["b"].get(URL, params)
        assert response.status_code == 404
        assert response.json()["status"] is False
        assert a["dataset"].name not in str(response.json())
    assert read(clients["b"], query(b))["entries"] == []
    workspace = Workspace.objects.create(
        name="Other audit workspace", organization=a["org"], created_by=a["user"]
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(workspace=workspace)
    response = clients["a"].get(URL, query(a))
    assert response.status_code == 404
    assert response.json()["error"] == "Dataset not found"


def test_viewer_can_read_dataset_but_not_workspace_history(tenants):
    a, _, clients = tenants
    version(a)
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"], organization=a["org"]
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"], workspace=a["workspace"]
    ).update(level=1, role="workspace_viewer")
    a["user"].organization_role = "Viewer"
    a["user"].save(update_fields=["organization_role"])
    assert read(clients["a"], query(a))["total"] == 1
    response = clients["a"].get(URL, query(a, "workspace"))
    assert response.status_code == 403
    assert response.json()["error"] == "Only workspace admins can do this."
    assert response.json()["code"] == "permission_denied"


def test_workspace_admin_can_read_without_organization_admin_role(tenants):
    a, _, clients = tenants
    version(a)
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"], organization=a["org"]
    ).update(level=3, role="Member")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"], workspace=a["workspace"]
    ).update(level=8, role="workspace_admin")
    body = read(clients["a"], query(a, "workspace"))
    assert body["total"] == 1
    assert body["scope"]["kind"] == "workspace"
    assert body["entries"][0]["scope"]["id"] == str(a["dataset"].pk)


def test_row_delete_appears_without_losing_deleted_row_history(tenants):
    a, _, clients = tenants
    row = a["rows"][0]
    response = clients["a"].delete(
        f"/model-hub/develops/{a['dataset'].pk}/delete_row/",
        {"row_ids": [str(row.pk)]},
        format="json",
    )
    assert response.status_code == 200, response.content
    body = read(clients["a"], query(a, action="dataset.rows_deleted"))
    assert body["total"] == 1
    event = body["entries"][0]
    assert event["action_label"] == "deleted rows"
    assert event["actor"]["id"] == str(a["user"].pk)
    assert event["target"] == {"kind": "row", "id": str(row.pk), "label": None}
    assert event["changes"] == {
        "before": {"deleted": False},
        "after": {"deleted": True},
    }


def test_experiment_scope_contains_only_actual_run_starts(tenants):
    a, b, clients = tenants
    snapshot = version(a)
    experiment = ExperimentsTable.objects.create(
        dataset=a["dataset"], name="Scoped experiment", user=a["user"]
    )
    run = ExperimentRun.objects.create(
        experiment=experiment,
        dataset_version=snapshot,
        started_at=timezone.now(),
        status="running",
        ordinal=1,
        model_config={"token": "not-for-audit"},
    )
    ExperimentRun.objects.create(experiment=experiment, dataset_version=snapshot)
    params = {"scope": f"experiment:{experiment.pk}"}
    body = read(clients["a"], params)
    assert body["total"] == 1
    event = body["entries"][0]
    assert event["id"] == f"run:{run.pk}"
    assert event["actor"] is None
    assert event["scope"] == {
        "kind": "experiment",
        "id": str(experiment.pk),
        "name": experiment.name,
    }
    assert event["changes"] == {"after": {"run": "#1"}}
    assert "not-for-audit" not in str(body)
    assert clients["b"].get(URL, params).status_code == 404
    assert read(clients["b"], query(b))["total"] == 0


def test_export_pages_remain_stable_when_new_records_arrive(tenants):
    a, _, clients = tenants
    records = [version(a, str(i)) for i in range(5)]
    at = timezone.now() - timedelta(minutes=1)
    DatasetVersion.no_workspace_objects.filter(pk__in=[v.pk for v in records]).update(
        created_at=at
    )
    expected = sorted([f"version:{v.pk}" for v in records], reverse=True)
    first = read(clients["a"], query(a, page_size=2))
    assert first["total"] == 5
    assert [e["id"] for e in first["entries"]] == expected[:2]
    version(a, "New arrival")
    seen = [e["id"] for e in first["entries"]]
    cursor = first["next_cursor"]
    for _ in range(5):
        if cursor is None:
            break
        page = read(clients["a"], query(a, page_size=2, cursor=cursor))
        seen.extend(e["id"] for e in page["entries"])
        cursor = page["next_cursor"]
    assert cursor is None
    assert seen == expected


def test_action_actor_and_time_filters_keep_unfiltered_facets(tenants):
    a, _, clients = tenants
    older = version(a, "Old")
    recent = version(a, "Recent")
    cutoff = timezone.now() - timedelta(days=1)
    DatasetVersion.no_workspace_objects.filter(pk=older.pk).update(
        created_at=cutoff - timedelta(days=1)
    )
    params = query(a, since=cutoff.isoformat(), actor=str(a["user"].pk))
    body = read(clients["a"], params)
    assert [e["id"] for e in body["entries"]] == [f"version:{recent.pk}"]
    filtered = read(clients["a"], {**params, "action": "dataset.label_moved"})
    assert filtered["total"] == 0
    assert filtered["groups"] == body["groups"]
    assert filtered["actors"] == body["actors"]
    assert read(clients["a"], query(a, until=cutoff.isoformat()))["total"] == 1


@pytest.mark.parametrize("scope", [None, "", "other:id", "dataset:"])
def test_invalid_scope_uses_prototype_error(tenants, scope):
    _, _, clients = tenants
    response = clients["a"].get(URL, {} if scope is None else {"scope": scope})
    assert response.status_code == 400
    assert response.json() == {"status": False, "error": SCOPE_ERROR}


@pytest.mark.parametrize(
    "extra,field,message",
    [
        (
            {"page_size": 0},
            "page_size",
            "Ensure this value is greater than or equal to 1.",
        ),
        (
            {"page_size": 201},
            "page_size",
            "Ensure this value is less than or equal to 200.",
        ),
        ({"page_size": "bad"}, "page_size", "A valid integer is required."),
        ({"surprise": "x"}, "surprise", "Unknown field."),
        ({"cursor": "bad"}, "cursor", "This audit cursor is invalid or expired."),
    ],
)
def test_invalid_query_is_refused(tenants, extra, field, message):
    a, _, clients = tenants
    response = clients["a"].get(URL, query(a, **extra))
    assert response.status_code == 400
    assert response.json()["details"][field] == [message]


def test_dates_and_cursor_reuse_are_refused(tenants):
    a, _, clients = tenants
    version(a)
    version(a)
    cursor = read(clients["a"], query(a, page_size=1))["next_cursor"]
    cursor_error = "This audit cursor is invalid or expired."
    for params, field, message in (
        (query(a, since="invalid"), "since", "Use an ISO 8601 timestamp."),
        (
            query(a, since="2026-02-02T00:00:00Z", until="2026-01-01T00:00:00Z"),
            "until",
            "Must be at or after since.",
        ),
        (
            query(a, cursor=cursor, action="dataset.version_saved"),
            "cursor",
            cursor_error,
        ),
        (query(a, "workspace", cursor=cursor), "cursor", cursor_error),
    ):
        response = clients["a"].get(URL, params)
        assert response.status_code == 400
        assert response.json()["details"][field] == [message]


def test_endpoint_is_read_only_and_requires_authentication(tenants):
    a, _, clients = tenants
    version(a)
    assert read(clients["a"], query(a))["total"] == 1
    before = DatasetVersion.no_workspace_objects.count()
    for method in ("post", "put", "patch", "delete"):
        response = getattr(clients["a"], method)(URL, {}, format="json")
        assert response.status_code == 405
    assert DatasetVersion.no_workspace_objects.count() == before
    assert APIClient().get(URL, query(a)).status_code in (401, 403)


def test_soft_deleted_records_keep_their_original_history(tenants):
    a, _, clients = tenants
    snapshot = version(a)
    experiment = ExperimentsTable.objects.create(
        dataset=a["dataset"], name="Retained history", user=a["user"]
    )
    run = ExperimentRun.objects.create(
        experiment=experiment, dataset_version=snapshot, started_at=timezone.now()
    )
    expected = read(clients["a"], query(a))["entries"]
    assert len(expected) == 2
    DatasetVersion.no_workspace_objects.filter(pk=snapshot.pk).update(deleted=True)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(deleted=True)
    assert read(clients["a"], query(a))["entries"] == expected


def test_mixed_sources_are_ordered_across_page_boundaries(tenants):
    a, _, clients = tenants
    snapshot = version(a)
    experiment = ExperimentsTable.objects.create(
        dataset=a["dataset"], name="Mixed history", user=a["user"]
    )
    at = snapshot.created_at
    run = ExperimentRun.objects.create(
        experiment=experiment, dataset_version=snapshot, started_at=at
    )
    event = RowActivity.objects.create(
        row=a["rows"][0],
        subject="row",
        action="delete",
        at=at,
        actor_id=str(a["user"].pk),
        actor=a["user"].name,
    )
    first = read(clients["a"], query(a, page_size=1))
    second = read(clients["a"], query(a, page_size=1, cursor=first["next_cursor"]))
    third = read(clients["a"], query(a, page_size=1, cursor=second["next_cursor"]))
    assert [page["entries"][0]["id"] for page in (first, second, third)] == [
        f"version:{snapshot.pk}",
        f"run:{run.pk}",
        f"row:{event.pk}",
    ]
    assert [page["total"] for page in (first, second, third)] == [3, 3, 3]
    assert third["next_cursor"] is None


def set_tag(client, tenant, snapshot, tag, **extra):
    return client.patch(
        f"/model-hub/datasets/{tenant['dataset'].pk}/versions/{snapshot.pk}/",
        {"tag": tag, **extra},
        format="json",
    )


def test_label_create_move_clear_and_noop_have_exact_durable_history(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    first, second = version(a), version(a)
    assert set_tag(clients["a"], a, first, "stable").status_code == 200
    assert set_tag(clients["a"], a, first, "stable").status_code == 200
    moved = set_tag(clients["a"], a, second, "stable", note="Validated")
    assert moved.status_code == 200
    assert set_tag(clients["a"], a, second, None).status_code == 200
    body = read(clients["a"], query(a, action="dataset.label_moved"))
    assert body["total"] == 3
    assert body["groups"][1]["count"] == 3
    assert [e["changes"] for e in body["entries"]] == [
        {"before": {"version": str(second.pk)}, "after": {"version": None}},
        {"before": {"version": str(first.pk)}, "after": {"version": str(second.pk)}},
        {"before": {"version": None}, "after": {"version": str(first.pk)}},
    ]
    assert [e["note"] for e in body["entries"]] == [None, "Validated", None]
    for event in body["entries"]:
        assert event["action_label"] == "moved a label"
        assert event["source"] == "log"
        assert event["summary"] == "stable"
        assert event["actor"] == {
            "id": str(a["user"].pk),
            "name": a["user"].name,
            "kind": "user",
        }
        assert event["target"] == {
            "kind": "label",
            "id": f"{a['dataset'].pk}:stable",
            "label": "stable",
        }
    expected = body["entries"]
    DatasetVersion.no_workspace_objects.filter(pk__in=[first.pk, second.pk]).delete()
    a["user"].name = "Renamed member"
    a["user"].save(update_fields=["name"])
    assert read(clients["a"], query(a))["entries"] == expected
    assert read(clients["a"], query(a, "workspace"))["entries"] == expected


def test_rejected_label_writes_record_nothing(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    snapshot = version(a)
    assert set_tag(clients["b"], a, snapshot, "stable").status_code == 404
    assert set_tag(clients["a"], a, snapshot, "invalid label").status_code == 400
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"], organization=a["org"]
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"], workspace=a["workspace"]
    ).update(level=1, role="workspace_viewer")
    response = set_tag(clients["a"], a, snapshot, "stable")
    assert response.status_code == 403
    assert response.json()["error"] == "Workspace write access required."
    assert read(clients["a"], query(a, action="dataset.label_moved"))["total"] == 0
    assert read(clients["b"], query(b))["entries"] == []
    assert snapshot.tags.count() == 0


def test_saved_version_log_survives_description_edit_and_hard_delete(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    saved = clients["a"].post(
        f"/model-hub/datasets/{a['dataset'].pk}/versions/",
        {"items": [], "description": "Original"},
        format="json",
    )
    assert saved.status_code == 201
    identifier = saved.json()["result"]["id"]
    before = read(clients["a"], query(a))["entries"]
    assert len(before) == 1
    assert before[0]["changes"] == {"after": {"description": "Original"}}
    DatasetVersion.no_workspace_objects.filter(pk=identifier).update(
        description="Edited later"
    )
    assert read(clients["a"], query(a))["entries"] == before
    DatasetVersion.no_workspace_objects.filter(pk=identifier).delete()
    assert read(clients["a"], query(a))["entries"] == before


def test_label_event_and_mutation_roll_back_together(tenants):
    from django.db import transaction

    a, _, clients = tenants
    read(clients["a"], query(a))
    snapshot = version(a)
    with pytest.raises(RuntimeError, match="Abort"):
        with transaction.atomic():
            assert set_tag(clients["a"], a, snapshot, "stable").status_code == 200
            body = read(clients["a"], query(a, action="dataset.label_moved"))
            assert body["total"] == 1
            raise RuntimeError("Abort")
    assert snapshot.tags.count() == 0
    assert read(clients["a"], query(a, action="dataset.label_moved"))["total"] == 0


def test_durable_event_filters_pagination_and_tenant_isolation(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    snapshot = version(a)
    for label in ("stable", "preview", "latest"):
        assert set_tag(clients["a"], a, snapshot, label).status_code == 200
    params = query(a, action="dataset.label_moved", actor=str(a["user"].pk))
    expected = read(clients["a"], params)["entries"]
    seen, cursor = [], None
    for _ in range(3):
        page = read(
            clients["a"],
            {**params, "page_size": 1, **({"cursor": cursor} if cursor else {})},
        )
        seen.extend(page["entries"])
        cursor = page["next_cursor"]
        assert page["total"] == 3
    assert cursor is None
    assert seen == expected
    assert read(clients["b"], query(b, "workspace"))["total"] == 0
    assert clients["b"].get(URL, query(a)).status_code == 404
    # A dataset moving to another workspace must not expose old workspace logs.
    workspace = Workspace.objects.create(
        name="Another", organization=a["org"], created_by=a["user"]
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(workspace=workspace)
    assert clients["a"].get(URL, query(a)).status_code == 404


def test_unrelated_audit_payloads_are_not_returned(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    snapshot = version(a)
    assert set_tag(clients["a"], a, snapshot, "stable").status_code == 200
    log = AuditLog.objects.get(action="dataset.label_moved", target_id=a["dataset"].pk)
    log.metadata["private"] = "hidden-metadata"
    log.changes["after"]["private"] = "hidden-change"
    log.save(update_fields=["metadata", "changes"])
    body = read(clients["a"], query(a, action="dataset.label_moved"))
    assert body["entries"][0]["changes"] == {
        "before": {"version": None},
        "after": {"version": str(snapshot.pk)},
    }
    assert "hidden-metadata" not in str(body)
    assert "hidden-change" not in str(body)


@pytest.mark.parametrize(
    "action,label",
    [
        ("member.removed", "removed a member"),
        ("workspace_member.added", "added a workspace member"),
        ("workspace_member.role_updated", "changed a workspace member's role"),
    ],
)
def test_workspace_account_logs_are_scoped_and_safe(tenants, action, label):
    a, b, clients = tenants
    read(clients["a"], query(a, "workspace"))
    event = AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action=action,
        scope="workspace",
        target_id=a["user"].pk,
        changes={
            "workspace_id": str(a["workspace"].pk),
            "role": "Member",
            "level": 3,
            "private": "hidden-change",
        },
        metadata={"private": "hidden-context"},
    )
    body = read(clients["a"], query(a, "workspace", action=action))
    assert body["total"] == 1
    assert body["entries"] == [
        {
            "id": f"log:{event.pk}",
            "at": event.created_at.isoformat().replace("+00:00", "Z"),
            "action": action,
            "action_label": label,
            "actor": {"id": str(a["user"].pk), "name": a["user"].name, "kind": "user"},
            "scope": body["scope"],
            "target": {"kind": "user", "id": str(a["user"].pk), "label": None},
            "summary": label,
            "changes": {"before": {"role": "Member", "level": 3}},
            "diff": [
                {"field": "level", "before": "3", "after": "—"},
                {"field": "role", "before": "Member", "after": "—"},
            ],
            "note": None,
            "source": "log",
        }
    ]
    assert body["groups"][-1]["key"] == "members"
    assert body["groups"][-1]["count"] == 1
    assert read(clients["a"], query(a))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []
    assert "hidden-context" not in str(body)
    assert "hidden-change" not in str(body)
    # A workspace hint never overrides the row's authoritative organization.
    AuditLog.objects.filter(pk=event.pk).update(organization=b["org"])
    assert read(clients["a"], query(a, "workspace"))["entries"] == []
    AuditLog.objects.filter(pk=event.pk).update(
        organization=a["org"], changes={"workspace_id": str(b["workspace"].pk)}
    )
    assert read(clients["a"], query(a, "workspace"))["entries"] == []


def test_account_events_use_safe_before_after_and_ignore_organization_scope(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a, "workspace"))
    event = AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action="workspace_member.role_updated",
        scope="workspace",
        target_id=a["user"].pk,
        changes={"before": {"role": "Viewer"}, "after": {"role": "Member"}},
        metadata={"workspace_id": str(a["workspace"].pk)},
    )
    body = read(clients["a"], query(a, "workspace"))
    assert body["entries"][0]["changes"] == {
        "before": {"role": "Viewer"},
        "after": {"role": "Member"},
    }
    AuditLog.objects.filter(pk=event.pk).update(scope="organization")
    assert read(clients["a"], query(a, "workspace"))["entries"] == []


def test_workspace_retains_snapshot_events_after_dataset_deletion(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    response = clients["a"].post(
        f"/model-hub/datasets/{a['dataset'].pk}/versions/",
        {"items": [], "description": "Retained snapshot"},
        format="json",
    )
    assert response.status_code == 201
    before = read(clients["a"], query(a))["entries"]
    assert len(before) == 1
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert clients["a"].get(URL, query(a)).status_code == 404
    assert read(clients["a"], query(a, "workspace"))["entries"] == before
    assert read(clients["b"], query(b, "workspace"))["entries"] == []
