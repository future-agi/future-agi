# ruff: noqa: F811 -- shared waitlist fixtures
"""Waitlist kill switch: admin actions, ``manage.py waitlist``, deploy reconcile."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.models import LogEntry
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

from accounts.models.audit_log import AuditLog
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


class TestReconcileCommand:
    def test_env_on_marks_seen_and_releases_nobody(self, gated_org):
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 0" in out.getvalue()
        assert WaitlistSettings.objects.get(pk=1).env_seen_on is True
        assert WaitlistEntry.objects.get(pk=gated_org.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )

    def test_env_off_after_seen_on_releases_everyone_once(self, gated_org, settings):
        call_command("waitlist_reconcile", stdout=StringIO())
        settings.LAUNCH_WAITLIST_ENABLED = False
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 1" in out.getvalue()
        _assert_released(gated_org, source="env_off")
        assert WaitlistSettings.objects.get(pk=1).env_seen_on is False
        out = StringIO()
        call_command("waitlist_reconcile", stdout=out)
        assert "released: 0" in out.getvalue()

    def test_not_cloud_is_a_no_op(self, gated_org, settings):
        WaitlistSettings.objects.update_or_create(pk=1, defaults={"env_seen_on": True})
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

    def test_bootstrap_install_reconciles_after_migrate(self, monkeypatch):
        from tfc.management.commands import bootstrap_install

        ran: list[str] = []
        monkeypatch.setattr(
            bootstrap_install, "call", lambda name, log, **options: ran.append(name)
        )
        monkeypatch.setattr(bootstrap_install, "ready_environments", lambda log: None)
        bootstrap_install.migrate_and_seed(lambda _: None)
        assert ran.index("migrate") + 1 == ran.index("waitlist_reconcile")
