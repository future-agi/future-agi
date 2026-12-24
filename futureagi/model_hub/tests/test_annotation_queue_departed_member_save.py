"""Annotation queue settings remain editable after a member leaves the workspace."""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueueAnnotator
from model_hub.models.choices import AnnotatorRole
from model_hub.tests.test_annotation_queues_api import (
    create_label_for_queue,
    create_queue,
    create_workspace_member_user,
    queue_detail_url,
)
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
class TestAnnotationQueueDepartedMemberSave:
    def test_removed_workspace_member_omitted_from_detail_and_dropped_on_patch(
        self, auth_client, organization, workspace, user
    ):
        label_id = str(create_label_for_queue(auth_client, name="Quality"))
        member = create_workspace_member_user(organization, workspace)
        create_resp = create_queue(
            auth_client,
            name="Departed Member Queue",
            label_ids=[label_id],
            annotator_ids=[str(member.id)],
            annotator_roles={str(member.id): [AnnotatorRole.ANNOTATOR.value]},
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        queue_id = create_resp.data["id"]

        # Remove member from workspace.
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).delete()

        # GET omits the departed member from queue.annotators.
        detail = auth_client.get(queue_detail_url(queue_id))
        assert detail.status_code == status.HTTP_200_OK
        returned_ids = {str(a["user_id"]) for a in detail.data["annotators"]}
        assert str(user.id) in returned_ids
        assert str(member.id) not in returned_ids

        # PATCH echoing the previously assigned departed member still saves
        # and soft-deletes the departed member's queue row.
        patch_resp = auth_client.patch(
            queue_detail_url(queue_id),
            {
                "name": "Departed Member Queue",
                "description": "Updated after member left",
                "annotator_ids": [str(user.id), str(member.id)],
                "annotator_roles": {
                    str(user.id): [
                        AnnotatorRole.MANAGER.value,
                        AnnotatorRole.REVIEWER.value,
                        AnnotatorRole.ANNOTATOR.value,
                    ],
                    str(member.id): [AnnotatorRole.ANNOTATOR.value],
                },
            },
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.data
        assert patch_resp.data["description"] == "Updated after member left"
        assert not AnnotationQueueAnnotator.objects.filter(
            queue_id=queue_id, user=member, deleted=False
        ).exists()

    def test_deactivated_org_member_does_not_block_queue_save(
        self, auth_client, organization, workspace, user
    ):
        label_id = str(create_label_for_queue(auth_client, name="Accuracy"))
        member = create_workspace_member_user(organization, workspace)
        create_resp = create_queue(
            auth_client,
            name="Deactivated Member Queue",
            label_ids=[label_id],
            annotator_ids=[str(member.id)],
            annotator_roles={str(member.id): [AnnotatorRole.ANNOTATOR.value]},
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        queue_id = create_resp.data["id"]

        OrganizationMembership.no_workspace_objects.filter(
            user=member, organization=organization
        ).update(is_active=False)

        detail = auth_client.get(queue_detail_url(queue_id))
        assert detail.status_code == status.HTTP_200_OK
        assert str(member.id) not in {
            str(a["user_id"]) for a in detail.data["annotators"]
        }

        patch_resp = auth_client.patch(
            queue_detail_url(queue_id),
            {
                "description": "Saved after deactivation",
                "annotator_ids": [str(user.id), str(member.id)],
                "annotator_roles": {
                    str(user.id): [AnnotatorRole.MANAGER.value],
                    str(member.id): [AnnotatorRole.ANNOTATOR.value],
                },
            },
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.data
        assert patch_resp.data["description"] == "Saved after deactivation"

    def test_adding_new_out_of_scope_user_on_patch_still_rejected(
        self, auth_client, organization, workspace, user
    ):
        label_id = str(create_label_for_queue(auth_client, name="Safety"))
        create_resp = create_queue(
            auth_client,
            name="Strict Scope Queue",
            label_ids=[label_id],
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        queue_id = create_resp.data["id"]

        outsider = User.objects.create_user(
            email=f"outsider-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Outsider",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )

        patch_resp = auth_client.patch(
            queue_detail_url(queue_id),
            {
                "description": "Should fail",
                "annotator_ids": [str(user.id), str(outsider.id)],
            },
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "not active members of this workspace" in str(patch_resp.data)
