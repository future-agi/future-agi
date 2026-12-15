"""Helpers for management commands that need the private ``ee.cloud`` package.

Open and self-hosted builds do not ship ``ee-billing-v2`` (mounted at
``futureagi/ee/cloud`` in cloud builds), so Stripe commands must stop with a
clear message instead of a bare ``ModuleNotFoundError``.
"""

from __future__ import annotations

from django.core.management.base import CommandError


def cloud_only_error(command_name: str) -> CommandError:
    return CommandError(
        f"{command_name} is a cloud-only billing command and requires "
        "the ee.cloud package from Future AGI Cloud (ee-billing-v2 mounted at "
        "futureagi/ee/cloud), which is not installed in this build."
    )


def _is_missing_ee_cloud(exc: ModuleNotFoundError) -> bool:
    missing = exc.name or ""
    return missing == "ee.cloud" or missing.startswith("ee.cloud.")


def import_stripe_service(command_name: str):
    """Return ``ee.cloud.billing.stripe_service.StripeService`` or fail clearly."""
    try:
        from ee.cloud.billing.stripe_service import StripeService
    except ModuleNotFoundError as exc:
        if not _is_missing_ee_cloud(exc):
            raise
        raise cloud_only_error(command_name) from exc
    return StripeService
