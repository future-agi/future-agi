import uuid

import pytest
from rest_framework import status as http_status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelHead,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

LABELS = "/model-hub/prompt-labels"


def _result(response):
    payload = response.json()
    return payload.get("result", payload)


@pytest.fixture
def prompt_versions(organization, workspace):
    template = PromptTemplate.no_workspace_objects.create(
        name=f"Protected label prompt {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    v1 = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v1"
    )
    v2 = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v2"
    )
    return template, v1, v2


@pytest.fixture
def system_labels(db):
    PromptLabel.create_default_system_labels()
    production = PromptLabel.no_workspace_objects.get(
        name="Production",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )
    staging = PromptLabel.no_workspace_objects.get(
        name="Staging",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )
    return production, staging


@pytest.fixture
def member_client(organization, workspace):
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.mark.django_db
def test_assign_by_id_rejects_stale_expected_revision_with_409(
    auth_client, prompt_versions, system_labels
):
    template, v1, v2 = prompt_versions
    production, _ = system_labels
    url = f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/"

    first = auth_client.post(
        url, {"version": "v1", "expected_revision": 0}, format="json"
    )
    assert first.status_code == http_status.HTTP_200_OK
    assert _result(first)["revision"] == 1

    # Stale caller still thinks revision is 0 -> 409 Conflict, label stays on v1.
    stale = auth_client.post(
        url, {"version": "v2", "expected_revision": 0}, format="json"
    )
    assert stale.status_code == http_status.HTTP_409_CONFLICT
    assert v1.labels.filter(id=production.id).exists()
    assert not v2.labels.filter(id=production.id).exists()

    # Fresh caller with revision 1 succeeds and bumps revision to 2.
    fresh = auth_client.post(
        url, {"version": "v2", "expected_revision": 1}, format="json"
    )
    assert fresh.status_code == http_status.HTTP_200_OK
    assert _result(fresh)["revision"] == 2
    assert v2.labels.filter(id=production.id).exists()

    # template-labels exposes the current head revision.
    tl_resp = auth_client.get(
        f"{LABELS}/template-labels/", {"template_id": str(template.id)}
    )
    assert tl_resp.status_code == http_status.HTTP_200_OK
    rows = {row["version"]: row for row in _result(tl_resp)}
    assert rows["v2"]["label_revisions"]["Production"] == 2


@pytest.mark.django_db
def test_remove_rejects_stale_expected_revision_with_409(
    auth_client, prompt_versions, system_labels
):
    template, v1, _ = prompt_versions
    _, staging = system_labels

    # Label was never on this template (effective revision 0); expecting 1 is stale.
    never_on = auth_client.post(
        f"{LABELS}/remove/",
        {
            "label_id": str(staging.id),
            "version_id": str(v1.id),
            "expected_revision": 1,
        },
        format="json",
    )
    assert never_on.status_code == http_status.HTTP_409_CONFLICT

    assign = auth_client.post(
        f"{LABELS}/{template.id}/{staging.id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert assign.status_code == http_status.HTTP_200_OK
    assert _result(assign)["revision"] == 1

    stale = auth_client.post(
        f"{LABELS}/remove/",
        {
            "label_id": str(staging.id),
            "version_id": str(v1.id),
            "expected_revision": 0,
        },
        format="json",
    )
    assert stale.status_code == http_status.HTTP_409_CONFLICT
    assert v1.labels.filter(id=staging.id).exists()

    fresh = auth_client.post(
        f"{LABELS}/remove/",
        {
            "label_id": str(staging.id),
            "version_id": str(v1.id),
            "expected_revision": 1,
        },
        format="json",
    )
    assert fresh.status_code == http_status.HTTP_200_OK
    assert _result(fresh)["revision"] == 2
    assert not v1.labels.filter(id=staging.id).exists()


@pytest.mark.django_db
def test_assign_multiple_rejects_stale_expected_revisions_atomically(
    auth_client, prompt_versions, system_labels
):
    template, v1, v2 = prompt_versions
    production, staging = system_labels

    r1 = auth_client.post(
        f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert r1.status_code == http_status.HTTP_200_OK
    assert _result(r1)["revision"] == 1

    stale = auth_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v2.id),
            "label_ids": [str(production.id), str(staging.id)],
            "expected_revisions": {str(production.id): 0},
        },
        format="json",
    )
    assert stale.status_code == http_status.HTTP_409_CONFLICT
    assert v1.labels.filter(id=production.id).exists()
    assert not v2.labels.filter(id=production.id).exists()
    assert not v2.labels.filter(id=staging.id).exists()

    fresh = auth_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v2.id),
            "label_ids": [str(production.id), str(staging.id)],
            "expected_revisions": {str(production.id): 1, str(staging.id): 0},
        },
        format="json",
    )
    assert fresh.status_code == http_status.HTTP_200_OK
    assert v2.labels.filter(id=production.id).exists()
    assert v2.labels.filter(id=staging.id).exists()
    assert (
        PromptLabelHead.objects.get(template=template, label=production).revision == 2
    )


@pytest.mark.django_db
def test_non_admin_member_cannot_modify_production_label_but_can_modify_staging(
    auth_client, member_client, prompt_versions, system_labels
):
    template, v1, v2 = prompt_versions
    production, staging = system_labels

    # Non-admin member cannot assign Production.
    denied_assign = member_client.post(
        f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert denied_assign.status_code == http_status.HTTP_403_FORBIDDEN
    assert not v1.labels.filter(id=production.id).exists()

    # Admin assigns Production to v1.
    admin_assign = auth_client.post(
        f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert admin_assign.status_code == http_status.HTTP_200_OK

    # Non-admin member cannot move Production to v2 or remove it from v1.
    denied_move = member_client.post(
        f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert denied_move.status_code == http_status.HTTP_403_FORBIDDEN

    denied_remove = member_client.post(
        f"{LABELS}/remove/",
        {"label_id": str(production.id), "version_id": str(v1.id)},
        format="json",
    )
    assert denied_remove.status_code == http_status.HTTP_403_FORBIDDEN
    assert v1.labels.filter(id=production.id).exists()

    # Non-admin member cannot silently strip Production via assign-multiple-labels.
    denied_strip = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(staging.id)],
        },
        format="json",
    )
    assert denied_strip.status_code == http_status.HTTP_403_FORBIDDEN
    assert v1.labels.filter(id=production.id).exists()

    # Non-admin member CAN add Staging to v1 while keeping Production untouched on v1.
    allowed_keep = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(production.id), str(staging.id)],
        },
        format="json",
    )
    assert allowed_keep.status_code == http_status.HTTP_200_OK
    assert v1.labels.filter(id=production.id).exists()
    assert v1.labels.filter(id=staging.id).exists()

    # Non-admin member CAN move Staging freely.
    allowed_staging = member_client.post(
        f"{LABELS}/{template.id}/{staging.id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert allowed_staging.status_code == http_status.HTTP_200_OK
    assert v2.labels.filter(id=staging.id).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("bad_revision", [-1, True, "1"])
def test_invalid_expected_revision_returns_400(
    auth_client, prompt_versions, system_labels, bad_revision
):
    template, _, _ = prompt_versions
    _, staging = system_labels

    resp = auth_client.post(
        f"{LABELS}/{template.id}/{staging.id}/assign-label-by-id/",
        {"version": "v1", "expected_revision": bad_revision},
        format="json",
    )
    assert resp.status_code == http_status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_assign_multiple_rejects_foreign_and_unknown_expected_revisions_with_400(
    member_client, organization, workspace, prompt_versions, system_labels
):
    template, v1, _ = prompt_versions
    _, staging = system_labels

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
    )
    foreign_label = PromptLabel.no_workspace_objects.create(
        name="SecretForeignLabel",
        type=LabelTypeChoices.CUSTOM.value,
        organization=other_org,
        workspace=other_workspace,
    )
    unrelated_local_label = PromptLabel.no_workspace_objects.create(
        name=f"UnrelatedLocal-{uuid.uuid4().hex[:6]}",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
    )

    # Foreign-org label ID with value 0 -> 400 and NO PromptLabelHead row created.
    resp_foreign_zero = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(staging.id)],
            "expected_revisions": {str(foreign_label.id): 0},
        },
        format="json",
    )
    assert resp_foreign_zero.status_code == http_status.HTTP_400_BAD_REQUEST
    assert "SecretForeignLabel" not in resp_foreign_zero.content.decode("utf-8")
    assert not PromptLabelHead.objects.filter(
        template=template, label_id=foreign_label.id
    ).exists()

    # Foreign-org label ID with value 5 -> 400 and NO foreign label name leaked.
    resp_foreign_five = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(staging.id)],
            "expected_revisions": {str(foreign_label.id): 5},
        },
        format="json",
    )
    assert resp_foreign_five.status_code == http_status.HTTP_400_BAD_REQUEST
    assert "SecretForeignLabel" not in resp_foreign_five.content.decode("utf-8")
    assert not PromptLabelHead.objects.filter(
        template=template, label_id=foreign_label.id
    ).exists()

    # Unknown UUID with value 0 -> 400 (never 500 IntegrityError).
    unknown_id = str(uuid.uuid4())
    resp_unknown = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(staging.id)],
            "expected_revisions": {unknown_id: 0},
        },
        format="json",
    )
    assert resp_unknown.status_code == http_status.HTTP_400_BAD_REQUEST
    assert not PromptLabelHead.objects.filter(
        template=template, label_id=unknown_id
    ).exists()

    # Same-org label not in label_ids and not attached to this prompt -> 400, no head row.
    resp_unrelated = member_client.post(
        f"{LABELS}/assign-multiple-labels/",
        {
            "template_version_id": str(v1.id),
            "label_ids": [str(staging.id)],
            "expected_revisions": {str(unrelated_local_label.id): 0},
        },
        format="json",
    )
    assert resp_unrelated.status_code == http_status.HTTP_400_BAD_REQUEST
    assert not PromptLabelHead.objects.filter(
        template=template, label_id=unrelated_local_label.id
    ).exists()


@pytest.mark.django_db
def test_non_admin_member_cannot_clear_or_delete_metadata_protected_label(
    auth_client, member_client, organization, workspace, prompt_versions
):
    template, v1, v2 = prompt_versions
    protected_label = PromptLabel.no_workspace_objects.create(
        name=f"ReleaseGate-{uuid.uuid4().hex[:6]}",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
        metadata={"protected": True},
    )
    normal_label = PromptLabel.no_workspace_objects.create(
        name=f"Scratch-{uuid.uuid4().hex[:6]}",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
        metadata={},
    )

    # Admin assigns the metadata-protected label to v1.
    admin_assign = auth_client.post(
        f"{LABELS}/{template.id}/{protected_label.id}/assign-label-by-id/",
        {"version": "v1"},
        format="json",
    )
    assert admin_assign.status_code == http_status.HTTP_200_OK

    # Non-admin member cannot move it to v2.
    denied_move = member_client.post(
        f"{LABELS}/{template.id}/{protected_label.id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert denied_move.status_code == http_status.HTTP_403_FORBIDDEN

    # Non-admin member cannot clear metadata.protected via PATCH to bypass move protection.
    denied_patch = member_client.patch(
        f"{LABELS}/{protected_label.id}/",
        {"metadata": {}},
        format="json",
    )
    assert denied_patch.status_code == http_status.HTTP_403_FORBIDDEN
    protected_label.refresh_from_db()
    assert protected_label.metadata == {"protected": True}

    # Move still returns 403 and the label stays on v1.
    denied_move_again = member_client.post(
        f"{LABELS}/{template.id}/{protected_label.id}/assign-label-by-id/",
        {"version": "v2"},
        format="json",
    )
    assert denied_move_again.status_code == http_status.HTTP_403_FORBIDDEN
    assert v1.labels.filter(id=protected_label.id).exists()
    assert not v2.labels.filter(id=protected_label.id).exists()

    # Non-admin member cannot delete a metadata-protected label.
    denied_delete = member_client.delete(f"{LABELS}/{protected_label.id}/")
    assert denied_delete.status_code == http_status.HTTP_403_FORBIDDEN
    protected_label.refresh_from_db()
    assert protected_label.deleted is False

    # Non-admin member cannot promote an unprotected label to metadata.protected=True.
    denied_promote = member_client.patch(
        f"{LABELS}/{normal_label.id}/",
        {"metadata": {"protected": True}},
        format="json",
    )
    assert denied_promote.status_code == http_status.HTTP_403_FORBIDDEN
    normal_label.refresh_from_db()
    assert not (normal_label.metadata or {}).get("protected")

    # Non-admin member CAN still update metadata on an unprotected label.
    allowed_patch = member_client.patch(
        f"{LABELS}/{normal_label.id}/",
        {"metadata": {"color": "blue"}},
        format="json",
    )
    assert allowed_patch.status_code == http_status.HTTP_200_OK

    # Admin CAN update and delete a metadata-protected label.
    admin_patch = auth_client.patch(
        f"{LABELS}/{protected_label.id}/",
        {"metadata": {"protected": True, "owner": "release-eng"}},
        format="json",
    )
    assert admin_patch.status_code == http_status.HTTP_200_OK

    admin_delete = auth_client.delete(f"{LABELS}/{protected_label.id}/")
    assert admin_delete.status_code == http_status.HTTP_204_NO_CONTENT
    protected_label.refresh_from_db()
    assert protected_label.deleted is True
