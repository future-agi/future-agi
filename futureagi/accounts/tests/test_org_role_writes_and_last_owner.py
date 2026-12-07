"""
User.organization_role writes and the last-owner checks.

User.organization_role is one value per account and describes the account's
own organization (User.organization). The last-owner checks on the
update-user, delete-user and deactivate-user routes count active Owner
membership rows, so a legacy field that disagrees with the rows neither
blocks nor allows the change.
"""

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

UPDATE_USER_URL = "/accounts/update-user/"
DELETE_USER_URL = "/accounts/user/delete/"
DEACTIVATE_USER_URL = "/accounts/user/deactivate/"
ROLE_UPDATE_URL = "/accounts/user/role/update/"

# (legacy field on the sole Owner, legacy field on an account whose row is
# Admin). Only the membership rows decide who is an Owner.
LAST_OWNER_SHAPES = [
    pytest.param("Owner", "Admin", id="fields-agree-with-rows"),
    pytest.param("Admin", "Admin", id="owner-field-reads-admin"),
    pytest.param("Owner", "Owner", id="admin-field-reads-owner"),
]


@pytest.fixture
def org(db):
    return Organization.objects.create(name="Owner Org", display_name="Owner Org")


def _account(org, email, field_role, level):
    """An account whose own organization is ``org``, with legacy field
    ``field_role`` and an active membership row at ``level``."""
    account = User.objects.create_user(
        email=email,
        password="testpass123",
        name=email.split("@")[0],
        organization=org,
        organization_role=field_role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=org,
        role=Level.to_org_string(level),
        level=level,
        is_active=True,
    )
    return account


def _row(account, org):
    return OrganizationMembership.no_workspace_objects.get(
        user=account, organization=org
    )


def _workspace(org, creator):
    return Workspace.objects.create(
        name="Default",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=creator,
    )


def _message(response):
    return response.json()["message"]


# ── update-user ─────────────────────────────────────────────────────────────


@pytest.mark.django_db
class TestUpdateUserLastOwner:
    @pytest.mark.parametrize(("owner_field", "admin_field"), LAST_OWNER_SHAPES)
    def test_last_owner_cannot_be_demoted(
        self, api_client, org, owner_field, admin_field
    ):
        owner = _account(org, "sole-owner@futureagi.com", owner_field, Level.OWNER)
        _account(org, "admin@futureagi.com", admin_field, Level.ADMIN)
        api_client.force_authenticate(user=owner)

        response = api_client.post(
            UPDATE_USER_URL,
            {
                "user_id": str(owner.id),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot demote the last owner."
        assert _row(owner, org).level == Level.OWNER

    def test_one_of_two_owners_can_be_demoted(self, api_client, org):
        first = _account(org, "owner-1@futureagi.com", "Owner", Level.OWNER)
        second = _account(org, "owner-2@futureagi.com", "Owner", Level.OWNER)
        api_client.force_authenticate(user=first)

        response = api_client.post(
            UPDATE_USER_URL,
            {
                "user_id": str(second.id),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _row(second, org).level == Level.MEMBER
        assert _row(first, org).level == Level.OWNER


# ── delete-user (organization level: no workspace on the request) ──────────


@pytest.mark.django_db
class TestDeleteUserLastOwner:
    @pytest.mark.parametrize(("owner_field", "admin_field"), LAST_OWNER_SHAPES)
    def test_last_owner_cannot_be_removed(
        self, api_client, org, owner_field, admin_field
    ):
        owner = _account(org, "sole-owner@futureagi.com", owner_field, Level.OWNER)
        admin = _account(org, "admin@futureagi.com", admin_field, Level.ADMIN)
        api_client.force_authenticate(user=admin)

        response = api_client.post(
            DELETE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot delete the last owner"
        assert User.objects.filter(id=owner.id).exists()
        assert _row(owner, org).is_active is True

    def test_one_of_two_owners_can_be_removed(self, api_client, org):
        first = _account(org, "owner-1@futureagi.com", "Owner", Level.OWNER)
        second = _account(org, "owner-2@futureagi.com", "Owner", Level.OWNER)
        api_client.force_authenticate(user=first)

        response = api_client.post(
            DELETE_USER_URL, {"user_id": str(second.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["level"] == "organization"
        assert not User.objects.filter(id=second.id).exists()


# ── deactivate-user ─────────────────────────────────────────────────────────


@pytest.mark.django_db
class TestDeactivateUserLastOwner:
    @pytest.mark.parametrize(("owner_field", "admin_field"), LAST_OWNER_SHAPES)
    def test_last_owner_cannot_be_deactivated(
        self, api_client, org, owner_field, admin_field
    ):
        owner = _account(org, "sole-owner@futureagi.com", owner_field, Level.OWNER)
        admin = _account(org, "admin@futureagi.com", admin_field, Level.ADMIN)
        api_client.force_authenticate(user=admin)

        response = api_client.post(
            DEACTIVATE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot deactivate the last owner"
        assert _row(owner, org).is_active is True
        owner.refresh_from_db()
        assert owner.is_active is True

    def test_one_of_two_owners_can_be_deactivated(self, api_client, org):
        first = _account(org, "owner-1@futureagi.com", "Owner", Level.OWNER)
        second = _account(org, "owner-2@futureagi.com", "Owner", Level.OWNER)
        api_client.force_authenticate(user=first)

        response = api_client.post(
            DEACTIVATE_USER_URL, {"user_id": str(second.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _row(second, org).is_active is False
        assert _row(first, org).is_active is True


# ── user role update: the legacy field follows its own organization ────────


@pytest.mark.django_db
class TestUserRoleUpdateLegacyField:
    def _client(self, actor, workspace):
        from conftest import WorkspaceAwareAPIClient

        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=actor)
        client.set_workspace(workspace)
        return client

    def _post(self, client, target, new_role, workspace):
        return client.post(
            ROLE_UPDATE_URL,
            {
                "user_id": str(target.id),
                "new_role": new_role,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

    def test_account_of_another_organization_is_not_found(self, org):
        other = Organization.objects.create(name="Other Org", display_name="Other")
        other_owner = _account(other, "b-owner@futureagi.com", "Owner", Level.OWNER)
        other_ws = _workspace(other, other_owner)
        # Its own organization is ``org``; it is a Member of ``other`` too.
        account = _account(org, "two-orgs@futureagi.com", "Member", Level.MEMBER)
        OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=other,
            role="Member",
            level=Level.MEMBER,
            is_active=True,
        )
        client = self._client(other_owner, other_ws)

        response = self._post(client, account, OrganizationRoles.ADMIN, other_ws)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        account.refresh_from_db()
        assert account.organization_role == "Member"
        assert _row(account, other).level == Level.MEMBER

    def test_account_of_this_organization_gets_the_field(self, org):
        owner = _account(org, "owner@futureagi.com", "Owner", Level.OWNER)
        workspace = _workspace(org, owner)
        account = _account(org, "member@futureagi.com", "Member", Level.MEMBER)
        client = self._client(owner, workspace)

        response = self._post(client, account, OrganizationRoles.ADMIN, workspace)

        assert response.status_code == status.HTTP_200_OK, response.content
        account.refresh_from_db()
        assert account.organization_role == OrganizationRoles.ADMIN
        assert _row(account, org).level == Level.ADMIN

    def test_a_passkey_marker_written_during_the_change_is_kept(self, org):
        """The view loads the account, then saves its new role. A passkey
        marker written to the account's config in between, as a passkey
        registration writes it, is still there after the role is saved."""
        from types import SimpleNamespace
        from unittest.mock import patch

        from accounts.views import workspace_management
        from accounts.views.rbac_views import (
            PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY,
            record_passkey_added_without_second_factor,
        )

        owner = _account(org, "owner@futureagi.com", "Owner", Level.OWNER)
        workspace = _workspace(org, owner)
        account = _account(org, "member@futureagi.com", "Member", Level.MEMBER)
        client = self._client(owner, workspace)
        passkey_id = "synthetic-passkey-id"
        check = workspace_management.is_last_active_owner

        def write_then_check(*args, **kwargs):
            # Runs inside the role write: after the view loaded the account
            # and before it saves the new role.
            record_passkey_added_without_second_factor(
                User.objects.get(pk=account.pk), SimpleNamespace(id=passkey_id)
            )
            return check(*args, **kwargs)

        with patch.object(
            workspace_management, "is_last_active_owner", side_effect=write_then_check
        ) as wrapped:
            response = self._post(client, account, OrganizationRoles.ADMIN, workspace)

        assert wrapped.call_count == 1
        assert response.status_code == status.HTTP_200_OK, response.content
        account.refresh_from_db()
        assert account.organization_role == OrganizationRoles.ADMIN
        stored = account.config.get(PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY)
        assert stored == [passkey_id]


# ── The last-owner check locks the Owner rows it counts ─────────────────────


@pytest.mark.django_db
class TestLastOwnerCheckLocks:
    def test_the_owner_rows_are_read_for_update(self, org):
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext

        from accounts.services.member_role_service import _enforce_not_last_owner

        _account(org, "owner-one@test.com", "Owner", Level.OWNER)
        _account(org, "owner-two@test.com", "Owner", Level.OWNER)
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            _enforce_not_last_owner(org)
        membership_table = OrganizationMembership._meta.db_table
        locked = [
            q["sql"]
            for q in queries.captured_queries
            if membership_table in q["sql"] and "FOR UPDATE" in q["sql"]
        ]
        # A count() on a select_for_update queryset drops FOR UPDATE, so a
        # check that counts in the database would lock nothing.
        assert locked
        assert not any("COUNT(" in sql.upper() for sql in locked)


# ── Owners with no membership row (legacy accounts) ─────────────────────────


def _legacy_owner(org, email):
    """An active account that is an Owner of ``org`` through its legacy
    organization_role only: its own organization is ``org`` and it has no
    membership row there."""
    return User.objects.create_user(
        email=email,
        password="testpass123",
        name=email.split("@")[0],
        organization=org,
        organization_role="Owner",
    )


@pytest.mark.django_db
class TestOwnerWithNoMembershipRow:
    def test_the_check_counts_owners_with_no_row(self, org):
        from django.db import transaction

        from accounts.services.member_role_service import (
            MemberRoleUpdateError,
            _enforce_not_last_owner,
        )

        _legacy_owner(org, "legacy-owner@futureagi.com")
        with transaction.atomic(), pytest.raises(MemberRoleUpdateError):
            _enforce_not_last_owner(org)
        _account(org, "row-owner@futureagi.com", "Owner", Level.OWNER)
        with transaction.atomic():
            _enforce_not_last_owner(org)

    def test_the_sole_owner_with_no_row_cannot_be_deleted(self, api_client, org):
        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        admin = _account(org, "admin@futureagi.com", "Admin", Level.ADMIN)
        api_client.force_authenticate(user=admin)

        response = api_client.post(
            DELETE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot delete the last owner"
        assert User.objects.filter(id=owner.id, is_active=True).exists()

    def test_the_sole_owner_with_no_row_cannot_be_deactivated(self, api_client, org):
        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        admin = _account(org, "admin@futureagi.com", "Admin", Level.ADMIN)
        api_client.force_authenticate(user=admin)

        response = api_client.post(
            DEACTIVATE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot deactivate the last owner"
        owner.refresh_from_db()
        assert owner.is_active is True

    def test_the_sole_owner_with_no_row_cannot_demote_itself(self, api_client, org):
        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        _account(org, "admin@futureagi.com", "Admin", Level.ADMIN)
        api_client.force_authenticate(user=owner)

        response = api_client.post(
            UPDATE_USER_URL,
            {
                "user_id": str(owner.id),
                "organization_role": OrganizationRoles.MEMBER,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _message(response) == "Cannot demote the last owner."
        owner.refresh_from_db()
        assert owner.organization_role == "Owner"

    def test_an_owner_with_no_row_can_go_when_another_owner_stays(
        self, api_client, org
    ):
        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        other = _account(org, "row-owner@futureagi.com", "Owner", Level.OWNER)
        api_client.force_authenticate(user=other)

        response = api_client.post(
            DEACTIVATE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        owner.refresh_from_db()
        assert owner.is_active is False

    def test_a_deactivated_owner_with_no_row_is_not_counted(self, org):
        from django.db import transaction

        from accounts.services.member_role_service import lock_owner_accounts

        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        owner.is_active = False
        owner.save(update_fields=["is_active"])
        with transaction.atomic():
            assert lock_owner_accounts(org) == []

    def test_an_account_with_a_soft_deleted_row_is_not_a_legacy_owner(self, org):
        from django.db import transaction

        from accounts.services.member_role_service import lock_owner_accounts

        account = _legacy_owner(org, "removed@futureagi.com")
        OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=org,
            role="Owner",
            level=Level.OWNER,
            is_active=False,
            deleted=True,
        )
        with transaction.atomic():
            assert lock_owner_accounts(org) == []

    def test_deleting_a_deactivated_owner_with_no_row_is_not_refused_as_last(
        self, api_client, org
    ):
        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        owner.is_active = False
        owner.save(update_fields=["is_active"])
        other = _account(org, "row-owner@futureagi.com", "Owner", Level.OWNER)
        api_client.force_authenticate(user=other)

        response = api_client.post(
            DELETE_USER_URL, {"user_id": str(owner.id)}, format="json"
        )

        assert response.json().get("message") != "Cannot delete the last owner"

    def test_the_check_reads_the_saved_role_not_the_unsaved_one(self, org):
        from django.db import transaction

        from accounts.views.workspace_management import is_last_active_owner

        owner = _legacy_owner(org, "legacy-owner@futureagi.com")
        owner.organization_role = "Member"  # set on the instance, not saved
        with transaction.atomic():
            assert is_last_active_owner(owner, org) is True
