"""Targeted regression tests for workspace scoping, marketplace owner checks,
member inviter attribution, workspace invite batches, and seat role/level parity.
"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.aws_marketplace_utils import has_user_in_organization
from accounts.models import Organization, User, Workspace
from accounts.models.aws_marketplace import AWSMarketplaceCustomer, SubscriptionStatus
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.services.workspace_members import list_workspace_members
from accounts.views.workspace_management import ManageTeamView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org(name_prefix="Org", created_at=None):
    org = Organization.objects.create(name=f"{name_prefix}-{uuid4().hex[:8]}")
    if created_at is not None:
        Organization.objects.filter(pk=org.pk).update(created_at=created_at)
        org.refresh_from_db()
    return org


def _make_user(org, email_prefix="u", role=OrganizationRoles.MEMBER, is_active=True):
    user = User.objects.create_user(
        email=f"{email_prefix}-{uuid4().hex[:8]}@example.com",
        password="TestPassword123!",
        name=email_prefix,
        organization=org,
        organization_role=role,
        is_active=is_active,
    )
    return user


# =====================================================================
# 1. Seat role & level parity on active update and soft-deleted revival
# =====================================================================


def test_add_user_to_workspace_updates_role_and_level_together_on_active_and_revived_seats():
    org = _make_org("SeatParity")
    ws = Workspace.objects.create(name="WS-1", organization=org, is_default=True)
    actor = _make_user(org, "actor", OrganizationRoles.OWNER)
    target = _make_user(org, "target", OrganizationRoles.MEMBER)
    OrganizationMembership.objects.create(
        user=target,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    seat = WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=target,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    view = ManageTeamView()

    # Active admin seat re-invited as Viewer must update both role and level
    view._add_user_to_workspace(target, ws, OrganizationRoles.WORKSPACE_VIEWER, actor)
    seat.refresh_from_db()
    assert seat.role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat.level == Level.WORKSPACE_VIEWER
    assert seat.level_or_legacy == Level.WORKSPACE_VIEWER

    # Soft-deleted admin seat revived as Viewer must also reset level to Viewer
    WorkspaceMembership.all_objects.filter(pk=seat.pk).update(
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        deleted=True,
        is_active=False,
    )
    view._add_user_to_workspace(target, ws, OrganizationRoles.WORKSPACE_VIEWER, actor)
    seat.refresh_from_db()
    assert seat.deleted is False
    assert seat.is_active is True
    assert seat.role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat.level == Level.WORKSPACE_VIEWER
    assert seat.level_or_legacy == Level.WORKSPACE_VIEWER


# =====================================================================
# 2. AWS Marketplace owner detection: membership-only, FK-only, no-Owner
# =====================================================================


def _make_aws_customer(org):
    return AWSMarketplaceCustomer.objects.create(
        customer_identifier=f"cust-{uuid4().hex[:8]}",
        customer_aws_account_id="111122223333",
        product_code="prod-test",
        product_id="pid-test",
        agreement_id="aid-test",
        organization=org,
        subscription_status=SubscriptionStatus.SUBSCRIBE_SUCCESS,
    )


def test_aws_marketplace_has_user_detects_membership_only_owner():
    other_org = _make_org("HomeOrg")
    mkt_org = _make_org("MktOrg")
    owner = _make_user(other_org, "mkt-owner", OrganizationRoles.MEMBER)
    OrganizationMembership.objects.create(
        user=owner,
        organization=mkt_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    customer = _make_aws_customer(mkt_org)
    assert has_user_in_organization(customer) is True


def test_aws_marketplace_has_user_detects_fk_only_owner_and_rejects_no_owner():
    org_fk = _make_org("FkOwnerOrg")
    _make_user(org_fk, "fk-owner", OrganizationRoles.OWNER)
    assert has_user_in_organization(_make_aws_customer(org_fk)) is True

    org_empty = _make_org("EmptyOrg")
    assert has_user_in_organization(_make_aws_customer(org_empty)) is False

    org_member_only = _make_org("MemberOnlyOrg")
    member = _make_user(org_member_only, "just-member", OrganizationRoles.MEMBER)
    OrganizationMembership.objects.create(
        user=member,
        organization=org_member_only,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    assert has_user_in_organization(_make_aws_customer(org_member_only)) is False

    org_inactive_owner = _make_org("InactiveOwnerOrg")
    inactive_owner = _make_user(
        org_inactive_owner, "inactive-owner", OrganizationRoles.OWNER, is_active=False
    )
    OrganizationMembership.objects.create(
        user=inactive_owner,
        organization=org_inactive_owner,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=False,
    )
    assert has_user_in_organization(_make_aws_customer(org_inactive_owner)) is False


# =====================================================================
# 3. Member details inviter after home org changes to an older org
# =====================================================================


def test_get_user_does_not_misattribute_inviter_after_home_org_changes_to_older_org():
    from ai_tools.base import ToolContext
    from ai_tools.tests.conftest import run_tool

    older_time = timezone.now() - timedelta(days=30)
    org_older = _make_org("OlderOrg", created_at=older_time)
    org_origin = _make_org("OriginOrg")
    ws_older = Workspace.objects.create(
        name="WS-Older", organization=org_older, is_default=True
    )

    inviter = _make_user(org_origin, "inviter", OrganizationRoles.OWNER)
    member = _make_user(org_origin, "member", OrganizationRoles.MEMBER)
    User.objects.filter(pk=member.pk).update(invited_by=inviter)
    member.refresh_from_db()

    OrganizationMembership.objects.create(
        user=inviter,
        organization=org_origin,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org_origin,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
        invited_by=inviter,
    )
    # Both also belong to the older org, where member's membership has no inviter
    OrganizationMembership.objects.create(
        user=inviter,
        organization=org_older,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org_older,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
        invited_by=None,
    )

    # Reassign home organization to the older org (as staff/admin does)
    member.organization = org_older
    member.save()
    member.refresh_from_db()
    assert member.invited_by_id is None

    ctx = ToolContext(
        user=inviter,
        organization=org_older,
        workspace=ws_older,
        support_session=False,
    )
    result = run_tool("get_user", {"user_id": str(member.id)}, ctx)
    assert not result.is_error, result.content
    assert "**Invited By:** —" in result.content
    assert inviter.email not in result.content


# =====================================================================
# 4. Workspace invite batches & selector workspace-organization guard
# =====================================================================


def test_list_workspace_members_rejects_mismatched_or_missing_workspace_org():
    org_a = _make_org("SelA")
    org_b = _make_org("SelB")
    ws_a = Workspace.objects.create(name="WS-A", organization=org_a, is_default=True)

    with pytest.raises(ValueError):
        list_workspace_members(workspace=ws_a, organization=org_b)
    with pytest.raises(ValueError):
        list_workspace_members(workspace=None, organization=org_a)
    with pytest.raises(ValueError):
        list_workspace_members(workspace=ws_a, organization=None)


def test_workspace_invite_batch_handles_secondary_org_mixed_case_and_sends_no_email_on_refusal():
    org_primary = _make_org("PrimaryOrg")
    org_target = _make_org("TargetOrg")
    ws = Workspace.objects.create(
        name="TargetWS", organization=org_target, is_default=True
    )

    owner = _make_user(org_target, "owner", OrganizationRoles.OWNER)
    OrganizationMembership.objects.create(
        user=owner,
        organization=org_target,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )

    # Active secondary-org member with mixed-case email
    sec_email = f"MixedCase-{uuid4().hex[:6]}@Example.COM"
    sec_user = User.objects.create_user(
        email=sec_email,
        password="TestPassword123!",
        name="SecUser",
        organization=org_primary,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=sec_user,
        organization=org_target,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    # Removed secondary-org member (must be refused in preflight)
    removed_user = _make_user(org_primary, "removed-sec", OrganizationRoles.MEMBER)
    OrganizationMembership.objects.create(
        user=removed_user,
        organization=org_target,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )

    client = APIClient()
    client.force_authenticate(user=owner)

    # 1. Refused batch: new email + removed secondary-org member -> 400, zero emails, zero new user
    new_email = f"never-sent-{uuid4().hex[:6]}@example.com"
    with patch("accounts.views.workspace_management.email_helper") as mock_mail:
        resp = client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [new_email, removed_user.email],
                "workspace_ids": [str(ws.id)],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org_target.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )
    assert resp.status_code == 400, resp.data
    mock_mail.assert_not_called()
    assert not User.objects.filter(email__iexact=new_email).exists()

    # 2. Manageable secondary-org member with mixed-case email -> succeeds cleanly
    resp_ok = client.post(
        "/accounts/workspace/invite/",
        {
            "emails": [sec_email.lower()],
            "workspace_ids": [str(ws.id)],
            "role": OrganizationRoles.WORKSPACE_VIEWER,
        },
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org_target.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    assert resp_ok.status_code == 200, resp_ok.data
    seat = WorkspaceMembership.no_workspace_objects.get(workspace=ws, user=sec_user)
    assert seat.role == OrganizationRoles.WORKSPACE_VIEWER
    assert seat.level == Level.WORKSPACE_VIEWER


# =====================================================================
# 5. Dataset cells, column configs, and experiment writes workspace scope
# =====================================================================


def test_dataset_cells_column_config_and_experiment_writes_enforce_workspace_scope():
    from model_hub.models.develop_dataset import (
        Cell,
        Column,
        Dataset,
        Row,
        SourceChoices,
    )
    from model_hub.models.experiments import ExperimentsTable
    from model_hub.views.develop_dataset import ColumnConfigView, GetCellDataView
    from model_hub.views.experiment_feedback_v2 import (
        ExperimentFeedbackCreateV2View,
        ExperimentFeedbackSubmitV2View,
    )
    from model_hub.views.experiments import AddExperimentEvalView
    from model_hub.views.separate_evals import CellErrorLocalizerView

    org = _make_org("ScopeOrg")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)

    member = _make_user(org, "scoped-member", OrganizationRoles.MEMBER)
    OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    ds_b = Dataset.objects.create(name="DS-B", organization=org, workspace=ws_b)
    col_b = Column.objects.create(
        name="Col-B",
        dataset=ds_b,
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(uuid4()),
    )
    row_b = Row.objects.create(dataset=ds_b, order=1)
    cell_b = Cell.objects.create(
        dataset=ds_b, column=col_b, row=row_b, value="secret-ws-b"
    )
    exp_b = ExperimentsTable.objects.create(
        name="Exp-B",
        dataset=ds_b,
        snapshot_dataset=ds_b,
    )

    rf = APIRequestFactory()

    def _authed(req):
        force_authenticate(req, user=member)
        req.organization = org
        req.workspace = ws_a
        return req

    # 1. ColumnConfigView cannot read ws_b column from ws_a
    req_col = _authed(rf.get(f"/model-hub/column-config/{col_b.id}/"))
    resp_col = ColumnConfigView.as_view()(req_col, column_id=col_b.id)
    assert resp_col.status_code == 404

    # 2. GetCellDataView cannot read ws_b cell from ws_a
    req_cell = _authed(
        rf.post(
            "/model-hub/develops/get-cell-data/",
            {"row_ids": [str(row_b.id)], "column_ids": [str(col_b.id)]},
            format="json",
        )
    )
    resp_cell = GetCellDataView.as_view()(req_cell)
    assert resp_cell.status_code == 200
    assert resp_cell.data.get("result", {}) == {}

    # 3. AddExperimentEvalView cannot write to ws_b experiment from ws_a
    req_eval = _authed(
        rf.post(
            f"/model-hub/experiments/{exp_b.id}/add-eval/",
            {
                "name": "cross-ws-eval",
                "template_id": str(uuid4()),
                "config": {},
            },
            format="json",
        )
    )
    resp_eval = AddExperimentEvalView.as_view()(req_eval, experiment_id=exp_b.id)
    assert resp_eval.status_code == 404

    # 4. ExperimentFeedbackCreateV2View & SubmitV2View refuse ws_b experiment from ws_a
    req_fb = _authed(
        rf.post(
            f"/model-hub/experiments/v2/{exp_b.id}/feedback/",
            {"user_eval_metric_id": str(uuid4())},
            format="json",
        )
    )
    resp_fb = ExperimentFeedbackCreateV2View.as_view()(req_fb, experiment_id=exp_b.id)
    assert resp_fb.status_code == 400

    req_fb_sub = _authed(
        rf.post(
            f"/model-hub/experiments/v2/{exp_b.id}/feedback/submit-feedback/",
            {"user_eval_metric_id": str(uuid4()), "feedback_rows": []},
            format="json",
        )
    )
    resp_fb_sub = ExperimentFeedbackSubmitV2View.as_view()(
        req_fb_sub, experiment_id=exp_b.id
    )
    assert resp_fb_sub.status_code == 400

    # 5. CellErrorLocalizerView cannot trigger error localization on ws_b cell from ws_a
    req_loc = _authed(
        rf.post(f"/model-hub/cells/{cell_b.id}/run-error-localizer/", {}, format="json")
    )
    resp_loc = CellErrorLocalizerView.as_view()(req_loc, cell_id=cell_b.id)
    assert resp_loc.status_code == 404


# =====================================================================
# 6. Error localizer status reads use the same workspace scope as its runs
# =====================================================================


def _make_scoped_user(org, email_prefix, role, level, workspace=None):
    user = _make_user(org, email_prefix, role)
    OrganizationMembership.objects.create(
        user=user, organization=org, role=role, level=level, is_active=True
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=user,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    return user


def _make_localized_cell(org, workspace, text, *, with_task=True, link_dataset=True):
    """An evaluation cell whose finished localizer result holds ``text``."""
    from model_hub.models.develop_dataset import (
        Cell,
        Column,
        Dataset,
        Row,
        SourceChoices,
    )
    from model_hub.models.error_localizer_model import (
        ErrorLocalizerStatus,
        ErrorLocalizerTask,
    )

    dataset = Dataset.objects.create(
        name=f"DS-{uuid4().hex[:8]}", organization=org, workspace=workspace
    )
    column = Column.objects.create(
        name="Eval",
        dataset=dataset,
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(uuid4()),
    )
    result = {
        "input_data": {"question": text},
        "error_analysis": {"question": [{"reason": text}]},
    }
    cell = Cell.objects.create(
        dataset=dataset if link_dataset else None,
        column=column,
        row=Row.objects.create(dataset=dataset, order=1),
        value="Failed",
        value_infos={} if with_task else result,
    )
    if with_task:
        ErrorLocalizerTask.objects.create(
            source_id=cell.id,
            organization=org,
            workspace=workspace,
            status=ErrorLocalizerStatus.COMPLETED,
            **result,
        )
    return cell


def _get_localizer_status(cell, user, org, workspace):
    from model_hub.views.separate_evals import CellErrorLocalizerView

    request = APIRequestFactory().get(
        f"/model-hub/cells/{cell.id}/run-error-localizer/"
    )
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = workspace
    return CellErrorLocalizerView.as_view()(request, cell_id=cell.id)


def _assert_localizer_result(response, text):
    assert response.status_code == 200
    result = response.data["result"]
    assert result["status"] == "completed"
    assert result["input_data"] == {"question": text}
    assert result["error_analysis"] == {"question": [{"reason": text}]}


def _assert_cell_not_found(response, text):
    assert response.status_code == 404
    assert response.data["result"] == "Cell not found."
    assert text not in str(response.data)


@pytest.mark.parametrize("with_task", [True, False])
def test_error_localizer_status_is_limited_to_the_request_workspace(with_task):
    org = _make_org("LocalizerOrg")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)
    member = _make_scoped_user(
        org, "loc-member", OrganizationRoles.MEMBER, Level.MEMBER, ws_a
    )
    cell_a = _make_localized_cell(org, ws_a, "text-ws-a", with_task=with_task)
    cell_b = _make_localized_cell(org, ws_b, "text-ws-b", with_task=with_task)

    _assert_localizer_result(
        _get_localizer_status(cell_a, member, org, ws_a), "text-ws-a"
    )
    _assert_cell_not_found(
        _get_localizer_status(cell_b, member, org, ws_a), "text-ws-b"
    )


def test_error_localizer_status_scopes_cells_without_a_dataset_link():
    org = _make_org("LocalizerOrg")
    other_org = _make_org("OtherLocalizerOrg")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)
    other_ws = Workspace.objects.create(
        name="WS-Other", organization=other_org, is_default=False
    )
    member = _make_scoped_user(
        org, "loc-member", OrganizationRoles.MEMBER, Level.MEMBER, ws_a
    )
    own = _make_localized_cell(org, ws_a, "text-own", link_dataset=False)
    _assert_localizer_result(_get_localizer_status(own, member, org, ws_a), "text-own")

    for owner_org, owner_ws in ((org, ws_b), (other_org, other_ws)):
        cell = _make_localized_cell(
            owner_org, owner_ws, "text-elsewhere", link_dataset=False
        )
        _assert_cell_not_found(
            _get_localizer_status(cell, member, org, ws_a), "text-elsewhere"
        )


def test_error_localizer_status_default_workspace_reads_unassigned_datasets():
    org = _make_org("LocalizerOrg")
    default_ws = Workspace.objects.create(
        name="WS-Default", organization=org, is_default=True
    )
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)
    member = _make_scoped_user(
        org, "loc-member", OrganizationRoles.MEMBER, Level.MEMBER, default_ws
    )
    unassigned = _make_localized_cell(org, None, "text-unassigned")
    cell_b = _make_localized_cell(org, ws_b, "text-ws-b")

    _assert_localizer_result(
        _get_localizer_status(unassigned, member, org, default_ws), "text-unassigned"
    )
    _assert_cell_not_found(
        _get_localizer_status(cell_b, member, org, default_ws), "text-ws-b"
    )


def test_error_localizer_status_without_a_workspace_is_for_org_admins_only():
    org = _make_org("LocalizerOrg")
    other_org = _make_org("OtherLocalizerOrg")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    other_ws = Workspace.objects.create(
        name="WS-Other", organization=other_org, is_default=False
    )
    admin = _make_scoped_user(org, "loc-admin", OrganizationRoles.ADMIN, Level.ADMIN)
    member = _make_scoped_user(
        org, "loc-member", OrganizationRoles.MEMBER, Level.MEMBER, ws_a
    )
    cell_a = _make_localized_cell(org, ws_a, "text-ws-a")
    other_cell = _make_localized_cell(other_org, other_ws, "text-other-org")

    _assert_localizer_result(
        _get_localizer_status(cell_a, admin, org, None), "text-ws-a"
    )
    _assert_cell_not_found(
        _get_localizer_status(cell_a, member, org, None), "text-ws-a"
    )
    _assert_cell_not_found(
        _get_localizer_status(other_cell, admin, org, None), "text-other-org"
    )
