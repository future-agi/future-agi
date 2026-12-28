"""End-to-end PG16 tests for shipped Gap 1, Gap 5, and Gap 7 wiring."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, transaction
from django.test import RequestFactory, override_settings
from rest_framework.exceptions import AuthenticationFailed

from accounts.api_key_policy import (
    APIKeyRetired,
    authenticate_api_key,
    is_retired_key,
    reject_if_retired,
)
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.hard_erase import _GUARD_STATE
from accounts.services.hard_erase_admin import HardEraseAdminMixin
from accounts.services.offboarding import hard_erase_organization
from accounts.services.service_grants import issue_person_grant
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

COMMAND = "accounts.management.commands.hard_erase_organization"
REMOVE_STORED_CONTENT = "agentcc.services.gateway_admin.stored_content.remove"
RESUME_STORED_CONTENT = "agentcc.services.gateway_admin.stored_content.resume"


def _first_atomic(first) -> SimpleNamespace:
    """The command's ``transaction``, with ``first`` around the erase only."""
    blocks = [first(), transaction.atomic(), transaction.atomic()]
    return SimpleNamespace(atomic=Mock(side_effect=blocks))


def _refusal(code: str) -> httpx.Response:
    error = {"code": code, "message": f"why it is\n{code}"}
    return httpx.Response(503, json={"error": error})


TEST_SECRET = hashlib.sha256(b"commands-e2e-test-fixture-key").hexdigest()


def _make_org_with_owner_and_member(suffix: str):
    org = Organization.objects.create(name=f"cmd-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"cmd-ws-{suffix}", organization=org, is_default=True
    )
    owner = User.objects.create(
        email=f"cmd-owner-{suffix}@example.com",
        name=f"Owner {suffix}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=owner,
        workspace=ws,
        role="admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    member = User.objects.create(
        email=f"cmd-member-{suffix}@example.com",
        name=f"Member {suffix}",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=member,
        workspace=ws,
        role="member",
        level=Level.MEMBER,
        is_active=True,
    )
    return org, ws, owner, member


class TestWiringAndGuards:
    def test_accounts_ready_does_not_install_process_wide_erase_guard(self):
        app_config = apps.get_app_config("accounts")
        app_config.ready()
        assert _GUARD_STATE["installed"] is False

    def test_admin_classes_use_hard_erase_admin_mixin(self):
        org_admin = admin.site._registry[Organization]
        user_admin = admin.site._registry[User]
        assert isinstance(org_admin, HardEraseAdminMixin)
        assert isinstance(user_admin, HardEraseAdminMixin)

    def test_operator_commands_registered_in_startup_mutation_allowlist(self):
        expected = {
            "retire_organization_keys",
            "hard_erase_member",
            "hard_erase_organization",
            "offboard_organization_member",
            "restart_demo_seeding",
            "replace_unedited_demo_rows",
            "seed_demo_workspace",
        }
        assert expected.issubset(OPERATOR_STARTUP_MUTATION_COMMANDS)

    def test_falcon_compat_resolves_ws_close_session_ended_from_guard(self):
        from ee.falcon_ai._compat import WS_CLOSE_SESSION_ENDED as compat_code
        from ee.falcon_ai._compat import MemberSocketMixin as compat_mixin
        from sockets.member_sockets import MemberSocketMixin as real_mixin
        from tfc.middleware.ws_session_guard import WS_CLOSE_SESSION_ENDED as guard_code

        assert guard_code == 4401
        assert compat_code == guard_code
        assert compat_mixin is real_mixin


@pytest.mark.django_db
class TestShippedRetireAndHardEraseCommands:
    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_retire_organization_keys_command_blocks_api_auth_end_to_end(
        self, monkeypatch
    ):
        suffix = uuid.uuid4().hex[:8]
        org, ws, owner, _member = _make_org_with_owner_and_member(suffix)

        sys_key = OrgApiKey.objects.create(
            name=f"legacy-sys-{suffix}",
            organization=org,
            workspace=ws,
            user=owner,
            type="system",
            enabled=True,
        )
        personal_key = OrgApiKey.objects.create(
            name=f"personal-{suffix}",
            organization=org,
            workspace=ws,
            user=owner,
            type="user",
            enabled=True,
        )

        # Within the grace window, the system key is not yet retired.
        monkeypatch.setenv("ENFORCE_ORG_KEY_RETIREMENT", "false")
        assert is_retired_key(sys_key) is False
        reject_if_retired(sys_key)
        if True:
            # Dry run reports count without retiring or breaking auth.
            dry_out = io.StringIO()
            call_command(
                "retire_organization_keys",
                organization_id=str(org.pk),
                reason="operator_cutover",
                dry_run=True,
                stdout=dry_out,
            )
            dry_payload = json.loads(dry_out.getvalue())
            assert dry_payload["dry_run"] is True
            assert dry_payload["retired_count"] == 1
            sys_key.refresh_from_db()
            assert sys_key.enabled is True
            assert sys_key.retired_at is None

            # Real execution retires the org key via the shipped command.
            out = io.StringIO()
            call_command(
                "retire_organization_keys",
                organization_id=str(org.pk),
                reason="operator_cutover",
                stdout=out,
            )
            payload = json.loads(out.getvalue())
            assert payload["dry_run"] is False
            assert payload["retired_count"] == 1
            assert payload["organizations_affected"] == 1
            assert payload["reason"] == "operator_cutover"

            sys_key.refresh_from_db()
            assert sys_key.enabled is False
            assert sys_key.prior_enabled is True
            assert sys_key.retired_at is not None
            assert sys_key.retired_reason == "operator_cutover"

            # Retired org key immediately fails API authentication.
            with pytest.raises(APIKeyRetired):
                authenticate_api_key(sys_key.api_key, sys_key.secret_key)

            # Wrong secret raises generic AuthenticationFailed (no oracle).
            with pytest.raises(AuthenticationFailed) as exc:
                authenticate_api_key(sys_key.api_key, "wrong-secret")
            assert not isinstance(exc.value, APIKeyRetired)

            # Personal key remains unaffected and continues to authenticate.
            authed_user, authed_row, _ = authenticate_api_key(
                personal_key.api_key, personal_key.secret_key
            )
            assert authed_user.pk == owner.pk
            assert authed_row.pk == personal_key.pk

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_offboard_organization_member_command_revokes_access_and_supports_dry_run(
        self,
    ):
        suffix = uuid.uuid4().hex[:8]
        org, ws, owner, member = _make_org_with_owner_and_member(suffix)

        key = OrgApiKey.objects.create(
            name=f"member-key-{suffix}",
            organization=org,
            workspace=ws,
            user=member,
            type="user",
            enabled=True,
        )
        _, _, grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=member.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )
        invite = OrganizationInvite.objects.create(
            target_email=member.email,
            organization=org,
            invited_by=owner,
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
        )
        token = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS.value,
            scoped_organization=org,
            is_active=True,
        )

        # Dry run leaves everything intact.
        dry_out = io.StringIO()
        call_command(
            "offboard_organization_member",
            organization_id=str(org.pk),
            user_id=str(member.pk),
            actor_id=str(owner.pk),
            mark_removed=True,
            dry_run=True,
            stdout=dry_out,
        )
        assert json.loads(dry_out.getvalue())["dry_run"] is True
        key.refresh_from_db()
        assert key.enabled is True

        # Real run revokes membership, keys, grants, invites, and sessions.
        out = io.StringIO()
        call_command(
            "offboard_organization_member",
            organization_id=str(org.pk),
            user_id=str(member.pk),
            actor_id=str(owner.pk),
            mark_removed=True,
            stdout=out,
        )
        payload = json.loads(out.getvalue())
        assert payload["offboarded"] is True

        membership = OrganizationMembership.all_objects.get(
            user=member, organization=org
        )
        assert membership.is_active is False
        key.refresh_from_db()
        assert key.enabled is False
        grant.refresh_from_db()
        assert grant.revoked_at is not None
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        token.refresh_from_db()
        assert token.is_active is False

        # Last-owner refusal surfaces as CommandError.
        with pytest.raises(CommandError):
            call_command(
                "offboard_organization_member",
                organization_id=str(org.pk),
                user_id=str(owner.pk),
            )

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_hard_erase_member_and_organization_commands_and_guard_refusal(self):
        suffix = uuid.uuid4().hex[:8]
        org, ws, owner, member = _make_org_with_owner_and_member(suffix)

        # Admin deletion of a user goes through HardEraseAdminMixin's scoped preflight
        # and refuses with HTTP 403 without writing an admin LogEntry.
        staff_admin = User.objects.create(
            email=f"cmd-staff-{suffix}@example.com",
            name=f"Staff {suffix}",
            organization=org,
            is_staff=True,
            is_superuser=True,
            is_active=True,
        )
        rf = RequestFactory()
        req = rf.post(f"/admin/accounts/user/{member.pk}/delete/", {"post": "yes"})
        req.user = staff_admin
        log_count_before = LogEntry.objects.count()
        user_admin = admin.site._registry[User]
        admin_response = user_admin.delete_view(req, str(member.pk))
        assert admin_response.status_code == 403
        assert User.objects.filter(pk=member.pk).exists()
        assert LogEntry.objects.count() == log_count_before

        # Admin delete_selected batch action refuses with 403 and rolls back LogEntry.
        batch_req = rf.post(
            "/admin/accounts/user/",
            {
                "action": "delete_selected",
                "_selected_action": [str(member.pk)],
                "post": "yes",
            },
        )
        batch_req.user = staff_admin
        batch_response = user_admin.changelist_view(batch_req)
        assert batch_response.status_code == 403
        assert User.objects.filter(pk=member.pk).exists()
        assert LogEntry.objects.count() == log_count_before
        staff_admin.delete()

        # Last-owner hard erase is refused without --allow-last-owner.
        with pytest.raises(CommandError):
            call_command("hard_erase_member", user_id=str(owner.pk))

        # Dry run does not erase member.
        dry_out = io.StringIO()
        call_command(
            "hard_erase_member",
            email=member.email,
            dry_run=True,
            stdout=dry_out,
        )
        assert json.loads(dry_out.getvalue())["erased"] is False
        assert User.objects.filter(pk=member.pk).exists()

        # Real member hard erase deletes user and credentials.
        _, _, grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=member.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )
        out = io.StringIO()
        call_command("hard_erase_member", user_id=str(member.pk), stdout=out)
        assert json.loads(out.getvalue())["erased"] is True
        assert not User.objects.filter(pk=member.pk).exists()
        grant.refresh_from_db()
        assert grant.revoked_at is not None

        # Organization hard erase deletes organization and revokes grants.
        _, _, owner_grant = issue_person_grant(
            kind="console-run",
            org=org.pk,
            user=owner.pk,
            workspace=ws.pk,
            sub=f"chat:{uuid.uuid4()}",
            ttl=600,
            models=["gpt-4o"],
        )
        org_out = io.StringIO()
        org_err = io.StringIO()
        removed = {"files": 2, "responses": 1, "damaged_left": 3}
        with patch(REMOVE_STORED_CONTENT, return_value=removed) as remove:
            call_command(
                "hard_erase_organization",
                organization_id=str(org.pk),
                stdout=org_out,
                stderr=org_err,
            )
        remove.assert_called_once_with(str(org.pk))
        assert "3 damaged records" in org_err.getvalue()
        assert json.loads(org_out.getvalue())["erased"] is True
        assert json.loads(org_out.getvalue())["gateway"] == removed
        assert not Organization.objects.filter(pk=org.pk).exists()
        owner_grant.refresh_from_db()
        assert owner_grant.revoked_at is not None

    @pytest.mark.parametrize(
        ("answer", "reason", "removed_some"),
        [
            (httpx.ConnectError("refused"), "it cannot be reached", False),
            (httpx.Response(401), "does not accept the admin token", False),
            (httpx.Response(403), "set AGENTCC_ADMIN_TOKEN for both", False),
            (httpx.Response(404), "too old for this: update it", False),
            (httpx.Response(405), "too old for this: update it", False),
            (_refusal("state_folder_not_in_use"), "why it is state_folder_not", False),
            (_refusal("state_folder_left_behind"), "why it is state_folder_le", False),
            (_refusal("stored_content_left"), "content_left.*Put right", True),
            (httpx.ReadTimeout("slow"), "its answer did not come", True),
            (httpx.Response(204), "it answered 204", True),
            (httpx.Response(308), "it answered 308", True),
            (httpx.Response(200), "it answered 200", True),
            (httpx.Response(200, text="<html>"), "it answered 200", True),
            (httpx.Response(200, json={"status": "ok"}), "it answered 200", True),
            (
                httpx.Response(
                    200, json={"org_id": "another", "files": 0, "responses": 0}
                ),
                "it answered 200",
                True,
            ),
        ],
        ids=[
            "down",
            "other-token",
            "no-access",
            "older-gateway",
            "other-gateway",
            "folder-not-in-use",
            "folder-left-behind",
            "not-complete",
            "late",
            "204",
            "308",
            "empty",
            "html",
            "other-json",
            "other-organization",
        ],
    )
    def test_hard_erase_organization_needs_the_gateway(
        self, answer, reason, removed_some
    ):
        org, _ws, owner, _member = _make_org_with_owner_and_member(uuid.uuid4().hex[:8])
        out = io.StringIO()
        answers = [answer, httpx.Response(200, json={"org_id": str(org.pk)})]
        with patch("httpx.Client.request", side_effect=answers) as sent:
            with pytest.raises(CommandError, match=reason) as refusal:
                call_command(
                    "hard_erase_organization", organization_id=str(org.pk), stdout=out
                )
        assert out.getvalue() == ""
        assert Organization.objects.filter(pk=org.pk).exists()
        assert User.objects.filter(pk=owner.pk).exists()
        # What may be gone is said, and the gateway takes new files again.
        assert ("may already be gone" in str(refusal.value)) is removed_some
        assert ("with its files" in str(refusal.value)) is not removed_some
        calls = [
            (call.args[0], call.args[1].partition("/-/")[2])
            for call in sent.call_args_list
        ]
        path = f"orgs/{org.pk}/stored-content"
        assert calls == [
            ("DELETE", path),
            *([("POST", f"{path}/resume")] if removed_some else []),
        ]

        with patch("httpx.Client.request") as sent:
            call_command(
                "hard_erase_organization",
                organization_id=str(org.pk),
                skip_gateway=True,
                stdout=out,
            )
        sent.assert_not_called()
        assert json.loads(out.getvalue())["gateway"] == "skipped"
        assert not Organization.objects.filter(pk=org.pk).exists()

    def test_hard_erase_organization_asks_the_database_before_the_gateway(self):
        """A table without a model still points at the organization, and the
        database checks that only at the commit."""
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE table_without_a_model (organization_id uuid REFERENCES "
                f"{Organization._meta.db_table} (id) DEFERRABLE INITIALLY DEFERRED)"
            )
            org, _ws, _owner, _member = _make_org_with_owner_and_member(
                uuid.uuid4().hex[:8]
            )
            cursor.execute(
                "INSERT INTO table_without_a_model VALUES (%s)", [str(org.pk)]
            )
        with patch("httpx.Client.request") as sent:
            with pytest.raises(CommandError, match="table_without_a_model"):
                call_command("hard_erase_organization", organization_id=str(org.pk))
        sent.assert_not_called()
        assert Organization.objects.filter(pk=org.pk).exists()

    @pytest.mark.parametrize("cut_off", [False, True])
    @pytest.mark.parametrize("resumed", [False, True])
    def test_hard_erase_organization_resumes_the_gateway_after_a_failed_commit(
        self, resumed, cut_off
    ):
        org, _ws, _owner, _member = _make_org_with_owner_and_member(
            uuid.uuid4().hex[:8]
        )

        @contextmanager
        def atomic():
            with transaction.atomic():
                yield
                if cut_off:
                    raise KeyboardInterrupt
                raise OperationalError("the connection is lost")

        answer = None if resumed else httpx.ConnectError("refused")
        err = io.StringIO()
        with (
            patch(f"{COMMAND}.transaction", _first_atomic(atomic)),
            patch(REMOVE_STORED_CONTENT, return_value={"files": 1, "responses": 0}),
            patch(RESUME_STORED_CONTENT, side_effect=[answer]) as resume,
            pytest.raises(KeyboardInterrupt if cut_off else CommandError) as fault,
        ):
            call_command(
                "hard_erase_organization", organization_id=str(org.pk), stderr=err
            )
        said = err.getvalue() if cut_off else str(fault.value)
        assert "are gone. Run this again to finish" in said
        # The gateway may go on refusing: the operator learns how to end that.
        assert (f"POST /-/orgs/{org.pk}/stored-content/resume" in said) is not resumed
        resume.assert_called_once_with(str(org.pk))
        assert Organization.objects.filter(pk=org.pk).exists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("skip_gateway", [False, True])
    @pytest.mark.parametrize("fault", ["database", "connection", "cache"])
    def test_hard_erase_organization_tells_a_later_fault_from_a_failed_commit(
        self, fault, skip_gateway
    ):
        """What runs after the commit fails inside the same block."""
        org, _ws, _owner, _member = _make_org_with_owner_and_member(
            uuid.uuid4().hex[:8]
        )

        def fail():
            if fault == "cache":
                raise ConnectionError("a later step")
            if fault == "connection":
                connection.connection.close()
            raise OperationalError("a later step")

        def erase(organization):
            transaction.on_commit(fail)
            return hard_erase_organization(organization)

        with (
            patch(f"{COMMAND}.hard_erase_organization", side_effect=erase),
            patch(REMOVE_STORED_CONTENT, return_value={"files": 1, "responses": 0}),
            patch(RESUME_STORED_CONTENT) as resume,
            pytest.raises(CommandError, match="is erased.*Error: a later step"),
        ):
            call_command(
                "hard_erase_organization",
                organization_id=str(org.pk),
                skip_gateway=skip_gateway,
            )
        resume.assert_not_called()
        assert not Organization.objects.filter(pk=org.pk).exists()

    @pytest.mark.django_db(transaction=True)
    def test_hard_erase_organization_leaves_a_cut_off_after_the_commit_as_it_is(self):
        org, _ws, _owner, _member = _make_org_with_owner_and_member(
            uuid.uuid4().hex[:8]
        )

        def erase(organization):
            transaction.on_commit(Mock(side_effect=KeyboardInterrupt))
            return hard_erase_organization(organization)

        err = io.StringIO()
        with (
            patch(f"{COMMAND}.hard_erase_organization", side_effect=erase),
            patch(REMOVE_STORED_CONTENT, return_value={"files": 1, "responses": 0}),
            patch(RESUME_STORED_CONTENT) as resume,
            pytest.raises(KeyboardInterrupt),
        ):
            call_command(
                "hard_erase_organization", organization_id=str(org.pk), stderr=err
            )
        resume.assert_not_called()
        assert err.getvalue() == ""
        assert not Organization.objects.filter(pk=org.pk).exists()

    @pytest.mark.django_db(transaction=True)
    def test_hard_erase_organization_does_not_guess_while_the_commit_goes_on(self):
        """The connection is lost, and the database still works on the commit: the
        row is there to see, and locked."""
        org, _ws, _owner, _member = _make_org_with_owner_and_member(
            uuid.uuid4().hex[:8]
        )
        database = connection.copy()

        @contextmanager
        def atomic():
            with transaction.atomic():
                yield
                transaction.set_rollback(True)
            database.set_autocommit(False)
            with database.cursor() as cursor:
                cursor.execute(
                    f"SELECT 1 FROM {Organization._meta.db_table} WHERE id = %s "
                    "FOR UPDATE",
                    [str(org.pk)],
                )
            raise OperationalError("the connection is lost")

        try:
            with (
                patch(f"{COMMAND}.transaction", _first_atomic(atomic)),
                patch(f"{COMMAND}._LOCK_TIMEOUT", "100ms"),
                patch(REMOVE_STORED_CONTENT, return_value={"files": 1, "responses": 0}),
                patch(RESUME_STORED_CONTENT) as resume,
                pytest.raises(CommandError, match="not known whether .*/resume with"),
            ):
                call_command("hard_erase_organization", organization_id=str(org.pk))
        finally:
            database.close()
        resume.assert_not_called()

    def test_hard_erase_organization_does_not_guess_when_the_database_is_away(self):
        org, _ws, _owner, _member = _make_org_with_owner_and_member(
            uuid.uuid4().hex[:8]
        )
        away = OperationalError("the database is away")

        @contextmanager
        def atomic():
            with transaction.atomic():
                yield
            model._base_manager.select_for_update.side_effect = away
            raise away

        with (
            patch(f"{COMMAND}.transaction", _first_atomic(atomic)),
            patch(f"{COMMAND}.Organization") as model,
            patch(REMOVE_STORED_CONTENT, return_value={"files": 1, "responses": 0}),
            patch(RESUME_STORED_CONTENT) as resume,
            pytest.raises(CommandError, match="not known whether .*/resume with"),
        ):
            model._base_manager.filter.return_value.first.return_value = org
            call_command("hard_erase_organization", organization_id=str(org.pk))
        resume.assert_not_called()
