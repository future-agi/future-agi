"""Org-bound platform gateway key management and BYOK gateway routing helpers.

Platform calls that run on an organization's own provider key (Run prompt,
eval judges, experiments, Prompt Playground) go straight to the provider. An
operator can send them through the organization's AI Gateway instead with
``AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED``. They then authenticate to the gateway
with an org-bound platform key provisioned via ``auth_bridge.provision_key``.
Each organization gets at most one active platform key, stored with a
Fernet-encrypted raw key and an HMAC-bound ``auth_platform_byok`` marker so:

* ``KeyAuthScoped`` sees a matching org-bound identity (no ``403 org_mismatch``)
  while preserving strict cross-org isolation.
* Org guardrails, hard budgets, rate limits and request logs apply normally.
* Settings -> AI Providers keys are passed per-request over the internal
  gateway URL via ``X-Agentcc-Provider-Key`` (stripped and redacted by the
  gateway, rejected for non-platform keys or public ingress).
* ``log_ingestion`` skips ``GATEWAY_REQUEST`` metering for ``is_platform_key``
  rows so platform calls are never double-charged.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db import IntegrityError

from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import resolve_gateway_internal_url

logger = structlog.get_logger(__name__)

PLATFORM_KEY_NAME = "Platform Internal Gateway Key"
PLATFORM_KEY_OWNER = "platform"
PLATFORM_KEY_PURPOSE = "platform_byok_routing"

# Gateway header carrying a per-request provider key from Settings -> AI Providers.
PROVIDER_KEY_HEADER = "X-Agentcc-Provider-Key"
PROVIDER_HINT_HEADER = "X-Agentcc-Provider"

# Gateway error codes that represent a genuine org policy refusal (guardrail or
# budget/rate limit) and must propagate instead of falling back directly to the
# provider. Crucially, ``org_mismatch`` and auth/header refusals are NEVER
# classified as guardrail refusals.
_GUARDRAIL_REFUSAL_CODES = frozenset(
    {
        "content_blocked",
        "guardrail_blocked",
        "guardrail_violation",
        "remediation_unavailable",
        "content_policy_violation",
    }
)
_BUDGET_REFUSAL_CODES = frozenset(
    {
        "budget_exceeded",
        "org_budget_exceeded",
        "budget_throttled",
        "usage_paused",
        "managed_spend_velocity",
        "rate_limit_exceeded",
        "token_rate_limit_exceeded",
    }
)
# ``metadata.reason`` of a 403 ``model_not_permitted`` that an organization's
# own rule made (its provider lock or its data policy). The key's own limits
# answer with the same code and another reason, and are not listed here.
_ORG_RULE_REFUSAL_REASONS = frozenset(
    {
        "org_provider_denied",
        "data_policy_zdr",
        "data_policy_collection",
        "region_not_allowed",
        "region_unpinnable_on_aggregator",
        "preview_blocked_in_env",
    }
)


def _resolve_organization(organization_or_id: Any):
    """Return an ``Organization`` instance or ``None`` if invalid/missing."""
    if organization_or_id is None:
        return None
    from accounts.models import Organization

    if isinstance(organization_or_id, Organization):
        return organization_or_id
    raw_id = str(organization_or_id).strip()
    if not raw_id:
        return None
    try:
        uuid.UUID(raw_id)
    except (ValueError, TypeError, AttributeError):
        return None
    return Organization.objects.filter(id=raw_id).first()


def _decrypt_platform_raw_key(api_key: AgentccAPIKey) -> str | None:
    """Decrypt ``api_key.encrypted_raw_key`` and return the raw gateway key."""
    blob = getattr(api_key, "encrypted_raw_key", None)
    if not blob:
        return None
    from integrations.services.credentials import (
        CredentialManager,
        UnreadableCredentials,
    )

    try:
        payload = CredentialManager.decrypt(bytes(blob))
    except (UnreadableCredentials, ValueError, TypeError):
        logger.warning(
            "platform_gateway_key_decrypt_failed",
            organization_id=str(api_key.organization_id),
            gateway_key_id=api_key.gateway_key_id,
        )
        return None
    raw = payload.get("api_key") if isinstance(payload, dict) else None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _find_active_platform_key(org_id: Any) -> tuple[AgentccAPIKey, str] | None:
    existing = (
        AgentccAPIKey.no_workspace_objects.filter(
            organization_id=org_id,
            is_platform_key=True,
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )
    if existing is None:
        return None
    raw_key = _decrypt_platform_raw_key(existing)
    if not raw_key:
        return None
    return existing, raw_key


def get_or_provision_org_platform_key(
    organization_or_id: Any,
) -> tuple[AgentccAPIKey, str] | None:
    """Return ``(AgentccAPIKey, raw_key)`` for ``organization_or_id``.

    Lazily mints one org-bound platform key via ``auth_bridge.provision_key``
    if the org does not yet have an active readable one. Concurrent first-mint
    races resolve cleanly via the unique partial constraint: the losing worker
    re-reads the winner's key after ``provision_key`` revokes its orphan.
    """
    org = _resolve_organization(organization_or_id)
    if org is None:
        return None

    existing = _find_active_platform_key(org.id)
    if existing is not None:
        return existing

    try:
        api_key, raw_key = auth_bridge.provision_key(
            name=PLATFORM_KEY_NAME,
            owner=PLATFORM_KEY_OWNER,
            organization=org,
            metadata={"purpose": PLATFORM_KEY_PURPOSE},
            byok_relay=True,
            is_platform_key=True,
            encrypt_raw_key=True,
        )
    except IntegrityError:
        return _find_active_platform_key(org.id)
    except Exception:
        logger.warning(
            "platform_gateway_key_provision_failed",
            organization_id=str(org.id),
            exc_info=True,
        )
        return None

    if not raw_key:
        return None
    return api_key, raw_key


def byok_gateway_routing_enabled() -> bool:
    """Whether the operator sends own-key platform calls through the gateway.

    Off unless set: the organization's gateway budgets, rate limits, guardrails
    and time limits are set for its application traffic, and would refuse or cut
    off evaluations and prompt runs.
    """
    value = os.environ.get("AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED", "")
    return value.strip().lower() in ("true", "1", "yes", "on")


def _is_gateway_configured() -> bool:
    """Return True when the AI Gateway is configured in this environment.

    ``resolve_gateway_internal_url()`` falls back to the Docker Compose
    hostname ``http://agentcc-gateway:8080`` even in unit-test or standalone
    environments where no gateway is deployed. Guarding on explicit gateway
    configuration avoids unreachable network calls and noisy provisioning
    warnings when no gateway is present.
    """
    if any(
        os.environ.get(var, "").strip()
        for var in (
            "AGENTCC_GATEWAY_INTERNAL_URL",
            "AGENTCC_INTERNAL_URL",
            "AGENTCC_GATEWAY_URL",
            "AGENTCC_ADMIN_URL",
            "AGENTCC_ADMIN_TOKEN",
        )
    ):
        return True
    from agentcc.services import gateway_client as gw_client_mod

    return bool(str(getattr(gw_client_mod, "AGENTCC_ADMIN_TOKEN", "") or "").strip())


def _gateway_v1_base_url() -> str:
    if not _is_gateway_configured():
        return ""
    url = str(resolve_gateway_internal_url() or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    if url.endswith("/v1"):
        return url
    return f"{url}/v1"


def get_org_gateway_client(
    organization_or_id: Any,
    *,
    async_client: bool = False,
    timeout: float = 120.0,
) -> tuple[Any, AgentccAPIKey] | None:
    """Build an OpenAI SDK client bound to the org's platform gateway key.

    None tells the caller to call the provider directly.
    """
    if not byok_gateway_routing_enabled():
        return None
    base_url = _gateway_v1_base_url()
    if not base_url:
        return None
    provisioned = get_or_provision_org_platform_key(organization_or_id)
    if provisioned is None:
        return None
    api_key_obj, raw_key = provisioned

    from openai import AsyncOpenAI, OpenAI

    client_cls = AsyncOpenAI if async_client else OpenAI
    client = client_cls(
        base_url=base_url,
        api_key=raw_key,
        timeout=timeout,
        max_retries=0,
    )
    return client, api_key_obj


def build_platform_gateway_headers(
    *,
    organization_id: Any,
    source: str,
    workspace_id: Any = None,
    run_type: str | None = None,
    template_id: Any = None,
    dataset_id: Any = None,
    run_id: Any = None,
    provider_api_key: str | None = None,
    provider: str | None = None,
) -> dict[str, str]:
    """Build gateway headers for an org-bound platform BYOK request."""
    headers: dict[str, str] = {
        "X-Org-Id": str(organization_id),
        "X-Fi-Source": str(source),
    }
    if workspace_id:
        headers["X-Fi-Workspace-Id"] = str(workspace_id)
    if run_type:
        headers["X-Fi-Run-Type"] = str(run_type)
    if template_id:
        headers["X-Fi-Template-Id"] = str(template_id)
    if dataset_id:
        headers["X-Fi-Dataset-Id"] = str(dataset_id)
    if run_id:
        headers["X-Fi-Run-Id"] = str(run_id)
    if isinstance(provider_api_key, str) and provider_api_key.strip():
        headers[PROVIDER_KEY_HEADER] = provider_api_key.strip()
        if isinstance(provider, str) and provider.strip():
            headers[PROVIDER_HINT_HEADER] = provider.strip().lower()
    return headers


def extract_plain_provider_key(api_key: Any) -> str | None:
    """Return a plain string API key from a Settings/direct key value, if any."""
    if isinstance(api_key, str):
        cleaned = api_key.strip()
        return cleaned or None
    if isinstance(api_key, dict):
        # Multi-field cloud configs (Vertex service account, AWS Bedrock, custom
        # base_url Azure) cannot be represented as a bare API key header alone.
        if any(
            api_key.get(k)
            for k in (
                "aws_access_key_id",
                "aws_secret_access_key",
                "vertex_credentials",
                "service_account_json",
                "api_base",
                "base_url",
                "endpoint_url",
            )
        ):
            return None
        candidate = api_key.get("api_key") or api_key.get("key")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _gateway_error_detail(err: BaseException) -> dict[str, Any]:
    """The gateway's ``error`` object. The OpenAI SDK sets ``body`` to it, a
    raw response body holds it under ``error``."""
    body = getattr(err, "body", None)
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def _extract_gateway_error_fields(err: BaseException) -> tuple[int | None, str, str]:
    status = getattr(err, "status_code", None)
    if status is None:
        resp = getattr(err, "response", None)
        status = getattr(resp, "status_code", None)
    detail = _gateway_error_detail(err)
    err_type = str(detail.get("type") or "").strip().lower()
    err_code = str(detail.get("code") or "").strip().lower()
    if not err_type:
        err_type = str(getattr(err, "type", "") or "").strip().lower()
    if not err_code:
        err_code = str(getattr(err, "code", "") or "").strip().lower()
    return (status if isinstance(status, int) else None), err_type, err_code


def _refusal_reason(err: BaseException) -> str:
    """The reason the gateway names in a refusal's metadata, else ""."""
    metadata = _gateway_error_detail(err).get("metadata")
    reason = metadata.get("reason") if isinstance(metadata, dict) else None
    return reason if isinstance(reason, str) else ""


def is_org_rule_refusal(err: BaseException) -> bool:
    """Whether the gateway refused the call by the organization's provider lock
    or data policy. Such a call must not be sent to a provider another way."""
    status, _, err_code = _extract_gateway_error_fields(err)
    if status != 403 or err_code != "model_not_permitted":
        return False
    return _refusal_reason(err) in _ORG_RULE_REFUSAL_REASONS


def is_gateway_policy_refusal(err: BaseException) -> bool:
    """Return True ONLY for genuine gateway policy refusals.

    Includes the organization's provider lock and data policy (403), guardrail
    refusals (403), budget/rate-limit refusals (429), and
    fail-closed gateway policy refusals (``503 guardrail_unavailable``,
    ``402 call_cap_unenforceable``, and ``503 budget_state_unavailable`` of a
    budget whose spend the gateway has not read yet).

    Never treats ``403 org_mismatch``, ``403 provider_key_header_not_allowed``,
    ``403 key_scope_denied``, or generic permission/upstream errors as policy
    refusals.
    """
    status, err_type, err_code = _extract_gateway_error_fields(err)
    if status == 403:
        if err_code in (
            "org_mismatch",
            "provider_key_header_not_allowed",
            "key_scope_denied",
            "invalid_api_key",
        ):
            return False
        return (
            err_type == "guardrail_error"
            or err_code in _GUARDRAIL_REFUSAL_CODES
            or is_org_rule_refusal(err)
        )
    if status == 429:
        return err_code in _BUDGET_REFUSAL_CODES or err_type in (
            "budget_error",
            "rate_limit_error",
        )
    if status == 503:
        # Sent another way, a call that a budget holds would not count in it. The
        # same code under another reason is a gateway without its Redis.
        return err_code == "guardrail_unavailable" or (
            err_code == "budget_state_unavailable"
            and _refusal_reason(err) == "spend_not_read"
        )
    if status == 402:
        return err_code == "call_cap_unenforceable"
    return False
