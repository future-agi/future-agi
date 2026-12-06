import datetime
import json
import os
import re
import uuid

import httpx
import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Avg, Count, Max, Q
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.status import HTTP_202_ACCEPTED
from rest_framework.viewsets import ViewSet

from agentcc.guardrail_settings import (
    canonical_setting_keys,
    normalize_guardrail_settings,
    normalize_saved_guardrail_settings,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.request_log import AgentccRequestLog
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.serializers.contracts import (
    AgentccEmptyRequestSerializer,
    AgentccErrorResponseSerializer,
    AgentccListResultResponseSerializer,
    GatewayBatchCancelResponseSerializer,
    GatewayBatchDetailResponseSerializer,
    GatewayBatchRequestSerializer,
    GatewayBatchSubmitRequestSerializer,
    GatewayBatchSubmitResponseSerializer,
    GatewayBudgetRemoveRequestSerializer,
    GatewayBudgetSetRequestSerializer,
    GatewayConfigPatchRequestSerializer,
    GatewayConfigResponseSerializer,
    GatewayDetailResponseSerializer,
    GatewayHealthErrorResponseSerializer,
    GatewayHealthResponseSerializer,
    GatewayListResponseSerializer,
    GatewayMCPGuardrailsUpdateRequestSerializer,
    GatewayMCPServerRemoveRequestSerializer,
    GatewayMCPServerUpdateRequestSerializer,
    GatewayMCPStatusResponseSerializer,
    GatewayMCPToolTestRequestSerializer,
    GatewayMCPToolTestResponseSerializer,
    GatewayMutationResponseSerializer,
    GatewayNamedConfigRequestSerializer,
    GatewayNameRequestSerializer,
    GatewayPlaygroundTestRequestSerializer,
    GatewayPlaygroundTestResponseSerializer,
    GatewayProvidersResponseSerializer,
    GatewayProviderUpdateRequestSerializer,
    GatewayToggleGuardrailRequestSerializer,
)
from agentcc.serializers.provider_credential import (
    AWS_ACCESS_KEY_ID_NAMES,
    AWS_KEY_NAMES,
    AWS_SECRET_ACCESS_KEY_NAMES,
    AWS_SESSION_TOKEN_NAMES,
    REENTER_KEY_FOR_DESTINATION,
    ProviderBaseURLField,
    allows_keyless_system_one,
    aws_key_id_error,
    aws_key_pair_error,
    changes_destination,
    credential_name_error,
    credential_type_error,
    extra_config_type_error,
    holds_aws_key_pair,
    holds_saved_credentials,
    masked_value_error,
    not_finite_error,
    nul_character_error,
    out_of_range_error,
    saved_credentials,
    sends_new_aws_key_id,
    stated_api_path_prefix,
    unencodable_text_error,
    validated_service_account_json,
)
from agentcc.services.config_push import (
    _RULE_TO_REGISTRY,
    GATEWAY_SYNC_WARNING,
    error_log_fields,
    kept_extra_config_secrets,
    measure_org_payload,
    provider_write_error,
    push_all_org_configs_activity,
    push_org_config,
    validate_org_config,
)
from agentcc.services.credential_manager import (
    CREDENTIAL_FIELD_SPELLINGS,
    SECRET_CREDENTIAL_FIELDS,
    STORED_CREDENTIAL_FIELDS,
    secret_keys_in,
)
from agentcc.services.gateway_client import (
    AGENTCC_GATEWAY_URL,
    GatewayClientError,
    get_gateway_client,
)
from agentcc.services.org_config_service import get_or_create_org_config
from agentcc.services.outbound_settings import (
    Lookups,
    alerting_settings_error,
    guardrail_secret_reference_error,
    guardrail_settings_error,
)
from agentcc.services.url_safety import ensure_provider_base_url_allowed
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Batches belong to an organization: the gateway keeps it with the batch and
# answers "not found" to any other. Without an organization there is nothing to
# bind a batch to, so no batch call is made.
BATCH_ORG_REQUIRED = "An organization is required for batch requests"

# Every batch submit carries an Idempotency-Key: the caller's own, or one made
# here for the submission. The gateway returns the first batch to a resubmit with
# the same key and organization, so when its answer is lost (a timeout, a broken
# connection, or its own "outcome_unknown") the caller gets the key back and can
# resubmit with it without the batch running, or being charged, twice.
BATCH_IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
BATCH_IDEMPOTENCY_KEY_MAX_LEN = 255
BATCH_IDEMPOTENCY_KEY_INVALID = (
    "Idempotency-Key must be printable ASCII of at most 255 characters"
)
BATCH_OUTCOME_UNKNOWN = "outcome_unknown"
BATCH_OUTCOME_UNKNOWN_MESSAGE = (
    "The gateway did not confirm whether the batch was accepted. Resubmit the "
    "same requests with this Idempotency-Key, or read the batch when a batch_id "
    "is given. A resubmit with this key does not run the batch twice."
)
# The exact text of the gateway's own batch-store 503 (writeBatchStoreUnavailable
# in agentcc-gateway/internal/server/server.go). For a submit with a key, which
# this route always sends, the gateway answers it only when the batch is known
# never to run: its requests could not be encoded (nothing was written), or its
# discard was applied before it was ever accepted.
_GATEWAY_BATCH_STORE_UNAVAILABLE = "batch store unavailable, try again"


def _is_gateway_own_error_body(body):
    """Whether an error answer is one of the gateway's own: a JSON object whose
    "error" is exactly the gateway's batch-store text, or an object with string
    "message", "type" and "code" (its shared error writer). Proxies answer with
    text, HTML or other JSON, including {"error": "<their own text>"}."""
    try:
        data = json.loads(body or "")
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    error = data.get("error")
    if isinstance(error, str):
        return error == _GATEWAY_BATCH_STORE_UNAVAILABLE
    return isinstance(error, dict) and all(
        isinstance(error.get(name), str) for name in ("message", "type", "code")
    )


def _batch_submit_outcome_unknown(error):
    """Whether a failed batch submit may still have been accepted by the gateway.

    Only an explicit refusal is definite: a 4xx other than 408 (including 429),
    or no status at all (the connection could not be opened, so nothing was
    sent). A timeout or a broken connection, a 408 (a request timeout, from the
    gateway or a proxy in front of it, which may answer after the request was
    passed on), and any 5xx, may come after the request reached the gateway and
    was acted on (a proxy's 502/504, a gateway 500 from a recovered panic), so
    the outcome is unknown. The one 5xx kept definite is the gateway's own 503:
    its batch-store answer, given only when the batch is known never to run, or
    its shared error envelope, which on this route is written only before the
    submit handler creates a batch (its middleware and admission checks). A 503
    in any other shape comes from a proxy in front of it."""
    if error.outcome_unknown:
        return True
    code = error.status_code
    if code is None:
        return False
    if code == 408:
        return True
    if code < 500:
        return False
    if code == 503:
        return not _is_gateway_own_error_body(error.body)
    return True


def _batch_idempotency_key(request):
    """Return the caller's Idempotency-Key, a new one when none was sent, or None
    when the sent key is not printable ASCII of at most 255 characters (the
    gateway's rule)."""
    key = request.headers.get(BATCH_IDEMPOTENCY_KEY_HEADER, "")
    if not key:
        return str(uuid.uuid4())
    if len(key) > BATCH_IDEMPOTENCY_KEY_MAX_LEN:
        return None
    if any(not " " <= char <= "~" for char in key):
        return None
    return key


def _batch_outcome_unknown(idempotency_key, batch_id=None):
    data = {
        "status": BATCH_OUTCOME_UNKNOWN,
        "idempotency_key": idempotency_key,
        "message": BATCH_OUTCOME_UNKNOWN_MESSAGE,
    }
    if batch_id:
        data["batch_id"] = batch_id
    return data


_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING

# What update-provider answers when the request keeps part of the saved
# credentials (no key sent, or only part of the AWS keys) and they cannot be
# decrypted, so nothing can be kept or merged.
SAVED_CREDENTIALS_UNREADABLE = (
    "The saved credentials cannot be read, so nothing of them can be kept. "
    "Send the full key (for AWS, the access key ID and secret access key) "
    "to replace them."
)

# Each AWS credential's names in the encrypted credentials, contract name
# first.
_AWS_KEY_SPELLINGS = (
    AWS_ACCESS_KEY_ID_NAMES,
    AWS_SECRET_ACCESS_KEY_NAMES,
    AWS_SESSION_TOKEN_NAMES,
    ("aws_region", "region"),
)


def _fold_credential_spellings(provider_config):
    """``provider_config`` with each credential under its own field name.

    A key sent as apiKey, awsSecretAccessKey or another spelling the gateway
    contract reads would otherwise land in plain-text extra_config. The field
    name wins when both are sent, as it does in the contract.
    """
    config = dict(provider_config)
    for spelling, field in CREDENTIAL_FIELD_SPELLINGS.items():
        if spelling != field and spelling in config:
            value = config.pop(spelling)
            config.setdefault(field, value)
    return config


# Vertex AI multi-region locations, served from aiplatform.{eu|us}.rep.googleapis.com
# rather than a {region}-aiplatform.googleapis.com host.
_VERTEX_MULTI_REGION_LOCATIONS = frozenset({"eu", "us"})


def _prepare_vertex_provider_config(provider_config):
    """Build a Vertex endpoint from validated GCP fields, never from a supplied URL."""
    config = dict(provider_config)
    raw_key = config.get("service_account_json")
    if raw_key is not None:
        config["service_account_json"] = validated_service_account_json(raw_key)

    project = str(config.pop("gcp_project", "") or "").strip()
    location = str(config.pop("gcp_location", "") or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,62}", project):
        raise ValueError("Enter a valid Google Cloud project ID.")
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", location):
        raise ValueError("Enter a valid Vertex AI location.")
    if location == "global":
        host = "aiplatform.googleapis.com"
    elif location in _VERTEX_MULTI_REGION_LOCATIONS:
        host = f"aiplatform.{location}.rep.googleapis.com"
    else:
        host = f"{location}-aiplatform.googleapis.com"
    config["base_url"] = (
        f"https://{host}/v1beta1/projects/{project}/locations/{location}"
    )
    config["api_format"] = "gemini"
    config.pop("api_key", None)
    return config


# Public-facing URL shown to users in the dashboard (e.g. https://gateway.futureagi.com).
# Falls back to AGENTCC_GATEWAY_URL if not set.
AGENTCC_GATEWAY_PUBLIC_URL = (
    os.environ.get("AGENTCC_GATEWAY_PUBLIC_URL", "") or AGENTCC_GATEWAY_URL
)

GATEWAY_BAD_REQUEST_RESPONSES = {
    400: AgentccErrorResponseSerializer,
}
GATEWAY_NOT_FOUND_RESPONSES = {
    404: AgentccErrorResponseSerializer,
}
GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES = {
    **GATEWAY_BAD_REQUEST_RESPONSES,
    **GATEWAY_NOT_FOUND_RESPONSES,
}

_BUDGET_LEVEL_KEY_ALIASES = {
    "orgLimit": "org_limit",
    "hardLimit": "hard_limit",
    "perKey": "per_key",
    "perUser": "per_user",
    "perModel": "per_model",
}


def _normalize_budget_level_key(level):
    if not isinstance(level, str):
        return level
    return _BUDGET_LEVEL_KEY_ALIASES.get(level, level)


def _set_budget_level_config(budgets, level, budget_config):
    if not isinstance(budgets, dict):
        budgets = {}
    else:
        budgets = {**budgets}

    normalized_level = _normalize_budget_level_key(level)
    if normalized_level != level:
        budgets.pop(level, None)
    budgets[normalized_level] = budget_config
    return budgets


def _remove_budget_level_config(budgets, level):
    if not isinstance(budgets, dict):
        return budgets

    updated = {**budgets}
    normalized_level = _normalize_budget_level_key(level)
    updated.pop(level, None)
    updated.pop(normalized_level, None)
    return updated


def _guardrail_checks_map(guardrails):
    """
    Return the checks{} map when guardrails use the Settings editor's shape.

    The gateway contract has no rules[] next to a non-empty checks{} map (see
    config_push._transform_guardrails), so edits must go into the map.
    """
    checks = guardrails.get("checks")
    if isinstance(checks, dict) and checks:
        return checks
    return None


def _guardrail_check_key(checks, name):
    """
    The checks{} key that `name` refers to. A rule name and its registry name
    (pii-detector / pii-detection) are the same check at the gateway, so an
    existing entry under either is reused instead of adding a duplicate.
    """
    aliases = [name, _RULE_TO_REGISTRY.get(name, name)]
    aliases += [
        rule for rule, registry in _RULE_TO_REGISTRY.items() if registry == name
    ]
    return next((alias for alias in aliases if alias in checks), name)


def _invalid_threshold_field(guardrail_config):
    """The threshold field of an update-guardrail payload outside 0..1, if any.

    A guardrail's confidence threshold is a score from 0 to 1. A value such as
    50 (meant as 50%) would never trigger, and the policy API refuses it.
    """
    for field in ("threshold", "confidence_threshold"):
        if field not in guardrail_config or guardrail_config[field] is None:
            continue
        value = guardrail_config[field]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 1
        ):
            return field
    return None


def _guardrail_check_fields(guardrail_config):
    """Map a rules-style guardrail config onto the fields a checks{} entry has."""
    fields = {
        key: guardrail_config[key]
        for key in ("enabled", "action", "confidence_threshold", "config")
        if key in guardrail_config
    }
    if "threshold" in guardrail_config:
        fields["confidence_threshold"] = guardrail_config["threshold"]
    return fields


def _require_runnable_check(entry, path, name, lookups=None):
    """Raise ValueError if a check left enabled has settings writes refuse.

    A stored check can predate the outbound address checks, so a change that
    keeps or turns it on checks the merged entry, not only the payload.
    Turning a check off is always allowed. ``name`` is the name the check is
    stored under. ``lookups`` is shared with the save's other checks.
    """
    if not isinstance(entry, dict) or entry.get("enabled") is False:
        return
    if reason := guardrail_settings_error(
        entry, path=path, check_name=name, lookups=lookups
    ):
        raise ValueError(reason)


# User-facing health-check failure text. The raw GatewayClientError carries the
# internal gateway URL and upstream response bodies; those go to the logs only.
HEALTH_CHECK_UNREACHABLE = "The gateway could not be reached."
HEALTH_CHECK_TIMED_OUT = "The gateway did not respond before the health-check timeout."
HEALTH_CHECK_UNEXPECTED = (
    "The health check could not be completed because of a server error."
)


def _health_check_failure_message(error):
    cause = error.__cause__
    if isinstance(cause, httpx.TimeoutException):
        return HEALTH_CHECK_TIMED_OUT
    if isinstance(cause, httpx.TransportError):
        return HEALTH_CHECK_UNREACHABLE
    if error.status_code:
        return f"The gateway returned HTTP {error.status_code}."
    return HEALTH_CHECK_UNREACHABLE


def _build_virtual_gateway(status="healthy", health=None):
    """Build the virtual gateway dict returned by list/retrieve."""
    data = {
        "id": "default",
        "name": "Agent Command Center Gateway",
        "base_url": AGENTCC_GATEWAY_PUBLIC_URL.rstrip("/") + "/v1",
        "status": status,
    }
    if health:
        # Don't let the gateway's raw status (e.g. "ok") overwrite ours
        health.pop("status", None)
        data.update(health)
    return data


def _normalize_circuit_state(value):
    """Canonicalise a gateway circuit-breaker state for comparisons.

    The Go gateway reports ``"half-open"`` (hyphen); older payloads and other
    callers may use ``"half_open"``, ``"HALF-OPEN"`` or ``"half open"``. All
    of those map to ``"half_open"``. Only used for comparisons; the response
    keeps the gateway's own (lower-cased) value.
    """
    if not isinstance(value, str):
        return ""
    return "_".join(value.strip().lower().replace("-", " ").replace("_", " ").split())


class AgentccGatewayViewSet(ViewSet):
    """
    Stateless proxy to the Go gateway (configured via env vars).
    No DB model — returns a virtual singleton gateway with live health.
    """

    # Keep action contracts explicit: each endpoint owns its success serializer,
    # while shared error serializers live at module level. If this file grows
    # further, split by gateway surface instead of hiding contracts in factories.
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _current_org(self, request):
        return getattr(request, "organization", None)

    def _current_org_id(self, request):
        organization = self._current_org(request)
        return str(organization.id) if organization else ""

    # ------------------------------------------------------------------
    # list / retrieve — virtual gateway with live health
    # ------------------------------------------------------------------

    @swagger_auto_schema(
        responses={
            200: GatewayListResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    def list(self, request, *args, **kwargs):
        try:
            status = "healthy"
            health = {}
            try:
                client = get_gateway_client()
                health = client.health_check()
            except GatewayClientError:
                status = "unreachable"

            data = _build_virtual_gateway(status=status, health=health)
            data["last_health_check"] = timezone.now().isoformat()

            org = self._current_org(request)
            if org:
                self._enrich_with_org_provider_counts(data, org)
            return self._gm.success_response([data])
        except Exception as e:
            logger.exception("gateway_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: GatewayDetailResponseSerializer,
            **GATEWAY_NOT_FOUND_RESPONSES,
        }
    )
    def retrieve(self, request, *args, **kwargs):
        """Accept any pk and ignore it — there is only one gateway."""
        try:
            status = "healthy"
            health = {}
            try:
                client = get_gateway_client()
                health = client.health_check()
            except GatewayClientError:
                status = "unreachable"

            data = _build_virtual_gateway(status=status, health=health)
            data["last_health_check"] = timezone.now().isoformat()

            org = self._current_org(request)
            if org:
                self._enrich_with_org_provider_counts(data, org)
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("gateway_retrieve_error", error=str(e))
            return self._gm.not_found("Gateway not found")

    def _enrich_with_org_provider_counts(self, data, org):
        providers = AgentccProviderCredential.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
        )
        provider_count = providers.count()
        model_count = sum(len(p.models_list or []) for p in providers)
        if isinstance(data, list):
            for item in data:
                item["provider_count"] = provider_count
                item["model_count"] = model_count
        else:
            data["provider_count"] = provider_count
            data["model_count"] = model_count
        return data

    # ------------------------------------------------------------------
    # health_check
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={
            200: GatewayHealthResponseSerializer,
            400: GatewayHealthErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def health_check(self, request, pk=None):
        try:
            client = get_gateway_client()
            org = self._current_org(request)

            try:
                health = client.health_check()
                # This is the live probe's completion time, not persisted history.
                last_health_check = timezone.now().isoformat()

                db_providers = AgentccProviderCredential.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                )
                provider_health = {
                    "providers": [
                        {
                            "name": p.provider_name,
                            "display_name": p.display_name or p.provider_name,
                            "models": p.models_list or [],
                            "status": "configured",
                        }
                        for p in db_providers
                    ]
                }

                providers = provider_health.get("providers", [])
                p_count = len(providers)
                m_count = sum(
                    len(p.get("models", [])) for p in providers if isinstance(p, dict)
                )

                # Auto-sync org configs to gateway on first successful health check
                # (e.g. after gateway container restart). Throttled to once per 5 min.
                # The re-sync pushes every active org config and can outlast the
                # client's request timeout, so it runs off the request path and the
                # response reports only this probe. cache.add claims the slot so
                # concurrent checks dispatch it at most once per window.
                cache_key = "agentcc:gateway_config_synced"
                # Claim and release are best-effort too: cache failures must not
                # replace a successful probe with a health-check error.
                try:
                    if not cache.get(cache_key) and cache.add(cache_key, True, 300):
                        try:
                            push_all_org_configs_activity.apply_async(
                                dispatch_timeout_seconds=5
                            )
                        except Exception:
                            cache.delete(cache_key)
                            raise
                        logger.info(
                            "gateway_auto_sync_dispatched", reason="first_health_check"
                        )
                except Exception:
                    logger.warning("gateway_auto_sync_dispatch_failed", exc_info=True)

                data = {
                    "status": "healthy",
                    "last_health_check": last_health_check,
                    "health": health,
                    "providers": provider_health,
                    "provider_count": p_count,
                    "model_count": m_count,
                }
                return self._gm.success_response(data)
            except GatewayClientError as e:
                last_health_check = timezone.now().isoformat()
                logger.warning(
                    "gateway_health_check_failed",
                    error=str(e),
                    status_code=e.status_code,
                )
                return self._gm.bad_request(
                    {
                        "status": "unreachable",
                        "last_health_check": last_health_check,
                        "error": _health_check_failure_message(e),
                    }
                )
        except Exception as e:
            logger.exception("health_check_error", error=str(e))
            return self._gm.bad_request(HEALTH_CHECK_UNEXPECTED)

    # ------------------------------------------------------------------
    # config / reload / update-config
    # ------------------------------------------------------------------

    @swagger_auto_schema(
        responses={
            200: GatewayConfigResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"])
    def config(self, request, pk=None):
        try:
            org = self._current_org(request)

            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            org_data = {"cost_tracking": default_cost_tracking_config()}
            if org_config:
                from agentcc.serializers.org_config import AgentccOrgConfigSerializer

                org_data = AgentccOrgConfigSerializer(org_config).data

            providers = list(
                AgentccProviderCredential.no_workspace_objects.filter(
                    organization=org,
                    deleted=False,
                    is_active=True,
                ).values(
                    "id",
                    "provider_name",
                    "display_name",
                    "base_url",
                    "api_format",
                    "models_list",
                    "extra_config",
                    "is_active",
                    "default_timeout_seconds",
                    "max_concurrent",
                    "conn_pool_size",
                    "created_at",
                )
            )
            providers_map = {}
            for p in providers:
                # Read under every spelling the gateway and the move check
                # read, so the dialog sends back the prefix that is saved.
                prefix = stated_api_path_prefix(p.get("extra_config"))
                providers_map[p["provider_name"]] = {
                    "id": str(p["id"]),
                    "name": p["provider_name"],
                    "display_name": p["display_name"] or p["provider_name"],
                    "base_url": p["base_url"],
                    "api_format": p["api_format"],
                    "api_path_prefix": "/v1" if prefix is None else prefix,
                    "models": p["models_list"] or [],
                    "is_active": p["is_active"],
                    "default_timeout": p["default_timeout_seconds"],
                    "max_concurrent": p["max_concurrent"],
                    "conn_pool_size": p["conn_pool_size"],
                }

            gateway_status = "unreachable"
            try:
                client = get_gateway_client()
                client.health_check()
                gateway_status = "healthy"
            except GatewayClientError:
                pass

            result = {**org_data}
            result["providers"] = providers_map
            result["gateway"] = {"status": gateway_status}
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception("config_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def reload(self, request, pk=None):
        """Re-push this org's config to the gateway."""
        try:
            org = self._current_org(request)
            synced = self._push_current_config(org)
            data = {"status": "ok", "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("reload_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayConfigPatchRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-config")
    def update_config(self, request, pk=None):
        """Patch one or more JSON fields on the org's active config and push."""
        try:
            org = self._current_org(request)
            config_patch = request.validated_data
            if not config_patch or not isinstance(config_patch, dict):
                return self._gm.bad_request("Config patch must be a JSON object")

            allowed_fields = {
                "guardrails",
                "routing",
                "cache",
                "rate_limiting",
                "budgets",
                "cost_tracking",
                "ip_acl",
                "alerting",
                "privacy",
                "tool_policy",
                "mcp",
                "a2a",
                "audit",
                "model_database",
                "model_map",
            }
            invalid = set(config_patch.keys()) - allowed_fields
            if invalid:
                return self._gm.bad_request(
                    f"Unknown config fields: {', '.join(sorted(invalid))}"
                )

            def _deep_merge(base, patch):
                """Recursively merge patch into base. None values = delete."""
                result = {**base}
                for k, v in patch.items():
                    if v is None:
                        result.pop(k, None)
                    elif isinstance(result.get(k), dict) and isinstance(v, dict):
                        result[k] = _deep_merge(result[k], v)
                    else:
                        result[k] = v
                return result

            def updater(cfg):
                # One deadline for every lookup this update makes, and the
                # lookup slots of this organization and the user who saves.
                lookups = Lookups(org, request.user)
                for field, value in config_patch.items():
                    existing = getattr(cfg, field, None)
                    if field == "guardrails" and isinstance(existing, dict):
                        existing = normalize_saved_guardrail_settings(existing)
                        value = canonical_setting_keys(value)
                    if field == "guardrails":
                        # A secret key the request submits is refused as
                        # "${NAME}" in any entry, turned off or not.
                        reason = guardrail_secret_reference_error(value)
                        if reason:
                            raise ValueError(reason)
                    # The merged section holds everything the request sends,
                    # and is checked whole, as a stored value: an entry it
                    # leaves turned off is not checked, so nothing stored in
                    # one blocks turning a check off or another change.
                    if isinstance(existing, dict) and isinstance(value, dict):
                        value = _deep_merge(existing, value)
                    if field == "guardrails" and isinstance(value, dict):
                        # A patched value is a new write: refuse ambiguous settings.
                        value = normalize_guardrail_settings(value)
                    if field == "guardrails":
                        reason = guardrail_settings_error(
                            value, lookups=lookups, submitted=False
                        )
                    elif field == "alerting":
                        reason = alerting_settings_error(value, lookups=lookups)
                    else:
                        reason = None
                    if reason:
                        raise ValueError(reason)
                    setattr(cfg, field, value)

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc="Config update",
            )
            data = {"version": new_config.version, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("update_config_error", error=str(e))
            return self._gm.bad_request(str(e))

    # ------------------------------------------------------------------
    # update-provider / remove-provider
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayProviderUpdateRequestSerializer,
        serializer_context=lambda request: {
            "active_providers": AgentccProviderCredential.no_workspace_objects.filter(
                organization=getattr(request, "organization", None), deleted=False
            ).only("default_timeout_seconds", "max_concurrent", "conn_pool_size")
        },
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-provider")
    def update_provider(self, request, pk=None):
        """Add or update a provider credential for the org, then push config."""
        try:
            org = self._current_org(request)
            provider_name = request.validated_data.get("name")
            provider_config = request.validated_data.get("config")
            if not provider_name or not provider_config:
                return self._gm.bad_request("name and config are required")
            provider_config = _fold_credential_spellings(provider_config)
            # The gateway reads its config as UTF-8 JSON, so text that is not
            # valid UTF-8 (a lone surrogate) in a key or setting could never
            # be sent. Checked first: the messages below name paths.
            if reason := unencodable_text_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # JSON has no inf or nan, and a push holding one fails the
            # gateway's bulk sync, so none is saved (text such as "NaN"
            # included, which the contract reads as a number).
            if reason := not_finite_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # Nor a number the gateway cannot decode.
            if reason := out_of_range_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # The database refuses a NUL character in a JSON value, and its
            # error quotes the stored text around it.
            if reason := nul_character_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            lookup = {
                "organization": org,
                "provider_name": provider_name,
                "deleted": False,
            }
            providers = AgentccProviderCredential.no_workspace_objects.filter(**lookup)
            existing = providers.only(
                "base_url",
                "default_timeout_seconds",
                "max_concurrent",
                "conn_pool_size",
            ).first()
            limit_errors = GatewayProviderUpdateRequestSerializer.limit_errors
            if errors := limit_errors(provider_config, existing):
                return self._gm.bad_request(errors)
            if provider_name == "vertex":
                try:
                    provider_config = _prepare_vertex_provider_config(provider_config)
                except ValueError as e:
                    # Its own fixed messages, which repeat no part of the key.
                    return self._gm.bad_request(str(e))
            elif "service_account_json" in provider_config:
                return self._gm.bad_request(
                    "Google service-account credentials can only be used with Vertex AI."
                )
            try:
                provider_config["base_url"] = ProviderBaseURLField(
                    max_length=500, allow_blank=True
                ).run_validation(provider_config.get("base_url", ""))
            except DRFValidationError as e:
                # The field's own fixed messages ("Enter a valid URL.").
                return self._gm.bad_request(" ".join(str(m) for m in e.detail))
            saved_base_url = existing.base_url if existing else None
            try:
                ensure_provider_base_url_allowed(
                    provider_config.get("base_url", ""), saved_base_url=saved_base_url
                )
            except ValueError as e:
                return self._gm.bad_request(str(e))

            from integrations.services.credentials import CredentialManager

            api_key = provider_config.pop("api_key", None)
            if api_key is not None and not isinstance(api_key, str):
                return self._gm.bad_request("API key must be a string")
            credential_fields = (
                "api_secret",
                "access_key",
                "secret_key",
                "region",
                "aws_access_key_id",
                "aws_secret_access_key",
                "aws_region",
                "aws_session_token",
                "service_account_json",
            )
            new_cred_values = {
                k: provider_config.pop(k)
                for k in list(provider_config)
                if k in credential_fields
            }
            if api_key is not None:
                new_cred_values["api_key"] = api_key
            # The push sends each credential to the gateway as stored, and a
            # value of another type fails the whole organization's push.
            if reason := credential_type_error(new_cred_values):
                return self._gm.bad_request(reason)
            # A masked value from a read is not a key, in any field. It is
            # matched as sent: an older mask can end in a space or line break
            # that trimming takes away.
            if reason := masked_value_error(new_cred_values):
                return self._gm.bad_request(reason)
            # The names create, PATCH and rotate allow. api_secret is taken
            # out of config above, so it is never stored in plain text, but
            # no gateway provider reads it, and the push would ignore it.
            if reason := credential_name_error(new_cred_values):
                return self._gm.bad_request(reason)
            # A new access key id never pairs with the saved secret.
            if reason := aws_key_id_error(new_cred_values):
                return self._gm.bad_request(reason)
            new_cred_values = {
                k: v.strip() if isinstance(v, str) else v
                for k, v in new_cred_values.items()
            }
            # Whether the provider is turned on, only when the request says
            # so: a save that leaves it out keeps the saved state, so an edit
            # cannot turn a provider that was turned off back on with its
            # saved key. A new provider is turned on.
            activation = [
                provider_config.pop(name)
                for name in ("is_active", "enabled")
                if name in provider_config
            ]
            if any(not isinstance(value, bool) for value in activation):
                return self._gm.bad_request("is_active must be true or false.")
            if len(set(activation)) > 1:
                return self._gm.bad_request("is_active and enabled must agree.")
            sent_active = activation[0] if activation else None

            defaults = {
                "base_url": provider_config.get("base_url", ""),
                "api_format": provider_config.get("api_format", "openai"),
                "models_list": provider_config.get("models", []),
                "default_timeout_seconds": provider_config.get(
                    "default_timeout_seconds",
                    provider_config.get("default_timeout", 60),
                ),
                "max_concurrent": provider_config.get("max_concurrent", 100),
                "conn_pool_size": provider_config.get("conn_pool_size", 100),
                "extra_config": {
                    k: v
                    for k, v in provider_config.items()
                    if k
                    not in (
                        "api_key",
                        "api_secret",
                        "access_key",
                        "secret_key",
                        "region",
                        "aws_access_key_id",
                        "aws_secret_access_key",
                        "aws_region",
                        "aws_session_token",
                        "service_account_json",
                        "base_url",
                        "api_format",
                        "models",
                        "display_name",
                        "default_timeout",
                        "default_timeout_seconds",
                        "max_concurrent",
                        "conn_pool_size",
                    )
                },
                "display_name": provider_config.get("display_name", "")
                or provider_name,
            }
            # What is left is stored, and read back, in plain text.
            if secret_keys := secret_keys_in(defaults["extra_config"]):
                return self._gm.bad_request(
                    "config cannot hold a key or other secret outside the "
                    f"credential fields ({', '.join(secret_keys)})."
                )
            if reason := extra_config_type_error(defaults["extra_config"]):
                return self._gm.bad_request(reason)
            models_list = defaults["models_list"]
            if models_list is not None and (
                not isinstance(models_list, list)
                or not all(isinstance(model, str) for model in models_list)
            ):
                return self._gm.bad_request("models must be a list of model names.")
            with transaction.atomic():
                try:
                    cred = providers.select_for_update().get()
                except AgentccProviderCredential.DoesNotExist:
                    cred = None
                # Recheck against the row we will actually update, not the earlier read.
                if errors := limit_errors(provider_config, cred):
                    return self._gm.bad_request(errors)
                # The URL check above passed against the URL saved then.
                locked_base_url = cred.base_url if cred else None
                if locked_base_url != saved_base_url:
                    try:
                        ensure_provider_base_url_allowed(
                            defaults["base_url"], saved_base_url=locked_base_url
                        )
                    except ValueError as e:
                        return self._gm.bad_request(str(e))

                # A saved key only goes where it was saved for. Moving the
                # provider to another base URL, API path prefix or API format
                # takes the credentials sent with the move, and nothing saved
                # carries over: an explicit empty key clears it (keyless rules
                # below). The config replaces extra_config whole, prefix too.
                moves = cred is not None and changes_destination(
                    cred,
                    {
                        "base_url": defaults["base_url"],
                        "api_format": defaults["api_format"],
                        "extra_config": defaults["extra_config"],
                    },
                )
                sends_secret = any(
                    field in new_cred_values for field in SECRET_CREDENTIAL_FIELDS
                )
                if moves and not sends_secret and holds_saved_credentials(cred):
                    return self._gm.bad_request(REENTER_KEY_FOR_DESTINATION)
                if sent_active is not None:
                    defaults["is_active"] = sent_active
                else:
                    defaults["is_active"] = cred.is_active if cred is not None else True

                # What the request sends is set over what is saved, or
                # replaces it:
                # - No key (a region, say): merged over the saved credentials.
                # - Only an AWS secret or session token, the dialog's "leave
                #   blank to keep current": merged over the saved AWS keys,
                #   so the saved access key id (and secret) stay.
                # - A new AWS access key id, which comes with its secret (see
                #   above): the saved keys and session token are replaced,
                #   since a token belongs to the pair it was issued for; the
                #   saved region and other settings stay.
                # - Any other key (an api_key, a service-account JSON): the
                #   saved credentials are replaced whole, as PATCH and rotate
                #   replace them, so an old AWS pair or a stored setting such
                #   as api_path_prefix does not stay live beside it.
                # A move keeps nothing saved. An explicit empty key must still
                # pass the same rules as a new provider.
                aws_only = all(
                    field in AWS_KEY_NAMES
                    for field in new_cred_values
                    if field in SECRET_CREDENTIAL_FIELDS
                )
                merges = not sends_secret or (
                    aws_only and not sends_new_aws_key_id(new_cred_values)
                )
                # The saved credentials are read only where something of
                # them is kept. A full replacement needs none of them, so a
                # row whose saved credentials cannot be decrypted can still
                # be given a new key; a merge over them cannot be made.
                saved = {}
                if cred is not None and not moves and (merges or aws_only):
                    saved = saved_credentials(cred)
                    if saved is None and merges:
                        return self._gm.bad_request(SAVED_CREDENTIALS_UNREADABLE)
                    if saved is None:
                        # A new AWS pair keeps the saved region and other
                        # settings; none can be read, so none is kept.
                        saved = {}
                if merges:
                    credentials = dict(saved)
                elif aws_only:
                    credentials = {
                        key: value
                        for key, value in saved.items()
                        if key in STORED_CREDENTIAL_FIELDS
                        and key not in SECRET_CREDENTIAL_FIELDS
                    }
                else:
                    credentials = {}
                for names in _AWS_KEY_SPELLINGS:
                    # One spelling of a key per row: the one sent replaces a
                    # saved older one, so the push cannot pick the stale one.
                    if any(name in new_cred_values for name in names):
                        for name in names:
                            credentials.pop(name, None)
                credentials.update(new_cred_values)
                # A save that keeps the destination and merges keeps what an
                # older save left under a secret name in extra_config; the
                # body cannot carry it back, since no read shows it. A key
                # the push takes from there moves into the encrypted
                # credentials, for a field they lack, and pushes as before.
                # Any other secret-named entry, which the push never sends,
                # stays in extra_config as it was. Every other entry the body
                # leaves out is dropped, as update-provider always did.
                migrated = {}
                if not moves and merges and cred is not None:
                    migrated, kept = kept_extra_config_secrets(
                        cred.extra_config, credentials
                    )
                    credentials.update(migrated)
                    defaults["extra_config"] = {**kept, **defaults["extra_config"]}
                has_credentials = isinstance(credentials.get("api_key"), str) and bool(
                    credentials["api_key"].strip()
                )
                if (
                    provider_name in ("bedrock", "vertex")
                    or defaults["api_format"] == "bedrock"
                ):
                    # Something the gateway signs with: an api_key, the AWS
                    # pair, or a service-account JSON. A region, or one AWS
                    # key alone, is not.
                    sa_json = credentials.get("service_account_json")
                    has_credentials = (
                        has_credentials
                        or holds_aws_key_pair(credentials)
                        or (isinstance(sa_json, str) and bool(sa_json.strip()))
                    )
                if not has_credentials and not allows_keyless_system_one(
                    provider_name, defaults["api_format"], defaults["base_url"]
                ):
                    return self._gm.bad_request(
                        "API key or provider credentials are required"
                    )
                # An AWS key this save sends must leave the row holding the
                # pair, as create, PATCH and rotate require, so a secret or a
                # session token is never stored beside an api_key without the
                # key id it signs with.
                if any(name in new_cred_values for name in AWS_KEY_NAMES) and (
                    reason := aws_key_pair_error(credentials)
                ):
                    return self._gm.bad_request(reason)

                before = measure_org_payload(org.id)
                if cred is not None:
                    for k, v in defaults.items():
                        setattr(cred, k, v)
                    if new_cred_values or migrated:
                        cred.encrypted_credentials = CredentialManager.encrypt(
                            credentials
                        )
                    cred.save()
                else:
                    # Encrypt even an empty dict: config push decrypts every
                    # provider row, including a keyless Generic endpoint.
                    defaults["encrypted_credentials"] = CredentialManager.encrypt(
                        credentials
                    )
                    cred = AgentccProviderCredential.no_workspace_objects.create(
                        **lookup, **defaults
                    )
                # Measured as the gateway would receive it: a row it would
                # leave out, or one that takes the organization over its
                # size limit, is not kept.
                if reason := provider_write_error(org.id, before, cred):
                    transaction.set_rollback(True)
                    return self._gm.bad_request(reason)

            synced = self._push_current_config(org)

            data = {
                "provider": provider_name,
                "action": "updated",
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - any error text can carry a key
            # Any other error's text can repeat a credential it was handed (a
            # contract validation error repeats its input), so neither the log
            # nor the response carries it.
            logger.warning("update_provider_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"The provider could not be saved ({type(e).__name__})."
            )

    @validated_request(
        request_serializer=GatewayNameRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-provider")
    def remove_provider(self, request, pk=None):
        """Soft-delete a provider credential and push config."""
        try:
            org = self._current_org(request)
            provider_name = request.validated_data.get("name")
            if not provider_name:
                return self._gm.bad_request("name is required")

            deleted_count = AgentccProviderCredential.no_workspace_objects.filter(
                organization=org,
                provider_name=provider_name,
                deleted=False,
            ).update(deleted=True, deleted_at=timezone.now())

            if not deleted_count:
                return self._gm.not_found(f"Provider '{provider_name}' not found")

            synced = self._push_current_config(org)

            data = {
                "provider": provider_name,
                "action": "removed",
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("remove_provider_error", error=str(e))
            return self._gm.bad_request(str(e))

    # ------------------------------------------------------------------
    # guardrails
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayToggleGuardrailRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="toggle-guardrail")
    def toggle_guardrail(self, request, pk=None):
        try:
            org = self._current_org(request)
            guardrail_name = request.validated_data.get("name")
            enabled = request.validated_data.get("enabled")
            if not guardrail_name or enabled is None:
                return self._gm.bad_request("name and enabled are required")

            def updater(cfg):
                # The deadline starts once the row lock is held.
                lookups = Lookups(org, request.user)
                guardrails = cfg.guardrails or {}
                checks = _guardrail_checks_map(guardrails)
                if checks is not None:
                    # Same upsert defaults as a new rule below
                    key = _guardrail_check_key(checks, guardrail_name)
                    check = checks.setdefault(
                        key,
                        {"action": "block", "confidence_threshold": 0.8, "config": {}},
                    )
                    check["enabled"] = enabled
                    _require_runnable_check(
                        check, f"guardrails.checks.{key}", key, lookups
                    )
                    cfg.guardrails = guardrails
                    return

                rules = guardrails.get("rules", [])

                # Find existing rule or create one with defaults
                found = False
                for i, rule in enumerate(rules):
                    if rule.get("name") == guardrail_name:
                        rule["enabled"] = enabled
                        _require_runnable_check(
                            rule, f"guardrails.rules[{i}]", guardrail_name, lookups
                        )
                        found = True
                        break

                if not found:
                    # Upsert: create the rule with sensible defaults
                    rules.append(
                        {
                            "name": guardrail_name,
                            "enabled": enabled,
                            "action": "block",
                            "threshold": 0.8,
                            "stage": "pre",
                            "mode": "sync",
                            "config": {},
                        }
                    )

                # Also update checks dict if it exists
                checks = guardrails.get("checks", {})
                if guardrail_name in checks:
                    checks[guardrail_name]["enabled"] = enabled
                    _require_runnable_check(
                        checks[guardrail_name],
                        f"guardrails.checks.{guardrail_name}",
                        guardrail_name,
                        lookups,
                    )

                guardrails["rules"] = rules
                guardrails["checks"] = checks
                cfg.guardrails = guardrails

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Toggle guardrail {guardrail_name} {'on' if enabled else 'off'}",
            )
            data = {
                "guardrail": guardrail_name,
                "enabled": enabled,
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("toggle_guardrail_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=False, methods=["get"], url_path="protect-templates")
    def protect_templates(self, request):
        """Return eval templates compatible with the FI protect guardrail."""
        try:
            from model_hub.models.evals_metric import EvalTemplate

            # Protect-compatible eval templates.
            protect_metrics = [
                "toxicity",
                "bias_detection",
                "prompt_injection",
                "data_privacy_compliance",
                "protect_flash",
            ]

            # System eval templates have organization_id=None, workspace_id=None,
            # so WorkspaceContextMiddleware filters them out. Use no_workspace_objects
            # to bypass workspace filtering.
            templates = EvalTemplate.no_workspace_objects.filter(
                owner="system",
                deleted=False,
                name__in=protect_metrics,
            ).values("eval_id", "name", "description")

            result = [
                {
                    "eval_id": t["eval_id"],
                    "name": t["name"],
                    "description": t["description"] or "",
                }
                for t in templates
            ]

            return self._gm.success_response(result)
        except Exception as e:
            logger.exception("protect_templates_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayNamedConfigRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-guardrail")
    def update_guardrail(self, request, pk=None):
        try:
            org = self._current_org(request)
            guardrail_name = request.validated_data.get("name")
            guardrail_config = request.validated_data.get("config")
            if not guardrail_name or not guardrail_config:
                return self._gm.bad_request("name and config are required")
            invalid = _invalid_threshold_field(guardrail_config)
            if invalid:
                return self._gm.bad_request(f"{invalid} must be a number from 0 to 1")
            # Each host is looked up once across the payload and the merged
            # entry.
            lookups = Lookups(org, request.user)
            reason = guardrail_settings_error(
                guardrail_config,
                path="config",
                check_name=guardrail_name,
                lookups=lookups,
            )
            if reason:
                return self._gm.bad_request(reason)

            def updater(cfg):
                # The merged entry's deadline starts once the row lock is
                # held, so a wait for the lock does not use it up. Hosts the
                # payload named keep their answers.
                merged_lookups = Lookups(org, request.user)
                merged_lookups.reasons.update(lookups.reasons)
                guardrails = cfg.guardrails or {}
                checks = _guardrail_checks_map(guardrails)
                if checks is not None:
                    # Merge, so _policy and fields the payload leaves out stay.
                    # A new check is enabled unless the payload says otherwise,
                    # as a new rule is (rules default enabled when pushed).
                    key = _guardrail_check_key(checks, guardrail_name)
                    checks[key] = {
                        **checks.get(key, {"enabled": True}),
                        **_guardrail_check_fields(guardrail_config),
                    }
                    _require_runnable_check(
                        checks[key], f"guardrails.checks.{key}", key, merged_lookups
                    )
                    cfg.guardrails = guardrails
                    return

                rules = guardrails.get("rules", [])
                found = False
                for i, rule in enumerate(rules):
                    if rule.get("name") == guardrail_name:
                        rules[i] = {**guardrail_config, "name": guardrail_name}
                        found = True
                        break
                if not found:
                    rules.append({**guardrail_config, "name": guardrail_name})
                guardrails["rules"] = rules
                cfg.guardrails = guardrails

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Update guardrail {guardrail_name}",
            )
            data = {
                "guardrail": guardrail_name,
                "action": "updated",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("update_guardrail_error", error=str(e))
            return self._gm.bad_request(str(e))

    # ------------------------------------------------------------------
    # test-playground
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayPlaygroundTestRequestSerializer,
        responses={
            200: GatewayPlaygroundTestResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-playground")
    def test_playground(self, request, pk=None):
        """Send a real chat completion through the gateway to test guardrails."""
        playground_key_id = None
        try:
            client = get_gateway_client()

            prompt = request.validated_data.get("prompt", "").strip()
            model = request.validated_data.get("model", "")
            system_prompt = request.validated_data.get("system_prompt", "")
            if not prompt:
                return self._gm.bad_request("prompt is required")

            # Ensure the org's active config is pushed to the gateway
            org_id = self._current_org_id(request)
            if not org_id:
                return self._gm.bad_request(
                    "An active organization is required for playground testing"
                )
            if not self._ensure_org_config_pushed(client, org_id):
                return self._gm.bad_request(
                    "Could not sync the active organization config to the gateway"
                )

            playground_key_id, api_key = self._create_playground_api_key(client, org_id)
            if not api_key:
                return self._gm.bad_request(
                    "Could not obtain an API key for playground testing"
                )

            # If no model specified, try to pick the first available one
            if not model:
                model = self._pick_default_model(client, org_id=org_id)
                if not model:
                    return self._gm.bad_request(
                        "No model specified and no providers configured. "
                        "Please specify a model or configure a provider first."
                    )

            status_code, body, headers = client.send_chat_completion(
                prompt=prompt,
                model=model,
                api_key=api_key,
                system_prompt=system_prompt or None,
                cache_control="no-store",
            )

            # Extract guardrail info from response
            guardrail_info = {}
            triggered = False
            for key, val in headers.items():
                lk = key.lower()
                if "guardrail" in lk or "x-agentcc" in lk:
                    guardrail_info[key] = val
                if lk == "x-agentcc-guardrail-triggered":
                    triggered = str(val).lower() == "true"
            blocked = status_code in (403, 446)

            return self._gm.success_response(
                {
                    "status_code": status_code,
                    "body": body,
                    "guardrail_headers": guardrail_info,
                    "model": model,
                    "blocked": blocked,
                    # A warn or log hit goes through and is marked by the
                    # guardrail-triggered header; 246 is the legacy warn code.
                    "warned": status_code == 246
                    or (triggered and not blocked and status_code < 400),
                }
            )
        except GatewayClientError as e:
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("test_playground_error", error=str(e))
            return self._gm.bad_request(str(e))
        finally:
            if playground_key_id:
                try:
                    client.revoke_key(playground_key_id)
                except GatewayClientError as e:
                    logger.warning(
                        "playground_key_revoke_failed",
                        key_id=playground_key_id,
                        error=str(e),
                    )

    def _ensure_org_config_pushed(self, client, org_id):
        """Push the org's active config to the gateway (idempotent)."""
        try:
            config = AgentccOrgConfig.no_workspace_objects.filter(
                organization_id=org_id, is_active=True, deleted=False
            ).first()
            if not config:
                return True

            # The playground calls the replica the push reaches, so whether
            # the bulk sync serves the org to the others does not matter here.
            if not push_org_config(org_id, config, replica_only=True):
                logger.warning("playground_config_push_failed", org_id=org_id)
                return False

            client.get_org_config(org_id)
            return True
        except Exception as e:
            logger.warning("playground_config_push_failed", org_id=org_id, error=str(e))
            return False

    def _create_playground_api_key(self, client, org_id):
        playground_key_name = f"__playground_{org_id[:8]}_{uuid.uuid4().hex[:8]}__"
        try:
            result = client.create_key(
                name=playground_key_name,
                owner="playground",
                metadata={
                    "org_id": str(org_id),
                    "purpose": "playground-testing",
                    "allow_policy_override": "true",
                },
            )
            return result.get("id", ""), result.get("key", "")
        except GatewayClientError as e:
            logger.warning("playground_key_create_failed", org_id=org_id, error=str(e))
            return None, None

    def _pick_default_model(self, client, org_id=None):
        if not org_id:
            return None
        try:
            cred = AgentccProviderCredential.no_workspace_objects.filter(
                organization_id=org_id,
                is_active=True,
                deleted=False,
            ).first()
            if cred and cred.models_list:
                first = cred.models_list[0]
                return first if isinstance(first, str) else first.get("name", "")
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # budgets
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayBudgetSetRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="set-budget")
    def set_budget(self, request, pk=None):
        try:
            org = self._current_org(request)
            level = request.validated_data.get("level")
            budget_config = request.validated_data.get("config")
            if not level or not budget_config:
                return self._gm.bad_request("level and config are required")

            def updater(cfg):
                cfg.budgets = _set_budget_level_config(
                    cfg.budgets,
                    level,
                    budget_config,
                )

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Set budget {level}",
            )
            data = {
                "budget": level,
                "action": "set",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("set_budget_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayBudgetRemoveRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-budget")
    def remove_budget(self, request, pk=None):
        try:
            org = self._current_org(request)
            level = request.validated_data.get("level")
            if not level:
                return self._gm.bad_request("level is required")

            def updater(cfg):
                cfg.budgets = _remove_budget_level_config(cfg.budgets, level)

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Remove budget {level}",
            )
            data = {
                "budget": level,
                "action": "removed",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("remove_budget_error", error=str(e))
            return self._gm.bad_request(str(e))

    # --- Batch API proxy ---

    @validated_request(
        request_serializer=GatewayBatchSubmitRequestSerializer,
        responses={
            200: GatewayBatchSubmitResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="submit-batch")
    def submit_batch(self, request, pk=None):
        idempotency_key = None
        batch_id = None
        try:
            client = get_gateway_client()
            requests_list = request.validated_data.get("requests", [])
            max_concurrency = request.validated_data.get("max_concurrency", 5)
            if not requests_list:
                return self._gm.bad_request("requests array is required")
            org_id = self._current_org_id(request)
            if not org_id:
                return self._gm.forbidden_response(BATCH_ORG_REQUIRED)
            idempotency_key = _batch_idempotency_key(request)
            if idempotency_key is None:
                return self._gm.bad_request(BATCH_IDEMPOTENCY_KEY_INVALID)
            result = client.submit_batch(
                requests_list,
                max_concurrency,
                owner=org_id,
                idempotency_key=idempotency_key,
            )
            if not isinstance(result, dict):
                result = {}
            batch_id = result.get("batch_id") or result.get("id")
            if batch_id:
                try:
                    cache.set(f"agentcc_batch:{batch_id}", org_id, timeout=86400)
                except Exception as e:  # noqa: BLE001 - cache errors vary by backend
                    # The gateway has the batch; a cache failure must not turn its
                    # answer into an error. No key or body goes into the log.
                    logger.warning(
                        "submit_batch_cache_set_failed", error_type=type(e).__name__
                    )
            if result.get("status") == BATCH_OUTCOME_UNKNOWN:
                logger.warning("submit_batch_outcome_unknown", status_code=202)
                return self._gm.success_response(
                    _batch_outcome_unknown(idempotency_key, batch_id),
                    status=HTTP_202_ACCEPTED,
                )
            if not batch_id:
                # A success without a batch id (an empty answer, or one with no
                # id) does not say which batch, if any, was accepted: the caller
                # gets the key to resubmit with, not an empty success.
                logger.warning("submit_batch_outcome_unknown", reason="no_batch_id")
                return self._gm.success_response(
                    _batch_outcome_unknown(idempotency_key),
                    status=HTTP_202_ACCEPTED,
                )
            return self._gm.success_response(result)
        except GatewayClientError as e:
            if idempotency_key and _batch_submit_outcome_unknown(e):
                # The batch may have been accepted. The caller gets the key back
                # instead of an error that invites a fresh, second submission.
                logger.warning(
                    "submit_batch_outcome_unknown", status_code=e.status_code
                )
                return self._gm.success_response(
                    _batch_outcome_unknown(idempotency_key),
                    status=HTTP_202_ACCEPTED,
                )
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            if idempotency_key:
                # The submit may have reached the gateway, or it answered and the
                # handling of its answer failed: the batch may have been accepted,
                # so the caller gets the key back, not an error that invites a
                # second submission. No key, body or error text goes into the log.
                logger.warning(
                    "submit_batch_outcome_unknown", error_type=type(e).__name__
                )
                return self._gm.success_response(
                    _batch_outcome_unknown(idempotency_key, batch_id),
                    status=HTTP_202_ACCEPTED,
                )
            logger.exception("submit_batch_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: GatewayBatchDetailResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"], url_path="get-batch")
    def get_batch(self, request, pk=None):
        try:
            client = get_gateway_client()
            batch_id = request.query_params.get("batch_id")
            if not batch_id:
                return self._gm.bad_request("batch_id query param is required")
            org_id = self._current_org_id(request)
            if not org_id:
                return self._gm.forbidden_response(BATCH_ORG_REQUIRED)
            owner = cache.get(f"agentcc_batch:{batch_id}")
            if not owner or owner != org_id:
                return self._gm.not_found("Batch not found")
            result = client.get_batch(batch_id, owner=owner)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("get_batch_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayBatchRequestSerializer,
        responses={
            200: GatewayBatchCancelResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="cancel-batch")
    def cancel_batch(self, request, pk=None):
        try:
            client = get_gateway_client()
            batch_id = request.validated_data.get("batch_id")
            if not batch_id:
                return self._gm.bad_request("batch_id is required")
            org_id = self._current_org_id(request)
            if not org_id:
                return self._gm.forbidden_response(BATCH_ORG_REQUIRED)
            owner = cache.get(f"agentcc_batch:{batch_id}")
            if not owner or owner != org_id:
                return self._gm.not_found("Batch not found")
            result = client.cancel_batch(batch_id, owner=owner)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("cancel_batch_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: GatewayProvidersResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"])
    def providers(self, request, pk=None):
        try:
            client = get_gateway_client()

            org = getattr(request, "organization", None)
            db_credentials = {}
            if org:
                for cred in AgentccProviderCredential.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                ):
                    db_credentials[cred.provider_name] = {
                        "id": str(cred.id),
                        "display_name": cred.display_name,
                        "base_url": cred.base_url,
                        "api_format": cred.api_format,
                        "models": cred.models_list,
                    }

            gateway_health = {}
            try:
                provider_health = client.provider_health()
                gw_providers = provider_health.get("providers", [])
                if isinstance(gw_providers, list):
                    for p in gw_providers:
                        pid = p.get("id") or p.get("name") or p.get("provider_name")
                        if pid:
                            gateway_health[pid] = p
                elif isinstance(gw_providers, dict):
                    gateway_health = gw_providers
            except Exception:
                pass

            # Per-org provider stats from request logs (last 24h)
            provider_stats = {}
            if org:
                since = timezone.now() - datetime.timedelta(hours=24)
                stats_qs = (
                    AgentccRequestLog.no_workspace_objects.filter(
                        organization=org,
                        started_at__gte=since,
                    )
                    .values("provider")
                    .annotate(
                        request_count=Count("id"),
                        avg_latency_ms=Avg("latency_ms"),
                        error_count=Count("id", filter=Q(is_error=True)),
                    )
                )
                for row in stats_qs:
                    pname = row["provider"]
                    req_count = row["request_count"]
                    provider_stats[pname] = {
                        "request_count": req_count,
                        "avg_latency_ms": round(row["avg_latency_ms"] or 0, 2),
                        "error_rate": round(
                            (
                                (row["error_count"] / req_count * 100)
                                if req_count > 0
                                else 0.0
                            ),
                            2,
                        ),
                    }

            merged = []
            for pid, creds in db_credentials.items():
                gw_data = gateway_health.get(pid, {})
                pstats = provider_stats.get(pid, {})
                healthy = gw_data.get("healthy", True)
                circuit_state = (gw_data.get("circuit_state") or "n/a").lower()
                circuit_kind = _normalize_circuit_state(circuit_state)
                if not healthy or circuit_kind == "open":
                    status = "unhealthy"
                elif circuit_kind == "half_open":
                    status = "degraded"
                else:
                    status = "healthy"
                merged.append(
                    {
                        "id": pid,
                        "name": pid,
                        "status": status,
                        "healthy": healthy,
                        "circuit_state": circuit_state,
                        "display_name": creds.get("display_name", ""),
                        "base_url": creds.get("base_url", ""),
                        "api_format": creds.get("api_format", ""),
                        "models": creds.get("models", []),
                        "request_count": pstats.get("request_count", 0),
                        "avg_latency": pstats.get("avg_latency_ms", 0),
                        "error_rate": pstats.get("error_rate", 0),
                    }
                )

            return self._gm.success_response({"providers": merged})
        except GatewayClientError as e:
            logger.exception("providers_gateway_error", error=str(e))
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("providers_error", error=str(e))
            return self._gm.bad_request(str(e))

    # --- MCP ---

    @swagger_auto_schema(
        responses={
            200: GatewayMCPStatusResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-status")
    def mcp_status(self, request, pk=None):
        try:
            org = self._current_org(request)
            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            mcp_cfg = (org_config.mcp or {}) if org_config else {}
            servers = mcp_cfg.get("servers", {})

            if not servers:
                return self._gm.success_response(
                    {
                        "enabled": False,
                        "sessions": 0,
                        "tools": 0,
                        "resources": 0,
                        "prompts": 0,
                        "servers": [],
                    }
                )

            try:
                client = get_gateway_client()
                result = client.mcp_status()
                gw_servers = result.get("servers", [])
                if isinstance(gw_servers, list):
                    result["servers"] = [
                        s
                        for s in gw_servers
                        if isinstance(s, dict) and s.get("id", s.get("name")) in servers
                    ]
                return self._gm.success_response(result)
            except (GatewayClientError, Exception) as e:
                logger.debug("mcp_status unavailable: %s", e)
                return self._gm.success_response(
                    {
                        "enabled": True,
                        "sessions": 0,
                        "tools": 0,
                        "resources": 0,
                        "prompts": 0,
                        "servers": [
                            {"id": server_id, "status": "configured"}
                            for server_id in servers.keys()
                        ],
                    }
                )
        except Exception as e:
            logger.exception("mcp_status_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-tools")
    def mcp_tools(self, request, pk=None):
        try:
            org = self._current_org(request)
            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            mcp_cfg = (org_config.mcp or {}) if org_config else {}
            org_servers = set(mcp_cfg.get("servers", {}).keys())

            if not org_servers:
                return self._gm.success_response([])

            client = get_gateway_client()
            result = client.mcp_tools()
            if isinstance(result, list):
                result = [
                    t
                    for t in result
                    if isinstance(t, dict)
                    and t.get("server", t.get("server_id")) in org_servers
                ]
            return self._gm.success_response(result)
        except (GatewayClientError, Exception) as e:
            logger.debug("mcp_tools unavailable: %s", e)
            return self._gm.success_response([])

    @validated_request(
        request_serializer=GatewayMCPServerUpdateRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-mcp-server")
    def update_mcp_server(self, request, pk=None):
        try:
            org = self._current_org(request)
            server_id = request.validated_data.get("server_id")
            server_config = request.validated_data.get("config")
            if not server_id or not server_config:
                return self._gm.bad_request("server_id and config are required")

            def updater(cfg):
                mcp_cfg = cfg.mcp or {}
                servers = mcp_cfg.get("servers", {})
                servers[server_id] = server_config
                mcp_cfg["servers"] = servers
                cfg.mcp = mcp_cfg

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Update MCP server {server_id}",
            )
            data = {
                "server": server_id,
                "action": "updated",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("update_mcp_server_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayMCPServerRemoveRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-mcp-server")
    def remove_mcp_server(self, request, pk=None):
        try:
            org = self._current_org(request)
            server_id = request.validated_data.get("server_id")
            if not server_id:
                return self._gm.bad_request("server_id is required")

            def updater(cfg):
                mcp_cfg = cfg.mcp or {}
                servers = mcp_cfg.get("servers", {})
                if server_id not in servers:
                    raise ValueError(f"MCP server '{server_id}' not found")
                del servers[server_id]
                mcp_cfg["servers"] = servers
                cfg.mcp = mcp_cfg

            try:
                new_config, synced = self._update_org_config(
                    org,
                    updater,
                    user=request.user,
                    desc=f"Remove MCP server {server_id}",
                )
            except ValueError as ve:
                return self._gm.not_found(str(ve))
            data = {
                "server": server_id,
                "action": "removed",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("remove_mcp_server_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayMCPGuardrailsUpdateRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-mcp-guardrails")
    def update_mcp_guardrails(self, request, pk=None):
        try:
            org = self._current_org(request)
            guardrail_config = request.validated_data.get("config")
            if not guardrail_config:
                return self._gm.bad_request("config is required")

            def updater(cfg):
                mcp_cfg = cfg.mcp or {}
                mcp_cfg["guardrails"] = guardrail_config
                cfg.mcp = mcp_cfg

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc="Update MCP guardrails",
            )
            data = {
                "action": "updated",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:
            logger.exception("update_mcp_guardrails_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=GatewayMCPToolTestRequestSerializer,
        responses={
            200: GatewayMCPToolTestResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-mcp-tool")
    def test_mcp_tool(self, request, pk=None):
        try:
            org = self._current_org(request)
            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            mcp_cfg = (org_config.mcp or {}) if org_config else {}
            if not mcp_cfg.get("servers"):
                return self._gm.bad_request("No MCP servers configured for this org")

            client = get_gateway_client()
            name = request.validated_data.get("name")
            arguments = request.validated_data.get("arguments", {})
            if not name:
                return self._gm.bad_request("tool name is required")
            result = client.mcp_test_tool(name, arguments)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("test_mcp_tool_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-resources")
    def mcp_resources(self, request, pk=None):
        try:
            org = self._current_org(request)
            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            mcp_cfg = (org_config.mcp or {}) if org_config else {}
            org_servers = set(mcp_cfg.get("servers", {}).keys())

            if not org_servers:
                return self._gm.success_response([])

            client = get_gateway_client()
            result = client.mcp_resources()
            if isinstance(result, list):
                result = [
                    r
                    for r in result
                    if isinstance(r, dict)
                    and r.get("server", r.get("server_id")) in org_servers
                ]
            return self._gm.success_response(result)
        except (GatewayClientError, Exception) as e:
            logger.debug("mcp_resources unavailable: %s", e)
            return self._gm.success_response([])

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-prompts")
    def mcp_prompts(self, request, pk=None):
        try:
            org = self._current_org(request)
            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            mcp_cfg = (org_config.mcp or {}) if org_config else {}
            org_servers = set(mcp_cfg.get("servers", {}).keys())

            if not org_servers:
                return self._gm.success_response([])

            client = get_gateway_client()
            result = client.mcp_prompts()
            if isinstance(result, list):
                result = [
                    p
                    for p in result
                    if isinstance(p, dict)
                    and p.get("server", p.get("server_id")) in org_servers
                ]
            return self._gm.success_response(result)
        except (GatewayClientError, Exception) as e:
            logger.debug("mcp_prompts unavailable: %s", e)
            return self._gm.success_response([])

    # --- Per-org config helpers ---

    def _get_or_create_org_config(self, org):
        return get_or_create_org_config(org)

    def _update_org_config(self, org, updater_fn, user=None, desc=""):
        with transaction.atomic():
            active_config = (
                AgentccOrgConfig.no_workspace_objects.select_for_update()
                .filter(
                    organization=org,
                    is_active=True,
                    deleted=False,
                )
                .first()
            )
            if not active_config:
                new_config = AgentccOrgConfig(
                    organization=org,
                    version=1,
                    is_active=True,
                    cost_tracking=default_cost_tracking_config(),
                    created_by=user,
                    change_description=desc or "Config update v1",
                )
            else:
                # The active version is not always the highest: after a rollback
                # an older version is active. The lock on the active row
                # serializes savers, so the max is stable here.
                next_version = (
                    AgentccOrgConfig.no_workspace_objects.filter(
                        organization=org, deleted=False
                    ).aggregate(Max("version"))["version__max"]
                    + 1
                )

                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org,
                    is_active=True,
                    deleted=False,
                ).update(is_active=False)

                new_config = AgentccOrgConfig(
                    organization=org,
                    version=next_version,
                    guardrails=active_config.guardrails,
                    routing=active_config.routing,
                    cache=active_config.cache,
                    rate_limiting=active_config.rate_limiting,
                    budgets=active_config.budgets,
                    cost_tracking=normalize_cost_tracking_config(
                        active_config.cost_tracking
                    ),
                    ip_acl=active_config.ip_acl,
                    alerting=active_config.alerting,
                    privacy=active_config.privacy,
                    tool_policy=active_config.tool_policy,
                    mcp=active_config.mcp,
                    a2a=active_config.a2a,
                    audit=active_config.audit,
                    model_database=active_config.model_database,
                    model_map=active_config.model_map,
                    is_active=True,
                    created_by=user,
                    change_description=desc or f"Config update v{next_version}",
                )
            updater_fn(new_config)
            # Fail closed: a version the gateway contract rejects must not
            # become active. Raising here rolls the whole save back.
            validate_org_config(new_config)
            new_config.save()

        synced = self._push_current_config(org, new_config)
        return new_config, synced

    def _push_current_config(self, org, config=None):
        """Returns True if gateway was updated, False if push failed."""
        try:
            if config is None:
                config = self._get_or_create_org_config(org)
            return push_org_config(str(org.id), config)
        except Exception as e:
            logger.warning(
                "config_push_failed", org_id=str(org.id), **error_log_fields(e)
            )
            return False
