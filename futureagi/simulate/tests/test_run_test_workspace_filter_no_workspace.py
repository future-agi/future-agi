"""Run-test workspace filter for a request with no workspace.

Below organization Admin the filter matches nothing. An Admin or Owner keeps
the organization-wide filter. A request with a workspace, or with no
organization, keeps its existing filter.
"""

from dataclasses import dataclass
from types import SimpleNamespace

from django.db.models import Q

from simulate.views.scoping import run_test_workspace_filter
from tfc.constants.levels import Level

ORGANIZATION = SimpleNamespace(id="org-1")
NO_ROWS = Q(pk__in=[])


@dataclass(frozen=True)
class _Workspace:
    """A hashable workspace stand-in: Q equality hashes its values."""

    is_default: bool
    organization_id: str


def _request(workspace=None, organization=ORGANIZATION, **extra):
    return SimpleNamespace(workspace=workspace, organization=organization, **extra)


def test_member_with_no_workspace_matches_nothing():
    for level in (Level.VIEWER, Level.MEMBER):
        request = _request(organization_level=level)
        assert run_test_workspace_filter(request) == NO_ROWS
        assert run_test_workspace_filter(request, "run_test") == NO_ROWS
        assert run_test_workspace_filter(request, "test_execution__run_test") == NO_ROWS


def test_missing_level_matches_nothing():
    assert run_test_workspace_filter(_request()) == NO_ROWS
    assert run_test_workspace_filter(_request(), "run_test") == NO_ROWS


def test_admin_with_no_workspace_is_unchanged():
    for level in (Level.ADMIN, Level.OWNER):
        request = _request(organization_level=level)
        assert run_test_workspace_filter(request) == Q()
        assert run_test_workspace_filter(request, "run_test") == Q()


def test_no_organization_is_unchanged():
    assert run_test_workspace_filter(_request(organization=None)) == Q()
    assert run_test_workspace_filter(SimpleNamespace(), "run_test") == Q()


def test_workspace_request_is_unchanged():
    workspace = _Workspace(is_default=False, organization_id="org-1")
    request = _request(workspace=workspace, organization_level=Level.MEMBER)
    assert run_test_workspace_filter(request) == Q(workspace=workspace)
    assert run_test_workspace_filter(request, "run_test") == Q(
        run_test__workspace=workspace
    )
