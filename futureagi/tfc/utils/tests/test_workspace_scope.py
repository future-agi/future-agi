"""Read scope for a request with an organization and no workspace."""

from types import SimpleNamespace

from django.db.models import Q

from tfc.constants.levels import Level
from tfc.utils.workspace_scope import (
    no_rows_q,
    reads_without_workspace_allowed,
    workspace_reads_closed,
)

ORGANIZATION = SimpleNamespace(id="org-1")
WORKSPACE = SimpleNamespace(id="ws-1", is_default=False)


def _request(**attrs):
    return SimpleNamespace(**attrs)


def test_below_admin_with_no_workspace_is_closed():
    for level in (Level.VIEWER, Level.MEMBER):
        request = _request(
            organization=ORGANIZATION, workspace=None, organization_level=level
        )
        assert not reads_without_workspace_allowed(request)
        assert workspace_reads_closed(request)


def test_admin_and_owner_with_no_workspace_read_the_organization():
    for level in (Level.ADMIN, Level.OWNER):
        request = _request(
            organization=ORGANIZATION, workspace=None, organization_level=level
        )
        assert reads_without_workspace_allowed(request)
        assert not workspace_reads_closed(request)


def test_a_missing_level_is_closed():
    request = _request(organization=ORGANIZATION, workspace=None)
    assert not reads_without_workspace_allowed(request)
    assert workspace_reads_closed(request)


def test_a_level_that_is_not_a_number_is_closed():
    for level in (None, True, "8", str(Level.OWNER)):
        request = _request(
            organization=ORGANIZATION, workspace=None, organization_level=level
        )
        assert workspace_reads_closed(request)


def test_a_workspace_request_is_not_closed():
    request = _request(
        organization=ORGANIZATION, workspace=WORKSPACE, organization_level=1
    )
    assert not workspace_reads_closed(request)
    assert not reads_without_workspace_allowed(request)


def test_no_organization_is_not_closed():
    assert not workspace_reads_closed(_request(organization=None, workspace=None))
    assert not workspace_reads_closed(_request())
    assert not workspace_reads_closed(None)


def test_no_rows_q_matches_nothing():
    assert no_rows_q() == Q(pk__in=[])
