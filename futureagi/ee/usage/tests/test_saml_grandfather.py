"""Tests for automatic SAML SSO grandfathering during deploy/billing sync."""

import uuid

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db.models.signals import post_migrate

from accounts.models.organization import Organization
from ee.usage.models.usage import PlanChoices, PlanEntitlement
from ee.usage.services.saml_grandfather import (
    SAML_SSO_FEATURE_KEY,
    grandfather_saml_sso_organizations,
)
from saml2_auth.models import SAMLMetadataModel


@pytest.mark.django_db
def test_grandfather_saml_sso_orgs_is_idempotent_and_preserves_overrides():
    active_org = Organization.objects.create(name="Active SAML Org")
    override_org = Organization.objects.create(name="Explicit Override SAML Org")
    deleted_org = Organization.objects.create(name="Deleted SAML Org")

    SAMLMetadataModel.no_workspace_objects.create(
        organization=active_org,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"rs-active-{uuid.uuid4().hex[:8]}",
        deleted=False,
    )
    SAMLMetadataModel.no_workspace_objects.create(
        organization=override_org,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"rs-override-{uuid.uuid4().hex[:8]}",
        deleted=False,
    )
    SAMLMetadataModel.no_workspace_objects.create(
        organization=deleted_org,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"rs-deleted-{uuid.uuid4().hex[:8]}",
        deleted=True,
    )

    # Pre-existing explicit override must never be modified
    explicit = PlanEntitlement.objects.create(
        feature=SAML_SSO_FEATURE_KEY,
        plan=PlanChoices.FREE,
        organization=override_org,
        value_bool=False,
    )

    # Dry run reports without writing
    dry = grandfather_saml_sso_organizations(dry_run=True)
    assert dry == {"grandfathered": 1, "skipped_existing": 1}
    assert not PlanEntitlement.objects.filter(
        feature=SAML_SSO_FEATURE_KEY, organization=active_org
    ).exists()

    # Real run creates override for active_org only
    first = grandfather_saml_sso_organizations()
    assert first == {"grandfathered": 1, "skipped_existing": 1}
    row = PlanEntitlement.objects.get(
        feature=SAML_SSO_FEATURE_KEY, organization=active_org, deleted=False
    )
    assert row.value_bool is True

    # Explicit override preserved, deleted SAML org skipped
    explicit.refresh_from_db()
    assert explicit.value_bool is False
    assert not PlanEntitlement.objects.filter(
        feature=SAML_SSO_FEATURE_KEY, organization=deleted_org
    ).exists()

    # Second run is a clean idempotent no-op
    second = grandfather_saml_sso_organizations()
    assert second == {"grandfathered": 0, "skipped_existing": 2}


@pytest.mark.django_db
def test_sync_billing_config_and_usage_post_migrate_wire_saml_grandfather():
    org_via_sync = Organization.objects.create(name="SAML Sync Deploy Org")
    SAMLMetadataModel.no_workspace_objects.create(
        organization=org_via_sync,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"rs-sync-{uuid.uuid4().hex[:8]}",
        deleted=False,
    )

    call_command("sync_billing_config")
    assert PlanEntitlement.objects.filter(
        feature=SAML_SSO_FEATURE_KEY,
        organization=org_via_sync,
        value_bool=True,
        deleted=False,
    ).exists()

    org_via_migrate = Organization.objects.create(name="SAML Post-Migrate Deploy Org")
    SAMLMetadataModel.no_workspace_objects.create(
        organization=org_via_migrate,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"rs-migrate-{uuid.uuid4().hex[:8]}",
        deleted=False,
    )

    usage_app = apps.get_app_config("usage")
    post_migrate.send(sender=usage_app, app_config=usage_app, using="default")
    assert PlanEntitlement.objects.filter(
        feature=SAML_SSO_FEATURE_KEY,
        organization=org_via_migrate,
        value_bool=True,
        deleted=False,
    ).exists()
