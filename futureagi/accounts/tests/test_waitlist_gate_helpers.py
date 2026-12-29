"""Launch waitlist core: switches, the gate helpers, models and the fit score."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.urls import Resolver404, resolve

from accounts.models.audit_log import AuditAction
from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistNeededBy,
    WaitlistSettings,
    WaitlistStage,
    WaitlistStatus,
)
from accounts.serializers.organization import OrganizationSerializer
from accounts.tests.waitlist_fixtures import (
    make_gated_org,
    reset_waitlist_settings_cache,
)
from accounts.waitlist import gate
from accounts.waitlist.fit import fit_score
from tfc.constants.email import normalize_email_domain
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

WAITLISTED_MESSAGE = (
    "You're on the early-access list. We'll email you when your spot is ready."
)


def _set_runtime_switch(enabled: bool) -> None:
    row, _ = WaitlistSettings.objects.get_or_create(pk=1)
    row.enabled = enabled
    row.save()
    reset_waitlist_settings_cache()


def _set_allowed_domains(domains: list[str]) -> None:
    row, _ = WaitlistSettings.objects.get_or_create(pk=1)
    row.allowed_domains = domains
    row.save()
    reset_waitlist_settings_cache()


def _request_for(path: str):
    request = RequestFactory().get(path)
    request.resolver_match = resolve(path)
    return request


class TestEnvSwitchParsing:
    @pytest.mark.parametrize(
        ("value", "on"),
        [
            ("1", True),
            ("true", True),
            (" TRUE ", True),
            ("yes", True),
            ("on", True),
            ("", False),
            ("0", False),
            ("false", False),
            ("no", False),
            ("off", False),
        ],
    )
    def test_reads_true_or_false(self, monkeypatch, value, on):
        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("LAUNCH_WAITLIST_ENABLED", value)
        assert tfc_settings._launch_waitlist_enabled() is on

    def test_unset_is_off(self, monkeypatch):
        from tfc.settings import settings as tfc_settings

        monkeypatch.delenv("LAUNCH_WAITLIST_ENABLED", raising=False)
        assert tfc_settings._launch_waitlist_enabled() is False

    @pytest.mark.parametrize("value", ["ture", "enabled", "2"])
    def test_unreadable_value_refuses_to_start(self, monkeypatch, value):
        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("LAUNCH_WAITLIST_ENABLED", value)
        with pytest.raises(ImproperlyConfigured):
            tfc_settings._launch_waitlist_enabled()


class TestSwitches:
    def test_env_needs_cloud(self, settings):
        settings.LAUNCH_WAITLIST_ENABLED = True
        settings.CLOUD_DEPLOYMENT = ""
        assert gate.waitlist_env_enabled() is False
        settings.CLOUD_DEPLOYMENT = " eu "
        assert gate.waitlist_env_enabled() is True

    def test_env_off_on_cloud(self, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        settings.CLOUD_DEPLOYMENT = "US"
        assert gate.waitlist_env_enabled() is False

    @pytest.mark.django_db
    def test_active_reads_runtime_switch(self, waitlist_on):
        assert gate.waitlist_active() is True
        _set_runtime_switch(False)
        assert gate.waitlist_active() is False

    @pytest.mark.django_db
    def test_active_is_off_with_env_off_without_db(
        self, settings, django_assert_num_queries
    ):
        settings.LAUNCH_WAITLIST_ENABLED = False
        with django_assert_num_queries(0):
            assert gate.waitlist_active() is False


@pytest.mark.django_db
class TestOrgIsGated:
    def test_none_is_not_gated(self, waitlist_on):
        assert gate.org_is_gated(None) is False

    def test_gated_org_by_instance_and_id(self, gated_org):
        org = gated_org.organization
        assert gate.org_is_gated(org) is True
        assert gate.org_is_gated(org.id) is True
        assert gate.org_is_gated(str(org.id)) is True

    def test_ungated_instance_needs_no_query(
        self, waitlist_on, django_assert_num_queries
    ):
        org = Organization.objects.create(name="Existing org")
        with django_assert_num_queries(0):
            assert gate.org_is_gated(org) is False

    def test_ungated_org_by_id(self, waitlist_on):
        org = Organization.objects.create(name="Existing org")
        assert gate.org_is_gated(org.id) is False

    def test_env_off_needs_no_query(
        self, gated_org, settings, django_assert_num_queries
    ):
        settings.LAUNCH_WAITLIST_ENABLED = False
        with django_assert_num_queries(0):
            assert gate.org_is_gated(gated_org.organization) is False
            assert gate.org_is_gated(gated_org.organization.id) is False

    def test_self_hosted_is_never_gated(self, gated_org, settings):
        settings.CLOUD_DEPLOYMENT = ""
        assert gate.org_is_gated(gated_org.organization) is False

    def test_runtime_switch_off_opens(self, gated_org):
        _set_runtime_switch(False)
        assert gate.org_is_gated(gated_org.organization) is False

    def test_stale_true_instance_is_reread(self, gated_org):
        org = gated_org.organization
        Organization.objects.filter(pk=org.pk).update(waitlist_gated=False)
        assert org.waitlist_gated is True
        assert gate.org_is_gated(org) is False

    def test_broken_ee_import_does_not_open_the_gate(self, gated_org):
        with patch("tfc.ee_gating.is_oss", return_value=True):
            assert gate.org_is_gated(gated_org.organization) is True

    @pytest.mark.parametrize("bad_id", ["not-a-uuid", "", 42, object()])
    def test_invalid_id_is_not_gated(self, gated_org, bad_id):
        assert gate.org_is_gated(bad_id) is False
        assert gate.org_is_gated(gated_org.organization.id) is True

    def test_unknown_id_is_not_gated(self, gated_org):
        import uuid

        assert gate.org_is_gated(uuid.uuid4()) is False
        assert gate.org_is_gated(str(uuid.uuid4())) is False
        assert gate.org_is_gated(gated_org.organization.id) is True


class TestOpenRoutes:
    def test_has_sixteen_routes(self):
        assert len(gate.WAITLIST_OPEN_ROUTES) == 16

    @pytest.mark.parametrize("route", sorted(gate.WAITLIST_OPEN_ROUTES))
    def test_each_route_resolves_to_itself(self, route):
        path = "/" + route.replace("<uidb64>", "MQ").replace("<token>", "abc-123")
        try:
            match = resolve(path)
        except Resolver404:
            if route.startswith("accounts/waitlist/"):
                pytest.skip("waitlist views are routed by the product API package")
            raise
        assert match.route == route
        assert gate.is_waitlist_open_request(_request_for(path)) is True

    def test_no_resolver_match_is_gated(self):
        request = RequestFactory().get("/accounts/user-info/")
        assert gate.is_waitlist_open_request(request) is False
        request.resolver_match = None
        assert gate.is_waitlist_open_request(request) is False

    def test_product_route_is_gated(self):
        assert gate.is_waitlist_open_request(_request_for("/accounts/keys/")) is False

    def test_no_prefix_matching(self):
        for route in ("accounts/user-info/x/", "accounts/", "accounts/token"):
            request = SimpleNamespace(resolver_match=SimpleNamespace(route=route))
            assert gate.is_waitlist_open_request(request) is False


@pytest.mark.django_db
class TestEnforce:
    def test_gated_org_refused_on_product_route(self, gated_org):
        with pytest.raises(gate.Waitlisted) as exc:
            gate.enforce_waitlist_gate(
                _request_for("/accounts/keys/"), gated_org.organization
            )
        assert exc.value.status_code == 403
        assert exc.value.get_codes() == "waitlisted"
        assert str(exc.value.detail) == WAITLISTED_MESSAGE

    def test_gated_org_allowed_on_open_route(self, gated_org):
        gate.enforce_waitlist_gate(
            _request_for("/accounts/user-info/"), gated_org.organization
        )

    def test_request_without_match_is_refused(self, gated_org):
        with pytest.raises(gate.Waitlisted):
            gate.enforce_waitlist_gate(
                RequestFactory().get("/accounts/user-info/"),
                gated_org.organization,
            )

    def test_ungated_org_and_none_pass(self, waitlist_on):
        org = Organization.objects.create(name="Existing org")
        gate.enforce_waitlist_gate(_request_for("/accounts/keys/"), org)
        gate.enforce_waitlist_gate(_request_for("/accounts/keys/"), None)


@pytest.mark.django_db
class TestSignupIsGated:
    def test_off_without_env(self, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        assert gate.signup_is_gated("a@acme.com", email_verified=True) is False

    def test_off_with_runtime_switch_off(self, waitlist_on):
        _set_runtime_switch(False)
        assert gate.signup_is_gated("a@acme.com", email_verified=False) is False

    def test_gated_by_default(self, waitlist_on):
        assert gate.signup_is_gated("a@acme.com", email_verified=True) is True

    def test_allow_listed_domain_exempt_only_when_verified(self, waitlist_on):
        _set_allowed_domains(["acme.com"])
        assert gate.signup_is_gated("A@ACME.com", email_verified=True) is False
        assert gate.signup_is_gated("a@acme.com", email_verified=False) is True

    @pytest.mark.parametrize("email", ["a@acme.com.evil.io", "a@sub.acme.com"])
    def test_exact_domain_match_only(self, waitlist_on, email):
        _set_allowed_domains(["acme.com"])
        assert gate.signup_is_gated(email, email_verified=True) is True

    def test_idna_domain(self, waitlist_on):
        _set_allowed_domains(["xn--bcher-kva.de"])
        assert gate.signup_is_gated("a@Bücher.de", email_verified=True) is False


class TestNormalizeEmailDomain:
    def test_lowercased_last_at(self):
        assert normalize_email_domain('"a@b"@Example.COM') == "example.com"

    def test_punycode(self):
        assert normalize_email_domain("a@Bücher.de") == "xn--bcher-kva.de"
        assert normalize_email_domain("a@xn--bcher-kva.de") == "xn--bcher-kva.de"


class TestFitScore:
    @pytest.mark.parametrize(
        ("work_email", "stage", "needed_by", "score"),
        [
            (False, "", "", 0),
            (True, "", "", 3),
            (False, WaitlistStage.PRODUCTION, "", 2),
            (False, WaitlistStage.PROTOTYPE, WaitlistNeededBy.THIS_WEEK, 1),
            (True, WaitlistStage.PRODUCTION, WaitlistNeededBy.THIS_WEEK, 6),
            (True, WaitlistStage.EXPLORING, WaitlistNeededBy.THIS_MONTH, 3),
        ],
    )
    def test_weights(self, work_email, stage, needed_by, score):
        entry = WaitlistEntry(work_email=work_email, stage=stage, needed_by=needed_by)
        assert fit_score(entry) == score


class TestErrorCodes:
    @pytest.mark.parametrize(
        ("code", "wire", "message"),
        [
            (ApiErrorCode.WAITLISTED, "waitlisted", WAITLISTED_MESSAGE),
            (
                ApiErrorCode.WAITLIST_RELEASE_PENDING,
                "waitlist_release_pending",
                "Your access is being set up. Try again in a minute.",
            ),
            (
                ApiErrorCode.WAITLIST_POST_NOT_ALLOWED,
                "waitlist_post_not_allowed",
                "You can't share a post right now.",
            ),
        ],
    )
    def test_code_and_message(self, code, wire, message):
        assert code == wire
        assert get_error_message(wire.upper()) == message

    def test_audit_actions(self):
        choices = dict(AuditAction.CHOICES)
        assert AuditAction.WAITLIST_GRANTED == "waitlist.granted"
        assert AuditAction.WAITLIST_REJECTED == "waitlist.rejected"
        assert AuditAction.WAITLIST_GRANTED in choices
        assert AuditAction.WAITLIST_REJECTED in choices


@pytest.mark.django_db
class TestModels:
    def test_existing_orgs_are_not_gated(self):
        org = Organization.objects.create(name="Plain org")
        org.refresh_from_db()
        assert org.waitlist_gated is False

    def test_org_serializer_never_emits_the_flag(self, gated_org):
        data = OrganizationSerializer(gated_org.organization).data
        assert "waitlist_gated" not in data
        assert data["id"] == str(gated_org.organization.id)

    def test_fixture_matches_a_gated_signup(self, gated_org):
        assert gated_org.organization.waitlist_gated is True
        assert gated_org.entry.status == WaitlistStatus.WAITLISTED
        assert gated_org.system_key.enabled is False
        assert (
            OrgApiKey.no_workspace_objects.filter(
                organization=gated_org.organization, type="system"
            ).count()
            == 1
        )

    def test_post_status_id_unique_when_set(self, waitlist_on):
        first = make_gated_org()
        second = make_gated_org()
        third = make_gated_org()
        first.entry.post_status_id = "123"
        first.entry.save()
        # Empty ids never collide.
        assert second.entry.post_status_id is None
        assert third.entry.post_status_id is None
        second.entry.post_status_id = "123"
        with pytest.raises(IntegrityError), transaction.atomic():
            second.entry.save()

    def test_settings_single_row(self):
        WaitlistSettings.objects.get_or_create(pk=1)
        with pytest.raises(IntegrityError), transaction.atomic():
            WaitlistSettings.objects.create(id=2)

    def test_settings_defaults(self):
        reset_waitlist_settings_cache()
        row = WaitlistSettings.load()
        assert row.pk == 1
        assert row.enabled is False
        assert row.allowed_domains == []
        assert row.book_call_url == ""

    def test_load_caches_and_save_drops_cache(self, django_assert_num_queries):
        reset_waitlist_settings_cache()
        WaitlistSettings.load()
        with django_assert_num_queries(0):
            assert WaitlistSettings.load().enabled is False
        row = WaitlistSettings.objects.get(pk=1)
        row.enabled = True
        row.save()
        assert WaitlistSettings.load().enabled is True

    def test_load_falls_back_to_db_on_cache_error(self):
        reset_waitlist_settings_cache()
        with (
            patch("accounts.models.waitlist.cache.get", side_effect=ConnectionError),
            patch("accounts.models.waitlist.cache.set", side_effect=ConnectionError),
        ):
            assert WaitlistSettings.load().pk == 1

    def test_load_propagates_db_errors(self):
        from django.db import DatabaseError

        reset_waitlist_settings_cache()
        with (
            patch.object(
                WaitlistSettings.objects,
                "get_or_create",
                side_effect=DatabaseError("down"),
            ),
            pytest.raises(DatabaseError),
        ):
            WaitlistSettings.load()
