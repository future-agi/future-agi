# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist Django admin: entry list, grant/reject actions, settings form."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.sites import site
from django.contrib.auth.models import Permission
from django.test import Client, RequestFactory

from accounts.admin import (
    OrganizationAdmin,
    WaitlistEntryAdmin,
    WaitlistSettingsAdmin,
    WaitlistSettingsForm,
    normalize_allowed_domains,
)
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistNotification,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    gated_org,
    make_gated_org,
    reset_waitlist_settings_cache,
    waitlist_on,
)

pytestmark = pytest.mark.django_db

ENTRIES_URL = "/admin/accounts/waitlistentry/"
SETTINGS_URL = "/admin/accounts/waitlistsettings/"


@pytest.fixture(autouse=True)
def _no_side_effects():
    with (
        patch("tfc.temporal.drop_in.start_activity"),
        patch("accounts.key_cache.publish_key_revocation"),
        patch("accounts.utils._dispatch_demo_seeding"),
    ):
        yield


def _superuser() -> User:
    return User.objects.create_superuser(
        email=f"root-{uuid4().hex[:6]}@futureagi.com", password="x" * 12
    )


def _staff(*codenames: str) -> User:
    user = User.objects.create_user(
        email=f"staff-{uuid4().hex[:6]}@futureagi.com",
        password="x" * 12,
        is_staff=True,
    )
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="accounts", codename__in=codenames
        )
    )
    return User.objects.get(pk=user.pk)  # drop the permission cache


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _priority(entry: WaitlistEntry, *, fit: int = 0) -> WaitlistEntry:
    entry.status = WaitlistStatus.PRIORITY_REVIEW
    entry.post_url = f"https://x.com/ana/status/{entry.pk.int % 10**12}"
    entry.post_status_id = str(entry.pk.int % 10**12)
    entry.fit_score = fit
    entry.status_version = 1
    entry.save()
    return entry


def _run_action(client: Client, url: str, action: str, pks) -> object:
    return client.post(
        url,
        {"action": action, ACTION_CHECKBOX_NAME: [str(pk) for pk in pks], "index": 0},
        follow=True,
    )


class TestVisibility:
    def test_hidden_with_env_off(self, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = "US"
        client = _client(_superuser())
        assert client.get(ENTRIES_URL).status_code == 403
        assert client.get(SETTINGS_URL).status_code == 403
        assert "waitlistentry" not in client.get("/admin/").content.decode()

    def test_visible_with_env_on(self, waitlist_on):
        client = _client(_superuser())
        assert client.get(ENTRIES_URL).status_code == 200
        assert "waitlistentry" in client.get("/admin/").content.decode()

    def test_visible_with_env_on_and_runtime_switch_at_default(self, settings):
        settings.LAUNCH_WAITLIST_ENABLED = True
        settings.CLOUD_DEPLOYMENT = "US"
        reset_waitlist_settings_cache()
        client = _client(_superuser())
        assert client.get(ENTRIES_URL).status_code == 200
        assert client.get(SETTINGS_URL).status_code == 200
        assert client.get(f"{SETTINGS_URL}1/change/").status_code == 200
        assert WaitlistSettings.objects.get(pk=1).enabled is False

    def test_organization_gate_is_read_only(self):
        assert "waitlist_gated" in OrganizationAdmin.readonly_fields
        assert "waitlist_gated" in OrganizationAdmin.list_filter

    def test_actions_need_manage_permission(self, waitlist_on):
        model_admin = WaitlistEntryAdmin(WaitlistEntry, site)
        request = RequestFactory().get(ENTRIES_URL)
        request.user = _staff("view_waitlistentry")
        assert model_admin.get_actions(request) == {}
        request.user = _staff("view_waitlistentry", "manage_waitlist")
        assert set(model_admin.get_actions(request)) == {
            "grant_access",
            "reject_post_unavailable",
            "reject_post_off_topic",
            "reject_post_other",
        }
        settings_admin = WaitlistSettingsAdmin(WaitlistSettings, site)
        request.user = _staff("view_waitlistsettings")
        assert settings_admin.get_actions(request) == {}

    def test_viewer_without_manage_cannot_grant(self, gated_org):
        client = _client(_staff("view_waitlistentry"))
        _run_action(client, ENTRIES_URL, "grant_access", [gated_org.entry.pk])
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED
        assert Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated


class TestEntryList:
    def test_queue_order_and_escaped_building(self, waitlist_on):
        low = make_gated_org()
        high = make_gated_org()
        waiting = make_gated_org()
        _priority(low.entry, fit=10)
        _priority(high.entry, fit=90)
        waiting.entry.building = "<script>alert(1)</script>"
        waiting.entry.fit_score = 100
        waiting.entry.save()

        response = _client(_superuser()).get(ENTRIES_URL)
        assert response.status_code == 200
        body = response.content.decode()
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
        assert 'rel="noopener noreferrer"' in body
        ordered = [entry.pk for entry in response.context["cl"].result_list]
        assert ordered == [high.entry.pk, low.entry.pk, waiting.entry.pk]

    def test_entry_is_read_only(self, gated_org):
        model_admin = WaitlistEntryAdmin(WaitlistEntry, site)
        request = RequestFactory().get(ENTRIES_URL)
        request.user = _superuser()
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request, gated_org.entry)
        assert not model_admin.has_delete_permission(request, gated_org.entry)
        assert "status" in model_admin.readonly_fields
        assert "fit_score" in model_admin.readonly_fields


class TestEntryActions:
    def test_grant_action(self, gated_org):
        staff = _superuser()
        response = _run_action(
            _client(staff), ENTRIES_URL, "grant_access", [gated_org.entry.pk]
        )
        assert "Granted 1." in response.content.decode()
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert entry.granted_by == staff
        assert not Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated
        audit = AuditLog.objects.get(target_id=entry.pk)
        assert audit.action == AuditAction.WAITLIST_GRANTED
        assert audit.actor == staff
        # Second grant is skipped: no new audit row, no second email.
        response = _run_action(
            _client(staff), ENTRIES_URL, "grant_access", [gated_org.entry.pk]
        )
        assert "Skipped 1" in response.content.decode()
        assert AuditLog.objects.filter(target_id=entry.pk).count() == 1
        assert (
            WaitlistNotification.objects.filter(
                entry=entry, kind=WaitlistNotification.Kind.SPOT_READY
            ).count()
            == 1
        )

    @pytest.mark.parametrize(
        "action,reason",
        [
            ("reject_post_unavailable", "post_unavailable"),
            ("reject_post_off_topic", "off_topic"),
            ("reject_post_other", "other"),
        ],
    )
    def test_reject_actions(self, waitlist_on, action, reason):
        priority = make_gated_org()
        waiting = make_gated_org()
        _priority(priority.entry)
        staff = _superuser()
        response = _run_action(
            _client(staff), ENTRIES_URL, action, [priority.entry.pk, waiting.entry.pk]
        )
        body = response.content.decode()
        assert "Rejected 1." in body and "Skipped 1" in body
        entry = WaitlistEntry.objects.get(pk=priority.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED
        assert entry.rejection_reason == reason
        assert entry.rejected_by == staff
        assert Organization.objects.get(pk=entry.organization_id).waitlist_gated
        assert WaitlistNotification.objects.filter(
            entry=entry, kind=WaitlistNotification.Kind.POST_NOT_FOUND
        ).count() == (1 if reason == "post_unavailable" else 0)


class TestSettingsAdmin:
    def test_allowed_domains_normalised(self):
        assert normalize_allowed_domains(" @Acme.COM \n\nbücher.de\nacme.com\n") == [
            "acme.com",
            "xn--bcher-kva.de",
        ]

    @pytest.mark.parametrize(
        "raw", ["acme.com/x", "http://acme.com", "acme .com", "a@acme.com"]
    )
    def test_allowed_domains_rejects_non_domains(self, raw):
        form = WaitlistSettingsForm(
            data={"book_call_url": "", "allowed_domains": raw},
            instance=WaitlistSettings.load(),
        )
        assert not form.is_valid()
        assert "allowed_domains" in form.errors

    def test_book_call_url_https_only(self):
        form = WaitlistSettingsForm(
            data={"book_call_url": "http://cal.com/x", "allowed_domains": ""},
            instance=WaitlistSettings.load(),
        )
        assert not form.is_valid()
        assert "book_call_url" in form.errors

    def test_save_never_undoes_the_kill_switch(self, waitlist_on):
        staff = _superuser()
        stale = WaitlistSettings.objects.get_or_create(pk=1)[0]
        # The switch goes off while the form is open; the form save must not undo it.
        WaitlistSettings.objects.filter(pk=1).update(enabled=False)
        stale.book_call_url = "https://cal.com/a"
        request = RequestFactory().post(SETTINGS_URL)
        request.user = staff
        WaitlistSettingsAdmin(WaitlistSettings, site).save_model(
            request, stale, form=None, change=True
        )
        row = WaitlistSettings.objects.get(pk=1)
        assert row.enabled is False
        assert row.book_call_url == "https://cal.com/a"
        assert row.updated_by == staff

    def test_change_form_saves_normalised_fields(self, waitlist_on):
        staff = _superuser()
        client = _client(staff)
        WaitlistSettings.load()
        page = client.get(f"{SETTINGS_URL}1/change/")
        assert page.status_code == 200
        response = client.post(
            f"{SETTINGS_URL}1/change/",
            {
                "book_call_url": "https://cal.com/futureagi",
                "allowed_domains": "Acme.com",
            },
        )
        assert response.status_code == 302, response.content
        row = WaitlistSettings.objects.get(pk=1)
        assert row.enabled is True
        assert row.allowed_domains == ["acme.com"]
        assert row.book_call_url == "https://cal.com/futureagi"
        assert row.updated_by == staff

    def test_no_add_or_delete(self, waitlist_on):
        model_admin = WaitlistSettingsAdmin(WaitlistSettings, site)
        request = RequestFactory().get(SETTINGS_URL)
        request.user = _superuser()
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_delete_permission(request, WaitlistSettings.load())


def _change_url(entry: WaitlistEntry) -> str:
    return f"{ENTRIES_URL}{entry.pk}/change/"


def _run_url(entry: WaitlistEntry, action: str) -> str:
    return f"{ENTRIES_URL}{entry.pk}/run/{action}/"


class TestEntryChangePageActions:
    def _manager(self) -> User:
        return _staff("view_waitlistentry", "manage_waitlist")

    def test_grant_from_change_page_is_idempotent(self, gated_org):
        staff = self._manager()
        client = _client(staff)
        response = client.post(_run_url(gated_org.entry, "grant_access"))
        assert response.status_code == 302
        assert response["Location"] == _change_url(gated_org.entry)
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.GRANTED
        assert entry.granted_by == staff
        assert not Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated

        response = client.post(_run_url(entry, "grant_access"), follow=True)
        assert "Skipped 1" in response.content.decode()
        assert AuditLog.objects.filter(target_id=entry.pk).count() == 1
        assert (
            WaitlistNotification.objects.filter(
                entry=entry, kind=WaitlistNotification.Kind.SPOT_READY
            ).count()
            == 1
        )

    @pytest.mark.parametrize(
        "action,reason",
        [
            ("reject_post_unavailable", "post_unavailable"),
            ("reject_post_off_topic", "off_topic"),
            ("reject_post_other", "other"),
        ],
    )
    def test_reject_from_change_page(self, waitlist_on, action, reason):
        entry = _priority(make_gated_org().entry)
        staff = self._manager()
        response = _client(staff).post(_run_url(entry, action), follow=True)
        assert "Rejected 1." in response.content.decode()
        entry = WaitlistEntry.objects.get(pk=entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED
        assert entry.rejection_reason == reason
        assert entry.rejected_by == staff

    def test_get_is_refused(self, gated_org):
        response = _client(self._manager()).get(
            _run_url(gated_org.entry, "grant_access")
        )
        assert response.status_code == 405
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED

    def test_without_manage_permission_is_forbidden(self, gated_org):
        client = _client(_staff("view_waitlistentry"))
        response = client.post(_run_url(gated_org.entry, "grant_access"))
        assert response.status_code == 403
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED
        assert Organization.objects.get(pk=gated_org.organization.pk).waitlist_gated

    def test_unknown_action_is_forbidden(self, gated_org):
        response = _client(_superuser()).post(_run_url(gated_org.entry, "delete"))
        assert response.status_code == 403

    def test_env_off_is_forbidden(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        response = _client(_superuser()).post(_run_url(gated_org.entry, "grant_access"))
        assert response.status_code == 403
        entry = WaitlistEntry.objects.get(pk=gated_org.entry.pk)
        assert entry.status == WaitlistStatus.WAITLISTED

    def test_buttons_follow_permission_and_status(self, gated_org):
        entry = gated_org.entry
        grant = _run_url(entry, "grant_access")
        reject = _run_url(entry, "reject_post_other")

        body = _client(_staff("view_waitlistentry")).get(_change_url(entry))
        assert body.status_code == 200
        assert grant not in body.content.decode()

        manager = _client(self._manager())
        body = manager.get(_change_url(entry)).content.decode()
        assert grant in body and reject not in body
        assert "csrfmiddlewaretoken" in body

        _priority(entry)
        body = manager.get(_change_url(entry)).content.decode()
        assert grant in body and reject in body

        manager.post(grant)
        body = manager.get(_change_url(entry)).content.decode()
        assert grant not in body and reject not in body
