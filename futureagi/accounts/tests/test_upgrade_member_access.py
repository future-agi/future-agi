"""Workspace access of an older install's members after an upgrade.

Up to v1.58 the first signed-in request seated any organization member in the
default workspace, as ``workspace_admin``. Now only an organization Admin or
Owner is seated that way, so a member who joined but had made no request before
the upgrade has no seat. The rows below are the ones a v1.58.0 install stored
for each case. The upgrade is the membership data migration added since then
(0029), followed by ``backfill_default_workspace_access --apply``; it runs
twice.
"""

import importlib
import io
import re
import uuid

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

PASSWORD = "synthetic-pass-1"
MIGRATION = "accounts.migrations.0029_lower_self_granted_default_workspace_admins"
# What the first request of v1.58.0 stored for a member of any level.
FIRST_REQUEST_SEAT = {"role": "workspace_admin", "level": None, "self_invited": True}
INVITED_SEAT = {"role": "workspace_member", "level": 3, "self_invited": False}
REMOVED = {"is_active": False}

# case: organization membership (None: no row) and default workspace seats.
CASES = {
    "owner": ({"role": "Owner", "level": 15}, FIRST_REQUEST_SEAT),
    "quiet_admin": ({"role": "Admin", "level": 8}, None),
    "quiet_member": ({"role": "Member", "level": 3}, None),
    "quiet_viewer": ({"role": "Viewer", "level": 1}, None),
    "writer": ({"role": "Member", "level": 3}, FIRST_REQUEST_SEAT),
    "viewer": ({"role": "Viewer", "level": 1}, FIRST_REQUEST_SEAT),
    "invited": ({"role": "Member", "level": 3}, INVITED_SEAT),
    "no_membership_row": (None, INVITED_SEAT),
    "removed": (
        {"role": "Member", "level": 3, **REMOVED},
        {**FIRST_REQUEST_SEAT, **REMOVED},
    ),
    "removed_quiet": ({"role": "Member", "level": 3, **REMOVED}, None),
    "removed_from_workspace": (
        {"role": "Member", "level": 3},
        {**FIRST_REQUEST_SEAT, **REMOVED},
    ),
    "deleted_from_workspace": (
        {"role": "Member", "level": 3},
        {**FIRST_REQUEST_SEAT, **REMOVED, "deleted": True},
    ),
}
WRITERS = (
    "owner",
    "quiet_admin",
    "quiet_member",
    "writer",
    "invited",
    "no_membership_row",
)


@pytest.fixture(autouse=True)
def _ungated(monkeypatch):
    # Licence gates are not what these tests check.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    clear_workspace_context()
    yield
    clear_workspace_context()


def _person(organization, case, organization_role="Owner"):
    # v1.58.0 invites left the account's older role field at its default, Owner.
    return User.objects.create_user(
        email=f"{case}-{uuid.uuid4().hex[:8]}@example.com",
        password=PASSWORD,
        name=case,
        organization=organization,
        organization_role=organization_role,
        is_active=True,
    )


@pytest.fixture
def install():
    """One organization with every case, and a signup that never signed in."""
    organization = Organization.objects.create(name=f"Older {uuid.uuid4().hex[:8]}")
    people = {case: _person(organization, case) for case in CASES}
    default = Workspace.no_workspace_objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=people["owner"],
    )
    for case, (org_row, seat) in CASES.items():
        user, membership = people[case], None
        # The account may already have a row here; keep only the one v1.58.0 had.
        OrganizationMembership._base_manager.filter(user=user).delete()
        if org_row is not None:
            membership = OrganizationMembership._base_manager.create(
                user=user, organization=organization, **org_row
            )
        if seat is not None:
            seat = dict(seat)
            inviter = user if seat.pop("self_invited") else people["owner"]
            WorkspaceMembership._base_manager.create(
                user=user,
                workspace=default,
                invited_by=inviter,
                organization_membership=membership,
                **seat,
            )
    new_organization = Organization.objects.create(name=f"New {uuid.uuid4().hex[:8]}")
    people["quiet_signup"] = _person(new_organization, "quiet_signup")
    OrganizationMembership._base_manager.update_or_create(
        user=people["quiet_signup"],
        organization=new_organization,
        defaults={"role": "Owner", "level": 15, "is_active": True},
    )
    return people, default


def _upgrade(backup_file):
    with connection.schema_editor(atomic=False) as editor:
        importlib.import_module(MIGRATION).lower_self_granted_admins(apps, editor)
    out = io.StringIO()
    call_command(
        "backfill_default_workspace_access",
        "--apply",
        "--backup-file",
        str(backup_file),
        stdout=out,
    )
    return int(re.search(r"^memberships written: (\d+)$", out.getvalue(), re.M)[1])


def _stored():
    """Every membership row, removed and soft-deleted ones included."""
    return (
        list(OrganizationMembership._base_manager.order_by("pk").values()),
        list(WorkspaceMembership._base_manager.order_by("pk").values()),
    )


def _first_writes(user, workspace=None):
    """Sign in and make a dataset and an annotation label, in ``workspace`` if named."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/", {"email": user.email, "password": PASSWORD}, format="json"
    )
    if login.status_code != status.HTTP_200_OK or "access" not in login.data:
        return None
    headers = {"HTTP_AUTHORIZATION": f"Bearer {login.data['access']}"}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    tag = uuid.uuid4().hex[:8]
    return [
        client.post(
            "/model-hub/develops/create-empty-dataset/",
            {"new_dataset_name": f"dataset {tag}", "model_type": "GenerativeLLM"},
            format="json",
        ),
        client.post(
            "/model-hub/annotations-labels/",
            {
                "name": f"label {tag}",
                "type": "categorical",
                "settings": {
                    "options": [{"label": "A"}, {"label": "B"}],
                    "multi_choice": False,
                    "rule_prompt": "",
                    "auto_annotate": False,
                    "strategy": None,
                },
            },
            format="json",
        ),
    ]


def _refused(responses):
    return responses is None or all(
        response.status_code == status.HTTP_403_FORBIDDEN for response in responses
    )


def test_a_member_who_never_wrote_is_refused_until_the_backfill(install, tmp_path):
    people, _default = install
    for response in _first_writes(people["quiet_member"]):
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert NO_WORKSPACE_ACCESS_CODE in str(response.data)

    _upgrade(tmp_path / "first.json")

    for response in _first_writes(people["quiet_member"]):
        assert response.status_code == status.HTTP_200_OK, response.data


def test_every_case_after_the_upgrade(install, tmp_path):
    people, default = install
    _upgrade(tmp_path / "first.json")

    for case in (*WRITERS, "quiet_signup"):
        for response in _first_writes(people[case]):
            assert response.status_code == status.HTTP_200_OK, (case, response.data)
    # A Viewer reads: the older seat wrote only because it was an admin seat.
    for case in ("quiet_viewer", "viewer"):
        assert _refused(_first_writes(people[case])), case
    for case in CASES:
        if case.startswith(("removed", "deleted")):
            assert _refused(_first_writes(people[case])), case

    seats = {
        case: list(
            WorkspaceMembership._base_manager.filter(
                user=people[case], workspace=default, is_active=True, deleted=False
            ).values_list("role", flat=True)
        )
        for case in CASES
    }
    assert seats == {
        "owner": ["workspace_admin"],
        "quiet_admin": ["workspace_admin"],
        "quiet_member": ["workspace_member"],
        "quiet_viewer": ["workspace_viewer"],
        "writer": ["workspace_member"],
        "viewer": ["workspace_viewer"],
        "invited": ["workspace_member"],
        "no_membership_row": ["workspace_member"],
        "removed": [],
        "removed_quiet": [],
        "removed_from_workspace": [],
        "deleted_from_workspace": [],
    }


def test_a_seat_without_an_organization_row_stays_in_its_own_workspace(
    install, tmp_path
):
    people, default = install
    user = people["no_membership_row"]
    other = Workspace.no_workspace_objects.create(
        name="Second",
        organization=default.organization,
        is_default=False,
        is_active=True,
        created_by=people["owner"],
    )
    _upgrade(tmp_path / "first.json")

    assert not OrganizationMembership._base_manager.filter(user=user).exists()
    for response in _first_writes(user, other):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


def test_a_second_run_changes_nothing(install, tmp_path):
    assert _upgrade(tmp_path / "first.json") >= 2
    stored = _stored()

    assert _upgrade(tmp_path / "second.json") == 0

    assert _stored() == stored
