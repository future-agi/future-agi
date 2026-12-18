"""Unit tests for ported agentcc Django admin classes and actions."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from accounts.models import Organization
from agentcc.admin import (
    PLATFORM_OAUTH_CALLBACK_BASE,
    AgentccAPIKeyAdmin,
    AgentccMCPCredentialAdmin,
    AgentccMCPOAuthClientAdmin,
    ManagedToolPriceRateAdmin,
    _PlatformOAuthCredentialAdminForm,
)
from agentcc.models import (
    AgentccAPIKey,
    AgentccMCPCredential,
    AgentccMCPOAuthClient,
    ManagedToolPriceRate,
)
from agentcc.services.credential_manager import ENCRYPTED_PREFIX


def _admin_request():
    rf = RequestFactory()
    req = rf.post("/admin/")
    req_any = cast(Any, req)
    req_any.session = {}
    req_any._messages = FallbackStorage(req)
    return req


def test_admin_classes_are_registered():
    assert isinstance(admin.site._registry[AgentccAPIKey], AgentccAPIKeyAdmin)
    assert isinstance(
        admin.site._registry[AgentccMCPOAuthClient], AgentccMCPOAuthClientAdmin
    )
    assert isinstance(
        admin.site._registry[AgentccMCPCredential], AgentccMCPCredentialAdmin
    )
    assert isinstance(
        admin.site._registry[ManagedToolPriceRate], ManagedToolPriceRateAdmin
    )


def test_api_key_admin_hardening():
    model_admin = AgentccAPIKeyAdmin(AgentccAPIKey, AdminSite())
    assert model_admin.has_add_permission(_admin_request()) is False
    for field in ("user", "organization", "workspace", "created_at", "updated_at"):
        assert field in model_admin.readonly_fields


def test_mcp_oauth_client_admin_displays():
    model_admin = AgentccMCPOAuthClientAdmin(AgentccMCPOAuthClient, AdminSite())
    configured = SimpleNamespace(
        client_id="https://app.example.com/github",
        redirect_uris=["https://cb.example.com/github"],
    )
    assert model_admin.exact_redirect_uri(configured) == "https://cb.example.com/github"
    assert model_admin.registration_status(configured) == "Configured"

    unconfigured = SimpleNamespace(client_id="client/slack", redirect_uris=[])
    assert (
        model_admin.exact_redirect_uri(unconfigured)
        == f"{PLATFORM_OAUTH_CALLBACK_BASE}/slack"
    )
    assert model_admin.registration_status(unconfigured) == "Needs Registration"


@pytest.mark.django_db
def test_mcp_credential_admin_form_encrypts_and_masks():
    org = Organization.objects.create(name="Admin Cred Org")
    model_admin = AgentccMCPCredentialAdmin(AgentccMCPCredential, AdminSite())

    cred = AgentccMCPCredential(
        organization=org,
        server_id="github",
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        scope=AgentccMCPCredential.Scope.SHARED,
        status=AgentccMCPCredential.Status.ACTIVE,
        oauth_client_id="client-123",
        encrypted_secret="",
    )
    assert (
        model_admin.exact_redirect_uri(cred) == f"{PLATFORM_OAUTH_CALLBACK_BASE}/github"
    )
    assert model_admin.registration_status(cred) == "Needs Registration"
    assert model_admin.masked_secret(cred) == "Not configured"

    form = _PlatformOAuthCredentialAdminForm(instance=cred)
    form.cleaned_data = {"plaintext_secret": "super-secret-oauth-client-value"}
    with MagicMock() as _:
        # Invoke ModelForm.save with a patched super().save so we test encryption cleanly
        base_form: Any = _PlatformOAuthCredentialAdminForm.__mro__[1]
        orig_super = base_form.save

        def _fake_super_save(self, commit=True):
            return cred

        base_form.save = _fake_super_save
        try:
            saved = form.save(commit=False)
        finally:
            base_form.save = orig_super

    assert saved.encrypted_secret.startswith(ENCRYPTED_PREFIX)
    assert "super-secret-oauth-client-value" not in saved.encrypted_secret
    assert model_admin.registration_status(saved) == "Configured"
    assert model_admin.masked_secret(saved) == "•••••••• (encrypted)"


@pytest.mark.django_db
def test_managed_tool_price_rate_admin_actions_and_override():
    rate = ManagedToolPriceRate.objects.create(
        app_id="tavily",
        tool_name="search",
        unit="call",
        upstream_usd_per_unit=Decimal("0.005000"),
        markup_bps=2000,
        is_active=True,
        is_custom_override=False,
    )
    model_admin = ManagedToolPriceRateAdmin(ManagedToolPriceRate, AdminSite())
    assert model_admin.billed_usd_per_unit_display(rate) == "$0.006000"

    req = _admin_request()
    qs = ManagedToolPriceRate.objects.filter(pk=rate.pk)

    model_admin.action_mark_verified(req, qs)
    rate.refresh_from_db()
    assert rate.last_verified_at is not None

    model_admin.action_set_markup_1000_bps(req, qs)
    rate.refresh_from_db()
    assert rate.markup_bps == 1000
    assert rate.is_custom_override is True

    model_admin.action_set_markup_0_bps(req, qs)
    rate.refresh_from_db()
    assert rate.markup_bps == 0

    model_admin.action_set_markup_2000_bps(req, qs)
    rate.refresh_from_db()
    assert rate.markup_bps == 2000

    model_admin.action_set_markup_2500_bps(req, qs)
    rate.refresh_from_db()
    assert rate.markup_bps == 2500

    rate.is_custom_override = False
    rate.save(update_fields=["is_custom_override"])
    fake_form = SimpleNamespace(changed_data=["upstream_usd_per_unit"])
    model_admin.save_model(req, rate, fake_form, change=True)
    rate.refresh_from_db()
    assert rate.is_custom_override is True


def test_managed_tool_price_rate_admin_default_markup_label():
    zero_desc = getattr(
        ManagedToolPriceRateAdmin.action_set_markup_0_bps, "short_description", ""
    )
    assert "0 bps" in zero_desc
    assert "default" in zero_desc.lower()
    for action in (
        ManagedToolPriceRateAdmin.action_set_markup_1000_bps,
        ManagedToolPriceRateAdmin.action_set_markup_2000_bps,
        ManagedToolPriceRateAdmin.action_set_markup_2500_bps,
    ):
        desc = getattr(action, "short_description", "")
        assert "default" not in desc.lower()
