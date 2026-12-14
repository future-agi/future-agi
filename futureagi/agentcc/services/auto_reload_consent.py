"""Bind auto-reload consent to the settings saved under the ledger account lock."""

from django.db import transaction
from django.db.models import F

from accounts.models import Organization, User
from agentcc.auto_reload_terms import (
    AUTO_RELOAD_CONSENT_VERSION,
    AutoReloadConsentError,
    require_current_consent_version,
)
from agentcc.models.auto_reload_consent import AgentccAutoReloadConsent
from tfc.constants.levels import Level
from tfc.routers import primary_required


def require_consent_actor(actor):
    if (
        not isinstance(actor, User)
        or not actor.is_authenticated
        or not actor.is_active
        or not actor.pk
        or actor._state.adding
    ):
        raise AutoReloadConsentError(
            "auto_reload_consent_actor_required",
            "An authenticated user must acknowledge the auto-reload terms.",
        )


def require_consent_admin(actor, organization_id):
    """Only an active admin or owner of the organization may accept the terms."""
    organization = Organization.objects.filter(pk=organization_id).first()
    level = actor.get_membership_level(organization) if organization else None
    if level is None or level < Level.ADMIN:
        raise AutoReloadConsentError(
            "auto_reload_consent_admin_required",
            "An organization admin must acknowledge the auto-reload terms.",
        )


def _payment_method_id(account):
    value = getattr(account, "autoreload_payment_method_id", None)
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 255
    ):
        return None
    return value


def record_auto_reload_consent(account, *, version, actor, accepted_at):
    """Append a receipt in the settings transaction so both writes commit together."""
    require_current_consent_version(version)
    require_consent_actor(actor)
    require_consent_admin(actor, account.organization_id)
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Auto-reload consent requires the settings transaction.")
    if (
        not account.autoreload_enabled
        or account.autoreload_consent_version != version
        or accepted_at is None
        or account.autoreload_consent_at != accepted_at
    ):
        raise AutoReloadConsentError(
            "auto_reload_consent_mismatch",
            "Auto-reload consent must match the saved settings.",
        )
    payment_method_id = _payment_method_id(account)
    if payment_method_id is None:
        raise AutoReloadConsentError(
            "auto_reload_payment_method_required",
            "Save a payment method before acknowledging auto-reload terms.",
        )
    return AgentccAutoReloadConsent.objects.create(
        organization_id=account.organization_id,
        actor=actor,
        actor_identifier=actor.pk,
        consent_version=version,
        accepted_at=accepted_at,
        threshold_micros=account.autoreload_threshold_micros,
        amount_micros=account.autoreload_amount_micros,
        payment_method_id=payment_method_id,
    )


@primary_required
def get_current_auto_reload_consent(account):
    """Read the receipt on the primary, not from a potentially delayed replica."""
    if (
        account is None
        or not account.autoreload_enabled
        or account.autoreload_consent_version != AUTO_RELOAD_CONSENT_VERSION
        or account.autoreload_consent_at is None
    ):
        return None
    payment_method_id = _payment_method_id(account)
    if payment_method_id is None:
        return None
    return AgentccAutoReloadConsent.objects.filter(
        organization_id=account.organization_id,
        consent_version=AUTO_RELOAD_CONSENT_VERSION,
        accepted_at=account.autoreload_consent_at,
        threshold_micros=account.autoreload_threshold_micros,
        amount_micros=account.autoreload_amount_micros,
        actor_id=F("actor_identifier"),
        payment_method_id=payment_method_id,
    ).first()


def has_current_auto_reload_consent(account):
    """Claims must pass the locked account and let database errors abort the claim."""
    return get_current_auto_reload_consent(account) is not None
