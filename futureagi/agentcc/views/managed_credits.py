"""Managed-credit org configuration helpers and read/settings primitives."""

from __future__ import annotations

import importlib
import os
from decimal import Decimal
from types import ModuleType
from typing import TYPE_CHECKING, Any

from django.conf import settings as django_settings
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.contracts.gateway_admin import contract_default
from agentcc.models.org_config import AgentccOrgConfig

if TYPE_CHECKING:
    from accounts.models.organization import Organization

_MICROS_PER_USD = Decimal("1000000")


def _default_auto_reload_available() -> bool:
    """Resolve whether automatic managed-credit reloads are enabled.

    Checks ``settings.AUTO_RELOAD_AVAILABLE`` first, then env
    ``BILLING_V2_AUTO_RELOAD_ENABLED``, and otherwise returns True only when
    the Cloud auto-topup runner module is installed (fail-closed otherwise).
    """
    override = getattr(django_settings, "AUTO_RELOAD_AVAILABLE", None)
    if override is not None:
        return bool(override)
    env_raw = os.environ.get("BILLING_V2_AUTO_RELOAD_ENABLED")
    if env_raw is not None and env_raw.strip() != "":
        return env_raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        importlib.import_module("ee.cloud.billing.managed_auto_topup")
        return True
    except ImportError:
        return False


AUTO_RELOAD_AVAILABLE: bool = _default_auto_reload_available()
AUTO_RELOAD_UNAVAILABLE = "auto_reload_unavailable"
AUTO_RELOAD_UNAVAILABLE_MESSAGE = "Automatic reloads are not available in this release."


def is_auto_reload_available() -> bool:
    """Runtime-dynamic availability check honoring settings/env/module override."""
    override = getattr(django_settings, "AUTO_RELOAD_AVAILABLE", None)
    if override is not None:
        return bool(override)
    env_raw = os.environ.get("BILLING_V2_AUTO_RELOAD_ENABLED")
    if env_raw is not None and env_raw.strip() != "":
        return env_raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(AUTO_RELOAD_AVAILABLE)


def _ledger() -> ModuleType:
    return importlib.import_module("ee.usage.services.managed_credits")


def _active_config(org: Organization) -> AgentccOrgConfig | None:
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()


def _managed_models(config: AgentccOrgConfig | None) -> dict[str, Any]:
    managed = getattr(config, "managed_models", None) if config is not None else None
    return managed if isinstance(managed, dict) else {}


def _min_topup_usd(config: AgentccOrgConfig | None) -> Decimal:
    topup = _managed_models(config).get("topup")
    value = topup.get("min_usd") if isinstance(topup, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        value = contract_default("ManagedTopupConfig", "min_usd")
    return Decimal(str(value))


def _micros(amount_usd: Decimal | int | float | str | None) -> int | None:
    if amount_usd is None:
        return None
    return int((Decimal(str(amount_usd)) * _MICROS_PER_USD).quantize(Decimal("1")))


def save_settings(
    ledger: ModuleType,
    org: Organization,
    data: dict[str, Any],
    min_topup: Decimal,
    opted_in: bool,
    *,
    actor: Any = None,
) -> Any:
    """Save low-balance threshold and auto-reload preference atomically."""
    del min_topup, actor
    auto = data["auto_reload"]
    fields: dict[str, Any] = {
        "low_balance_threshold_micros": _micros(data.get("low_balance_threshold_usd")),
        "autoreload_enabled": bool(auto["enabled"]),
        "autoreload_threshold_micros": _micros(auto.get("threshold_usd")),
        "autoreload_amount_micros": _micros(auto.get("amount_usd")),
        "updated_at": timezone.now(),
    }
    accounts = ledger.ManagedCreditAccount.objects
    with transaction.atomic():
        _, created = accounts.get_or_create(organization=org)
        account = accounts.select_for_update().get(organization=org)
        if not auto["enabled"]:
            fields.update(autoreload_consent_version="", autoreload_consent_at=None)
        accounts.filter(pk=account.pk).update(**fields)
    if created and opted_in:
        ledger.request_push(str(org.pk))
    return ledger.get_account(org)


class _ManagedCreditJsonReadView(APIView):
    """Base JSON read view that refuses unknown query parameters before dependency access."""

    def _reject_unknown_query(self, request: Any) -> Response | None:
        params = request.query_params
        unknown = [key for key in params if key != "format"]
        if unknown or ("format" in params and params.get("format") != "json"):
            return Response(
                {
                    "status": False,
                    "result": "Unexpected query parameters.",
                    "code": "invalid_query",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return None


class ManagedCreditSummaryView(_ManagedCreditJsonReadView):
    def get(self, request: Any) -> Response:
        invalid = self._reject_unknown_query(request)
        if invalid is not None:
            return invalid
        _ledger()
        return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE)


class ManagedCreditSettingsView(_ManagedCreditJsonReadView):
    def get(self, request: Any) -> Response:
        invalid = self._reject_unknown_query(request)
        if invalid is not None:
            return invalid
        _ledger()
        return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE)


class ManagedCreditCheckoutStatusView(_ManagedCreditJsonReadView):
    def get(self, request: Any, session_id: str) -> Response:
        del session_id
        invalid = self._reject_unknown_query(request)
        if invalid is not None:
            return invalid
        _ledger()
        return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE)
