"""BYOK-first, managed-gateway-fallback routing for native Jev models.

Only native TypeSafe Jev models (``jev-latest``, ``jev-1.13.0``, ``jev-1.14.0``)
can fall back to the gateway's managed route when the organization has not saved
a TypeSafe API key. All other decision models stay strictly BYOK.

Security invariants:
- BYOK always wins: if the organization has a saved TypeSafe key, the managed
  routing port is never consulted.
- Never fall back from a broken or rejected BYOK key (including a TypeSafe key
  configured with a custom base URL, or an unreadable/corrupted key).
- Every managed request carries a non-empty, organization-scoped workspace ID so
  settlement receipts never dead-letter with ``workspace_missing``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog

from model_hub.services import model_route
from model_hub.services.model_route import (
    MODE_BYOK,
    MODE_MANAGED,
    MODE_UNAVAILABLE,
    PAYER_FUTURE_AGI_CREDITS,
    PAYER_OWN_PROVIDER_KEY,
)
from tfc.ee_gates import is_jev_model

logger = structlog.get_logger(__name__)

# Canonical mapping between native Jev model IDs and Vercel AI Gateway catalog IDs.
JEV_MANAGED_CATALOG_MODELS: dict[str, str] = {
    "jev-latest": "typesafe-ai/jev",
    "jev-1.13.0": "typesafe-ai/jev-1.13.0",
    "jev-1.14.0": "typesafe-ai/jev-1.14.0",
}
MANAGED_TO_NATIVE_JEV_MODELS: dict[str, str] = {
    catalog: native for native, catalog in JEV_MANAGED_CATALOG_MODELS.items()
}

JEV_MANAGED_OPERATION = "jev_eval"


def managed_catalog_model(model: object) -> str | None:
    """Return the gateway's managed catalog model ID for a native Jev model."""
    if not isinstance(model, str):
        return None
    return JEV_MANAGED_CATALOG_MODELS.get(model)


@dataclass(frozen=True, repr=False)
class JevManagedRoute:
    """Managed gateway route binding for one native Jev model and tenant scope.

    Not a provider key: converting it to ``str`` raises ``TypeError``.
    """

    organization_id: str
    workspace_id: str
    model: str
    gateway_model: str
    port: Any = field(compare=False)
    operation: str = JEV_MANAGED_OPERATION

    def __repr__(self) -> str:
        return (
            f"<JevManagedRoute model={self.model!r} "
            f"gateway_model={self.gateway_model!r} operation={self.operation!r}>"
        )

    def __str__(self) -> str:
        raise TypeError("a managed Jev route is not a provider key")


@dataclass(frozen=True)
class JevRoute:
    """Resolved execution route for a native Jev model."""

    mode: str
    payer: str | None
    api_key: str | None = field(default=None, repr=False, compare=False)
    managed_route: JevManagedRoute | None = field(
        default=None, repr=False, compare=False
    )
    refusal_code: str | None = None

    @property
    def is_managed(self) -> bool:
        return self.mode == MODE_MANAGED and self.managed_route is not None

    @property
    def is_byok(self) -> bool:
        return self.mode == MODE_BYOK and bool(self.api_key)


def _normalize_id(value: object) -> str | None:
    if value is None or value == "":
        return None
    if hasattr(value, "_meta"):
        pk = getattr(value, "pk", None)
        return str(pk) if pk is not None else None
    text = str(value).strip()
    return text or None


def _default_workspace_id(organization_id: str) -> str | None:
    """Resolve a non-empty active workspace ID for ``organization_id``."""
    from accounts.models.workspace import Workspace

    ws_id = (
        Workspace.no_workspace_objects.filter(
            organization_id=organization_id,
            is_default=True,
            is_active=True,
        )
        .values_list("id", flat=True)
        .first()
    )
    if ws_id is None:
        ws_id = (
            Workspace.no_workspace_objects.filter(
                organization_id=organization_id,
                is_active=True,
            )
            .order_by("created_at")
            .values_list("id", flat=True)
            .first()
        )
    return str(ws_id) if ws_id is not None else None


def _resolve_managed_workspace_id(
    organization_id: str, workspace_id: object = None
) -> str | None:
    """Return a validated, non-empty workspace ID owned by ``organization_id``.

    Raises ``ModelRouteScopeError`` if an explicit workspace does not belong to
    ``organization_id``. Returns ``None`` when no workspace exists for the org.
    """
    ws_id = _normalize_id(workspace_id)
    if ws_id is not None:
        model_route._require_workspace_in_organization(organization_id, ws_id)
        return ws_id
    return _default_workspace_id(organization_id)


def _managed_port_if_available():
    port = model_route.get_managed_routing_port()
    if port is model_route._DEFAULT_PORT:
        return None
    return port


def resolve_jev_route(
    model: str,
    organization_id: object,
    workspace_id: object = None,
) -> JevRoute:
    """Resolve a native Jev model to BYOK first, else gateway-managed.

    Raises:
    - ``MissingProviderKeyError("typesafe")`` when neither a TypeSafe BYOK key
      nor an eligible managed gateway route is available (or when a custom
      base-URL TypeSafe key is saved, which must fail closed).
    - ``InvalidProviderKeyError`` (or other key-read error) when a saved
      TypeSafe key is invalid or unreadable; never falls back to managed.
    - ``ModelRouteScopeError`` when an explicit ``workspace_id`` does not belong
      to ``organization_id``.
    """
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from evaluations.engine import instance as eval_instance

    org_id = _normalize_id(organization_id)
    ws_id_arg = _normalize_id(workspace_id)

    try:
        api_key = eval_instance._get_typesafe_api_key(org_id, ws_id_arg)
    except MissingProviderKeyError as missing:
        # Subclasses (such as a TypeSafe key configured with a custom base URL)
        # indicate the org HAS a saved key that Jev refuses: fail closed and
        # never silently route onto Future AGI credits.
        if type(missing) is not MissingProviderKeyError:
            raise
        catalog_model = managed_catalog_model(model)
        if catalog_model is None or not org_id:
            raise
        port = _managed_port_if_available()
        if port is None:
            raise
        resolved_ws = _resolve_managed_workspace_id(org_id, ws_id_arg)
        if not resolved_ws:
            raise
        try:
            eligible = port.eligible_models(
                organization_id=org_id,
                workspace_id=resolved_ws,
                model_names=(catalog_model,),
            )
        except Exception as exc:  # noqa: BLE001 - eligibility read boundary fails closed
            logger.warning(
                "jev_managed_eligibility_failed",
                model=model,
                error_type=type(exc).__name__,
            )
            raise missing from None
        if catalog_model not in (eligible or ()):
            raise missing from None
        return JevRoute(
            mode=MODE_MANAGED,
            payer=PAYER_FUTURE_AGI_CREDITS,
            api_key=None,
            managed_route=JevManagedRoute(
                organization_id=org_id,
                workspace_id=resolved_ws,
                model=model,
                gateway_model=catalog_model,
                port=port,
            ),
        )

    return JevRoute(
        mode=MODE_BYOK,
        payer=PAYER_OWN_PROVIDER_KEY,
        api_key=api_key,
        managed_route=None,
    )


def inspect_jev_route(
    organization_id: object,
    workspace_id: object = None,
    *,
    model: str = "jev-latest",
) -> JevRoute:
    """Non-raising inspection of how a native Jev model would run for this scope.

    Never returns key material: the returned ``JevRoute`` has ``api_key=None``
    and ``managed_route=None`` and carries only ``mode``, ``payer``, and any
    ``refusal_code``.
    """
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from evaluations.engine import instance as eval_instance

    org_id = _normalize_id(organization_id)
    ws_id_arg = _normalize_id(workspace_id)
    if not org_id or not is_jev_model(model):
        return JevRoute(mode=MODE_UNAVAILABLE, payer=None)

    try:
        eval_instance._get_typesafe_api_key(org_id, ws_id_arg)
        return JevRoute(mode=MODE_BYOK, payer=PAYER_OWN_PROVIDER_KEY)
    except MissingProviderKeyError as missing:
        if type(missing) is not MissingProviderKeyError:
            return JevRoute(mode=MODE_UNAVAILABLE, payer=None)
    except Exception:  # noqa: BLE001 - invalid/unreadable BYOK key never falls back
        return JevRoute(mode=MODE_UNAVAILABLE, payer=None)

    catalog_model = managed_catalog_model(model)
    port = _managed_port_if_available()
    if catalog_model is None or port is None:
        return JevRoute(mode=MODE_UNAVAILABLE, payer=None)
    try:
        resolved_ws = _resolve_managed_workspace_id(org_id, ws_id_arg)
        if not resolved_ws:
            return JevRoute(mode=MODE_UNAVAILABLE, payer=None)
        eligible = port.eligible_models(
            organization_id=org_id,
            workspace_id=resolved_ws,
            model_names=(catalog_model,),
        )
    except Exception as exc:  # noqa: BLE001 - availability read fails closed
        logger.warning(
            "jev_managed_inspect_failed",
            model=model,
            error_type=type(exc).__name__,
        )
        return JevRoute(mode=MODE_UNAVAILABLE, payer=None)

    if catalog_model in (eligible or ()):
        return JevRoute(mode=MODE_MANAGED, payer=PAYER_FUTURE_AGI_CREDITS)

    refused = getattr(eligible, "refused", None)
    refusal_code = refused.get(catalog_model) if isinstance(refused, Mapping) else None
    return JevRoute(
        mode=MODE_UNAVAILABLE,
        payer=None,
        refusal_code=refusal_code if isinstance(refusal_code, str) else None,
    )


def managed_jev_models_for_org(
    organization_id: object,
    workspace_id: object = None,
) -> frozenset[str]:
    """Native Jev model IDs eligible on Future AGI credits for this scope.

    For model-picker availability reads only: returns an empty ``frozenset`` on
    any unavailability, scope error, or when no managed port is registered.
    """
    org_id = _normalize_id(organization_id)
    port = _managed_port_if_available()
    if not org_id or port is None:
        return frozenset()
    try:
        resolved_ws = _resolve_managed_workspace_id(org_id, workspace_id)
        if not resolved_ws:
            return frozenset()
        catalog_names = tuple(sorted(JEV_MANAGED_CATALOG_MODELS.values()))
        eligible = port.eligible_models(
            organization_id=org_id,
            workspace_id=resolved_ws,
            model_names=catalog_names,
        )
    except Exception as exc:  # noqa: BLE001 - catalog availability fails closed
        logger.warning(
            "jev_managed_catalog_availability_failed",
            error_type=type(exc).__name__,
        )
        return frozenset()
    return frozenset(
        MANAGED_TO_NATIVE_JEV_MODELS[name]
        for name in (eligible or ())
        if name in MANAGED_TO_NATIVE_JEV_MODELS
    )


_MANAGED_JEV_EXHAUSTED_MESSAGE = (
    "Not enough Future AGI credits to run Jev. Add credits in "
    "Settings → Billing, or add your own TypeSafe API key under "
    "Settings → AI Providers."
)


def check_managed_jev_wallet(organization_id: object):
    """Cloud preflight wallet check for a managed Jev run.

    Returns a refusing ``CheckResult`` (with ``error_code="JEV_CREDITS_EXHAUSTED"``
    when the prepaid managed wallet is exhausted or frozen) or ``None`` when the
    organization may start a managed Jev run (or off Cloud, where the gateway's
    own 402 is the sole balance authority).
    """
    org_id = _normalize_id(organization_id)
    if not org_id:
        return None
    try:
        from ee.usage.deployment import DeploymentMode
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services.balance_cache import (
            ERROR_CODE as BALANCE_EXHAUSTED_CODE,
        )
        from ee.usage.services.balance_cache import EXHAUSTED_REASON
        from ee.usage.services.metering import check_usage
    except ImportError:
        return None
    if not DeploymentMode.is_cloud():
        return None

    result = check_usage(org_id, "gateway_managed_spend")
    if result.allowed:
        return None
    if result.error_code == BALANCE_EXHAUSTED_CODE:
        # Preserve specific freeze copy (dispute/receivable); normalize generic
        # empty-wallet copy so Jev surfaces show both Billing and BYOK options.
        reason = (
            _MANAGED_JEV_EXHAUSTED_MESSAGE
            if not result.reason or result.reason == EXHAUSTED_REASON
            else result.reason
        )
        return CheckResult(
            allowed=False,
            error_code="JEV_CREDITS_EXHAUSTED",
            reason=reason,
            dimension=result.dimension,
            current_usage=result.current_usage,
            limit=result.limit,
            upgrade_cta=result.upgrade_cta,
        )
    return result
