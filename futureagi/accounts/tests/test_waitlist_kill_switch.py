# ruff: noqa: F811 -- shared waitlist fixtures
"""Waitlist kill switch: admin actions, ``manage.py waitlist``, deploy reconcile."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistGrantReason,
    WaitlistNotification,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    gated_org,
    jwt_client,
    make_gated_org,
    reset_waitlist_settings_cache,
    waitlist_on,
)
from accounts.waitlist.gate import org_is_gated, signup_is_gated
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

pytestmark = pytest.mark.django_db

SETTINGS_URL = "/admin/accounts/waitlistsettings/"
ENTRYPOINT = Path(__file__).resolve().parents[2] / "entrypoint.sh"


@pytest.fixture(autouse=True)
def _no_side_effects():
    with (
        patch("tfc.temporal.drop_in.start_activity"),
        patch("accounts.key_cache.publish_key_revocation"),
        patch("accounts.utils._dispatch_demo_seeding"),
    ):
        yield


def _staff(**extra) -> User:
    return User.objects.create_user(
        email=f"staff-{uuid4().hex[:6]}@futureagi.com",
        password="x" * 12,
        is_staff=True,
        **extra,
    )


def _spot_ready(entry: WaitlistEntry) -> int:
    return WaitlistNotification.objects.filter(
        entry=entry, kind=WaitlistNotification.Kind.SPOT_READY
    ).count()


def _assert_released(gated, *, source: str) -> None:
    entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
    assert entry.status == WaitlistStatus.GRANTED
    assert entry.granted_reason == WaitlistGrantReason.WAITLIST_DISABLED
    assert _spot_ready(entry) == 1
    assert not Organization.objects.get(pk=gated.organization.pk).waitlist_gated
    assert OrgApiKey.no_workspace_objects.get(pk=gated.system_key.pk).enabled
    assert AuditLog.objects.get(target_id=entry.pk).metadata["source"] == source


def _turn(client: Client, action: str):
    WaitlistSettings.load()
    return client.post(
        SETTINGS_URL,
        {"action": action, ACTION_CHECKBOX_NAME: ["1"], "index": 0},
        follow=True,
    )


class TestAdminKillSwitch:
    def test_off_releases_everyone_once_and_on_gates_only_new(self, waitlist_on):
        orgs = [make_gated_org(), make_gated_org(status=WaitlistStatus.PRIORITY_REVIEW)]
        staff = User.objects.create_superuser(
            email=f"root-{uuid4().hex[:6]}@futureagi.com", password="x" * 12
        )
        client = Client()
        client.force_login(staff)

        response = _turn(client, "turn_waitlist_off")
        assert "Gave access to 2 waiting." in response.content.decode()
        reset_waitlist_settings_cache()
        assert WaitlistSettings.objects.get(pk=1).enabled is False
        for gated in orgs:
            _assert_released(gated, source="admin")
            assert not org_is_gated(gated.organization)
        log = LogEntry.objects.get(change_message__startswith="Turned the waitlist off")
        assert log.user == staff

        # Idempotent: nobody left to release, no second email.
        response = _turn(client, "turn_waitlist_off")
        assert "Gave access to 0 waiting." in response.content.decode()
        assert all(_spot_ready(gated.entry) == 1 for gated in orgs)

        # The released orgs keep working through the gate with a real bearer.
        api = jwt_client(orgs[0].user, orgs[0].organization)
        assert api.get("/accounts/keys/").status_code == 200

        _turn(client, "turn_waitlist_on")
        reset_waitlist_settings_cache()
        assert WaitlistSettings.objects.get(pk=1).enabled is True
        assert all(not org_is_gated(gated.organization) for gated in orgs)
        assert api.get("/accounts/keys/").status_code == 200
        # New signups are gated again.
        assert signup_is_gated("new@example.com", email_verified=True)


class TestWaitlistCommand:
    def test_actor_required_and_must_be_staff(self, gated_org):
        with pytest.raises(CommandError, match="--actor"):
            call_command("waitlist", "off")
        plain = User.objects.create_user(
            email=f"user-{uuid4().hex[:6]}@futureagi.com", password="x" * 12
        )
        with pytest.raises(CommandError, match="staff"):
            call_command("waitlist", "off", "--actor", plain.email)
        assert WaitlistEntry.objects.get(pk=gated_org.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )

    def test_off_and_on(self, waitlist_on):
        gated = make_gated_org()
        staff = _staff()
        out = StringIO()
        call_command("waitlist", "off", "--actor", staff.email.upper(), stdout=out)
        assert "released: 1" in out.getvalue()
        _assert_released(gated, source="command")
        assert WaitlistSettings.objects.get(pk=1).enabled is False
        assert LogEntry.objects.filter(user=staff).count() == 1

        out = StringIO()
        call_command("waitlist", "on", "--actor", staff.email, stdout=out)
        assert "released: 0" in out.getvalue()
        assert WaitlistSettings.objects.get(pk=1).enabled is True
        assert LogEntry.objects.filter(user=staff).count() == 2
        assert not org_is_gated(gated.organization)

    def test_release_works_with_env_off(self, waitlist_on, settings):
        orgs = [make_gated_org(), make_gated_org()]
        settings.LAUNCH_WAITLIST_ENABLED = False
        staff = _staff()
        out = StringIO()
        call_command("waitlist", "release", "--actor", staff.email, stdout=out)
        assert "released: 2" in out.getvalue()
        for gated in orgs:
            _assert_released(gated, source="command")
        out = StringIO()
        call_command("waitlist", "release", "--actor", staff.email, stdout=out)
        assert "released: 0" in out.getvalue()

    def test_status(self, gated_org):
        out = StringIO()
        call_command("waitlist", "status", stdout=out)
        text = out.getvalue()
        assert "env_enabled: True" in text
        assert "waitlisted: 1" in text


class TestWaitlistSingleEmail:
    def _manager(self, **extra) -> User:
        staff_user = _staff(**extra)
        manage_permission = Permission.objects.get(
            content_type__app_label="accounts",
            codename="manage_waitlist",
        )
        staff_user.user_permissions.add(manage_permission)
        return User.objects.get(pk=staff_user.pk)

    def _run_json(self, *args: str) -> dict[str, object]:
        output = StringIO()
        call_command("waitlist", *args, stdout=output)
        lines = output.getvalue().splitlines()
        assert len(lines) == 1
        return json.loads(lines[0])

    def _assert_still_gated(self, gated) -> None:
        entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED
        assert entry.granted_at is None
        assert entry.granted_by is None
        assert Organization.objects.get(pk=gated.organization.pk).waitlist_gated is True
        assert (
            OrgApiKey.no_workspace_objects.get(pk=gated.system_key.pk).enabled is False
        )
        assert _spot_ready(entry) == 0
        assert AuditLog.objects.filter(target_id=entry.pk).count() == 0

    def test_missing_or_blank_email_raises(self, waitlist_on):
        manager = self._manager()
        with pytest.raises(CommandError):
            call_command("waitlist", "lookup")
        with pytest.raises(CommandError):
            call_command("waitlist", "lookup", "--email", "   ")
        with pytest.raises(CommandError):
            call_command("waitlist", "grant", "--actor", manager.email)
        with pytest.raises(CommandError):
            call_command(
                "waitlist", "grant", "--actor", manager.email, "--email", "   "
            )

    def test_lookup_existing_gated_user(self, gated_org):
        payload = self._run_json("lookup", "--email", gated_org.user.email)
        assert payload == {
            "email": gated_org.user.email,
            "user_exists": True,
            "entry_status": WaitlistStatus.WAITLISTED,
            "granted_at": None,
            "org_gated": True,
        }

    def test_lookup_missing_email(self, waitlist_on):
        missing_email = f"missing-{uuid4().hex[:8]}@example.com"
        payload = self._run_json("lookup", "--email", missing_email)
        assert payload == {
            "email": missing_email,
            "user_exists": False,
            "entry_status": None,
            "granted_at": None,
            "org_gated": None,
        }

    def test_lookup_user_without_entry(self, waitlist_on):
        plain_user = User.objects.create_user(
            email=f"no-entry-lookup-{uuid4().hex[:8]}@example.com",
            password="x" * 12,
        )
        payload = self._run_json("lookup", "--email", plain_user.email)
        assert payload == {
            "email": plain_user.email,
            "user_exists": True,
            "entry_status": None,
            "granted_at": None,
            "org_gated": None,
        }

    def test_lookup_trimmed_and_case_insensitive_email(self, gated_org):
        raw_email = f"  {gated_org.user.email.upper()}  "
        payload = self._run_json("lookup", "--email", raw_email)
        local_part, domain_part = gated_org.user.email.split("@", 1)
        assert payload == {
            "email": f"{local_part.upper()}@{domain_part}",
            "user_exists": True,
            "entry_status": WaitlistStatus.WAITLISTED,
            "granted_at": None,
            "org_gated": True,
        }

    def test_unicode_domain_matches_punycode_stored_user(self, gated_org):
        local_part = gated_org.user.email.split("@", 1)[0]
        stored_email = f"{local_part}@xn--bcher-kva.example"
        User.objects.filter(pk=gated_org.user.pk).update(email=stored_email)
        typed_email = f"{local_part}@Bücher.example"

        lookup_payload = self._run_json("lookup", "--email", typed_email)
        assert lookup_payload["email"] == stored_email
        assert lookup_payload["user_exists"] is True
        assert lookup_payload["entry_status"] == WaitlistStatus.WAITLISTED

        grant_payload = self._run_json(
            "grant", "--actor", self._manager().email, "--email", typed_email
        )
        assert grant_payload == {
            "email": stored_email,
            "result": "granted",
            "dry_run": False,
        }
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED

    def test_duplicate_case_insensitive_emails_raise_without_writes(self, waitlist_on):
        gated = make_gated_org()
        local_part, domain_part = gated.user.email.split("@", 1)
        duplicate_email = f"{local_part.upper()}@{domain_part}"
        User.objects.create_user(email=duplicate_email, password="x" * 12)
        manager = self._manager()
        audit_count_before = AuditLog.objects.count()
        log_count_before = LogEntry.objects.count()

        with pytest.raises(CommandError):
            call_command("waitlist", "lookup", "--email", gated.user.email)
        with pytest.raises(CommandError):
            call_command(
                "waitlist",
                "grant",
                "--actor",
                manager.email,
                "--email",
                gated.user.email,
            )

        self._assert_still_gated(gated)
        assert AuditLog.objects.count() == audit_count_before
        assert LogEntry.objects.count() == log_count_before

    def test_grant_waitlisted_entry_and_followup_lookup(self, gated_org):
        manager = self._manager()
        log_count_before = LogEntry.objects.count()

        payload = self._run_json(
            "grant", "--actor", manager.email, "--email", gated_org.user.email
        )

        assert payload == {
            "email": gated_org.user.email,
            "result": "granted",
            "dry_run": False,
        }
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert entry.granted_by == manager
        assert entry.granted_reason == WaitlistGrantReason.ADMIN
        assert entry.granted_at is not None
        assert _spot_ready(entry) == 1
        assert (
            Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated
            is False
        )
        assert (
            OrgApiKey.no_workspace_objects.get(pk=gated_org.system_key.pk).enabled
            is True
        )
        audit = AuditLog.objects.get(target_id=entry.pk)
        assert audit.action == AuditAction.WAITLIST_GRANTED
        assert audit.actor == manager
        assert audit.metadata["source"] == "cli"
        assert audit.metadata["reason"] == WaitlistGrantReason.ADMIN
        assert LogEntry.objects.count() == log_count_before

        lookup_payload = self._run_json("lookup", "--email", gated_org.user.email)
        assert lookup_payload == {
            "email": gated_org.user.email,
            "user_exists": True,
            "entry_status": WaitlistStatus.GRANTED,
            "granted_at": entry.granted_at.isoformat(),
            "org_gated": False,
        }

    def test_grant_is_idempotent(self, gated_org):
        manager = self._manager()
        log_count_before = LogEntry.objects.count()

        first_payload = self._run_json(
            "grant", "--actor", manager.email, "--email", gated_org.user.email
        )
        second_payload = self._run_json(
            "grant", "--actor", manager.email, "--email", gated_org.user.email
        )

        assert first_payload == {
            "email": gated_org.user.email,
            "result": "granted",
            "dry_run": False,
        }
        assert second_payload == {
            "email": gated_org.user.email,
            "result": "already_granted",
            "dry_run": False,
        }
        assert _spot_ready(gated_org.entry) == 1
        assert AuditLog.objects.filter(target_id=gated_org.entry.pk).count() == 1
        assert LogEntry.objects.count() == log_count_before

    def test_grant_with_explicit_reason(self, gated_org):
        manager = self._manager()

        payload = self._run_json(
            "grant",
            "--actor",
            manager.email,
            "--email",
            gated_org.user.email,
            "--reason",
            WaitlistGrantReason.WAITLIST_DISABLED.value,
        )

        assert payload == {
            "email": gated_org.user.email,
            "result": "granted",
            "dry_run": False,
        }
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert entry.granted_reason == WaitlistGrantReason.WAITLIST_DISABLED
        audit = AuditLog.objects.get(target_id=entry.pk)
        assert audit.metadata["reason"] == WaitlistGrantReason.WAITLIST_DISABLED
        assert audit.metadata["source"] == "cli"

    def test_grant_unknown_email_returns_not_signed_up(self, waitlist_on):
        manager = self._manager()
        unknown_email = f"unknown-{uuid4().hex[:8]}@example.com"
        audit_count_before = AuditLog.objects.count()
        log_count_before = LogEntry.objects.count()

        payload = self._run_json(
            "grant", "--actor", manager.email, "--email", unknown_email
        )

        assert payload == {
            "email": unknown_email,
            "result": "not_signed_up",
            "dry_run": False,
        }
        assert AuditLog.objects.count() == audit_count_before
        assert LogEntry.objects.count() == log_count_before

    def test_grant_user_without_entry_returns_no_entry(self, waitlist_on):
        manager = self._manager()
        plain_user = User.objects.create_user(
            email=f"no-entry-{uuid4().hex[:8]}@example.com",
            password="x" * 12,
        )
        audit_count_before = AuditLog.objects.count()
        log_count_before = LogEntry.objects.count()

        payload = self._run_json(
            "grant", "--actor", manager.email, "--email", plain_user.email
        )

        assert payload == {
            "email": plain_user.email,
            "result": "no_entry",
            "dry_run": False,
        }
        assert AuditLog.objects.count() == audit_count_before
        assert LogEntry.objects.count() == log_count_before

    def test_grant_dry_run_on_waitlisted_entry(self, gated_org):
        manager = self._manager()
        log_count_before = LogEntry.objects.count()

        with patch("accounts.waitlist.services.grant_entry") as mock_grant_entry:
            payload = self._run_json(
                "grant",
                "--actor",
                manager.email,
                "--email",
                gated_org.user.email,
                "--dry-run",
            )

        assert payload == {
            "email": gated_org.user.email,
            "result": "granted",
            "dry_run": True,
        }
        mock_grant_entry.assert_not_called()
        self._assert_still_gated(gated_org)
        assert LogEntry.objects.count() == log_count_before

    def test_grant_dry_run_on_already_granted_entry(self, gated_org):
        manager = self._manager()
        first_payload = self._run_json(
            "grant", "--actor", manager.email, "--email", gated_org.user.email
        )
        assert first_payload["result"] == "granted"

        with patch("accounts.waitlist.services.grant_entry") as mock_grant_entry:
            dry_run_payload = self._run_json(
                "grant",
                "--actor",
                manager.email,
                "--email",
                gated_org.user.email,
                "--dry-run",
            )

        assert dry_run_payload == {
            "email": gated_org.user.email,
            "result": "already_granted",
            "dry_run": True,
        }
        mock_grant_entry.assert_not_called()
        assert _spot_ready(gated_org.entry) == 1
        assert AuditLog.objects.filter(target_id=gated_org.entry.pk).count() == 1

    def test_grant_actor_and_permission_guards(self, gated_org):
        staff_without_permission = _staff()
        inactive_manager = self._manager(is_active=False)
        non_staff_user = User.objects.create_user(
            email=f"plain-{uuid4().hex[:6]}@futureagi.com",
            password="x" * 12,
        )
        log_count_before = LogEntry.objects.count()

        with pytest.raises(CommandError):
            call_command("waitlist", "grant", "--email", gated_org.user.email)
        self._assert_still_gated(gated_org)

        with pytest.raises(CommandError):
            call_command(
                "waitlist",
                "grant",
                "--actor",
                non_staff_user.email,
                "--email",
                gated_org.user.email,
            )
        self._assert_still_gated(gated_org)

        with pytest.raises(CommandError):
            call_command(
                "waitlist",
                "grant",
                "--actor",
                staff_without_permission.email,
                "--email",
                gated_org.user.email,
            )
        self._assert_still_gated(gated_org)

        with pytest.raises(CommandError):
            call_command(
                "waitlist",
                "grant",
                "--actor",
                inactive_manager.email,
                "--email",
                gated_org.user.email,
            )
        self._assert_still_gated(gated_org)

        with pytest.raises(CommandError):
            call_command(
                "waitlist",
                "grant",
                "--actor",
                staff_without_permission.email,
                "--email",
                f"missing-{uuid4().hex[:6]}@example.com",
            )
        assert LogEntry.objects.count() == log_count_before

    def test_grant_isolates_other_waitlisted_orgs(self, waitlist_on):
        target_org = make_gated_org()
        other_org = make_gated_org()
        manager = self._manager()

        with patch(
            "accounts.waitlist.services.release_all_waiting"
        ) as mock_release_all:
            payload = self._run_json(
                "grant", "--actor", manager.email, "--email", target_org.user.email
            )

        assert payload == {
            "email": target_org.user.email,
            "result": "granted",
            "dry_run": False,
        }
        mock_release_all.assert_not_called()
        assert (
            WaitlistEntry.objects.get(pk=target_org.entry.pk).status
            == WaitlistStatus.GRANTED
        )
        self._assert_still_gated(other_org)


class TestReconcileCommand:
    def test_env_on_releases_nobody(self, gated_org):
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 0" in out.getvalue()
        assert WaitlistEntry.objects.get(pk=gated_org.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )

    def test_env_off_releases_everyone_once(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 1" in out.getvalue()
        _assert_released(gated_org, source="env_off")
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 0" in out.getvalue()

    def test_not_cloud_is_a_no_op(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = ""
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 0" in out.getvalue()
        assert WaitlistEntry.objects.get(pk=gated_org.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )


class TestDeployWiring:
    def test_commands_are_operator_commands(self):
        assert {"waitlist", "waitlist_reconcile"} <= OPERATOR_STARTUP_MUTATION_COMMANDS

    def test_entrypoint_reconciles_right_after_migrate(self):
        source = ENTRYPOINT.read_text()
        start = source.index("run_migrations() {")
        body = source[start : source.index("\n}\n", start)]
        assert body.index("python manage.py migrate --noinput") < body.index(
            "python manage.py waitlist_reconcile"
        )
        # Fatal for the one-shot bootstrap, a warning for a backend.
        assert 'if [ "$SERVICE_TYPE" = "bootstrap" ]; then' in body
        assert "exit 1" in body[body.index("waitlist_reconcile") :]
