"""Tests for explicit admitted authority enforcement in model_hub.utils.secret_scope."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.legacy_org_helpers import org_with_workspace
from model_hub.models.api_key import ApiKey, SecretModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.utils import secret_scope
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context


def _make_user(
    email: str, org, workspace, *, org_level=Level.MEMBER, ws_level=Level.MEMBER
):
    user = User.objects.create(
        email=email,
        organization=org,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        level=org_level,
        is_active=True,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            level=ws_level,
            is_active=True,
        )
    return user


@pytest.fixture(autouse=True)
def _clean_ws_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.mark.django_db
class TestSecretScopeEnforcement:
    def test_request_and_live_authority_enforce_membership_and_write_access(self):
        org_a, ws_a = org_with_workspace("Secret Scope Org A")
        org_b, ws_b = org_with_workspace("Secret Scope Org B")

        writer = _make_user("writer-ss@example.com", org_a, ws_a, ws_level=Level.MEMBER)
        viewer = _make_user("viewer-ss@example.com", org_a, ws_a, ws_level=Level.VIEWER)

        ds_a = Dataset.no_workspace_objects.create(
            name="DS A", organization=org_a, workspace=ws_a
        )
        ds_b = Dataset.no_workspace_objects.create(
            name="DS B", organization=org_b, workspace=ws_b
        )

        writer_req = SimpleNamespace(user=writer, organization=org_a, workspace=ws_a)
        viewer_req = SimpleNamespace(user=viewer, organization=org_a, workspace=ws_a)

        authority = secret_scope.request_authority(writer_req, ds_a.id)
        assert authority["version"] == 1
        assert authority["dataset_id"] == str(ds_a.id)

        # Viewer refused for write authority, allowed for read-only authority
        with pytest.raises(PermissionDenied):
            secret_scope.request_authority(viewer_req, ds_a.id, require_write=True)
        read_auth = secret_scope.request_authority(
            viewer_req, ds_a.id, require_write=False
        )
        assert read_auth["actor_id"] == str(viewer.id)

        # Foreign dataset refused
        with pytest.raises(PermissionDenied):
            secret_scope.request_authority(writer_req, ds_b.id)

        # Missing workspace refused (no ambient fallback)
        with pytest.raises(PermissionDenied):
            secret_scope.request_authority(
                SimpleNamespace(user=writer, organization=org_a, workspace=None),
                ds_a.id,
            )

        # Live revalidation detects deactivated user and wrong org/workspace
        with pytest.raises(PermissionDenied):
            secret_scope.live_authority(authority, organization_id=org_b.id)
        with pytest.raises(PermissionDenied):
            secret_scope.live_authority(authority, workspace_id=ws_b.id)
        with pytest.raises(PermissionDenied):
            secret_scope.live_authority({"version": 2})

        writer.is_active = False
        writer.save(update_fields=["is_active"])
        with pytest.raises(PermissionDenied):
            secret_scope.live_authority(authority)

    def test_authorized_dataset_bindings_and_inconsistent_cell_refusal(self):
        org_a, ws_a = org_with_workspace("Secret Scope Bindings Org")
        writer = _make_user("bind-writer@example.com", org_a, ws_a)

        ds1 = Dataset.no_workspace_objects.create(
            name="DS 1", organization=org_a, workspace=ws_a
        )
        ds2 = Dataset.no_workspace_objects.create(
            name="DS 2", organization=org_a, workspace=ws_a
        )
        col_src = Column.no_workspace_objects.create(
            name="src",
            dataset=ds1,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        col_dst = Column.no_workspace_objects.create(
            name="dst",
            dataset=ds1,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        col_other = Column.no_workspace_objects.create(
            name="other",
            dataset=ds2,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        row1 = Row.no_workspace_objects.create(dataset=ds1, order=1)
        row2 = Row.no_workspace_objects.create(dataset=ds2, order=1)

        req = SimpleNamespace(user=writer, organization=org_a, workspace=ws_a)
        authority = secret_scope.request_authority(req, ds1.id)
        authority["destination_id"] = str(col_dst.id)

        assert (
            secret_scope.authorized_dataset(
                authority,
                dataset_id=ds1.id,
                destination_id=col_dst.id,
                source_id=col_src.id,
                row_id=row1.id,
            ).pk
            == ds1.pk
        )

        # Foreign column / row / mismatched destination refused
        with pytest.raises(PermissionDenied):
            secret_scope.authorized_dataset(authority, source_id=col_other.id)
        with pytest.raises(PermissionDenied):
            secret_scope.authorized_dataset(authority, row_id=row2.id)
        with pytest.raises(PermissionDenied):
            secret_scope.authorized_dataset(authority, destination_id=col_src.id)

        # Inconsistent Cell linking col_dst to ds2 triggers refusal
        Cell.no_workspace_objects.create(
            column=col_dst, row=row1, dataset=ds2, value="bad-link"
        )
        with pytest.raises(PermissionDenied):
            secret_scope.authorized_dataset(authority, destination_id=col_dst.id)

    def test_scoped_secret_embedding_key_and_config_validators(self):
        org_a, ws_a = org_with_workspace("Secret Scope Config Org A")
        org_b, ws_b = org_with_workspace("Secret Scope Config Org B")
        sibling_ws = Workspace.no_workspace_objects.create(
            name="Sibling WS",
            organization=org_a,
            is_default=False,
            is_active=True,
        )
        writer = _make_user("cfg-writer@example.com", org_a, ws_a)
        viewer = _make_user(
            "cfg-viewer@example.com", org_a, ws_a, ws_level=Level.VIEWER
        )

        ds = Dataset.no_workspace_objects.create(
            name="Vec DS", organization=org_a, workspace=ws_a
        )
        col = Column.no_workspace_objects.create(
            name="query",
            dataset=ds,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        own_secret = SecretModel.no_workspace_objects.create(
            name="own-sec", organization=org_a, workspace=ws_a, key="secret-own"
        )
        sibling_secret = SecretModel.no_workspace_objects.create(
            name="sib-sec", organization=org_a, workspace=sibling_ws, key="secret-sib"
        )
        foreign_secret = SecretModel.no_workspace_objects.create(
            name="for-sec", organization=org_b, workspace=ws_b, key="secret-for"
        )
        own_api_key = ApiKey.no_workspace_objects.create(
            provider="huggingface",
            organization=org_a,
            workspace=ws_a,
            key="hf-key-own",
        )

        writer_req = SimpleNamespace(user=writer, organization=org_a, workspace=ws_a)
        viewer_req = SimpleNamespace(user=viewer, organization=org_a, workspace=ws_a)
        authority = secret_scope.request_authority(writer_req, ds.id)
        read_auth = secret_scope.request_authority(
            viewer_req, ds.id, require_write=False
        )

        assert (
            secret_scope.scoped_secret(
                own_secret.id, org_a.id, ws_a.id, authority=authority
            ).pk
            == own_secret.pk
        )
        with pytest.raises(PermissionDenied):
            secret_scope.scoped_secret(
                sibling_secret.id, org_a.id, ws_a.id, authority=authority
            )
        with pytest.raises(PermissionDenied):
            secret_scope.scoped_secret(
                foreign_secret.id, org_a.id, ws_a.id, authority=authority
            )

        assert (
            secret_scope.scoped_embedding_key("huggingface", authority).pk
            == own_api_key.pk
        )
        with pytest.raises(PermissionDenied):
            secret_scope.scoped_embedding_key("openai", authority)

        good_vec = {
            "column_id": str(col.id),
            "sub_type": "qdrant",
            "api_key": str(own_secret.id),
            "embedding_config": {
                "type": "sentence_transformers",
                "model": "acme-embed-v1",
            },
        }
        secret_scope.validate_vector_config(good_vec, authority)

        # Conditional config checks every branch, including foreign retrieval branch
        secret_scope.validate_conditional_config(
            [{"branch_node_config": {"type": "retrieval", "config": good_vec}}],
            authority,
        )
        bad_branch_vec = {**good_vec, "api_key": str(foreign_secret.id)}
        with pytest.raises(PermissionDenied):
            secret_scope.validate_conditional_config(
                [
                    {"branch_node_config": {"type": "retrieval", "config": good_vec}},
                    {
                        "branch_node_config": {
                            "type": "retrieval",
                            "config": bad_branch_vec,
                        }
                    },
                ],
                authority,
            )

        # Read-only operation config validation works for viewer on in-scope refs
        secret_scope.validate_operation_config(
            {
                "branches": [
                    {"type": "retrieval", "config": good_vec},
                    {"type": "Secret", "value": str(own_secret.id)},
                ]
            },
            read_auth,
            source="conditional",
        )
        # Refuses smuggled extra field in embedding_config
        smuggled_vec = {
            **good_vec,
            "embedding_config": {
                "type": "huggingface",
                "model": "acme-embed-v1",
                "api_key_id": str(uuid4()),
            },
        }
        with pytest.raises(PermissionDenied):
            secret_scope.validate_operation_config(
                smuggled_vec, read_auth, source="vector_db"
            )
        # Refuses foreign Secret node
        with pytest.raises(PermissionDenied):
            secret_scope.validate_operation_config(
                {"nodes": [{"type": "Secret", "value": str(foreign_secret.id)}]},
                read_auth,
                source="other",
            )
