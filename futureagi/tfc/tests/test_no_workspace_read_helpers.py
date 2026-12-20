from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser

from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.no_workspace_layout import no_workspace_layout, request_for
from tfc.utils.base_viewset import (
    limit_to_readable_workspace,
    no_workspace_q,
    reads_every_workspace_of,
    workspace_read_allowed,
)
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.utils.workspace_scope import (
    project_queryset_for_request,
    request_project_queryset,
    request_project_scope_q,
)

__all__ = ["no_workspace_layout"]


def _live_projects():
    return Project.no_workspace_objects.filter(deleted=False)


def _live_versions():
    return ProjectVersion.no_workspace_objects.filter(
        deleted=False, project__deleted=False
    )


def _project_ids(qs):
    return set(qs.values_list("id", flat=True))


def _version_project_ids(qs):
    return set(qs.values_list("project_id", flat=True))


@pytest.mark.django_db
@pytest.mark.parametrize("actor_attr", ["member_a", "viewer_a"])
def test_member_and_viewer_without_workspace_read_nothing(
    no_workspace_layout, actor_attr
):
    L = no_workspace_layout
    actor = getattr(L, actor_attr)
    req = request_for(actor, L.org_a, None)

    assert reads_every_workspace_of(req, L.org_a) is False
    assert workspace_read_allowed(req, L.org_a) is False
    assert (
        _project_ids(_live_projects().filter(no_workspace_q(req, organization=L.org_a)))
        == set()
    )
    assert (
        _project_ids(
            limit_to_readable_workspace(_live_projects(), req, organization=L.org_a)
        )
        == set()
    )
    assert _project_ids(request_project_queryset(req, organization=L.org_a)) == set()
    assert (
        _version_project_ids(
            _live_versions().filter(request_project_scope_q(req, organization=L.org_a))
        )
        == set()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("actor_attr", ["admin_a", "owner_a"])
def test_admin_and_owner_without_workspace_read_all_live_org_rows(
    no_workspace_layout, actor_attr
):
    L = no_workspace_layout
    actor = getattr(L, actor_attr)
    req = request_for(actor, L.org_a, None)
    expected = {L.p0.id, L.p1.id, L.p2.id}

    assert reads_every_workspace_of(req, L.org_a) is True
    assert workspace_read_allowed(req, L.org_a) is True
    assert (
        _project_ids(_live_projects().filter(no_workspace_q(req, organization=L.org_a)))
        == expected
    )
    assert (
        _project_ids(
            limit_to_readable_workspace(_live_projects(), req, organization=L.org_a)
        )
        == expected
    )
    assert _project_ids(
        limit_to_readable_workspace(
            _live_projects().filter(pk=L.p1.pk), req, organization=L.org_a
        )
    ) == {L.p1.id}
    assert _project_ids(request_project_queryset(req, organization=L.org_a)) == expected
    assert (
        _version_project_ids(
            _live_versions().filter(request_project_scope_q(req, organization=L.org_a))
        )
        == expected
    )
    assert (
        _version_project_ids(
            _live_versions().filter(
                no_workspace_q(
                    req,
                    organization=L.org_a,
                    organization_lookup="project__organization",
                )
            )
        )
        == expected
    )


@pytest.mark.django_db
def test_cross_org_admin_is_denied_on_member_org_and_mismatched_target(
    no_workspace_layout,
):
    L = no_workspace_layout
    req_a = request_for(L.admin_b_member_a, L.org_a, None)

    assert reads_every_workspace_of(req_a, L.org_a) is False
    assert reads_every_workspace_of(req_a, L.org_b) is False
    assert _project_ids(request_project_queryset(req_a, organization=L.org_a)) == set()
    assert _project_ids(request_project_queryset(req_a, organization=L.org_b)) == set()
    assert (
        _project_ids(
            limit_to_readable_workspace(_live_projects(), req_a, organization=L.org_b)
        )
        == set()
    )

    req_b = request_for(L.admin_b_member_a, L.org_b, None)
    assert _project_ids(request_project_queryset(req_b, organization=L.org_b)) == {
        L.pb.id,
        L.pb0.id,
    }


@pytest.mark.django_db
def test_missing_identity_or_inactive_admin_or_missing_workspace_attr_denied(
    no_workspace_layout,
):
    L = no_workspace_layout
    cases = [
        (None, L.org_a),
        (request_for(None, L.org_a, None), L.org_a),
        (request_for(AnonymousUser(), L.org_a, None), L.org_a),
        (request_for(L.admin_a, None, None), None),
        (request_for(L.admin_a, None, None), L.org_a),
        (request_for(L.admin_a, None, L.w1), None),
        (request_for(L.admin_a, None, L.w1), L.org_a),
        (SimpleNamespace(user=L.admin_a, workspace=None), L.org_a),
        (SimpleNamespace(user=L.admin_a, organization=L.org_a), L.org_a),
        (request_for(L.inactive_admin_a, L.org_a, None), L.org_a),
    ]
    for req, target_org in cases:
        assert workspace_read_allowed(req, target_org) is False
        assert (
            _project_ids(request_project_queryset(req, organization=target_org))
            == set()
        )
        assert (
            _project_ids(
                _live_projects().filter(no_workspace_q(req, organization=target_org))
            )
            == set()
        )
        assert (
            _project_ids(
                limit_to_readable_workspace(
                    _live_projects(), req, organization=target_org
                )
            )
            == set()
        )


@pytest.mark.django_db
def test_explicit_absent_workspace_ignores_user_workspace_and_ambient_context(
    no_workspace_layout,
):
    L = no_workspace_layout
    L.member_a.workspace = L.w2
    L.admin_a.workspace = L.w2
    try:
        req_member = request_for(L.member_a, L.org_a, None)
        set_workspace_context(workspace=L.w1, organization=L.org_a, user=L.admin_a)
        assert (
            _project_ids(request_project_queryset(req_member, organization=L.org_a))
            == set()
        )
        assert (
            _version_project_ids(
                _live_versions().filter(
                    request_project_scope_q(req_member, organization=L.org_a)
                )
            )
            == set()
        )
        # Intentional divergence from legacy helper, which falls back to user.workspace.
        assert _project_ids(project_queryset_for_request(req_member)) == {L.p2.id}

        req_admin = request_for(L.admin_a, L.org_a, None)
        assert _project_ids(
            request_project_queryset(req_admin, organization=L.org_a)
        ) == {
            L.p0.id,
            L.p1.id,
            L.p2.id,
        }
    finally:
        clear_workspace_context()
        delattr(L.member_a, "workspace")
        delattr(L.admin_a, "workspace")


@pytest.mark.django_db
def test_resolved_workspace_scoping_and_global_role_call_counts(no_workspace_layout):
    L = no_workspace_layout
    req_w2 = request_for(L.admin_a, L.org_a, L.w2)
    req_w1 = request_for(L.admin_a, L.org_a, L.w1)

    with patch.object(
        L.admin_a,
        "has_global_workspace_access",
        wraps=L.admin_a.has_global_workspace_access,
    ) as spy_admin:
        assert _project_ids(request_project_queryset(req_w2, organization=L.org_a)) == {
            L.p2.id
        }
        assert _project_ids(request_project_queryset(req_w1, organization=L.org_a)) == {
            L.p1.id,
            L.p0.id,
        }
        # Out-of-contract org-only input is still narrowed to org A (never B rows).
        assert _project_ids(
            limit_to_readable_workspace(_live_projects(), req_w2, organization=L.org_a)
        ) == {L.p0.id, L.p1.id, L.p2.id}
        assert spy_admin.call_count == 0

        req_none = request_for(L.admin_a, L.org_a, None)
        assert workspace_read_allowed(req_none, L.org_a) is True
        assert spy_admin.call_count == 1

    with patch.object(
        L.member_a,
        "has_global_workspace_access",
        wraps=L.member_a.has_global_workspace_access,
    ) as spy_member:
        req_member_none = request_for(L.member_a, L.org_a, None)
        assert workspace_read_allowed(req_member_none, L.org_a) is False
        assert spy_member.call_count == 1


@pytest.mark.django_db
def test_foreign_default_workspace_does_not_rescue_org_a_rows(no_workspace_layout):
    L = no_workspace_layout
    req = request_for(L.owner_a, L.org_a, L.w3)

    assert workspace_read_allowed(req, L.org_a) is False
    assert _project_ids(request_project_queryset(req, organization=L.org_a)) == set()
    assert (
        _version_project_ids(
            _live_versions().filter(request_project_scope_q(req, organization=L.org_a))
        )
        == set()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("ws_attr", ["w1", "w2"])
def test_caller_target_org_mismatch_with_resolved_workspace_denied_without_role_lookup(
    no_workspace_layout, ws_attr
):
    L = no_workspace_layout
    ws = getattr(L, ws_attr)
    req = request_for(L.owner_a, L.org_a, ws)

    with patch.object(
        L.owner_a,
        "has_global_workspace_access",
        wraps=L.owner_a.has_global_workspace_access,
    ) as spy:
        assert (
            _project_ids(request_project_queryset(req, organization=L.org_b)) == set()
        )
        assert (
            _version_project_ids(
                _live_versions().filter(
                    request_project_scope_q(req, organization=L.org_b)
                )
            )
            == set()
        )
        assert (
            _project_ids(
                _live_projects().filter(no_workspace_q(req, organization=L.org_b))
            )
            == set()
        )
        assert (
            _project_ids(
                limit_to_readable_workspace(_live_projects(), req, organization=L.org_b)
            )
            == set()
        )
        assert spy.call_count == 0

    req_b_with_w1 = request_for(L.admin_b_member_a, L.org_b, L.w1)
    assert (
        _project_ids(request_project_queryset(req_b_with_w1, organization=L.org_b))
        == set()
    )


@pytest.mark.django_db
def test_resolved_workspace_scopes_without_reauthorizing_membership(
    no_workspace_layout,
):
    L = no_workspace_layout
    req = request_for(L.member_a, L.org_a, L.w2)
    assert _project_ids(request_project_queryset(req, organization=L.org_a)) == {
        L.p2.id
    }


@pytest.mark.django_db
def test_legacy_helpers_preserve_existing_semantics(no_workspace_layout):
    L = no_workspace_layout

    assert _project_ids(
        project_queryset_for_request(request_for(L.w2_member, L.org_a, L.w2))
    ) == {L.p2.id}
    assert _project_ids(
        project_queryset_for_request(request_for(L.admin_a, L.org_a, L.w1))
    ) == {L.p1.id, L.p0.id}
    assert _project_ids(
        project_queryset_for_request(request_for(L.admin_a, L.org_a, None))
    ) == {L.p0.id, L.p1.id, L.p2.id}
    assert _project_ids(
        project_queryset_for_request(
            SimpleNamespace(organization=L.org_a, workspace=L.w2)
        )
    ) == {L.p2.id}
    assert (
        _project_ids(
            project_queryset_for_request(
                SimpleNamespace(organization=None, workspace=None)
            )
        )
        == set()
    )
    # Legacy 1-arg no_workspace_q preserves existing contract.
    assert (
        _project_ids(
            _live_projects()
            .filter(organization=L.org_a)
            .filter(no_workspace_q(request_for(L.member_a, L.org_a, None)))
        )
        == set()
    )
    assert _project_ids(
        _live_projects()
        .filter(organization=L.org_a)
        .filter(no_workspace_q(request_for(L.admin_a, L.org_a, None)))
    ) == {L.p0.id, L.p1.id, L.p2.id}
