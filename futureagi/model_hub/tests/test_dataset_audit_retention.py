"""Legacy snapshots retain default-workspace ownership independently of datasets."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.tests.test_dataset_audit import (
    URL,
    query,
    read,
    set_tag,
    tenants,  # noqa: F401
)
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client
from tfc.middleware.workspace_context import set_workspace_context

UNRECORDED = [
    "dataset.access_changed",
    "dataset.access_requested",
    "workspace.sharing_policy_changed",
    "dataset.share_link_created",
    "dataset.share_link_revoked",
    "review.invite_created",
    "review.invite_approved",
    "review.invite_revoked",
    "review.corrections_applied",
    "experiment.run_rerun",
    "experiment.run_stopped",
    "experiment.run_resumed",
    "experiment.rows_rerun",
    "experiment.run_deleted",
    "evaluator.attached",
    "evaluator.edited",
]
NOTICE = (
    "Incomplete history: access, sharing, reviews, evaluator changes and run "
    "controls are not recorded. Row deletions and run starts retain snapshots; "
    "previously purged history cannot be recovered. Older versions use surviving "
    "records; membership history is best-effort. "
    "Zero matches do not establish that no action occurred."
)


def legacy(tenant):
    Dataset.no_workspace_objects.filter(pk=tenant["dataset"].pk).update(workspace=None)
    tenant["dataset"].workspace = None


def save_version(client, tenant):
    response = client.post(
        f"/model-hub/datasets/{tenant['dataset'].pk}/versions/",
        {"items": [], "description": "Retained legacy snapshot"},
        format="json",
    )
    assert response.status_code == 201, response.content
    return DatasetVersion.no_workspace_objects.get(pk=response.json()["result"]["id"])


def sibling(tenant, clients):
    workspace = Workspace.objects.create(
        name="Sibling audit workspace",
        organization=tenant["org"],
        created_by=tenant["user"],
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=tenant["user"],
        workspace=workspace,
        level=8,
        role="workspace_admin",
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=tenant["user"],
            organization=tenant["org"],
        ),
    )
    other = {**tenant, "workspace": workspace}
    clients["sibling"] = _client(other)
    return other


@pytest.mark.parametrize("action", ["dataset.version_saved", "dataset.label_moved"])
def test_legacy_mutation_survives_dataset_deletion_only_in_default_workspace(
    tenants,
    action,
):
    a, b, clients = tenants
    read(clients["a"], query(a))
    legacy(a)
    other = sibling(a, clients)
    snapshot = save_version(clients["a"], a)
    if action == "dataset.label_moved":
        assert set_tag(clients["a"], a, snapshot, "stable").status_code == 200
    params = query(a, "workspace", action=action)
    before = read(clients["a"], params)
    assert before["total"] == 1
    entry = before["entries"][0]
    assert entry["action"] == action
    assert entry["scope"] == {
        "kind": "dataset",
        "id": str(a["dataset"].pk),
        "name": a["dataset"].name,
    }
    assert entry["actor"] == {
        "id": str(a["user"].pk),
        "name": a["user"].name,
        "kind": "user",
    }
    assert entry["changes"] == (
        {"after": {"description": "Retained legacy snapshot"}}
        if action == "dataset.version_saved"
        else {"before": {"version": None}, "after": {"version": str(snapshot.pk)}}
    )
    event = AuditLog.objects.get(pk=entry["id"].removeprefix("log:"))
    assert event.organization_id == a["org"].pk
    assert event.metadata["workspace_id"] is None
    assert event.metadata["legacy_workspace_organization_id"] == str(a["org"].pk)
    assert snapshot.workspace_id is None
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert clients["a"].get(URL, query(a)).status_code == 404
    assert read(clients["a"], params) == before
    assert read(clients["sibling"], query(other, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []
    assert clients["sibling"].get(URL, params).status_code == 404
    assert clients["b"].get(URL, params).status_code == 404
    # The snapshot does not depend on any surviving dataset/version foreign key.
    Dataset._base_manager.filter(pk=a["dataset"].pk).delete()
    assert not Dataset._base_manager.filter(pk=a["dataset"].pk).exists()
    assert read(clients["a"], params) == before
    assert AuditLog.objects.filter(pk=event.pk).exists()


@pytest.mark.parametrize("marker", [None, "other_organization", "wrong_row_owner"])
def test_default_workspace_does_not_adopt_unbound_or_foreign_legacy_events(
    tenants,
    marker,
):
    a, b, clients = tenants
    read(clients["a"], query(a))
    legacy(a)
    save_version(clients["a"], a)
    event = AuditLog.objects.get(organization=a["org"], action="dataset.version_saved")
    metadata = dict(event.metadata)
    metadata.pop("legacy_workspace_organization_id")
    if marker == "other_organization":
        metadata["legacy_workspace_organization_id"] = str(b["org"].pk)
    elif marker == "wrong_row_owner":
        metadata["legacy_workspace_organization_id"] = str(a["org"].pk)
    AuditLog.objects.filter(pk=event.pk).update(
        metadata=metadata,
        organization=b["org"] if marker == "wrong_row_owner" else a["org"],
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert read(clients["a"], query(a, "workspace"))["entries"] == []
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


def test_legacy_mapping_uses_dataset_ownership_not_ambient_workspace(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    from model_hub.services.dataset_version_service import create_dataset_version

    legacy(a)
    set_workspace_context(
        workspace=b["workspace"],
        organization=b["org"],
        user=b["user"],
    )
    snapshot = create_dataset_version(
        dataset=a["dataset"],
        items=[],
        created_by=a["user"],
        description="Explicit dataset ownership",
    )
    event = AuditLog.objects.get(target_id=snapshot.pk, action="dataset.version_saved")
    assert event.organization_id == a["org"].pk
    assert event.metadata["workspace_id"] is None
    assert event.metadata["legacy_workspace_organization_id"] == str(a["org"].pk)
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert read(clients["a"], query(a, "workspace"))["entries"][0]["id"] == (
        f"log:{event.pk}"
    )
    assert read(clients["b"], query(b, "workspace"))["entries"] == []


def test_explicit_sibling_snapshot_is_not_adopted_by_default_workspace(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    other = sibling(a, clients)
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        workspace=other["workspace"],
    )
    snapshot = save_version(clients["sibling"], a)
    event = AuditLog.objects.get(target_id=snapshot.pk, action="dataset.version_saved")
    assert event.metadata["legacy_workspace_organization_id"] is None
    assert event.metadata["workspace_id"] == str(other["workspace"].pk)
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert read(clients["a"], query(a, "workspace"))["entries"] == []
    assert read(clients["sibling"], query(other, "workspace"))["total"] == 1


def test_legacy_label_noops_and_refused_mutations_do_not_add_snapshots(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a))
    legacy(a)
    snapshot = save_version(clients["a"], a)
    assert set_tag(clients["a"], a, snapshot, "stable").status_code == 200
    assert set_tag(clients["a"], a, snapshot, "stable").status_code == 200
    assert set_tag(clients["a"], a, snapshot, None).status_code == 200
    assert set_tag(clients["a"], a, snapshot, None).status_code == 200
    assert set_tag(clients["a"], a, snapshot, "invalid label").status_code == 400
    assert set_tag(clients["b"], a, snapshot, "stable").status_code == 404
    before = read(clients["a"], query(a))["entries"]
    assert [e["action"] for e in before] == [
        "dataset.label_moved",
        "dataset.label_moved",
        "dataset.version_saved",
    ]
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"],
        organization=a["org"],
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"],
        workspace=a["workspace"],
    ).update(level=1, role="workspace_viewer")
    a["user"].organization_role = "Viewer"
    a["user"].save(update_fields=["organization_role"])
    responses = [
        clients["a"].post(
            f"/model-hub/datasets/{a['dataset'].pk}/versions/",
            {"items": []},
            format="json",
        ),
        set_tag(clients["a"], a, snapshot, "stable"),
    ]
    for response in responses:
        assert response.status_code == 403
        assert response.json()["error"] == "Workspace write access required."
    assert read(clients["a"], query(a))["entries"] == before
    assert snapshot.tags.count() == 0
    assert DatasetVersion.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1
    assert read(clients["b"], query(b))["entries"] == []


@pytest.mark.parametrize("action", [None, *UNRECORDED])
def test_empty_results_disclose_exact_incomplete_action_coverage(tenants, action):
    a, _, clients = tenants
    params = query(a, **({"action": action} if action else {}))
    page = read(clients["a"], params)
    assert page["entries"] == []
    assert page["total"] == 0
    assert page["coverage"] == {
        "complete": False,
        "unrecorded_actions": UNRECORDED,
        "notice": NOTICE,
    }
