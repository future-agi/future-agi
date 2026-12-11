"""Regression tests for uniform foreign-ID handling on annotation endpoints."""

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.develop_annotations import AnnotationsSerializer
from model_hub.views.develop_annotations import AnnotationsViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = pytest.mark.django_db


def _make_org_user(
    organization,
    *,
    role,
    level,
    workspace=None,
    ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    ws_level=Level.WORKSPACE_MEMBER,
):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"annot-scope-{suffix}@example.invalid",
        password="Synthetic-scope-password-1",
        name=f"Scope User {suffix}",
        organization=organization,
        organization_role=role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": org_membership,
                "is_active": True,
            },
        )
    return user


def _api_client(user, organization, workspace):
    key = OrgApiKey.objects.create(
        name=f"Scope key {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _make_dataset_bundle(organization, workspace, label, *, row_order=0):
    dataset = Dataset.objects.create(
        name=f"Synthetic dataset {label} {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name=f"Synthetic col {label}",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=row_order)
    cell = Cell.objects.create(
        dataset=dataset,
        column=column,
        row=row,
        value=f"value-{label}",
    )
    return SimpleNamespace(dataset=dataset, column=column, row=row, cell=cell)


def _call_action(
    actions,
    user,
    organization,
    workspace,
    *,
    method="post",
    data=None,
    no_workspace_access=False,
    **kw,
):
    clear_workspace_context()
    factory = getattr(APIRequestFactory(), method)
    request = factory("/model-hub/annotations/", data or {}, format="json")
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=user)
    set_workspace_context(
        workspace=workspace,
        organization=organization,
        user=user,
        no_workspace_access=no_workspace_access,
    )
    try:
        return AnnotationsViewSet.as_view(actions)(request, **kw)
    finally:
        clear_workspace_context()


@pytest.fixture
def env():
    clear_workspace_context()
    org_a = Organization.objects.create(name=f"Org A {uuid.uuid4().hex[:6]}")
    org_b = Organization.objects.create(name=f"Org B {uuid.uuid4().hex[:6]}")

    owner_a = _make_org_user(org_a, role=OrganizationRoles.OWNER, level=Level.OWNER)
    owner_b = _make_org_user(org_b, role=OrganizationRoles.OWNER, level=Level.OWNER)

    ws_a = Workspace.objects.create(
        name=f"WS A {uuid.uuid4().hex[:6]}",
        organization=org_a,
        is_default=False,
        is_active=True,
        created_by=owner_a,
    )
    ws_b = Workspace.objects.create(
        name=f"WS B {uuid.uuid4().hex[:6]}",
        organization=org_a,
        is_default=False,
        is_active=True,
        created_by=owner_a,
    )
    ws_other_org = Workspace.objects.create(
        name=f"WS Other Org {uuid.uuid4().hex[:6]}",
        organization=org_b,
        is_default=False,
        is_active=True,
        created_by=owner_b,
    )

    member_a = _make_org_user(
        org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER, workspace=ws_a
    )
    member_b = _make_org_user(
        org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER, workspace=ws_b
    )
    member_no_ws = _make_org_user(
        org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    admin_no_ws = _make_org_user(org_a, role=OrganizationRoles.ADMIN, level=Level.ADMIN)

    own = _make_dataset_bundle(org_a, ws_a, "own", row_order=2)
    sibling_ds = _make_dataset_bundle(org_a, ws_a, "sibling-ds", row_order=0)
    other_ws = _make_dataset_bundle(org_a, ws_b, "other-ws", row_order=0)
    other_org = _make_dataset_bundle(org_b, ws_other_org, "other-org", row_order=0)

    deleted_col = Column.objects.create(
        name="Deleted col",
        dataset=own.dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    deleted_col.delete()
    deleted_row = Row.objects.create(dataset=own.dataset, order=0)
    deleted_row.delete()

    label_a = AnnotationsLabels.objects.create(
        name=f"Label A {uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=org_a,
        workspace=ws_a,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )

    ann_a = Annotations.objects.create(
        name="Annotation A",
        organization=org_a,
        workspace=ws_a,
        dataset=own.dataset,
        responses=1,
        lowest_unfinished_row=5,
    )
    ann_a.assigned_users.add(member_a, admin_no_ws)
    ann_a.labels.add(label_a)
    ann_a.columns.add(own.column)
    own.cell.value = "annotated"
    own.cell.feedback_info = {"annotation": {"user_id": str(member_a.id)}}
    own.cell.save()

    ann_b = Annotations.objects.create(
        name="Annotation B",
        organization=org_a,
        workspace=ws_b,
        dataset=other_ws.dataset,
        responses=1,
        lowest_unfinished_row=5,
    )
    ann_b.assigned_users.add(member_b)
    ann_b.columns.add(other_ws.column)

    yield SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        ws_a=ws_a,
        ws_b=ws_b,
        member_a=member_a,
        member_b=member_b,
        member_no_ws=member_no_ws,
        admin_no_ws=admin_no_ws,
        client_a=_api_client(member_a, org_a, ws_a),
        client_b=_api_client(member_b, org_a, ws_b),
        own=own,
        sibling_ds=sibling_ds,
        other_ws=other_ws,
        other_org=other_org,
        deleted_col=deleted_col,
        deleted_row=deleted_row,
        ann_a=ann_a,
        ann_b=ann_b,
    )
    clear_workspace_context()


class TestAnnotationColumnsUniformResponses:
    @pytest.mark.parametrize(
        "target",
        ["sibling_ds", "other_ws", "other_org", "deleted_col"],
    )
    def test_create_rejects_foreign_columns_identically_to_missing_id(
        self, env, target
    ):
        missing_col_id = str(uuid.uuid4())
        bad_col = (
            env.deleted_col
            if target == "deleted_col"
            else getattr(env, target).column
        )

        def payload(col_id):
            return {
                "name": f"Attempt {uuid.uuid4().hex[:6]}",
                "dataset": str(env.own.dataset.id),
                "assigned_users": [str(env.member_a.id)],
                "labels": [],
                "columns": [col_id],
                "responses": 1,
            }

        before_count = Annotations.no_workspace_objects.count()
        missing_resp = env.client_a.post(
            "/model-hub/annotations/", payload(missing_col_id), format="json"
        )
        foreign_resp = env.client_a.post(
            "/model-hub/annotations/", payload(str(bad_col.id)), format="json"
        )

        assert missing_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert foreign_resp.status_code == missing_resp.status_code
        assert foreign_resp.json() == missing_resp.json()
        assert Annotations.no_workspace_objects.count() == before_count

    def test_create_accepts_own_dataset_column(self, env):
        name = f"Own Column {uuid.uuid4().hex[:6]}"
        resp = env.client_a.post(
            "/model-hub/annotations/",
            {
                "name": name,
                "dataset": str(env.own.dataset.id),
                "assigned_users": [str(env.member_a.id)],
                "labels": [],
                "columns": [str(env.own.column.id)],
                "responses": 1,
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK
        created = Annotations.no_workspace_objects.get(name=name)
        assert list(created.columns.values_list("id", flat=True)) == [env.own.column.id]

    @pytest.mark.parametrize(
        "target",
        ["sibling_ds", "other_ws", "other_org", "deleted_col"],
    )
    def test_patch_rejects_foreign_columns_identically_to_missing_id(self, env, target):
        missing_col_id = str(uuid.uuid4())
        bad_col = (
            env.deleted_col
            if target == "deleted_col"
            else getattr(env, target).column
        )
        url = f"/model-hub/annotations/{env.ann_a.id}/"

        missing_resp = env.client_a.patch(
            url, {"columns": [missing_col_id]}, format="json"
        )
        foreign_resp = env.client_a.patch(
            url, {"columns": [str(bad_col.id)]}, format="json"
        )

        assert missing_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert foreign_resp.status_code == missing_resp.status_code
        assert foreign_resp.json() == missing_resp.json()
        stored_columns = list(env.ann_a.columns.values_list("id", flat=True))
        assert stored_columns == [env.own.column.id]

    def test_serializer_error_code_matches_between_foreign_and_missing_column(
        self, env
    ):
        request = APIRequestFactory().patch("/model-hub/annotations/")
        request.organization = env.org_a
        request.workspace = env.ws_a
        request.user = env.member_a

        missing_id = str(uuid.uuid4())
        foreign_id = str(env.other_ws.column.id)

        missing_ser = AnnotationsSerializer(
            env.ann_a,
            data={"columns": [missing_id]},
            partial=True,
            context={"request": request},
        )
        foreign_ser = AnnotationsSerializer(
            env.ann_a,
            data={"columns": [foreign_id]},
            partial=True,
            context={"request": request},
        )

        assert missing_ser.is_valid() is False
        assert foreign_ser.is_valid() is False
        assert [e.code for e in foreign_ser.errors["columns"]] == [
            e.code for e in missing_ser.errors["columns"]
        ]
        assert [e.code for e in foreign_ser.errors["columns"]] == ["does_not_exist"]

    def test_serializer_init_handles_swagger_fake_view_and_anonymous_request(self, env):
        anon_request = APIRequestFactory().get("/model-hub/annotations/")
        anon_request.user = AnonymousUser()

        def fail_if_called():
            raise AssertionError("_scoped_datasets must not run for swagger_fake_view")

        fake_view = SimpleNamespace(
            swagger_fake_view=True,
            _scoped_datasets=fail_if_called,
        )
        swagger_serializer = AnnotationsSerializer(
            context={"request": anon_request, "view": fake_view}
        )
        assert "columns" in swagger_serializer.fields

        anon_serializer = AnnotationsSerializer(
            data={
                "name": "Anon Attempt",
                "dataset": str(env.own.dataset.id),
                "columns": [str(env.own.column.id)],
            },
            context={"request": anon_request},
        )
        assert anon_serializer.is_valid() is False
        assert [e.code for e in anon_serializer.errors["dataset"]] == ["does_not_exist"]
        assert [e.code for e in anon_serializer.errors["columns"]] == ["does_not_exist"]

    def test_model_field_validation_treats_foreign_column_like_missing(self, env):
        missing_id = str(uuid.uuid4())
        foreign_id = str(env.other_org.column.id)

        for field_name, extra in (
            ("static_fields", {}),
            ("response_fields", {"edit": "editable"}),
        ):
            base = {"type": "plain_text", "view": "default_open", **extra}
            missing_ann = Annotations(
                name="Missing field col",
                organization=env.org_a,
                workspace=env.ws_a,
                dataset=env.own.dataset,
                **{field_name: [{**base, "column_id": missing_id}]},
            )
            foreign_ann = Annotations(
                name="Foreign field col",
                organization=env.org_a,
                workspace=env.ws_a,
                dataset=env.own.dataset,
                **{field_name: [{**base, "column_id": foreign_id}]},
            )

            with pytest.raises(ValidationError) as missing_exc:
                missing_ann.clean()
            with pytest.raises(ValidationError) as foreign_exc:
                foreign_ann.clean()

            foreign_msg = foreign_exc.value.messages[0].replace(foreign_id, "<id>")
            missing_msg = missing_exc.value.messages[0].replace(missing_id, "<id>")
            assert foreign_msg == missing_msg


class TestResetAnnotationsUniformResponses:
    @pytest.mark.parametrize(
        "target",
        ["sibling_ds", "other_ws", "other_org", "deleted_row"],
    )
    def test_reset_annotations_rejects_foreign_rows_identically_to_missing(
        self, env, target
    ):
        missing_row_id = str(uuid.uuid4())
        bad_row = (
            env.deleted_row if target == "deleted_row" else getattr(env, target).row
        )
        url = f"/model-hub/annotations/{env.ann_a.id}/reset_annotations/"

        missing_resp = env.client_a.post(url, {"row_id": missing_row_id}, format="json")
        foreign_resp = env.client_a.post(
            url, {"row_id": str(bad_row.id)}, format="json"
        )

        assert missing_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert foreign_resp.status_code == missing_resp.status_code
        assert foreign_resp.json() == missing_resp.json()

        env.ann_a.refresh_from_db()
        assert env.ann_a.lowest_unfinished_row == 5
        env.own.cell.refresh_from_db()
        assert env.own.cell.value == "annotated"

    def test_reset_annotations_updates_own_row(self, env):
        url = f"/model-hub/annotations/{env.ann_a.id}/reset_annotations/"
        resp = env.client_a.post(url, {"row_id": str(env.own.row.id)}, format="json")

        assert resp.status_code == status.HTTP_200_OK
        env.ann_a.refresh_from_db()
        assert env.ann_a.lowest_unfinished_row == 2
        env.own.cell.refresh_from_db()
        assert env.own.cell.value is None


class TestOtherWorkspaceAndNoWorkspaceCallers:
    def test_caller_in_other_workspace_gets_uniform_replies(self, env):
        missing_dataset_id = str(uuid.uuid4())
        missing_col_id = str(uuid.uuid4())
        missing_ann_id = str(uuid.uuid4())
        missing_row_id = str(uuid.uuid4())

        # Create naming workspace A's dataset & column vs nonexistent IDs.
        before_count = Annotations.no_workspace_objects.count()
        create_missing = env.client_b.post(
            "/model-hub/annotations/",
            {
                "name": "Missing cross-ws",
                "dataset": missing_dataset_id,
                "assigned_users": [str(env.member_b.id)],
                "labels": [],
                "columns": [missing_col_id],
                "responses": 1,
            },
            format="json",
        )
        create_foreign = env.client_b.post(
            "/model-hub/annotations/",
            {
                "name": "Foreign cross-ws",
                "dataset": str(env.own.dataset.id),
                "assigned_users": [str(env.member_b.id)],
                "labels": [],
                "columns": [str(env.own.column.id)],
                "responses": 1,
            },
            format="json",
        )
        assert create_missing.status_code == status.HTTP_400_BAD_REQUEST
        assert create_foreign.status_code == create_missing.status_code
        assert create_foreign.json() == create_missing.json()
        assert Annotations.no_workspace_objects.count() == before_count

        # Create on caller's own workspace B dataset with workspace A's column.
        own_ds_missing_col = env.client_b.post(
            "/model-hub/annotations/",
            {
                "name": "WS B missing col",
                "dataset": str(env.other_ws.dataset.id),
                "assigned_users": [str(env.member_b.id)],
                "labels": [],
                "columns": [missing_col_id],
                "responses": 1,
            },
            format="json",
        )
        own_ds_foreign_col = env.client_b.post(
            "/model-hub/annotations/",
            {
                "name": "WS B foreign col",
                "dataset": str(env.other_ws.dataset.id),
                "assigned_users": [str(env.member_b.id)],
                "labels": [],
                "columns": [str(env.own.column.id)],
                "responses": 1,
            },
            format="json",
        )
        assert own_ds_missing_col.status_code == status.HTTP_400_BAD_REQUEST
        assert own_ds_foreign_col.status_code == own_ds_missing_col.status_code
        assert own_ds_foreign_col.json() == own_ds_missing_col.json()
        assert Annotations.no_workspace_objects.count() == before_count

        # Patch & reset_annotations on workspace A's annotation vs missing ID.
        patch_missing = env.client_b.patch(
            f"/model-hub/annotations/{missing_ann_id}/",
            {"columns": [missing_col_id]},
            format="json",
        )
        patch_foreign = env.client_b.patch(
            f"/model-hub/annotations/{env.ann_a.id}/",
            {"columns": [str(env.own.column.id)]},
            format="json",
        )
        assert patch_missing.status_code == status.HTTP_404_NOT_FOUND
        assert patch_foreign.status_code == patch_missing.status_code
        assert patch_foreign.json() == patch_missing.json()

        reset_missing_ann = env.client_b.post(
            f"/model-hub/annotations/{missing_ann_id}/reset_annotations/",
            {"row_id": str(env.own.row.id)},
            format="json",
        )
        reset_foreign_ann = env.client_b.post(
            f"/model-hub/annotations/{env.ann_a.id}/reset_annotations/",
            {"row_id": str(env.own.row.id)},
            format="json",
        )
        assert reset_missing_ann.status_code == status.HTTP_404_NOT_FOUND
        assert reset_foreign_ann.status_code == reset_missing_ann.status_code
        assert reset_foreign_ann.json() == reset_missing_ann.json()

        # Reset on caller's own workspace B annotation naming workspace A's row.
        reset_missing_row = env.client_b.post(
            f"/model-hub/annotations/{env.ann_b.id}/reset_annotations/",
            {"row_id": missing_row_id},
            format="json",
        )
        reset_ws_a_row = env.client_b.post(
            f"/model-hub/annotations/{env.ann_b.id}/reset_annotations/",
            {"row_id": str(env.own.row.id)},
            format="json",
        )
        assert reset_missing_row.status_code == status.HTTP_400_BAD_REQUEST
        assert reset_ws_a_row.status_code == reset_missing_row.status_code
        assert reset_ws_a_row.json() == reset_missing_row.json()
        env.ann_b.refresh_from_db()
        assert env.ann_b.lowest_unfinished_row == 5

    def test_member_without_workspace_gets_uniform_replies(self, env):
        missing_dataset_id = str(uuid.uuid4())
        missing_col_id = str(uuid.uuid4())
        missing_ann_id = str(uuid.uuid4())

        before_count = Annotations.no_workspace_objects.count()
        create_missing = _call_action(
            {"post": "create"},
            env.member_no_ws,
            env.org_a,
            None,
            data={
                "name": "No-WS Missing",
                "dataset": missing_dataset_id,
                "assigned_users": [str(env.member_no_ws.id)],
                "labels": [],
                "columns": [missing_col_id],
                "responses": 1,
            },
            no_workspace_access=True,
        )
        create_foreign = _call_action(
            {"post": "create"},
            env.member_no_ws,
            env.org_a,
            None,
            data={
                "name": "No-WS Foreign",
                "dataset": str(env.own.dataset.id),
                "assigned_users": [str(env.member_no_ws.id)],
                "labels": [],
                "columns": [str(env.own.column.id)],
                "responses": 1,
            },
            no_workspace_access=True,
        )
        assert create_missing.status_code == status.HTTP_400_BAD_REQUEST
        assert create_foreign.status_code == create_missing.status_code
        assert create_foreign.data == create_missing.data
        assert Annotations.no_workspace_objects.count() == before_count

        patch_missing = _call_action(
            {"patch": "partial_update"},
            env.member_no_ws,
            env.org_a,
            None,
            method="patch",
            data={"columns": [missing_col_id]},
            no_workspace_access=True,
            pk=missing_ann_id,
        )
        patch_foreign = _call_action(
            {"patch": "partial_update"},
            env.member_no_ws,
            env.org_a,
            None,
            method="patch",
            data={"columns": [str(env.own.column.id)]},
            no_workspace_access=True,
            pk=str(env.ann_a.id),
        )
        assert patch_missing.status_code == status.HTTP_404_NOT_FOUND
        assert patch_foreign.status_code == patch_missing.status_code
        assert patch_foreign.data == patch_missing.data

        reset_missing = _call_action(
            {"post": "reset_annotations"},
            env.member_no_ws,
            env.org_a,
            None,
            data={"row_id": str(env.own.row.id)},
            no_workspace_access=True,
            pk=missing_ann_id,
        )
        reset_foreign = _call_action(
            {"post": "reset_annotations"},
            env.member_no_ws,
            env.org_a,
            None,
            data={"row_id": str(env.own.row.id)},
            no_workspace_access=True,
            pk=str(env.ann_a.id),
        )
        assert reset_missing.status_code == status.HTTP_404_NOT_FOUND
        assert reset_foreign.status_code == reset_missing.status_code
        assert reset_foreign.data == reset_missing.data
        env.ann_a.refresh_from_db()
        assert env.ann_a.lowest_unfinished_row == 5

    def test_admin_without_workspace_gets_uniform_replies_for_foreign_ids(self, env):
        missing_dataset_id = str(uuid.uuid4())
        missing_col_id = str(uuid.uuid4())
        missing_row_id = str(uuid.uuid4())

        create_missing = _call_action(
            {"post": "create"},
            env.admin_no_ws,
            env.org_a,
            None,
            data={
                "name": "Admin Missing Org",
                "dataset": missing_dataset_id,
                "assigned_users": [str(env.admin_no_ws.id)],
                "labels": [],
                "columns": [missing_col_id],
                "responses": 1,
            },
        )
        create_other_org = _call_action(
            {"post": "create"},
            env.admin_no_ws,
            env.org_a,
            None,
            data={
                "name": "Admin Foreign Org",
                "dataset": str(env.other_org.dataset.id),
                "assigned_users": [str(env.admin_no_ws.id)],
                "labels": [],
                "columns": [str(env.other_org.column.id)],
                "responses": 1,
            },
        )
        assert create_missing.status_code == status.HTTP_400_BAD_REQUEST
        assert create_other_org.status_code == create_missing.status_code
        assert create_other_org.data == create_missing.data

        reset_missing = _call_action(
            {"post": "reset_annotations"},
            env.admin_no_ws,
            env.org_a,
            None,
            data={"row_id": missing_row_id},
            pk=str(env.ann_a.id),
        )
        for foreign_row in (env.other_ws.row, env.other_org.row):
            reset_foreign = _call_action(
                {"post": "reset_annotations"},
                env.admin_no_ws,
                env.org_a,
                None,
                data={"row_id": str(foreign_row.id)},
                pk=str(env.ann_a.id),
            )
            assert reset_missing.status_code == status.HTTP_400_BAD_REQUEST
            assert reset_foreign.status_code == reset_missing.status_code
            assert reset_foreign.data == reset_missing.data

        env.ann_a.refresh_from_db()
        assert env.ann_a.lowest_unfinished_row == 5


class TestPreviewAnnotationsUniformColumns:
    @pytest.mark.parametrize("field_key", ["static_column", "response_column"])
    @pytest.mark.parametrize("target", ["sibling_ds", "other_ws", "other_org"])
    def test_preview_annotations_treats_foreign_columns_like_missing(
        self, env, field_key, target
    ):
        missing_col_id = str(uuid.uuid4())
        foreign_col_id = str(getattr(env, target).column.id)

        missing_resp = env.client_a.post(
            "/model-hub/annotations/preview_annotations/",
            {"dataset_id": str(env.own.dataset.id), field_key: [missing_col_id]},
            format="json",
        )
        foreign_resp = env.client_a.post(
            "/model-hub/annotations/preview_annotations/",
            {"dataset_id": str(env.own.dataset.id), field_key: [foreign_col_id]},
            format="json",
        )

        assert missing_resp.status_code == status.HTTP_404_NOT_FOUND
        assert foreign_resp.status_code == missing_resp.status_code
        assert foreign_resp.json() == missing_resp.json()
