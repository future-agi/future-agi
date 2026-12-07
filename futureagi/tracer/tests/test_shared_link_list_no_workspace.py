"""Share-link management list for a request with no workspace.

Below organization Admin the list is empty. An Admin or Owner keeps the
organization-wide list. A request with a workspace keeps its workspace list,
and a request with no organization keeps its existing behaviour.
"""

import uuid
from types import SimpleNamespace

import pytest

from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tracer.models.shared_link import SharedLink
from tracer.views.shared_link import SharedLinkViewSet

pytestmark = pytest.mark.django_db


class _UserOrgLinks(BaseModelViewSetMixinWithUserOrg):
    queryset = SharedLink.no_workspace_objects.all()


def _link(user, organization, workspace):
    return SharedLink.no_workspace_objects.create(
        resource_type="trace",
        resource_id=str(uuid.uuid4()),
        created_by=user,
        organization=organization,
        workspace=workspace,
    )


def _request(user, organization, workspace, **extra):
    return SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
        query_params={},
        **extra,
    )


def _listed(request, view_class=SharedLinkViewSet):
    view = view_class()
    view.request = request
    return set(view.get_queryset().values_list("id", flat=True))


@pytest.fixture
def links(user, organization, workspace):
    other_workspace = Workspace.objects.create(
        name=f"other-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    in_default = _link(user, organization, workspace)
    in_other = _link(user, organization, other_workspace)
    clear_workspace_context()
    yield SimpleNamespace(
        in_default=in_default.id,
        in_other=in_other.id,
        other_workspace=other_workspace,
    )
    clear_workspace_context()


@pytest.mark.parametrize("view_class", [SharedLinkViewSet, _UserOrgLinks])
def test_member_with_no_workspace_lists_nothing(user, organization, links, view_class):
    for level in (Level.VIEWER, Level.MEMBER):
        request = _request(user, organization, None, organization_level=level)
        assert _listed(request, view_class) == set()


@pytest.mark.parametrize("view_class", [SharedLinkViewSet, _UserOrgLinks])
def test_missing_level_lists_nothing(user, organization, links, view_class):
    request = _request(user, organization, None)
    assert _listed(request, view_class) == set()


@pytest.mark.parametrize("view_class", [SharedLinkViewSet, _UserOrgLinks])
def test_admin_with_no_workspace_lists_the_organization(
    user, organization, links, view_class
):
    for level in (Level.ADMIN, Level.OWNER):
        request = _request(user, organization, None, organization_level=level)
        assert _listed(request, view_class) == {links.in_default, links.in_other}


@pytest.mark.parametrize("view_class", [SharedLinkViewSet, _UserOrgLinks])
def test_workspace_request_is_unchanged(user, organization, links, view_class):
    request = _request(
        user, organization, links.other_workspace, organization_level=Level.MEMBER
    )
    assert _listed(request, view_class) == {links.in_other}


def test_no_organization_is_unchanged(user, links):
    request = _request(user, None, None)
    assert {links.in_default, links.in_other} <= _listed(request)
