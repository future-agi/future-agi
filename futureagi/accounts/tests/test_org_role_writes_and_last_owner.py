"""
User.organization_role writes and the last-owner checks.

User.organization_role is one value per account and describes the account's
own organization (User.organization). The last-owner checks on the
update-user, delete-user and deactivate-user routes count active Owner
membership rows, so a legacy field that disagrees with the rows neither
blocks nor allows the change.
"""

import threading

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


# ── The last-owner check locks the Owner rows it counts ─────────────────────


THREAD_TIMEOUT_S = 30


def _locked_by_another_session(model, pk):
    """Whether another session holds a row lock on ``model``'s row ``pk``:
    a ``FOR UPDATE SKIP LOCKED`` read of it, run on a connection of its own
    in a thread, finds nothing. ``None`` when the read did not finish."""
    from django.db import connection, transaction

    outcome = {}

    def probe():
        try:
            with transaction.atomic():
                outcome["found"] = list(
                    model._base_manager.select_for_update(skip_locked=True)
                    .filter(pk=pk)
                    .values_list("pk", flat=True)
                )
        finally:
            connection.close()

    thread = threading.Thread(target=probe)
    try:
        thread.start()
    finally:
        thread.join(THREAD_TIMEOUT_S)
    if "found" not in outcome:
        return None
    return outcome["found"] == []


@pytest.mark.django_db(transaction=True)
class TestLastOwnerCheckLocks:
    def test_the_owner_rows_are_read_for_no_key_update(self, org):
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext

        from accounts.services.member_role_service import _enforce_not_last_owner

        owner_one = _account(org, "owner-one@test.com", "Owner", Level.OWNER)
        owner_two = _account(org, "owner-two@test.com", "Owner", Level.OWNER)
        admin = _account(org, "admin@test.com", "Admin", Level.ADMIN)
        owner_pks = {_row(owner_one, org).pk, _row(owner_two, org).pk}
        admin_pk = _row(admin, org).pk
        # The test runs outside a test transaction, so the rows above are
        # committed and another session sees them. While the check's
        # transaction is open, that session probes each row for a lock.
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            _enforce_not_last_owner(org)
            owners_locked = {
                pk: _locked_by_another_session(OrganizationMembership, pk)
                for pk in owner_pks
            }
            admin_locked = _locked_by_another_session(OrganizationMembership, admin_pk)

        # The statement that locks the Owner membership rows selects from the
        # membership table itself (not a lock on another table that reads it
        # in a subquery) and takes them FOR NO KEY UPDATE, so a seat insert's
        # commit-time foreign key check on an Owner row does not wait on the
        # count. Matching on the table name anywhere in the statement was
        # vacuous: the account lock taken first (``lock_owner_accounts``)
        # also contains the membership table, in the ``~Exists`` subquery of
        # ``legacy_owner_accounts_q``, and is FOR NO KEY UPDATE too, so it
        # matched with no lock on the membership rows at all. A plain FOR
        # UPDATE here fails this check, and so does a COUNT, which drops the
        # lock.
        prefix = f'SELECT "{OrganizationMembership._meta.db_table}".'
        locked = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith(prefix) and "FOR NO KEY UPDATE" in q["sql"]
        ]
        assert len(locked) == 1, [q["sql"] for q in queries.captured_queries]
        assert "COUNT(" not in locked[0].upper(), locked[0]
        # Both Owner rows are held until the check's transaction ends; the
        # Admin row, which the check does not count, is not.
        assert owners_locked == dict.fromkeys(owner_pks, True), owners_locked
        assert admin_locked is False
        assert all(
            _locked_by_another_session(OrganizationMembership, pk) is False
            for pk in owner_pks
        )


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
