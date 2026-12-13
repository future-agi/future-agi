"""Agent connect scan detail, scan logs and preflight logs read through the
caller's organization and the workspace the request resolved, never the
organization or workspace stored on the account. A request with no workspace
reads every workspace of its organization for an organization Admin or Owner,
and nothing for anyone else. A workspace named by ``X-Workspace-Id`` that the
caller may not use reads nothing."""

from types import SimpleNamespace

import pytest
from django.db.models import Q
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, Workspace
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models import AgentDefinition, AgentScan, AgentVersion
from simulate.views.agent_connect import AgentScanDetailView
from simulate.views.sandbox_logs import (
    AgentScanLogsView,
    AgentVersionPreflightLogsView,
)
from simulate.views.scoping import request_read_scope
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

# The request carries no resolved workspace; only its X-Workspace-Id names one.
_UNSET = object()


@pytest.fixture(autouse=True)
def _rows_keep_the_workspace_they_name(user):
    """The ``user`` fixture leaves its workspace set for the thread, which a row
    made with no workspace would otherwise take."""
    clear_workspace_context()


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Elsewhere Org")


@pytest.fixture
def foreign_workspace(other_organization, user):
    return Workspace.no_workspace_objects.create(
        name="Foreign",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )


def _member(organization, workspace):
    """An organization Member who belongs to ``workspace`` only."""
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="scope-member",
    )


def _withdraw(member, workspace):
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)


def _scan(organization, workspace):
    return AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={"kind": "github", "repository": "acme/support"},
        status=AgentScan.Status.PENDING,
    )


def _version(organization, workspace):
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="support-bot",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    return AgentVersion.no_workspace_objects.create(
        agent_definition=agent,
        version_number=1,
        version_name="v1",
        configuration_snapshot={},
        commit_message="test",
        organization=organization,
        workspace=workspace,
    )


def _call(view, user, organization, workspace, header, **kwargs):
    """``view`` as ``user`` reads it, with the organization and workspace the
    request resolved."""
    extra = {"HTTP_X_WORKSPACE_ID": str(header.id)} if header is not None else {}
    request = APIRequestFactory().get("/simulate/", **extra)
    request.organization = organization
    if workspace is not _UNSET:
        request.workspace = workspace
    force_authenticate(request, user=user)
    return view.as_view()(request, **kwargs)


def _scan_reads(scan, user, organization, workspace=_UNSET, header=None):
    """The status of the scan detail and of the scan logs."""
    return [
        _call(
            view,
            user,
            organization,
            workspace,
            header,
            scan_id=scan.id,
        ).status_code
        for view in (AgentScanDetailView, AgentScanLogsView)
    ]


def _preflight_read(version, user, organization, workspace=_UNSET, header=None):
    """The status of the version's preflight logs."""
    return _call(
        AgentVersionPreflightLogsView,
        user,
        organization,
        workspace,
        header,
        agent_id=version.agent_definition_id,
        version_id=version.id,
    ).status_code


class TestRequestReadScope:
    def test_the_request_workspace_is_the_scope(self, organization, workspace, user):
        request = SimpleNamespace(
            organization=organization, workspace=workspace, user=user, headers={}
        )

        assert request_read_scope(request) == (organization, Q(workspace=workspace))

    def test_no_organization_reads_nothing(self, workspace, user):
        request = SimpleNamespace(
            organization=None, workspace=workspace, user=user, headers={}
        )

        assert request_read_scope(request) is None

    def test_a_workspace_of_another_organization_reads_nothing(
        self, organization, foreign_workspace, user
    ):
        request = SimpleNamespace(
            organization=organization,
            workspace=foreign_workspace,
            user=user,
            headers={},
        )

        assert request_read_scope(request) is None

    def test_a_header_workspace_the_caller_may_not_use_reads_nothing(
        self, organization, foreign_workspace, user
    ):
        request = SimpleNamespace(
            organization=organization,
            workspace=None,
            user=user,
            headers={"X-Workspace-Id": str(foreign_workspace.id)},
        )

        assert request_read_scope(request) is None

    def test_no_workspace_reads_every_workspace_for_an_owner_only(
        self, organization, workspace, user
    ):
        member = _member(organization, workspace)

        def scope(caller):
            return request_read_scope(
                SimpleNamespace(
                    organization=organization, workspace=None, user=caller, headers={}
                )
            )

        assert scope(user) == (organization, Q())
        assert scope(member) is None


class TestScanReads:
    def test_the_request_workspace_reads_its_scan(self, organization, workspace, user):
        scan = _scan(organization, workspace)

        assert _scan_reads(scan, user, organization, workspace) == [200, 200]

    def test_another_workspace_reads_no_scan(
        self, organization, workspace, other_workspace
    ):
        scan = _scan(organization, workspace)
        member = _member(organization, other_workspace)

        assert _scan_reads(scan, member, organization, other_workspace) == [404, 404]

    def test_the_account_workspace_never_stands_in_for_the_request(
        self, organization, workspace
    ):
        scan = _scan(organization, workspace)
        member = _member(organization, workspace)
        member.workspace = workspace

        assert _scan_reads(scan, member, organization, None) == [404, 404]

    def test_the_account_organization_never_stands_in_for_the_request(
        self, organization, workspace, user
    ):
        scan = _scan(organization, workspace)

        assert _scan_reads(scan, user, None, workspace) == [404, 404]

    def test_a_member_with_no_workspace_reads_no_scan(self, organization, workspace):
        unplaced = _scan(organization, None)
        member = _member(organization, workspace)

        assert _scan_reads(unplaced, member, organization, None) == [404, 404]

    def test_an_owner_with_no_workspace_reads_every_workspace(
        self, organization, workspace, other_workspace, user
    ):
        scans = [
            _scan(organization, place) for place in (workspace, other_workspace, None)
        ]

        for scan in scans:
            assert _scan_reads(scan, user, organization, None) == [200, 200]

    def test_an_owner_with_no_workspace_reads_no_other_organization(
        self, organization, other_organization, user
    ):
        scan = _scan(other_organization, None)

        assert _scan_reads(scan, user, organization, None) == [404, 404]

    def test_a_workspace_named_by_header_reads_its_scan(self, organization, workspace):
        scan = _scan(organization, workspace)
        member = _member(organization, workspace)

        assert _scan_reads(scan, member, organization, header=workspace) == [200, 200]

    def test_a_workspace_whose_access_was_withdrawn_reads_no_scan(
        self, organization, workspace
    ):
        scan = _scan(organization, workspace)
        member = _member(organization, workspace)
        _withdraw(member, workspace)

        assert _scan_reads(scan, member, organization, header=workspace) == [404, 404]

    def test_an_owner_naming_another_organizations_workspace_reads_no_scan(
        self, organization, workspace, foreign_workspace, user
    ):
        scan = _scan(organization, workspace)

        reads = _scan_reads(scan, user, organization, header=foreign_workspace)

        assert reads == [404, 404]


class TestPreflightLogReads:
    def test_the_request_workspace_reads_its_agent(self, organization, workspace, user):
        version = _version(organization, workspace)

        assert _preflight_read(version, user, organization, workspace) == 200

    def test_another_workspace_reads_no_agent(
        self, organization, workspace, other_workspace
    ):
        version = _version(organization, workspace)
        member = _member(organization, other_workspace)

        assert _preflight_read(version, member, organization, other_workspace) == 404

    def test_only_a_default_workspace_reads_an_agent_with_no_workspace(
        self, organization, workspace, other_workspace, user
    ):
        version = _version(organization, None)
        member = _member(organization, other_workspace)

        assert _preflight_read(version, user, organization, workspace) == 200
        assert _preflight_read(version, member, organization, other_workspace) == 404

    def test_the_account_workspace_never_stands_in_for_the_request(
        self, organization, workspace
    ):
        version = _version(organization, workspace)
        member = _member(organization, workspace)
        member.workspace = workspace

        assert _preflight_read(version, member, organization, None) == 404

    def test_the_account_organization_never_stands_in_for_the_request(
        self, organization, workspace, user
    ):
        version = _version(organization, workspace)

        assert _preflight_read(version, user, None, workspace) == 404

    def test_a_member_with_no_workspace_reads_no_agent(self, organization, workspace):
        version = _version(organization, None)
        member = _member(organization, workspace)

        assert _preflight_read(version, member, organization, None) == 404

    def test_an_owner_with_no_workspace_reads_every_workspace(
        self, organization, other_workspace, user
    ):
        version = _version(organization, other_workspace)

        assert _preflight_read(version, user, organization, None) == 200

    def test_a_workspace_whose_access_was_withdrawn_reads_no_agent(
        self, organization, workspace
    ):
        version = _version(organization, workspace)
        member = _member(organization, workspace)
        _withdraw(member, workspace)

        assert _preflight_read(version, member, organization, header=workspace) == 404

    def test_an_owner_naming_another_organizations_workspace_reads_no_agent(
        self, organization, workspace, foreign_workspace, user
    ):
        version = _version(organization, workspace)

        read = _preflight_read(version, user, organization, header=foreign_workspace)

        assert read == 404
