# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist outbox, Slack alert, emails and the grant/release services."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.template.loader import render_to_string
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistGrantReason,
    WaitlistNotification,
    WaitlistRejectionReason,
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
from accounts.waitlist import notifications, services
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.slack import SlackWebhookError, escape_slack_text, post_slack_webhook

pytestmark = pytest.mark.django_db

Kind = WaitlistNotification.Kind
WEBHOOK = "https://hooks.slack.com/services/T000/B000/secret-token"
HOSTILE = "<!channel> <b>x</b> & <https://evil|click>"


def _priority(gated, *, building: str = "A voice agent") -> WaitlistEntry:
    entry = gated.entry
    entry.building = building
    entry.stage = "production"
    entry.needed_by = "this_week"
    entry.profiled_at = timezone.now()
    entry.post_url = "https://x.com/ana/status/42"
    entry.post_status_id = "42"
    entry.status = WaitlistStatus.PRIORITY_REVIEW
    entry.status_version = 1
    entry.save()
    gated.user.role = "ML Engineer"
    gated.user.save(update_fields=["role"])
    return entry


def _row(entry: WaitlistEntry, kind: str) -> WaitlistNotification:
    return WaitlistNotification.objects.create(
        entry=entry, kind=kind, version=entry.status_version
    )


def _staff() -> User:
    return User.objects.create_user(
        email=f"staff-{uuid4().hex[:6]}@futureagi.com", password="x" * 12
    )


# ---------------------------------------------------------------------------
# Slack helpers
# ---------------------------------------------------------------------------


class TestSlackHelpers:
    def test_escape(self):
        assert escape_slack_text(HOSTILE) == (
            "&lt;!channel&gt; &lt;b&gt;x&lt;/b&gt; &amp; &lt;https://evil|click&gt;"
        )

    def test_post_ok(self):
        client = MagicMock()
        client.send.return_value = MagicMock(status_code=200)
        with patch("tfc.utils.slack.WebhookClient", return_value=client) as cls:
            post_slack_webhook(WEBHOOK, "hi")
        cls.assert_called_once_with(WEBHOOK, timeout=10)
        client.send.assert_called_once_with(text="hi")

    def test_post_non_2xx_raises_with_status(self):
        client = MagicMock()
        client.send.return_value = MagicMock(status_code=404)
        with patch("tfc.utils.slack.WebhookClient", return_value=client):
            with pytest.raises(SlackWebhookError) as exc:
                post_slack_webhook(WEBHOOK, "hi")
        assert exc.value.status_code == 404
        assert WEBHOOK not in str(exc.value)

    def test_post_client_error_raises_without_status(self):
        client = MagicMock()
        client.send.side_effect = OSError(f"connect failed {WEBHOOK}")
        with patch("tfc.utils.slack.WebhookClient", return_value=client):
            with pytest.raises(SlackWebhookError) as exc:
                post_slack_webhook(WEBHOOK, "hi")
        assert exc.value.status_code is None
        assert WEBHOOK not in str(exc.value)

    def test_eval_alerts_share_the_helper(self):
        from tracer.services.eval_tasks import failure_alert

        assert failure_alert._esc is escape_slack_text


# ---------------------------------------------------------------------------
# Slack alert through the outbox
# ---------------------------------------------------------------------------


class TestSlackAlert:
    def test_user_text_is_escaped(self, gated_org, settings):
        settings.WAITLIST_SLACK_WEBHOOK_URL = WEBHOOK
        entry = _priority(gated_org, building=HOSTILE)
        row = _row(entry, Kind.SLACK_PRIORITY)
        with patch("accounts.waitlist.notifications.post_slack_webhook") as post:
            assert notifications.send(row.pk) is True
        url, text = post.call_args.args
        assert url == WEBHOOK
        assert "<!channel>" not in text and "<https://evil" not in text
        assert escape_slack_text(HOSTILE) in text
        assert gated_org.user.email in text
        assert "In production" in text and "needs it this week" in text
        assert "Post: https://x.com/ana/status/42" in text
        assert f"/admin/accounts/waitlistentry/{entry.id}/change/" in text
        row.refresh_from_db()
        assert row.sent_at is not None

    @pytest.mark.parametrize("mode", ["non_2xx", "exception"])
    def test_failure_logs_no_url_and_stays_unsent(self, gated_org, settings, mode):
        settings.WAITLIST_SLACK_WEBHOOK_URL = WEBHOOK
        row = _row(_priority(gated_org), Kind.SLACK_PRIORITY)
        client = MagicMock()
        if mode == "non_2xx":
            client.send.return_value = MagicMock(status_code=500)
        else:
            client.send.side_effect = RuntimeError(f"boom {WEBHOOK}")
        with patch("tfc.utils.slack.WebhookClient", return_value=client):
            with capture_logs() as logs, pytest.raises(SlackWebhookError) as exc:
                notifications.send(row.pk)
        assert exc.value.__cause__ is None
        assert WEBHOOK not in repr(logs) and "boom" not in repr(logs)
        (failed,) = [
            log for log in logs if log["event"] == "waitlist_slack_alert_failed"
        ]
        assert failed["status_code"] == (500 if mode == "non_2xx" else None)
        row.refresh_from_db()
        assert row.sent_at is None and row.claimed_at is None and row.attempts == 1

    def test_empty_webhook_sends_nothing(self, gated_org, settings):
        settings.WAITLIST_SLACK_WEBHOOK_URL = ""
        row = _row(_priority(gated_org), Kind.SLACK_PRIORITY)
        with patch("accounts.waitlist.notifications.post_slack_webhook") as post:
            assert notifications.send(row.pk) is True
        post.assert_not_called()
        row.refresh_from_db()
        assert row.sent_at is not None

    def test_post_succeeds_when_slack_fails(self, gated_org, settings):
        settings.WAITLIST_SLACK_WEBHOOK_URL = WEBHOOK
        entry = gated_org.entry
        entry.profiled_at = timezone.now()
        entry.save(update_fields=["profiled_at"])
        client = jwt_client(gated_org.user, gated_org.organization)
        with patch("tfc.temporal.drop_in.start_activity") as start:
            response = client.post(
                "/accounts/waitlist/post/",
                {"url": "https://x.com/a/status/5"},
                format="json",
            )
        assert response.status_code == 200
        start.assert_not_called()  # dispatch waits for commit
        row = WaitlistNotification.objects.get(entry=entry, kind=Kind.SLACK_PRIORITY)
        failing = MagicMock()
        failing.send.return_value = MagicMock(status_code=500)
        with patch("tfc.utils.slack.WebhookClient", return_value=failing):
            with pytest.raises(SlackWebhookError):
                notifications.send(row.pk)
        row.refresh_from_db()
        assert row.sent_at is None


# ---------------------------------------------------------------------------
# Emails and the outbox mechanics
# ---------------------------------------------------------------------------


class TestEmails:
    def test_spot_ready_links_to_org_setup(self, gated_org, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.com"
        gated_org.user.name = "Ana Lima"
        gated_org.user.save(update_fields=["name"])
        context = notifications._email_context(Kind.SPOT_READY, gated_org.entry)
        html = render_to_string(
            "waitlist_spot_ready.html",
            {"base_url": "https://app.example.com", **context},
        )
        assert "https://app.example.com/auth/jwt/setup-org?step=2" in html
        assert "Hi Ana" in html
        assert gated_org.user.email in html

    @pytest.mark.parametrize(
        "kind,subject,template",
        [
            (
                Kind.ON_LIST,
                "You're on the Future AGI early-access list",
                "waitlist_email.html",
            ),
            (Kind.POST_RECEIVED, "We got your post", "waitlist_post_received.html"),
            (
                Kind.SPOT_READY,
                "Your Future AGI access is ready",
                "waitlist_spot_ready.html",
            ),
            (
                Kind.POST_NOT_FOUND,
                "We couldn't find your post",
                "waitlist_post_not_found.html",
            ),
        ],
    )
    def test_send_email(self, gated_org, kind, subject, template):
        gated_org.user.name = "Ana Lima"
        gated_org.user.save(update_fields=["name"])
        entry = gated_org.entry
        entry.building = "<script>secret build</script>"
        entry.rejection_reason = WaitlistRejectionReason.OFF_TOPIC
        entry.post_url = "https://x.com/ana/status/42"
        entry.save()
        row = _row(entry, kind)
        with patch("accounts.waitlist.notifications.email_helper") as mail:
            assert notifications.send(row.pk) is True
        args = mail.call_args.args
        assert args[0] == subject and args[1] == template
        assert args[3] == [gated_org.user.email]
        html = render_to_string(template, args[2])
        assert "secret build" not in html
        # Demand-based copy: the template's own text never says waitlist/queue/position.
        source = Path(__file__).resolve().parents[1] / "templates" / template
        text = source.read_text().lower()
        for word in ("waitlist", "queue", "position"):
            assert word not in text

    def test_sent_once(self, gated_org):
        row = _row(gated_org.entry, Kind.ON_LIST)
        with patch("accounts.waitlist.notifications.email_helper") as mail:
            assert notifications.send(row.pk) is True
            assert notifications.send(row.pk) is False
        assert mail.call_count == 1

    def test_stale_message_is_skipped(self, gated_org):
        entry = gated_org.entry
        row = _row(entry, Kind.POST_NOT_FOUND)
        entry.status_version += 1
        entry.save(update_fields=["status_version"])
        with patch("accounts.waitlist.notifications.email_helper") as mail:
            assert notifications.send(row.pk) is True
        mail.assert_not_called()

    def test_attempt_cap(self, gated_org):
        row = _row(gated_org.entry, Kind.ON_LIST)
        WaitlistNotification.objects.filter(pk=row.pk).update(
            attempts=notifications.MAX_ATTEMPTS
        )
        with patch("accounts.waitlist.notifications.email_helper") as mail:
            assert notifications.send(row.pk) is False
        mail.assert_not_called()

    def test_enqueue_is_once_per_version_and_dispatches_on_commit(
        self, gated_org, django_capture_on_commit_callbacks
    ):
        with patch("tfc.temporal.drop_in.start_activity") as start:
            with django_capture_on_commit_callbacks(execute=True):
                notifications.enqueue(gated_org.entry, Kind.ON_LIST)
                notifications.enqueue(gated_org.entry, Kind.ON_LIST)
        assert WaitlistNotification.objects.filter(entry=gated_org.entry).count() == 1
        assert start.call_count == 1
        assert start.call_args.args[0] == "send_waitlist_notification_activity"

    def test_redispatch_pending(self, gated_org):
        old = _row(gated_org.entry, Kind.ON_LIST)
        WaitlistNotification.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        _row(gated_org.entry, Kind.POST_RECEIVED)  # too new
        with patch.object(notifications, "dispatch_notification") as dispatch:
            assert notifications.redispatch_pending() == 1
        dispatch.assert_called_once_with(old.pk)


# ---------------------------------------------------------------------------
# Grant, reject, release, sweep, reconcile
# ---------------------------------------------------------------------------


class TestServices:
    def test_regrant_repairs_a_regated_org(self, gated_org):
        with (
            patch("accounts.utils._dispatch_demo_seeding"),
            patch("tfc.temporal.drop_in.start_activity"),
        ):
            assert services.grant_entry(gated_org.entry, actor=None)
            Organization.objects.filter(pk=gated_org.organization.pk).update(
                waitlist_gated=True
            )
            assert services.grant_entry(gated_org.entry, actor=None) is False
        org = Organization.objects.get(pk=gated_org.organization.pk)
        assert org.waitlist_gated is False

    def test_grant_opens_the_org(self, gated_org, django_capture_on_commit_callbacks):
        staff = _staff()
        with (
            patch("accounts.key_cache.publish_key_revocation") as publish,
            patch("accounts.utils._dispatch_demo_seeding") as seed,
            patch("tfc.temporal.drop_in.start_activity"),
        ):
            with django_capture_on_commit_callbacks(execute=True):
                assert services.grant_entry(gated_org.entry, actor=staff)
        org = Organization.objects.get(pk=gated_org.organization.pk)
        assert org.waitlist_gated is False
        key = OrgApiKey.no_workspace_objects.get(pk=gated_org.system_key.pk)
        assert key.enabled is True
        publish.assert_called_once_with(key.api_key, key.secret_key)
        seed.assert_called_once()
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert entry.granted_by == staff
        audit = AuditLog.objects.get(target_id=entry.id)
        assert audit.action == AuditAction.WAITLIST_GRANTED
        assert audit.changes == {"status": {"old": "waitlisted", "new": "granted"}}
        assert audit.metadata == {"reason": "admin", "source": "admin"}
        assert (
            WaitlistNotification.objects.filter(
                entry=entry, kind=Kind.SPOT_READY
            ).count()
            == 1
        )
        client = jwt_client(gated_org.user, gated_org.organization)
        assert client.get("/accounts/keys/").status_code == 200
        # Idempotent: no second audit row or email.
        assert services.grant_entry(entry, actor=staff) is False
        assert AuditLog.objects.filter(target_id=entry.id).count() == 1

    def test_reject_only_from_priority_review(self, gated_org):
        staff = _staff()
        assert not services.reject_entry(
            gated_org.entry, actor=staff, reason=WaitlistRejectionReason.OTHER
        )
        entry = _priority(gated_org)
        assert services.reject_entry(
            entry, actor=staff, reason=WaitlistRejectionReason.POST_UNAVAILABLE
        )
        entry.refresh_from_db()
        assert entry.status == WaitlistStatus.WAITLISTED
        assert entry.rejection_reason == "post_unavailable"
        assert entry.rejected_by == staff
        assert AuditLog.objects.get(target_id=entry.id).action == (
            AuditAction.WAITLIST_REJECTED
        )
        assert (
            WaitlistNotification.objects.filter(
                entry=entry, kind=Kind.POST_NOT_FOUND
            ).count()
            == 1
        )
        assert Organization.objects.get(pk=entry.organization_id).waitlist_gated

    @pytest.mark.parametrize(
        "reason", [WaitlistRejectionReason.OFF_TOPIC, WaitlistRejectionReason.OTHER]
    )
    def test_reject_off_topic_or_other_sends_no_email(self, gated_org, reason):
        staff = _staff()
        entry = _priority(gated_org)
        assert services.reject_entry(entry, actor=staff, reason=reason)
        entry.refresh_from_db()
        assert entry.status == WaitlistStatus.WAITLISTED
        assert entry.rejection_reason == reason
        assert AuditLog.objects.get(target_id=entry.id).action == (
            AuditAction.WAITLIST_REJECTED
        )
        assert not WaitlistNotification.objects.filter(
            entry=entry, kind=Kind.POST_NOT_FOUND
        ).exists()

    def test_switch_off_releases_everyone_once(self, waitlist_on):
        orgs = [make_gated_org(), make_gated_org()]
        staff = _staff()
        assert services.set_waitlist_enabled(False, staff) == 2
        assert services.set_waitlist_enabled(False, staff) == 0
        for gated in orgs:
            entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
            assert entry.status == WaitlistStatus.GRANTED
            assert entry.granted_reason == WaitlistGrantReason.WAITLIST_DISABLED
            assert (
                WaitlistNotification.objects.filter(
                    entry=entry, kind=Kind.SPOT_READY
                ).count()
                == 1
            )
        assert WaitlistSettings.objects.get(pk=1).enabled is False

    def test_runtime_off_release_evicts_enabled_keys(
        self, waitlist_on, django_capture_on_commit_callbacks
    ):
        gated = make_gated_org()
        with (
            patch("accounts.key_cache.publish_key_revocation") as publish,
            patch("accounts.utils._dispatch_demo_seeding"),
            patch("tfc.temporal.drop_in.start_activity"),
        ):
            with django_capture_on_commit_callbacks(execute=True):
                assert services.set_waitlist_enabled(False, None) == 1
        key = OrgApiKey.no_workspace_objects.get(pk=gated.system_key.pk)
        assert key.enabled is True
        publish.assert_called_once_with(key.api_key, key.secret_key)

    def test_sweep_releases_after_runtime_switch(self, gated_org):
        WaitlistSettings.objects.update_or_create(pk=1, defaults={"enabled": False})
        with patch.object(notifications, "redispatch_pending"):
            assert services.waitlist_sweep() == 1
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        audit = AuditLog.objects.get(target_id=entry.id)
        assert audit.metadata["source"] == "sweep" and audit.actor is None

    def test_sweep_reports_live_credentials_without_granting(self, gated_org):
        OrgApiKey.no_workspace_objects.create(
            organization=gated_org.organization, type="user", user=gated_org.user
        )
        with patch.object(notifications, "redispatch_pending"), capture_logs() as logs:
            assert services.waitlist_sweep() == 0
        (report,) = [
            log
            for log in logs
            if log["event"] == "waitlist_waiting_org_has_live_credentials"
        ]
        assert report["log_level"] == "error"
        assert report["entries"] == [
            {"entry_id": str(gated_org.entry.pk), "evidence": ["user_key"]}
        ]
        assert WaitlistEntry.objects.get(pk=gated_org.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )

    def test_sweep_releases_after_env_switch_off(
        self, waitlist_on, settings, django_capture_on_commit_callbacks
    ):
        orgs = [
            make_gated_org(),
            make_gated_org(status=WaitlistStatus.PRIORITY_REVIEW),
        ]
        settings.LAUNCH_WAITLIST_ENABLED = False
        with (
            patch("accounts.key_cache.publish_key_revocation") as publish,
            patch("accounts.utils._dispatch_demo_seeding"),
            patch("tfc.temporal.drop_in.start_activity"),
            patch.object(notifications, "redispatch_pending") as retry,
        ):
            with django_capture_on_commit_callbacks(execute=True):
                assert services.waitlist_sweep() == 2
            assert services.waitlist_sweep() == 0
        # The collector caches negative lookups: each enabled key is evicted.
        keys = OrgApiKey.no_workspace_objects.filter(
            pk__in=[g.system_key.pk for g in orgs]
        )
        assert sorted(c.args for c in publish.call_args_list) == sorted(
            (k.api_key, k.secret_key) for k in keys
        )
        assert retry.call_count == 2
        for gated in orgs:
            entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
            assert entry.status == WaitlistStatus.GRANTED
            assert entry.granted_reason == WaitlistGrantReason.WAITLIST_DISABLED
            assert not Organization.objects.get(pk=gated.organization.pk).waitlist_gated
            key = OrgApiKey.no_workspace_objects.get(pk=gated.system_key.pk)
            assert key.enabled is True
            spot_ready = WaitlistNotification.objects.filter(
                entry=entry, kind=Kind.SPOT_READY
            )
            assert spot_ready.count() == 1
            audit = AuditLog.objects.get(target_id=entry.id)
            assert audit.action == AuditAction.WAITLIST_GRANTED
            assert audit.metadata["source"] == "env_off" and audit.actor is None

    def test_sweep_env_off_releases_in_batches(self, waitlist_on, settings):
        for _ in range(3):
            make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        with (
            patch.object(services, "SWEEP_RELEASE_BATCH", 2),
            patch.object(notifications, "redispatch_pending"),
        ):
            assert services.waitlist_sweep() == 2
            assert services.waitlist_sweep() == 1
            assert services.waitlist_sweep() == 0
        assert not WaitlistEntry.objects.filter(
            status__in=services.WAITING_STATUSES
        ).exists()

    def test_sweep_env_off_with_nobody_waiting_is_one_query(
        self, settings, django_assert_num_queries
    ):
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = "US"
        with (
            patch.object(notifications, "redispatch_pending") as retry,
            django_assert_num_queries(1),
        ):
            assert services.waitlist_sweep() == 0
        # The outbox retry still runs: env-off releases queue spot-ready emails.
        assert retry.call_count == 1

    def test_batched_release_skips_rows_another_tick_holds(self, waitlist_on):
        gated = make_gated_org()
        manager = WaitlistEntry.objects
        with patch.object(
            manager, "select_for_update", wraps=manager.select_for_update
        ) as lock:
            assert services.release_all_waiting(actor=None, limit=5) == 1
        lock.assert_any_call(skip_locked=True)
        assert WaitlistEntry.objects.get(pk=gated.entry.pk).status == (
            WaitlistStatus.GRANTED
        )

    def test_sweep_never_releases_outside_cloud(self, waitlist_on, settings):
        gated = make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = ""
        with patch.object(notifications, "redispatch_pending"):
            assert services.waitlist_sweep() == 0
        assert WaitlistEntry.objects.get(pk=gated.entry.pk).status == (
            WaitlistStatus.WAITLISTED
        )

    def test_sweep_schedule_is_registered_regardless_of_env(self):
        from tfc.temporal.schedules import ALL_SCHEDULES

        (schedule,) = [s for s in ALL_SCHEDULES if s.schedule_id == "waitlist-sweep"]
        assert schedule.activity_name == "waitlist_sweep_activity"
        assert schedule.queue == "default"

    def test_reconcile_env_on_releases_only_orgs_with_user_credentials(
        self, waitlist_on
    ):
        quiet = make_gated_org()
        with_key = make_gated_org()
        with_member = make_gated_org()
        backend_only = make_gated_org()
        OrgApiKey.no_workspace_objects.create(
            organization=with_key.organization, type="mcp", user=with_key.user
        )
        OrgApiKey.no_workspace_objects.create(
            organization=backend_only.organization, type="ingest"
        )
        OrganizationMembership.no_workspace_objects.create(
            user=quiet.user,
            organization=with_member.organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        assert services.reconcile_env_switch() == 2
        status = {
            g.entry.pk: WaitlistEntry.objects.get(pk=g.entry.pk).status
            for g in (quiet, with_key, with_member, backend_only)
        }
        assert status[with_key.entry.pk] == WaitlistStatus.GRANTED
        assert status[with_member.entry.pk] == WaitlistStatus.GRANTED
        assert status[quiet.entry.pk] == WaitlistStatus.WAITLISTED
        assert status[backend_only.entry.pk] == WaitlistStatus.WAITLISTED
        assert services.reconcile_env_switch() == 0

    def test_reconcile_env_off_releases_everyone_once(self, waitlist_on, settings):
        gated = make_gated_org()
        assert services.reconcile_env_switch() == 0
        settings.LAUNCH_WAITLIST_ENABLED = False
        assert services.reconcile_env_switch() == 1
        entry = WaitlistEntry.objects.get(pk=gated.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert AuditLog.objects.get(target_id=entry.id).metadata["source"] == "env_off"
        assert services.reconcile_env_switch() == 0

    def test_reconcile_skips_outside_cloud(self, waitlist_on, settings):
        make_gated_org()
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = ""
        assert services.reconcile_env_switch() == 0
        assert WaitlistEntry.objects.filter(status=WaitlistStatus.WAITLISTED).exists()
