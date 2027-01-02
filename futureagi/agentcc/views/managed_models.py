"""FutureAGI-managed models: the gateway's managed providers' catalog, and an
org's opt-in and credit balance. The org opts in through its org config
(managed_models.enabled, via the gateway's update-config action); requests
the managed providers serve are drawn from the org's balance."""

import structlog
from django.core.cache import cache
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.managed_models import (
    ManagedCatalogResponseSerializer,
    ManagedModelsStatusResponseSerializer,
)

# One cache entry with the console's model list (GET /agentcc/console-models/),
# which reads the same gateway catalog.
from agentcc.services.console_models import CATALOG_CACHE_KEY, CATALOG_CACHE_SECONDS
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.managed_models_default import (
    ensure_first_org_config,
    hosted_managed_models_deployment,
)
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

MANAGED_MODELS_DISABLED = "managed_models_disabled"

__all__ = [
    "AgentccManagedModelsViewSet",
    "CATALOG_CACHE_KEY",
    "CATALOG_CACHE_SECONDS",
    "disabled_catalog",
]


def disabled_catalog():
    """The catalog of a gateway that offers no managed models."""
    return {
        "available": False,
        "providers": [],
        "models": [],
        "price_card_expiry": [],
    }


def _is_managed_off(error):
    """The gateway's 404 answer when it has no managed providers."""
    return error.status_code == 404 and error.code == MANAGED_MODELS_DISABLED


def _managed_models_enabled(config):
    # The org config's managed_models section arrives with the control-plane
    # schema port; a config without it has not opted in.
    managed = getattr(config, "managed_models", None) if config is not None else None
    return bool(isinstance(managed, dict) and managed.get("enabled"))


_MANAGED_PUBLIC_PROVIDER = "future_agi"


def _is_vercel_provider(value) -> bool:
    return isinstance(value, str) and "vercel" in value.lower()


def _is_managed_vercel_meta_model(entry) -> bool:
    if not isinstance(entry, dict) or not _is_vercel_provider(entry.get("provider")):
        return False
    model_id = str(entry.get("id") or "").strip().lower()
    vendor = str(entry.get("vendor") or "").strip().lower()
    return model_id.startswith("vercel/") or vendor == "vercel"


def _catalog_for_console(data):
    # The console reads the catalog's providers, models, and price-card
    # expiry statuses; the gateway's internal pricing field and upstream
    # managed vendor slug stay server-side.
    if not isinstance(data, dict):
        return data
    out = {k: v for k, v in data.items() if k != "markup_percent"}

    pruned_by_provider: dict[str, int] = {}
    raw_models = out.get("models")
    if isinstance(raw_models, list):
        sanitized_models = []
        for item in raw_models:
            if _is_managed_vercel_meta_model(item):
                raw_provider = str(item.get("provider") or "")
                pruned_by_provider[raw_provider] = (
                    pruned_by_provider.get(raw_provider, 0) + 1
                )
                continue
            if isinstance(item, dict) and _is_vercel_provider(item.get("provider")):
                sanitized_models.append({**item, "provider": _MANAGED_PUBLIC_PROVIDER})
            else:
                sanitized_models.append(item)
        out["models"] = sanitized_models

    raw_providers = out.get("providers")
    if isinstance(raw_providers, list):
        sanitized_providers = []
        for item in raw_providers:
            if isinstance(item, dict) and _is_vercel_provider(item.get("provider")):
                raw_provider = str(item.get("provider") or "")
                pruned_count = pruned_by_provider.get(raw_provider, 0)
                updated = {**item, "provider": _MANAGED_PUBLIC_PROVIDER}
                model_count = updated.get("models")
                if (
                    pruned_count
                    and isinstance(model_count, int)
                    and not isinstance(model_count, bool)
                    and model_count >= pruned_count
                ):
                    updated["models"] = model_count - pruned_count
                sanitized_providers.append(updated)
            else:
                sanitized_providers.append(item)
        out["providers"] = sanitized_providers

    raw_expiry = out.get("price_card_expiry")
    if isinstance(raw_expiry, list):
        sanitized_expiry = []
        for item in raw_expiry:
            if isinstance(item, dict) and (
                _is_vercel_provider(item.get("provider"))
                or _is_vercel_provider(item.get("warning_banner"))
            ):
                updated = dict(item)
                if _is_vercel_provider(updated.get("provider")):
                    updated["provider"] = _MANAGED_PUBLIC_PROVIDER
                if _is_vercel_provider(updated.get("warning_banner")):
                    updated["warning_banner"] = (
                        "The managed price card may be out of date."
                    )
                sanitized_expiry.append(updated)
            else:
                sanitized_expiry.append(item)
        out["price_card_expiry"] = sanitized_expiry

    return out


def _gateway_error_response(error):
    # Internal admin auth is not the browser's session. Never turn upstream
    # 401/403 or an untyped 404 into a browser logout or a missing feature.
    status_code = 503 if error.status_code in (None, 503) else 502
    metadata = getattr(error, "metadata", None)
    body = build_error_envelope(
        error.public_message,
        status_code=status_code,
        code=error.code,
        error_type="server_error" if status_code == 502 else None,
        extra={"metadata": metadata} if metadata else None,
    )
    return Response(body, status=status_code, headers=getattr(error, "headers", None))


class AgentccManagedModelsViewSet(ViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: ManagedModelsStatusResponseSerializer,
            400: AgentccErrorResponseSerializer,
            502: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        }
    )
    def list(self, request):
        """Whether managed models are offered, enabled for this org, and its balance."""
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("No organization on the request")

        active = AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        ).first()
        result = {
            "available": False,
            "enabled": False,
            "balance_usd": None,
        }
        managed_models = getattr(active, "managed_models", None)
        hosted = hosted_managed_models_deployment()
        stored_enabled = _managed_models_enabled(active)
        try:
            credits = get_gateway_client().get_org_credits(str(org.id))
            # Hosted/cloud deployments keep managed models always enabled; on a
            # self-hosted gateway with its own managed provider, respect the
            # org's stored opt-in. Gateways with no managed providers hit 404
            # managed_models_disabled and stay available=False, enabled=False.
            result.update(
                available=True,
                enabled=hosted or stored_enabled,
                balance_usd=credits.get("balance_usd"),
            )
            if hosted and active is None:
                ensure_first_org_config(
                    org, user=getattr(request, "user", None), offered=True
                )
            if (
                isinstance(managed_models, dict)
                and "allow_data_collection" in managed_models
            ):
                result["allow_data_collection"] = bool(
                    managed_models["allow_data_collection"]
                )
        except GatewayClientError as e:
            logger.info(
                "managed_models_unavailable", code=e.code, status_code=e.status_code
            )
            if not _is_managed_off(e):
                return _gateway_error_response(e)
        return self._gm.success_response(result)

    @swagger_auto_schema(
        responses={
            200: ManagedCatalogResponseSerializer,
            400: AgentccErrorResponseSerializer,
            502: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        }
    )
    @action(detail=False, methods=["get"])
    def catalog(self, request):
        """Every managed model in the gateway's catalog, with its prices.

        On a gateway that offers no managed models the catalog is
        `available: false`, with no providers or models, as
        GET /agentcc/managed-models/ reports."""
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("No organization on the request")

        try:
            data = cache.get(CATALOG_CACHE_KEY)
        except Exception:  # noqa: BLE001 - a cache outage never stops the read
            data = None
        if data is None:
            try:
                data = get_gateway_client().get_catalog()
            except GatewayClientError as e:
                # The gateway answers 404 (managed_models_disabled) when it has
                # no managed providers. That answer is not cached, so the
                # catalog comes back with the status; an unreachable gateway
                # stays an error the console retries.
                if _is_managed_off(e):
                    return self._gm.success_response(disabled_catalog())
                return _gateway_error_response(e)
            try:
                cache.set(CATALOG_CACHE_KEY, data, CATALOG_CACHE_SECONDS)
            except Exception:  # noqa: BLE001 - a cache outage never stops the read
                logger.info("managed_models_catalog_cache_unavailable")
        return self._gm.success_response(_catalog_for_console(data))
