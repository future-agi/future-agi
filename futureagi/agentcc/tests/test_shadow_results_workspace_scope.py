"""Workspace scoping for /agentcc/shadow-results/ list and retrieve routes."""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.shadow_experiment import AgentccShadowExperiment
from agentcc.models.shadow_result import AgentccShadowResult
from agentcc.views.shadow_experiments import AgentccShadowResultViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

SHADOW_RESULTS = "/agentcc/shadow-results/"


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"shadow-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="shadow-scope",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=ws,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _get(
    action,
    path,
    user,
    *,
    organization,
    workspace,
    no_workspace_access=False,
    **view_kwargs,
):
    """Invoke AgentccShadowResultViewSet with the given auth scope."""
    clear_workspace_context()
    request = APIRequestFactory().get(path)
    request.organization = organization
    request.workspace = workspace
    if no_workspace_access:
        setattr(request, NO_WORKSPACE_ACCESS, True)
    force_authenticate(request, user=user)
    return AgentccShadowResultViewSet.as_view({"get": action})(request, **view_kwargs)


def _result_ids(response) -> set[str]:
    body = response.data
    rows = body["result"] if "result" in body else body["results"]
    return {str(row["id"]) for row in rows}


def _make_experiment(organization, workspace, user, name, *, deleted=False):
    return AgentccShadowExperiment.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        name=name,
        source_model="gpt-4o",
        shadow_model="claude-3-5-sonnet",
        shadow_provider="anthropic",
        sample_rate=0.2,
        deleted=deleted,
    )


def _make_result(organization, experiment, workspace=None, *, deleted=False):
    return AgentccShadowResult.no_workspace_objects.create(
        organization=organization,
        experiment=experiment,
        workspace=workspace,
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        source_model="gpt-4o",
        shadow_model="claude-3-5-sonnet",
        deleted=deleted,
    )


@pytest.fixture
def shadow_results_matrix(organization, user, workspace):
    workspace_a = Workspace.objects.create(
        name="Shadow Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.objects.create(
        name="Shadow Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Shadow Other Org")

    exp_a = _make_experiment(organization, workspace_a, user, "shadow-exp-a")
    exp_b = _make_experiment(organization, workspace_b, user, "shadow-exp-b")
    exp_default = _make_experiment(organization, workspace, user, "shadow-exp-default")
    exp_null = _make_experiment(organization, None, user, "shadow-exp-null")
    exp_deleted = _make_experiment(
        organization, workspace_a, user, "shadow-exp-deleted", deleted=True
    )
    exp_other_org = _make_experiment(other_org, None, user, "shadow-exp-other-org")

    return {
        "default_workspace": workspace,
        "workspace_a": workspace_a,
        "workspace_b": workspace_b,
        "other_org": other_org,
        "exp_a": exp_a,
        "exp_b": exp_b,
        "exp_default": exp_default,
        "exp_null": exp_null,
        # Webhook-ingested results leave AgentccShadowResult.workspace as None.
        "res_a_webhook": _make_result(organization, exp_a, workspace=None),
        "res_a_tagged": _make_result(organization, exp_a, workspace=workspace_a),
        "res_b_webhook": _make_result(organization, exp_b, workspace=None),
        # Mismatched result.workspace must not grant workspace A access to exp_b.
        "res_b_mismatched_ws": _make_result(organization, exp_b, workspace=workspace_a),
        "res_default": _make_result(organization, exp_default, workspace=None),
        "res_null": _make_result(organization, exp_null, workspace=None),
        "res_deleted_exp": _make_result(organization, exp_deleted, workspace=None),
        "res_deleted": _make_result(organization, exp_a, workspace=None, deleted=True),
        "res_orphan": _make_result(organization, None, workspace=workspace_a),
        "res_other_org": _make_result(other_org, exp_other_org, workspace=None),
        "res_cross_org_exp": _make_result(organization, exp_other_org, workspace=None),
    }


class TestShadowResultsWorkspaceScope:
    def test_non_default_workspace_lists_only_own_experiment_results(
        self, organization, shadow_results_matrix
    ):
        data = shadow_results_matrix
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (data["workspace_a"],)
        )

        listed = _get(
            "list",
            SHADOW_RESULTS,
            member_a,
            organization=organization,
            workspace=data["workspace_a"],
        )
        assert listed.status_code == status.HTTP_200_OK
        assert _result_ids(listed) == {
            str(data["res_a_webhook"].id),
            str(data["res_a_tagged"].id),
        }

        own_filtered = _get(
            "list",
            f"{SHADOW_RESULTS}?experiment={data['exp_a'].id}",
            member_a,
            organization=organization,
            workspace=data["workspace_a"],
        )
        assert own_filtered.status_code == status.HTTP_200_OK
        assert _result_ids(own_filtered) == {
            str(data["res_a_webhook"].id),
            str(data["res_a_tagged"].id),
        }

        other_filtered = _get(
            "list",
            f"{SHADOW_RESULTS}?experiment={data['exp_b'].id}",
            member_a,
            organization=organization,
            workspace=data["workspace_a"],
        )
        assert other_filtered.status_code == status.HTTP_200_OK
        assert _result_ids(other_filtered) == set()

    def test_default_workspace_excludes_non_default_workspace_experiment_results(
        self, organization, shadow_results_matrix
    ):
        data = shadow_results_matrix
        default_member = _org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (data["default_workspace"],),
        )

        listed = _get(
            "list",
            SHADOW_RESULTS,
            default_member,
            organization=organization,
            workspace=data["default_workspace"],
        )
        assert listed.status_code == status.HTTP_200_OK
        assert _result_ids(listed) == {
            str(data["res_default"].id),
            str(data["res_null"].id),
        }

        other_filtered = _get(
            "list",
            f"{SHADOW_RESULTS}?experiment={data['exp_b'].id}",
            default_member,
            organization=organization,
            workspace=data["default_workspace"],
        )
        assert other_filtered.status_code == status.HTTP_200_OK
        assert _result_ids(other_filtered) == set()

    def test_retrieve_returns_200_for_own_workspace_and_404_for_others(
        self, organization, shadow_results_matrix
    ):
        data = shadow_results_matrix
        member_a = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (data["workspace_a"],)
        )
        default_member = _org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (data["default_workspace"],),
        )

        own = _get(
            "retrieve",
            f"{SHADOW_RESULTS}{data['res_a_webhook'].id}/",
            member_a,
            organization=organization,
            workspace=data["workspace_a"],
            pk=str(data["res_a_webhook"].id),
        )
        assert own.status_code == status.HTTP_200_OK
        assert own.data["result"]["id"] == str(data["res_a_webhook"].id)

        for hidden_key in (
            "res_b_webhook",
            "res_b_mismatched_ws",
            "res_default",
            "res_null",
            "res_deleted_exp",
            "res_deleted",
            "res_orphan",
            "res_other_org",
            "res_cross_org_exp",
        ):
            row = data[hidden_key]
            resp = _get(
                "retrieve",
                f"{SHADOW_RESULTS}{row.id}/",
                member_a,
                organization=organization,
                workspace=data["workspace_a"],
                pk=str(row.id),
            )
            assert resp.status_code == status.HTTP_404_NOT_FOUND

        for allowed_key in ("res_default", "res_null"):
            row = data[allowed_key]
            resp = _get(
                "retrieve",
                f"{SHADOW_RESULTS}{row.id}/",
                default_member,
                organization=organization,
                workspace=data["default_workspace"],
                pk=str(row.id),
            )
            assert resp.status_code == status.HTTP_200_OK

        for other_ws_key in ("res_a_webhook", "res_b_webhook"):
            row = data[other_ws_key]
            resp = _get(
                "retrieve",
                f"{SHADOW_RESULTS}{row.id}/",
                default_member,
                organization=organization,
                workspace=data["default_workspace"],
                pk=str(row.id),
            )
            assert resp.status_code == status.HTTP_404_NOT_FOUND


class TestShadowResultsNoWorkspaceRule:
    @pytest.mark.parametrize(
        ("level", "role"),
        [
            (Level.MEMBER, OrganizationRoles.MEMBER),
            (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
        ],
    )
    def test_below_admin_without_workspace_reads_no_results(
        self, organization, shadow_results_matrix, level, role
    ):
        data = shadow_results_matrix
        caller = _org_user(organization, level, role)

        listed = _get(
            "list",
            SHADOW_RESULTS,
            caller,
            organization=organization,
            workspace=None,
        )
        assert listed.status_code == status.HTTP_200_OK
        assert _result_ids(listed) == set()

        filtered = _get(
            "list",
            f"{SHADOW_RESULTS}?experiment={data['exp_a'].id}",
            caller,
            organization=organization,
            workspace=None,
        )
        assert filtered.status_code == status.HTTP_200_OK
        assert _result_ids(filtered) == set()

        for key in ("res_a_webhook", "res_default", "res_null"):
            row = data[key]
            detail = _get(
                "retrieve",
                f"{SHADOW_RESULTS}{row.id}/",
                caller,
                organization=organization,
                workspace=None,
                pk=str(row.id),
            )
            assert detail.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        ("level", "role"),
        [
            (Level.ADMIN, OrganizationRoles.ADMIN),
            (Level.OWNER, OrganizationRoles.OWNER),
        ],
    )
    def test_admin_and_owner_without_workspace_read_live_org_results_only(
        self, organization, shadow_results_matrix, level, role
    ):
        data = shadow_results_matrix
        caller = _org_user(organization, level, role)

        listed = _get(
            "list",
            SHADOW_RESULTS,
            caller,
            organization=organization,
            workspace=None,
        )
        assert listed.status_code == status.HTTP_200_OK
        assert _result_ids(listed) == {
            str(data["res_a_webhook"].id),
            str(data["res_a_tagged"].id),
            str(data["res_b_webhook"].id),
            str(data["res_b_mismatched_ws"].id),
            str(data["res_default"].id),
            str(data["res_null"].id),
        }

        for foreign_key in ("res_other_org", "res_cross_org_exp"):
            row = data[foreign_key]
            detail = _get(
                "retrieve",
                f"{SHADOW_RESULTS}{row.id}/",
                caller,
                organization=organization,
                workspace=None,
                pk=str(row.id),
            )
            assert detail.status_code == status.HTTP_404_NOT_FOUND

    def test_no_workspace_access_flag_and_missing_org_read_no_results(
        self, organization, shadow_results_matrix
    ):
        data = shadow_results_matrix
        owner = _org_user(organization, Level.OWNER, OrganizationRoles.OWNER)

        marked_list = _get(
            "list",
            SHADOW_RESULTS,
            owner,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
        )
        assert marked_list.status_code == status.HTTP_200_OK
        assert _result_ids(marked_list) == set()

        marked_detail = _get(
            "retrieve",
            f"{SHADOW_RESULTS}{data['res_a_webhook'].id}/",
            owner,
            organization=organization,
            workspace=None,
            no_workspace_access=True,
            pk=str(data["res_a_webhook"].id),
        )
        assert marked_detail.status_code == status.HTTP_404_NOT_FOUND

        orgless_user = User.objects.create_user(
            email=f"shadow-orgless-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="shadow-orgless",
            organization=None,
        )
        orgless_list = _get(
            "list",
            SHADOW_RESULTS,
            orgless_user,
            organization=None,
            workspace=None,
        )
        assert orgless_list.status_code == status.HTTP_200_OK
        assert _result_ids(orgless_list) == set()

        orgless_detail = _get(
            "retrieve",
            f"{SHADOW_RESULTS}{data['res_a_webhook'].id}/",
            orgless_user,
            organization=None,
            workspace=None,
            pk=str(data["res_a_webhook"].id),
        )
        assert orgless_detail.status_code == status.HTTP_404_NOT_FOUND
