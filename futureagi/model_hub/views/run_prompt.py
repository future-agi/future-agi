import _string
import ast
import base64
import json
import math
import os
import re
import string
import time
import traceback
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, NamedTuple

import chevron
import chevron.tokenizer
import litellm
import openai
import structlog
import yaml
from chevron.tokenizer import tokenize as chevron_tokenize
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import (
    DatabaseError,
    InterfaceError,
    close_old_connections,
    transaction,
)
from django.db.models import Q
from django.http import Http404
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from jinja2 import meta as jinja2_meta
from jinja2 import nodes as jinja2_nodes
from jinja2.idtracking import VAR_LOAD_RESOLVE
from jinja2.runtime import Context
from jinja2.sandbox import SandboxedEnvironment
from redis.exceptions import RedisError
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.generics import CreateAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Organization
from accounts.utils import get_request_organization
from agentcc.permissions import RefusesSupportWritesMixin
from agentic_eval.core.utils.jinja_utils import (
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    bind_spaced_placeholders,
    bind_spaced_placeholders_as_text,
    render_variables,
    replace_placeholders_literally,
)
from agentic_eval.core_evals.run_prompt.available_models import (
    AVAILABLE_MODELS,
    RETIRED_MODELS,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidCustomModelKeyError,
    InvalidProviderKeyError,
    LiteLLMModelManager,
    MissingProviderKeyError,
    UnavailableModelError,
    has_openrouter_catalog_route,
    openrouter_chat_model_names,
    provider_key_error_message,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.model_pricing import (
    get_model_pricing,
    price_changes,
)
from agentic_eval.core_evals.run_prompt.other_services.manager import (
    get_model_parameters,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.factory import (
    repeats_refused_calls,
)
from integrations.services.credentials import EncryptionKeyNotConfigured
from model_hub.models.api_key import (
    DISCOVERY_CONFIG_KEYS,
    ApiKey,
    mask_key,
)
from model_hub.models.choices import (
    CellStatus,
    LiteLlmModelProvider,
    ProviderLogoUrls,
    SourceChoices,
    StatusType,
)
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.openai_tools import Tools
from model_hub.models.run_prompt import RunPrompter, UserResponseSchema
from model_hub.queries.tts_voices import get_custom_voices
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    DatasetRunPromptStatsResponseSerializer,
    LiteLLMModelVoicesResponseSerializer,
    ModelHubStringResultResponseSerializer,
    ModelHubSuccessMessageResponseSerializer,
    ModelParametersResponseSerializer,
    RunPromptColumnConfigResponseSerializer,
    RunPromptForRowsRequestSerializer,
    RunPromptOptionsResponseSerializer,
)
from model_hub.serializers.dataset_summary import DatasetSummaryQuerySerializer
from model_hub.serializers.decision_models import (
    DecisionModelGroupSerializer,
    ModelListQuerySerializer,
    ModelListResponseSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DevelopDatasetMessageResponseSerializer,
    RunPromptColumnPreviewResponseSerializer,
)
from model_hub.serializers.run_prompt import (
    AddRunPromptSerializer,
    ApiKeyListResponseSerializer,
    ApiKeyRequestSerializer,
    ApiKeyResponseSerializer,
    ApiKeySerializer,
    ApiKeySuccessResponseSerializer,
    EditRunPromptColumnSerializer,
    LitellmSerializer,
    PreviewRunPromptSerializer,
)
from model_hub.services.column_service import (
    create_run_prompt_column,
    update_column_for_rerun,
)
from model_hub.services.dataset_row_state import shown_rows
from model_hub.services.dataset_summary_scope import resolve_summary_row_ids
from model_hub.services.gateway_provider_keys import (
    get_configured_gateway_provider_names,
)
from model_hub.services.model_route import (
    MANAGED_MODEL_MODES,
    OP_RUN_PROMPT,
    ManagedRouteDenied,
    ModelRouteError,
    ModelRouteUnavailable,
    availability_fields,
    bind_managed_route,
    managed_model_names,
)
from model_hub.services.provider_key_auth import cleared_auth_state, replaces_saved_key
from model_hub.services.run_prompt_ownership import (
    OwnershipLostError,
    PromptSupersededError,
    queue_prompt_rows,
)
from model_hub.services.selective_rerun import (
    input_fingerprints,
    save_fingerprints,
    selected_rows,
    unfinished_rows,
)
from model_hub.utils.bounded_template_render import (
    DEFAULT_RENDER_TIMEOUT_SECONDS,
    NonSerializableContextError,
    render_jinja_bounded,
)
from model_hub.utils.column_concurrency import bounded_concurrency
from model_hub.utils.credential_encryption import log_credential_write_refused
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    DISALLOWED_CREDENTIAL_FIELDS,
    custom_model_credential_error,
    disallowed_credential_fields,
    is_secret_reference,
    plain_key_credential_error,
)
from model_hub.utils.llm_providers import is_model_in_catalog
from model_hub.utils.model_provider_update import (
    one_time_model_providers_update,
)
from model_hub.utils.prompt_config import (
    canonical_template_format,
    edit_run_prompt_config,
    resolve_prompt_template_format,
)
from model_hub.utils.prompt_sandbox import (
    DEFAULT_MAX_JINJA_RENDER_CHARS,
    JsonStr,
    PromptRenderLimitError,
    PromptSandbox,
    UnresolvedTemplateNamesError,
    clean_unresolved_names,
    render_in_sandbox,
)
from model_hub.utils.utils import (
    get_model_mode,
    remove_empty_text_from_messages,
)
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.prompt_template import handle_media
from model_hub.views.utils.utils import (
    sanitize_uuid_for_jinja,
    sanitize_uuids_in_template,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.telemetry import wrap_for_thread
from tfc.temporal import temporal_activity
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import no_workspace_q, workspace_q
from tfc.utils.error_codes import (
    UsageLimitDeclined,
    get_error_for_api_status,
    get_error_message,
    get_specific_error_message,
)
from tfc.utils.functions import get_prompt_stats
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.parse_errors import parse_serialized_errors
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage import (
    MediaToolUnavailable,
    convert_image_from_url_to_base64,
    detect_audio_format,
)

logger = structlog.get_logger(__name__)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


def _request_organization(request):
    return request_organization(request)


EMPTY_RUN_PROMPT_RESPONSE_ERROR = "Model returned an empty response"


def _is_empty_run_prompt_response(response, value_info) -> bool:
    """Return True when a model completion produced no text and no tool calls."""
    if response is not None and (
        not isinstance(response, str) or response.strip() != ""
    ):
        return False
    if isinstance(value_info, dict):
        data = value_info.get("data")
        if isinstance(data, dict) and data.get("tool_calls"):
            return False
        if value_info.get("tool_calls"):
            return False
    return True


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None)
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _request_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


def _request_column_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Column.objects.none()
    return Column.objects.filter(
        _request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__organization=organization,
        deleted=False,
        dataset__deleted=False,
    )


def _request_run_prompter_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return RunPrompter.objects.none()
    return RunPrompter.objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


_CATALOGUE_BY_NAME = {
    model["model_name"]: model
    for model in (*RETIRED_MODELS, *AVAILABLE_MODELS)
    if isinstance(model, dict) and isinstance(model.get("model_name"), str)
}


def _display_pricing(model: dict) -> Any:
    """The price a model picker shows for ``model``.

    A catalogue entry, carrying the catalogue's own pricing under its exact
    name, shows get_model_pricing's price in force now. A custom or discovered
    model keeps the pricing it carries, even under a catalogue name.
    """
    pricing = model.get("pricing")
    name = model.get("model_name")
    if not isinstance(name, str):
        return pricing
    entry = _CATALOGUE_BY_NAME.get(name)
    if entry is None or not pricing or pricing != entry.get("pricing"):
        return pricing
    # Few names have a price that changes with the date; for the rest the
    # catalogue's pricing is already in force, so the list skips the lookup.
    if not price_changes(name):
        return pricing
    return get_model_pricing(name)


def _extract_tool_ids(tools):
    tool_ids = []
    for tool in tools or []:
        if isinstance(tool, dict):
            tool_id = tool.get("id")
        else:
            tool_id = tool
        if tool_id:
            tool_ids.append(tool_id)
    return tool_ids


def _resolve_tools_for_request(request, tools):
    """Resolve the complete tool selection within the request's active scope."""
    error_message = "One or more tools are unavailable for this workspace."
    tool_ids = _extract_tool_ids(tools)
    if len(tool_ids) != len(tools or []):
        raise ValueError(error_message)
    try:
        requested_ids = {uuid.UUID(str(tool_id)) for tool_id in tool_ids}
    except ValueError:
        raise ValueError(error_message) from None
    if not requested_ids:
        return []

    organization = _request_organization(request)
    if not organization:
        raise ValueError(error_message)
    resolved_tools = list(
        Tools.objects.filter(
            _request_workspace_filter(request),
            id__in=requested_ids,
            organization=organization,
            deleted=False,
        )
    )
    if {tool.id for tool in resolved_tools} != requested_ids:
        raise ValueError(error_message)
    return resolved_tools


PROVIDERS_WITH_JSON = ["vertex_ai", "azure", "bedrock", "sagemaker"]


class _DisallowedProviderKeyFields(Exception):
    """A provider key config is refused on save, with a fixed message."""

    def __init__(self, message=DISALLOWED_CREDENTIAL_FIELDS):
        self.message = message
        super().__init__(message)


# Re-export for backward compatibility - prefer importing from column_utils directly


class ApiKeyViewSet(RefusesSupportWritesMixin, viewsets.ModelViewSet):
    serializer_class = ApiKeySerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _key_scope(self):
        """The authorized organization and workspace, or None for no access."""
        request = self.request
        if not request.user.is_authenticated:
            return None
        organization = get_request_organization(request)
        workspace = getattr(request, "workspace", None)
        if organization is None:
            return None
        if workspace is None:
            if not request.user.has_global_workspace_access(organization):
                return None
        elif workspace.organization_id != organization.pk:
            return None
        return {"organization": organization, "workspace": workspace}

    def get_queryset(self):
        scope = self._key_scope()
        if scope is None:
            return ApiKey.no_workspace_objects.none()
        keys = ApiKey.no_workspace_objects.filter(organization=scope["organization"])
        workspace = scope["workspace"]
        if workspace is not None:
            keys = keys.filter(workspace_q(workspace, "workspace", ApiKey))
        return keys

    def _provider_uses_json_config(self, provider):
        return any(
            provider and provider.startswith(json_provider)
            for json_provider in PROVIDERS_WITH_JSON
        )

    def _check_stored_provider_key(self, provider, instance):
        """An update that keeps the stored credential (for example one that
        only changes the provider) must leave a credential usable for the
        effective provider."""
        stored_json = instance.actual_json
        if self._provider_uses_json_config(provider):
            if isinstance(stored_json, dict) and stored_json:
                if disallowed_credential_fields(stored_json):
                    raise _DisallowedProviderKeyFields()
                error = custom_model_credential_error(provider, stored_json)
            else:
                error = plain_key_credential_error(provider, instance.actual_key)
        elif isinstance(stored_json, dict) and stored_json:
            error = API_KEY_REQUIRED
        else:
            error = plain_key_credential_error(provider, instance.actual_key)
        if error:
            raise _DisallowedProviderKeyFields(error)

    def _normalize_provider_key_payload(self, data, instance=None):
        payload = data.copy() if hasattr(data, "copy") else dict(data)
        provider = payload.get("provider") or getattr(instance, "provider", None)

        if not self._provider_uses_json_config(provider):
            # These providers take a plain key; a config_json sent with one is
            # checked for refused settings, then never stored.
            config_json = payload.get("config_json")
            if isinstance(config_json, str):
                try:
                    config_json = json.loads(config_json)
                except json.JSONDecodeError:
                    config_json = None
            if disallowed_credential_fields(config_json):
                raise _DisallowedProviderKeyFields()
            if is_secret_reference(payload.get("key")):
                raise _DisallowedProviderKeyFields()
            if instance is None:
                # A new key must be a usable plain key for this provider.
                error = plain_key_credential_error(provider, payload.get("key"))
                if error:
                    raise _DisallowedProviderKeyFields(error)
            if "key" in payload or "config_json" in payload:
                payload["config_json"] = None
            elif instance is not None:
                self._check_stored_provider_key(provider, instance)
            return payload

        has_config_json = "config_json" in payload and payload.get(
            "config_json"
        ) not in (
            None,
            "",
        )
        has_key = "key" in payload and payload.get("key") not in (None, "")

        if not has_config_json and not has_key:
            if instance is None:
                # A new JSON key must carry its provider's credentials.
                raise _DisallowedProviderKeyFields(
                    custom_model_credential_error(provider, {}) or API_KEY_REQUIRED
                )
            self._check_stored_provider_key(provider, instance)
            return payload

        config_json = (
            payload.get("config_json") if has_config_json else payload.get("key")
        )
        if isinstance(config_json, str):
            config_json = json.loads(config_json)

        if not isinstance(config_json, dict) or any(
            isinstance(value, dict) for value in config_json.values()
        ):
            raise ValidationError("Invalid JSON format for config_json")
        # Settings that would pick the platform's identity or reroute the call
        # are refused when saved; run time drops them from older keys.
        if disallowed_credential_fields(config_json):
            raise _DisallowedProviderKeyFields()
        # A JSON key must hold its provider's own credentials (for Vertex AI a
        # service account key); otherwise calls would run on the environment.
        credential_error = custom_model_credential_error(provider, config_json)
        if credential_error:
            raise _DisallowedProviderKeyFields(credential_error)

        # The model-discovery keys are written by the server only.
        payload["config_json"] = {
            k: v for k, v in config_json.items() if k not in DISCOVERY_CONFIG_KEYS
        }
        payload["key"] = None
        return payload

    @staticmethod
    def _mask_gateway_provider_credential(cred):
        """Return a masked representation of a gateway BYOK credential without
        exposing plaintext secrets."""
        try:
            from cryptography.fernet import InvalidToken

            from integrations.services.credentials import CredentialManager

            decrypted = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
            if isinstance(decrypted, dict):
                api_key = decrypted.get("api_key") or decrypted.get("key")
                if isinstance(api_key, str) and api_key.strip():
                    return mask_key(api_key.strip())
                if decrypted:
                    return mask_key(decrypted)
        except (ImportError, InvalidToken, ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                "gateway_provider_credential_mask_fallback",
                credential_id=str(getattr(cred, "id", "")),
                error_type=type(exc).__name__,
            )
        return "****"

    def _gateway_byok_entries(self, existing_providers):
        """Return active BYOK gateway provider entries for the caller's scope
        not already represented in legacy ``model_hub.ApiKey``."""
        scope = self._key_scope()
        if scope is None:
            return []
        try:
            from agentcc.models.provider_credential import AgentccProviderCredential
        except ImportError:
            return []

        creds = AgentccProviderCredential.no_workspace_objects.filter(
            organization=scope["organization"],
            deleted=False,
            is_active=True,
        )
        workspace = scope["workspace"]
        if workspace is not None:
            creds = creds.filter(Q(workspace=workspace) | Q(workspace__isnull=True))

        seen = {str(p).strip().lower() for p in existing_providers if p}
        entries = []
        for cred in creds.order_by("-created_at"):
            provider_name = (cred.provider_name or "").strip()
            provider_key = provider_name.lower()
            if not provider_key or provider_key in seen:
                continue
            seen.add(provider_key)
            entries.append(
                {
                    "id": str(cred.id),
                    "provider": provider_name,
                    "organization": (
                        str(cred.organization_id) if cred.organization_id else None
                    ),
                    "masked_actual_key": self._mask_gateway_provider_credential(cred),
                    "auth_failed_at": None,
                    "auth_error_class": None,
                    "source": "gateway",
                }
            )
        return entries

    @swagger_auto_schema(
        responses={200: ApiKeyListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        legacy_items = list(self.get_serializer(queryset, many=True).data)
        for item in legacy_items:
            if isinstance(item, dict):
                item.setdefault("source", "model_hub")
        gateway_items = self._gateway_byok_entries(
            item.get("provider") for item in legacy_items
        )
        combined = legacy_items + gateway_items

        page = self.paginate_queryset(combined)
        if page is not None:
            return self.get_paginated_response(page)
        return Response(combined)

    @validated_request(
        request_serializer=ApiKeyRequestSerializer,
        responses={200: ApiKeySuccessResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def create(self, request, *args, **kwargs):
        scope = self._key_scope()
        if scope is None:
            return self._gm.forbidden_response("Cannot save a key at this scope.")
        try:
            payload = self._normalize_provider_key_payload(request.data)
        except _DisallowedProviderKeyFields as refused:
            return self._gm.bad_request(refused.message)
        except (json.JSONDecodeError, TypeError, ValidationError):
            return self._gm.bad_request(get_error_message("INVALID_FORMAT"))
        except ValueError as error:
            from model_hub.utils.provider_key_probe import ProviderKeyValidationError

            if isinstance(error, ProviderKeyValidationError):
                return self._gm.bad_request(str(error))
            raise

        serializer = self.get_serializer(data=payload)
        if serializer.is_valid():
            validated_data = serializer.validated_data
            from model_hub.utils.provider_key_probe import (
                KEY_VERIFICATION_NOT_VERIFIED,
                ProviderKeyValidationError,
                validate_provider_api_key,
            )

            verification_status = KEY_VERIFICATION_NOT_VERIFIED
            if not validated_data.get("config_json") and validated_data.get("key"):
                try:
                    verification_status = validate_provider_api_key(
                        validated_data["provider"], validated_data["key"]
                    )
                except ProviderKeyValidationError as error:
                    return self._gm.bad_request(str(error))

            # First try to get the existing key saved at exactly this scope. A
            # workspace save never touches the organization-level key (NULL
            # workspace) that other workspaces fall back to.
            try:
                lookup = {"provider": validated_data["provider"], **scope}
                with transaction.atomic():
                    # Saves in one organization take turns on its row, so a
                    # second save for the same provider and scope finds the
                    # key the first one wrote and updates it.
                    Organization.objects.select_for_update(no_key=True).get(
                        pk=scope["organization"].pk
                    )
                    api_key = ApiKey.no_workspace_objects.filter(**lookup).first()
                    previous = (
                        api_key.discovered_models
                        if api_key is not None
                        else ([], False)
                    )
                    if api_key is None:
                        api_key = ApiKey(**lookup)
                    else:
                        # A replaced key starts healthy.
                        for field, value in cleared_auth_state().items():
                            setattr(api_key, field, value)
                    api_key.config_json = validated_data.get("config_json") or None
                    api_key.key = (
                        None if api_key.config_json else validated_data.get("key")
                    )
                    api_key.user = request.user
                    if api_key.workspace_id is None:
                        api_key.disable_auto_workspace_assignment = True
                    api_key.save()
            except EncryptionKeyNotConfigured as exc:
                return self._gm.bad_request(
                    log_credential_write_refused(exc, endpoint="api_keys_create")
                )
            except Exception:
                return self._gm.bad_request(get_error_message("UNABLE_TO_ADD_API_KEY"))

            self._refresh_model_discovery(api_key, previous)
            return self._gm.success_response(
                {
                    "id": str(api_key.id),
                    "provider": api_key.provider,
                    "masked_actual_key": api_key.masked_actual_key,
                    "verification_status": verification_status,
                }
            )
        return self._gm.bad_request(parse_serialized_errors(serializer))

    def _org_key_refusal(self, request, instance):
        """Every workspace falls back to the organization-level key (no
        workspace), so only an organization admin may change or remove it."""
        from tfc.constants.levels import Level

        if instance.workspace_id is not None:
            return None
        level = request.user.get_membership_level(instance.organization)
        if level is not None and level >= Level.ADMIN:
            return None
        return self._gm.forbidden_response(
            "Only an organization admin can change the organization-wide key."
        )

    def perform_update(self, serializer):
        # An update keeps the key's own scope: the organization-level key (no
        # workspace) is never moved into the workspace that edits it, neither
        # here nor by the save signals that fill an empty workspace.
        if serializer.instance.workspace_id is None:
            serializer.instance.disable_auto_workspace_assignment = True
        previous = serializer.instance.discovered_models
        new_provider = serializer.validated_data.get("provider")
        if new_provider and new_provider != serializer.instance.provider:
            # The old provider's catalog does not describe the new one.
            previous = ([], False)
            instance = serializer.instance
            instance.config_json = instance.actual_json or None
        if replaces_saved_key(self.request.data):
            # A replaced key starts healthy; a metadata-only edit keeps state.
            serializer.save(**cleared_auth_state())
        else:
            serializer.save()
        self._refresh_model_discovery(serializer.instance, previous)

    @staticmethod
    def _refresh_model_discovery(api_key, previous):
        """List the provider's models with the saved key and store them on it.
        A save rewrites config_json, so when the listing fails or
        does not apply, the listing stored before the save is put back: a
        failed discovery never clears a stored list."""
        from model_hub.services.gateway_provider_keys import (
            refresh_native_key_discovery,
        )

        if refresh_native_key_discovery(api_key):
            return True
        previous_models, previous_authoritative = previous
        if previous_models and not api_key.discovered_models[0]:
            try:
                api_key.record_discovered_models(
                    previous_models, authoritative=previous_authoritative
                )
            except Exception as exc:  # noqa: BLE001 - never fail the save
                logger.warning(
                    "native_key_model_discovery_not_restored",
                    error_type=type(exc).__name__,
                )
        return False

    @swagger_auto_schema(
        responses={200: ApiKeySuccessResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    @action(detail=True, methods=["post"], url_path="refresh-models")
    def refresh_models(self, request, *args, **kwargs):
        """Refresh the models this saved native key can use from the
        provider's model listing. Answers whether a listing was stored."""
        instance = self.get_object()
        refused = self._org_key_refusal(request, instance)
        if refused is not None:
            return refused
        refreshed = self._refresh_model_discovery(instance, instance.discovered_models)
        models, authoritative = instance.discovered_models
        return self._gm.success_response(
            {
                "id": str(instance.id),
                "provider": instance.provider,
                "refreshed": refreshed,
                "models_count": len(models),
                "models_catalog_authoritative": authoritative,
            }
        )

    def _update_provider_key(self, request, *, partial):
        instance = self.get_object()
        refused = self._org_key_refusal(request, instance)
        if refused is not None:
            return refused
        payload = self._normalize_provider_key_payload(request.data, instance=instance)
        serializer = self.get_serializer(instance, data=payload, partial=partial)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data
        from model_hub.utils.provider_key_probe import (
            KEY_VERIFICATION_NOT_VERIFIED,
            validate_provider_api_key,
        )

        provider = validated_data.get("provider") or instance.provider
        verification_status = KEY_VERIFICATION_NOT_VERIFIED
        if (
            replaces_saved_key(request.data)
            and not self._provider_uses_json_config(provider)
            and not validated_data.get("config_json")
            and validated_data.get("key")
        ):
            verification_status = validate_provider_api_key(
                provider,
                validated_data["key"],
            )
        try:
            with transaction.atomic():
                self.perform_update(serializer)
        except EncryptionKeyNotConfigured as exc:
            return self._gm.bad_request(
                log_credential_write_refused(exc, endpoint="api_keys_update")
            )
        response_data = dict(serializer.data)
        response_data["verification_status"] = verification_status
        return Response(response_data)

    @swagger_auto_schema(
        responses={200: ApiKeySuccessResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        data = serializer.data
        # Use the decrypted key in the response
        # if instance.actual_key:
        #     data['key'] = instance.actual_key
        return self._gm.success_response(data)

    @validated_request(
        request_serializer=ApiKeyRequestSerializer,
        responses={200: ApiKeyResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def update(self, request, *args, **kwargs):
        from model_hub.utils.provider_key_probe import ProviderKeyValidationError

        try:
            return self._update_provider_key(request, partial=False)
        except _DisallowedProviderKeyFields as refused:
            return self._gm.bad_request(refused.message)
        except ProviderKeyValidationError as error:
            return self._gm.bad_request(str(error))
        except (json.JSONDecodeError, TypeError, ValidationError):
            return self._gm.bad_request(get_error_message("INVALID_FORMAT"))
        except ValueError as error:
            from model_hub.utils.provider_key_probe import ProviderKeyValidationError

            if isinstance(error, ProviderKeyValidationError):
                return self._gm.bad_request(str(error))
            raise

    @validated_request(
        request_serializer=ApiKeyRequestSerializer,
        partial_request_validation=True,
        responses={200: ApiKeyResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def partial_update(self, request, *args, **kwargs):
        from model_hub.utils.provider_key_probe import ProviderKeyValidationError

        try:
            return self._update_provider_key(request, partial=True)
        except _DisallowedProviderKeyFields as refused:
            return self._gm.bad_request(refused.message)
        except ProviderKeyValidationError as error:
            return self._gm.bad_request(str(error))
        except (json.JSONDecodeError, TypeError, ValidationError):
            return self._gm.bad_request(get_error_message("INVALID_FORMAT"))
        except ValueError as error:
            from model_hub.utils.provider_key_probe import ProviderKeyValidationError

            if isinstance(error, ProviderKeyValidationError):
                return self._gm.bad_request(str(error))
            raise

    def destroy(self, request, *args, **kwargs):
        """
        Soft-delete an API key.

        ApiKey inherits from BaseModel, so `instance.delete()` sets:
        - deleted=True
        - deleted_at=<timestamp>
        and excludes it from the default manager (`objects`) queries.
        """
        instance = self.get_object()
        refused = self._org_key_refusal(request, instance)
        if refused is not None:
            return refused
        if instance.workspace_id is None:
            instance.disable_auto_workspace_assignment = True
        instance.delete()
        return self._gm.success_response("success")


def create_placeholder(variable_name):
    """Create a Jinja2/Mustache placeholder like {{variable_name}}"""
    return "{{" + str(variable_name) + "}}"


def fix_double_quotes(text):
    """Fix double quotes that appear as ""quoted text"" to become "quoted text" """
    return re.sub(r'""([^"]*?)""', r'"\1"', text)


def convert_uuids_to_column_names(messages: list, dataset_id: str) -> list:
    """
    Convert column UUIDs in message templates back to column names for display in editor.
    Handles both simple {{uuid}} and nested {{uuid.property}} patterns.

    Args:
        messages: List of message dicts with 'role' and 'content'
        dataset_id: The dataset ID to look up columns

    Returns:
        Messages with UUIDs replaced by column names
    """
    from model_hub.views.utils.utils import replace_uuids_in_messages

    if not messages or not dataset_id:
        return messages

    # Build a mapping of column_id -> column_name for this dataset
    try:
        columns = Column.objects.filter(dataset_id=dataset_id, deleted=False)
        uuid_to_name = {str(col.id): col.name for col in columns}
    except Exception as e:
        logger.warning(f"Could not fetch columns for dataset {dataset_id}: {e}")
        return messages

    return replace_uuids_in_messages(messages, uuid_to_name)


# Template format options
TEMPLATE_FORMAT_FSTRING = "f-string"
TEMPLATE_FORMAT_MUSTACHE = "mustache"
TEMPLATE_FORMAT_JINJA2 = "jinja2"
DEFAULT_TEMPLATE_FORMAT = TEMPLATE_FORMAT_JINJA2

_MAX_JINJA_RENDER_CHARS = DEFAULT_MAX_JINJA_RENDER_CHARS
_MAX_JINJA_RENDER_SECONDS = DEFAULT_RENDER_TIMEOUT_SECONDS
_PromptSandbox = PromptSandbox
_jinja2_env = _PromptSandbox()


class TemplateRenderError(ValueError):
    def __init__(self, category: str):
        self.category = category
        super().__init__(f"Template rendering failed: {category}.")


class UnresolvedPromptPlaceholdersError(TemplateRenderError):
    """A prompt uses placeholders that have no value, so it is not sent.

    ``placeholders`` names them (column names where known), so the row's
    error says which values are missing.
    """

    def __init__(self, placeholders):
        self.category = "UnresolvedPlaceholder"
        self.placeholders = clean_unresolved_names(placeholders)
        if self.placeholders:
            message = (
                "The prompt was not sent because these placeholders have no "
                "value in this row: " + ", ".join(self.placeholders) + "."
            )
        else:
            message = (
                "The prompt was not sent because it uses a value this row "
                "does not have."
            )
        ValueError.__init__(self, message)


class PromptPreparationError(ValueError):
    """The prompt could not be prepared, so it is not sent unrendered."""

    def __init__(self):
        super().__init__(
            "The prompt could not be prepared for this row, so it was not sent."
        )


_MUSTACHE_NOT_FOUND = object()
# A list index has at most 9 digits; a name is followed by at most 32 of them.
_MUSTACHE_MAX_INDEX_DIGITS = 9
_MUSTACHE_MAX_INDEXES = 32


def _mustache_indexed_value(value: dict, name: str) -> Any:
    """``lines[0]`` or ``grid[0][1]`` of a dict: its list there, else not found.

    The indexes are taken off the end one by one, so the time a name takes
    does not grow faster than its length.
    """
    indexes: list[int] = []
    while name.endswith("]"):
        head, _, index = name[:-1].rpartition("[")
        if not (
            head
            and len(index) <= _MUSTACHE_MAX_INDEX_DIGITS
            and index.isascii()
            and index.isdigit()
        ):
            break
        if len(indexes) == _MUSTACHE_MAX_INDEXES:
            return _MUSTACHE_NOT_FOUND
        indexes.append(int(index))
        name = head
    if not indexes or name not in value:
        return _MUSTACHE_NOT_FOUND
    found = value[name]
    for position in reversed(indexes):
        if not isinstance(found, list) or position >= len(found):
            return _MUSTACHE_NOT_FOUND
        found = found[position]
    return found


def _mustache_lookup(key: str, scopes: list[Any]) -> Any:
    """The value of a Mustache key over data only, or ``_MUSTACHE_NOT_FOUND``.

    Dict keys and list indexes only, an index written as ``lines.0`` or
    ``lines[0]``; attributes of a value are never read.
    "." is the current scope. Each scope is tried in turn, as in chevron.
    """
    if key == ".":
        return scopes[0]
    for scope in scopes:
        value = scope
        for child in key.split("."):
            if isinstance(value, dict) and child in value:
                value = value[child]
            elif (
                isinstance(value, list) and child.isdigit() and int(child) < len(value)
            ):
                value = value[int(child)]
            elif isinstance(value, dict):
                value = _mustache_indexed_value(value, child)
                if value is _MUSTACHE_NOT_FOUND:
                    break
            else:
                break
        else:
            return value
    return _MUSTACHE_NOT_FOUND


def _mustache_get_key(key: str, scopes: list[Any], warn: bool = False) -> Any:
    """Mustache key lookup over data only: dict keys and list indexes.

    Installed as chevron's key lookup (chevron is used only in this module).
    Attributes of a value are never read. "." is the current scope. Each
    scope is tried in turn, as in chevron, and a key found nowhere renders
    as "". A callable renders as "". 0, 0.0 and False are returned as
    themselves, and any other falsy value as "".
    """
    value = _mustache_lookup(key, scopes)
    if value is _MUSTACHE_NOT_FOUND:
        return ""
    _reject_media_value(value)
    if key == ".":
        return value
    if callable(value):
        return ""
    if isinstance(value, (int, float)) and not value:
        return value
    return value or ""


def _missing_mustache_names(template_str: str, context: dict) -> list[str]:
    """Names a Mustache template prints at its top level that ``context`` lacks.

    Uses chevron's own tokenizer, so delimiters, comments, partials and
    triple braces are read as chevron reads them. Section names are not
    checked (a missing section renders nothing, which is how optional parts
    are written), and nor are names inside a section body: there they are
    looked up in each item first, which is not known before rendering.
    A template chevron cannot tokenize is left to the render.
    """
    try:
        tokens = list(chevron.tokenizer.tokenize(template_str))
    except Exception:  # noqa: BLE001 - the render reports templates it cannot read
        return []
    missing = []
    depth = 0
    for tag_type, key in tokens:
        if tag_type in ("section", "inverted section"):
            depth += 1
        elif tag_type == "end":
            depth = max(0, depth - 1)
        elif (
            tag_type in ("variable", "no escape")
            and depth == 0
            and _mustache_lookup(key, [context]) is _MUSTACHE_NOT_FOUND
        ):
            missing.append(key)
    return missing


chevron.renderer._get_key = _mustache_get_key


# A {{ ... }} tag, for variables whose names contain spaces.
_JINJA2_VARIABLE_TAG = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def _inline_spaced_jinja2_variables(template_str: str, context: dict):
    """
    Inline variables whose names contain spaces, which Jinja2 cannot parse.

    Returns the Jinja2 source to compile, the render context without the
    inlined names, and the inlined names.
    """
    processed = template_str
    safe_ctx = dict(context)
    inlined = []
    raw_vars = _JINJA2_VARIABLE_TAG.findall(processed)
    for var_name in raw_vars:
        stripped = var_name.strip()
        if " " in stripped and stripped in safe_ctx:
            inlined.append(stripped)
            processed = processed.replace(
                "{{" + var_name + "}}", str(safe_ctx.pop(stripped))
            )
            processed = processed.replace(
                "{{ " + stripped + " }}", str(context.get(stripped, ""))
            )
    return processed, safe_ctx, inlined


def render_template(
    template_str: str,
    context: dict,
    template_format: str | None = None,
    *,
    strict: bool = False,
    escape_mustache: bool = True,
    literal_speech: bool = False,
) -> str:
    """
    Render a template string with the given context.
    Supports multiple formats: f-string, mustache, jinja2.

    Args:
        template_str: The template string
        context: Dictionary of variables to substitute
        template_format: One of 'f-string', 'mustache', 'jinja2' (default: jinja2)
        strict: Raise ``UnresolvedPromptPlaceholdersError`` when the template
            prints a name ``context`` does not have, instead of rendering it
            as an empty string. f-string always does this. Only the template
            is checked: text inside a value is never read as a placeholder.
        escape_mustache: HTML-escape Mustache variables. Experiments pass False
            so cell values (JSON, quotes, <, &) reach the model as written.

    Returns:
        Rendered string
    """
    if not template_str:
        return template_str or ""

    if template_format in (None, ""):
        template_format = DEFAULT_TEMPLATE_FORMAT

    # The "jinja" spelling renders exactly like "jinja2" (#5948); unknown
    # spellings pass through so the final branch keeps raising for them.
    template_format = canonical_template_format(template_format)

    if template_format == TEMPLATE_FORMAT_FSTRING:
        from tfc.utils.named_field_template import render_named_fields

        # Named fields only: no attribute access, conversions or nested specs,
        # so a saved template reads only the row data in ``context``.
        rendered = render_named_fields(template_str, context)
        if len(rendered) > _MAX_JINJA_RENDER_CHARS:
            raise PromptRenderLimitError(_MAX_JINJA_RENDER_CHARS)
        return rendered

    elif template_format == TEMPLATE_FORMAT_MUSTACHE:
        # Keys are looked up as data only (_mustache_get_key). Partials are
        # not supported, so nothing is read from disk.
        if strict:
            missing = _missing_mustache_names(template_str, context)
            if missing:
                raise UnresolvedPromptPlaceholdersError(missing)
        template: str | list = template_str
        if not escape_mustache:
            # {{name}} renders like {{{name}}}: the value is inserted raw.
            template = [
                ("no escape", key) if tag == "variable" else (tag, key)
                for tag, key in chevron.tokenizer.tokenize(template_str)
            ]
        rendered = str(chevron.render(template, context, partials_path=None))
        if len(rendered) > _MAX_JINJA_RENDER_CHARS:
            raise PromptRenderLimitError(_MAX_JINJA_RENDER_CHARS)
        return rendered

    elif template_format == TEMPLATE_FORMAT_JINJA2:
        # Names with spaces are not Jinja identifiers. Their values are bound
        # as render data, so text inside a value is never parsed as template.
        safe_ctx = dict(context)
        try:
            processed, bindings = bind_spaced_placeholders(
                template_str, safe_ctx, env=_jinja2_env
            )
        except SpacedPlaceholderPositionError as exc:
            raise ValueError(
                "A variable whose name contains spaces can only be used on its "
                "own, as {{Variable Name}}."
            ) from exc
        except SpacedPlaceholderUnclassifiableError:
            if literal_speech:
                raise
            # A template Jinja cannot read is sent as plain text with the
            # values filled in, never compiled. It is held to the same size
            # as a rendered template.
            processed, bindings = bind_spaced_placeholders_as_text(
                template_str, safe_ctx
            )
            rendered = replace_placeholders_literally(processed, safe_ctx, bindings)
            if len(rendered) > _MAX_JINJA_RENDER_CHARS:
                raise PromptRenderLimitError(_MAX_JINJA_RENDER_CHARS) from None
            return rendered
        if literal_speech:
            vars_dict = render_variables(safe_ctx, bindings, _literal_speech_jinja2_env)
            rendered = _literal_speech_jinja2_env.from_string(processed).render(
                **vars_dict
            )
            if len(rendered) > _MAX_JINJA_RENDER_CHARS:
                raise PromptRenderLimitError(_MAX_JINJA_RENDER_CHARS)
            return rendered
        vars_dict = render_variables(safe_ctx, bindings, _jinja2_env)
        timeout_override = (
            _MAX_JINJA_RENDER_SECONDS
            if _MAX_JINJA_RENDER_SECONDS != DEFAULT_RENDER_TIMEOUT_SECONDS
            else None
        )
        try:
            try:
                return render_jinja_bounded(
                    processed,
                    vars_dict,
                    max_render_chars=_MAX_JINJA_RENDER_CHARS,
                    timeout_seconds=timeout_override,
                    strict=strict,
                )
            except NonSerializableContextError:
                return render_in_sandbox(
                    processed,
                    vars_dict,
                    max_render_chars=_MAX_JINJA_RENDER_CHARS,
                    timeout_seconds=timeout_override,
                    strict=strict,
                )
        except UnresolvedTemplateNamesError as error:
            raise UnresolvedPromptPlaceholdersError(error.names) from None

    else:
        raise ValueError(
            f"Unknown template_format: {template_format}. "
            f"Supported: {TEMPLATE_FORMAT_FSTRING}, {TEMPLATE_FORMAT_MUSTACHE}, {TEMPLATE_FORMAT_JINJA2}"
        )


def _is_list_literal(value: str) -> bool:
    """True when ``value`` is written as a JSON or Python list.

    Text that only the tolerant JSON repair turns into a list, such as
    "{{ 7*7 }}", is not a list literal.
    """
    text = value.strip()
    try:
        return isinstance(json.loads(text), list)
    except (TypeError, ValueError, RecursionError):
        pass
    try:
        return isinstance(ast.literal_eval(text), list)
    except (TypeError, ValueError, SyntaxError, MemoryError, RecursionError):
        return False


def _placeholder_display_names(names, dataset_id) -> list[str]:
    """Show a column's name for a placeholder written as its (sanitized) id."""
    try:
        columns = Column.objects.filter(dataset_id=dataset_id).values_list("id", "name")
        by_id = {sanitize_uuid_for_jinja(str(col_id)): name for col_id, name in columns}
    except Exception:  # noqa: BLE001 - the names are only for the message
        return list(names)
    return [by_id.get(name, name) for name in names]


# Column types whose values are media files rather than text.
MEDIA_COLUMN_TYPES = ("audio", "image", "images", "document")


class LiteralSpeechMediaError(ValueError):
    """A literal text-to-speech prompt uses a media column, or cannot be checked."""


class LiteralSpeechMediaColumn(NamedTuple):
    """A media column that a literal text-to-speech prompt must not use."""

    name: str
    data_type: str
    # Render-context paths of the value: the dotted name's parts, and the
    # sanitized column id.
    paths: tuple


def is_literal_speech_run(model_name, output_format, organization_id) -> bool:
    """
    Whether a run sends the prompt's text to a speech API that reads it aloud.

    Follows RunPrompt's routing: ModelHandlerFactory's choice of TTSHandler,
    the provider resolved the way RunPrompt resolves it, then TTSHandler's
    sub-handler. A completion-audio model (gpt-4o-audio-preview, Vertex Gemini
    TTS) is not literal speech: it receives the whole prompt, media included.
    """
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.factory import (
        uses_tts_handler,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts_handler import (
        speaks_text_literally,
    )

    if not model_name or not uses_tts_handler(model_name, output_format):
        return False
    try:
        provider = LiteLLMModelManager(
            model_name, organization_id=organization_id
        ).get_provider(model_name=model_name, organization_id=organization_id)
    except Exception as e:  # noqa: BLE001 - provider resolution errors are handled by RunPrompt
        # RunPrompt resolves the provider the same way and fails the run
        # before any provider call, so there is no speech to guard.
        logger.warning(
            "literal_speech_provider_resolution_failed",
            model=model_name,
            error=str(e),
        )
        return False
    return speaks_text_literally(model_name, provider)


def _literal_speech_media_columns(media_columns, column_paths) -> list:
    """
    Render-context paths at which each media column would be read.

    A column is read by its dotted name and by its sanitized id. A JSON text
    column whose name is a prefix of a media column's name also carries that
    media value under its own id, e.g. <id of clip>.audio for clip.audio.
    """
    result = []
    for column in media_columns:
        parts = column.name.split(".")
        paths = {tuple(parts), (sanitize_uuid_for_jinja(str(column.id)),)}
        for parent_parts, parent_id in column_paths:
            size = len(parent_parts)
            if size < len(parts) and parts[:size] == parent_parts:
                paths.add((parent_id, *parts[size:]))
        result.append(
            LiteralSpeechMediaColumn(
                name=column.name, data_type=column.data_type, paths=tuple(paths)
            )
        )
    return result


class _Attribute(str):
    """A lookup key that the renderer resolves as an attribute first."""


def _context_path(root, keys, context) -> tuple:
    """
    Render-context path that a variable lookup reads.

    Dotted column names are grouped in plain dicts. A dict attribute that is
    not one of the group's columns (e.g. .get or .items) reads the group
    itself, so the path stops at the group.
    """
    path = [root]
    value = context.get(root)
    for key in keys:
        if type(value) in (dict, JsonStr):
            attribute_first = isinstance(key, _Attribute)
            if hasattr(dict, key) and (attribute_first or key not in value):
                break
            value = value.get(key)
        else:
            value = None
        path.append(key)
    return tuple(path)


def _jinja2_lookup_key(node):
    """The constant key of a Jinja2 attribute or item lookup, else None."""
    if isinstance(node, jinja2_nodes.Getattr):
        # Jinja reads an attribute (e.g. a dict method) before an item.
        return _Attribute(node.attr)
    if (
        isinstance(node.arg, jinja2_nodes.Const)
        and isinstance(node.arg.value, (str, int))
        and not isinstance(node.arg.value, bool)
    ):
        return str(node.arg.value)
    return None


class _Jinja2ContextReads(jinja2_meta.TrackingCodeGenerator):
    """
    The Name nodes a Jinja2 template resolves from its render context.

    Jinja's own scoping decides (set, with, for and macro parameters shadow a
    column). Unlike jinja2.meta.find_undeclared_variables, names of
    environment globals (range, dict, ...) count, since a column shadows them.
    """

    def __init__(self, environment):
        super().__init__(environment)
        self.context_reads = set()

    def visit_Name(self, node, frame):
        super().visit_Name(node, frame)
        # A name also assigned in this frame may hold the assigned value when
        # read; leave it to the render-time check.
        if node.ctx == "load" and node.name not in frame.symbols.stores:
            load = frame.symbols.find_load(frame.symbols.ref(node.name))
            if load is not None and load[0] == VAR_LOAD_RESOLVE:
                self.context_reads.add(id(node))


def _jinja2_variable_paths(source, context) -> list:
    """Context paths read by a Jinja2 template, from its parsed syntax tree."""
    tree = _jinja2_env.parse(source)
    tracker = _Jinja2ContextReads(tree.environment)
    tracker.visit(tree)
    lookups = (jinja2_nodes.Getattr, jinja2_nodes.Getitem)
    inner = {
        id(lookup.node)
        for lookup in tree.find_all(lookups)
        if isinstance(lookup, lookups) and _jinja2_lookup_key(lookup) is not None
    }
    paths = []
    for raw_node in tree.find_all(lookups + (jinja2_nodes.Name,)):
        node: Any = raw_node
        if id(node) in inner:
            continue
        keys = []
        while isinstance(node, lookups) and _jinja2_lookup_key(node) is not None:
            keys.append(_jinja2_lookup_key(node))
            node = node.node
        if isinstance(node, jinja2_nodes.Name) and id(node) in tracker.context_reads:
            paths.append(_context_path(node.name, keys[::-1], context))
    return paths


def _mustache_variable_paths(text, context) -> list:
    """
    Context paths read by a Mustache template, from chevron's tokens.

    Inside an open section chevron looks keys up in the section's value first,
    so those lookups are left to the render-time check.
    """
    paths = []
    sections = 0
    for tag, key in chevron_tokenize(text):
        if tag == "end":
            sections -= 1
        elif tag in (
            "variable",
            "no escape",
            "no escape?",
            "section",
            "inverted section",
        ):
            if not sections and key != ".":
                root, *keys = key.split(".")
                paths.append(_context_path(root, keys, context))
            if tag == "section":
                sections += 1
            elif tag == "inverted section":
                # Opens no scope, but its end tag closes one.
                sections += 1
    return paths


def _fstring_variable_paths(text, context) -> list:
    """Context paths read by a str.format template, nested fields included."""
    paths = []
    for _, field_name, format_spec, _ in string.Formatter().parse(text):
        if field_name is not None:
            root, keys = _string.formatter_field_name_split(field_name)
            # Positional fields have no value in the render context.
            if isinstance(root, str) and root:
                keys = [
                    _Attribute(key) if is_attribute else str(key)
                    for is_attribute, key in keys
                ]
                paths.append(_context_path(root, keys, context))
        if format_spec:
            paths.extend(_fstring_variable_paths(format_spec, context))
    return paths


def _media_columns_used(text, template_format, context, media_columns) -> list:
    """Media columns whose values a template reads, by the renderer's parser."""
    if template_format == TEMPLATE_FORMAT_FSTRING:
        paths = _fstring_variable_paths(text, context)
    elif template_format == TEMPLATE_FORMAT_MUSTACHE:
        paths = _mustache_variable_paths(text, context)
    elif template_format in (None, TEMPLATE_FORMAT_JINJA2):
        source, _, inlined = _inline_spaced_jinja2_variables(text, context)
        # A media column whose name has a space is not in the context, so it
        # is not inlined; its {{ name }} tag would not parse.
        spaced = {
            name.strip()
            for name in _JINJA2_VARIABLE_TAG.findall(source)
            if " " in name.strip()
        }
        paths = [(name,) for name in (*inlined, *sorted(spaced))]
        if not _media_columns_at(paths, media_columns):
            paths += _jinja2_variable_paths(source, context)
    else:
        # render_template rejects an unknown format.
        return []
    return _media_columns_at(paths, media_columns)


def _media_columns_at(paths, media_columns) -> list:
    """Media columns read by any of the paths (at or below the media value)."""

    def reads(path, media_path):
        return path[: len(media_path)] == media_path

    return [
        column
        for column in media_columns
        if any(reads(path, media_path) for path in paths for media_path in column.paths)
    ]


def _literal_speech_media_message(model_name, columns) -> str:
    columns = [column for column in columns if column is not None]
    if not columns:
        return (
            f'Text-to-speech model "{model_name}" reads the prompt aloud as text, '
            "so it cannot use media columns. Remove media column variables from "
            "the prompt."
        )
    if len(columns) == 1:
        return (
            f'Text-to-speech model "{model_name}" reads the prompt aloud as text, '
            f'so it cannot use the {columns[0].data_type} column "{columns[0].name}". '
            "Remove this variable from the prompt."
        )
    names = ", ".join(f'"{column.name}" ({column.data_type})' for column in columns)
    return (
        f'Text-to-speech model "{model_name}" reads the prompt aloud as text, '
        f"so it cannot use the media columns {names}. "
        "Remove these variables from the prompt."
    )


def _literal_speech_unreadable_message(model_name, error) -> str:
    return (
        f'Text-to-speech model "{model_name}" cannot read this prompt: its '
        f"template is invalid ({type(error).__name__}: {error}). Fix the template."
    )


class _LiteralSpeechMediaRead(BaseException):
    """
    A template read a media value on the literal speech lane.

    A BaseException, so no renderer can swallow it: chevron and Jinja filters
    catch ValueError, KeyError, AttributeError and Exception. It is converted
    to LiteralSpeechMediaError where the template is rendered.
    """

    def __init__(self, column=None):
        super().__init__(getattr(column, "name", ""))
        self.column = column


def _refuse_class_read(*args, **kwargs):
    raise _LiteralSpeechMediaRead()


class _LiteralSpeechMediaValueType(type):
    """
    Metaclass that refuses to show or expose the class.

    str.format and chevron can walk attributes (`{x.__class__.__init__...}`);
    the class's functions would reach this module's globals.
    """

    __getattribute__ = __str__ = __repr__ = __format__ = _refuse_class_read


class _LiteralSpeechMediaValue(metaclass=_LiteralSpeechMediaValueType):
    """
    Stands for a media column's value while a literal speech prompt renders.

    Reading any attribute (including __class__, so isinstance-based template
    tests too), turning it into text, or looking anything up in it raises
    _LiteralSpeechMediaRead. A template expression the parser check did not
    resolve still cannot speak a media value, drop it silently, or walk to
    Python internals.
    """

    __slots__ = ("_column",)

    def __init__(self, column):
        object.__setattr__(self, "_column", column)

    def _read(self, *args, **kwargs):
        raise _LiteralSpeechMediaRead(object.__getattribute__(self, "_column"))

    __getattribute__ = __setattr__ = __delattr__ = _read
    __str__ = __repr__ = __format__ = __bytes__ = _read
    __iter__ = __reversed__ = __len__ = __contains__ = __getitem__ = _read
    __bool__ = __int__ = __float__ = __index__ = __call__ = _read
    __add__ = __radd__ = __mul__ = __rmul__ = __mod__ = __rmod__ = _read
    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = __hash__ = _read


def _reject_media_value(value):
    """Reject at lookup boundaries, before identity tests can discard provenance."""
    if type(value) is _LiteralSpeechMediaValue:
        raise _LiteralSpeechMediaRead(object.__getattribute__(value, "_column"))
    return value


def _reject_contained_media(value, seen=None, *, allow_json_text=False):
    _reject_media_value(value)
    if allow_json_text and type(value) is JsonStr:
        return
    if type(value) not in (
        dict,
        JsonStr,
        list,
        tuple,
        type({}.values()),
        type({}.items()),
    ):
        return
    if seen is None:
        seen = set()
    if id(value) in seen:
        return
    seen.add(id(value))
    children = value.values() if type(value) in (dict, JsonStr) else value
    for child in children:
        _reject_contained_media(child, seen)


def _guard_media_result(value, *, allow_json_text=False):
    _reject_contained_media(value, allow_json_text=allow_json_text)
    if isinstance(value, Iterator):
        # Jinja assigns loop targets without getitem/getattr. Check lazy
        # results before handing an item (including a tuple) to the template.
        return (_guard_media_result(item) for item in value)
    return value


# These filters stringify a JsonStr's original text, never its mapping values.
# default/d can also return it unchanged; a subsequent structural operation
# must still inspect it. Do not exempt the type for all filters or for tests:
# items/dictsort expose the media children inserted into its mapping.
_JSON_TEXT_FILTERS = frozenset(
    {
        "string",
        "upper",
        "lower",
        "capitalize",
        "center",
        "title",
        "trim",
        "replace",
        "escape",
        "e",
        "forceescape",
        "safe",
        "striptags",
        "format",
        "wordcount",
        "urlize",
        "default",
        "d",
    }
)


def _guard_template_operation(operation, *, allow_json_text=False):
    # Keep Jinja's pass_context/pass_environment metadata via wraps. A filter
    # or identity test must not silently reduce a media-containing value to a
    # boolean, count, or default without ever coercing the media value.
    @wraps(operation)
    def guarded(*args, **kwargs):
        for value in (*args, *kwargs.values()):
            _reject_contained_media(value, allow_json_text=allow_json_text)
        return _guard_media_result(
            operation(*args, **kwargs), allow_json_text=allow_json_text
        )

    return guarded


class _MediaGuardedContext(Context):
    def resolve_or_missing(self, key):
        return _reject_media_value(super().resolve_or_missing(key))


class _MediaGuardedEnvironment(SandboxedEnvironment):
    context_class = _MediaGuardedContext

    def __init__(self):
        super().__init__()
        self.filters = {
            name: _guard_template_operation(
                operation, allow_json_text=name in _JSON_TEXT_FILTERS
            )
            for name, operation in self.filters.items()
        }
        self.tests = {
            name: _guard_template_operation(operation)
            for name, operation in self.tests.items()
        }

    def getattr(self, obj, attribute):
        return _reject_media_value(super().getattr(obj, attribute))

    def getitem(self, obj, argument):
        return _reject_media_value(super().getitem(obj, argument))

    def call(self, context, obj, *args, **kwargs):
        return _guard_media_result(super().call(context, obj, *args, **kwargs))


_literal_speech_jinja2_env = _MediaGuardedEnvironment()


def check_literal_speech_prompt(
    text, template_format, context, media_columns, model_name
):
    """
    Reject a literal text-to-speech prompt that uses a media column.

    The speech API reads the rendered text aloud, so a media column could only
    reach it as a generated label or as its URL. Variables the template reads,
    through filters, tests, lookups or formats, are found with the renderer's
    own parser; a template the parser cannot read is rejected rather than
    spoken as written. Reads this check does not resolve are caught while
    rendering (_LiteralSpeechMediaValue).
    """
    try:
        used = _media_columns_used(text, template_format, context, media_columns)
    except _LiteralSpeechMediaRead as read:
        used = [read.column]
    except Exception as e:
        raise LiteralSpeechMediaError(
            _literal_speech_unreadable_message(model_name, e)
        ) from e
    if used:
        raise LiteralSpeechMediaError(_literal_speech_media_message(model_name, used))


def check_literal_speech_messages(
    messages, context, media_columns, model_name, template_format
):
    """
    Check each message's text the way process_text_with_media renders it.

    On the literal speech lane no media column is in column_info, so the
    rendered text is the template after quote fixing and UUID sanitizing.
    """
    if template_format == "jinja":
        template_format = TEMPLATE_FORMAT_JINJA2
    for text in _message_texts(messages):
        check_literal_speech_prompt(
            sanitize_uuids_in_template(fix_double_quotes(text)),
            template_format,
            context,
            media_columns,
            model_name,
        )


def populate_placeholders(
    messages: list[dict],
    dataset_id,
    row_id,
    col_id,
    model_name,
    template_format=None,
    output_format=None,
    *,
    strict: bool = True,
    escape_mustache: bool = True,
):
    """Fill a prompt's placeholders with this row's values.

    A placeholder that has no value in this row (a missing or deleted column,
    a missing key, an index past the end of a list) renders as empty text in
    Mustache. Jinja and f-string templates refuse it; in Jinja, ``| default``
    or a condition makes a value optional.

    With ``strict`` (the default), a prompt that could not be prepared, or
    whose column values could not be read from the database, raises instead of
    being returned with its placeholders in it, and text inside a value that
    looks like a placeholder is kept as written. ``strict=False`` keeps the
    best-effort rendering for callers that only display the prompt.
    """
    literal_speech_media = []
    try:
        dataset = Dataset.objects.get(id=dataset_id)
        column_ids = dataset.column_order

        # Literal text-to-speech reads the prompt's text aloud, and today it
        # reads every message. A media column could only reach it as a
        # generated label or a URL, so on that lane media columns are left out
        # of the render context (never fetched) and a prompt that uses one is
        # rejected.
        literal_speech = is_literal_speech_run(
            model_name, output_format, dataset.organization_id
        )
        column_paths = []  # (name parts, sanitized id) of every column

        # Create context for Handlebars with proper nesting
        context: dict[str, Any] = {}
        column_info = {}  # For image handling

        # Collect column values
        for column_id in column_ids:
            try:
                if column_id != str(col_id):
                    column = Column.objects.get(id=column_id)
                    if literal_speech:
                        column_paths.append(
                            (column.name.split("."), sanitize_uuid_for_jinja(column_id))
                        )
                    media_value = None
                    if literal_speech and column.data_type in MEDIA_COLUMN_TYPES:
                        # Never fetched (no column_info). Its place in the
                        # context holds a value that refuses to become text, so
                        # any template read is rejected. An empty or missing
                        # cell is still a media column.
                        literal_speech_media.append(column)
                        media_value = _LiteralSpeechMediaValue(column)
                    cell = (
                        None
                        if media_value is not None
                        else Cell.objects.filter(
                            dataset=dataset, column=column, row__id=row_id
                        ).first()
                    )

                    if media_value is None:
                        if cell is None:
                            continue
                        # Store column info for image handling
                        column_info[column_id] = {
                            "value": cell.value if cell.value is not None else "",
                            "data_type": column.data_type,
                            "name": column.name,
                        }

                    # Build nested structure based on column name (e.g., account.name)
                    parts = column.name.split(".")
                    current: Any = context

                    # Determine the value to store - parse JSON for dot notation access.
                    # For any column with a JSON string value, parse it into a
                    # JsonStr dict so {{col.key}} works via Jinja attribute access
                    # while {{col}} still renders as the original JSON string.
                    cell_value: Any
                    if media_value is not None:
                        cell_value = media_value
                    else:
                        cell_value = (
                            cell.value
                            if cell is not None and cell.value is not None
                            else ""
                        )
                    if (
                        media_value is None
                        and cell_value
                        and isinstance(cell_value, str)
                    ):
                        from model_hub.utils.json_path_resolver import parse_json_safely

                        parsed_json, is_valid = parse_json_safely(cell_value)
                        if is_valid and isinstance(parsed_json, dict):
                            cell_value = JsonStr(parsed_json, cell_value)
                        elif (
                            is_valid
                            and isinstance(parsed_json, list)
                            and canonical_template_format(template_format)
                            == TEMPLATE_FORMAT_JINJA2
                            and _is_list_literal(cell_value)
                        ):
                            # Only parse lists for Jinja mode ({% for %} iteration).
                            # Mustache/default mode keeps the raw JSON string.
                            # Only text written as a list becomes one: repaired
                            # text such as "{{ 7*7 }}" stays as the user wrote it.
                            cell_value = parsed_json

                    # Create nested objects
                    for i, part in enumerate(parts):
                        if i == len(parts) - 1:
                            # Set the leaf value (parsed dict for JSON, string otherwise)
                            current[part] = cell_value
                        else:
                            if type(current) is _LiteralSpeechMediaValue:
                                # As for any non-dict value: skip the column.
                                raise TypeError(
                                    f"{column.name}: {part} is under a media column"
                                )
                            # Create intermediate objects if they don't exist
                            if part not in current:
                                current[part] = {}
                            current = current[part]

                    # Store at sanitized column_id level (hyphens -> underscores for Jinja2)
                    sanitized_col_id = sanitize_uuid_for_jinja(column_id)
                    context[sanitized_col_id] = cell_value
            except Exception as e:
                if strict and isinstance(e, (DatabaseError, InterfaceError)):
                    # The row may have a value: do not send a blank in its place.
                    logger.exception("prompt_column_read_failed")
                    raise PromptPreparationError() from None
                logger.exception(
                    f"Error processing column {column_id} ({column.name if 'column' in locals() else 'unknown'}): {e}"
                )
                continue

        # All named-field paths must exist before the first part is formatted.
        image_counter = 0
        prepared_texts = None
        prepared_text = None
        if literal_speech_media:
            # Check and render every message's text before any content
            # (inline media included) is processed.
            check_literal_speech_messages(
                messages,
                context,
                _literal_speech_media_columns(literal_speech_media, column_paths),
                model_name,
                template_format,
            )
        if template_format == TEMPLATE_FORMAT_FSTRING:
            prepared_texts = _prepare_named_texts(
                messages,
                column_info,
                context,
                image_counter,
            )
        if literal_speech_media:
            # Materialize every text result before processing any inline
            # media. Reuse those segments: a second render could mutate the
            # context and either speak different text or reject too late.
            prepared_text = iter(
                [
                    process_text_with_media(
                        text,
                        column_info,
                        context,
                        0,
                        model_name,
                        template_format=template_format,
                        prepared_texts=prepared_texts,
                        strict=strict,
                        escape_mustache=escape_mustache,
                        literal_speech=True,
                    )
                    for text in _message_texts(messages)
                ]
            )
        processed_messages = []
        for message in messages:
            content = message.get("content")
            processed_content = []

            if isinstance(content, list):
                processed_content = process_list_content(
                    content,
                    column_info,
                    context,
                    image_counter,
                    model_name,
                    template_format=template_format,
                    prepared_texts=prepared_texts,
                    strict=strict,
                    escape_mustache=escape_mustache,
                    literal_speech=bool(literal_speech_media),
                    prepared_text=prepared_text,
                )
            elif isinstance(content, str):
                processed_content = process_string_content(
                    content,
                    column_info,
                    context,
                    image_counter,
                    model_name,
                    template_format=template_format,
                    prepared_texts=prepared_texts,
                    strict=strict,
                    escape_mustache=escape_mustache,
                    literal_speech=bool(literal_speech_media),
                    prepared_text=prepared_text,
                )

            if not processed_content and template_format != TEMPLATE_FORMAT_FSTRING:
                if isinstance(content, str):
                    processed_content = [{"type": "text", "text": content}]
                elif isinstance(content, list):
                    processed_content = content

            # Preserve all message keys (name, tool_calls, tool_call_id, etc.)
            processed_messages.append({**message, "content": processed_content})

        return processed_messages

    except _LiteralSpeechMediaRead as read:
        raise LiteralSpeechMediaError(
            _literal_speech_media_message(model_name, [read.column])
        ) from None
    except UnresolvedPromptPlaceholdersError as error:
        logger.error(
            "template_placeholders_unresolved",
            count=len(error.placeholders),
            dataset_id=str(dataset_id),
            row_id=str(row_id),
            column_id=str(col_id),
        )
        raise UnresolvedPromptPlaceholdersError(
            _placeholder_display_names(error.placeholders, dataset_id)
        ) from None
    except TemplateRenderError as error:
        if literal_speech_media:
            raise LiteralSpeechMediaError(
                _literal_speech_unreadable_message(model_name, error)
            ) from error
        logger.error(
            "template_render_failed",
            category=error.category,
            dataset_id=str(dataset_id),
            row_id=str(row_id),
            column_id=str(col_id),
        )
        raise
    except ValueError:
        raise
    except Exception as error:  # noqa: BLE001 - retain non-format message recovery
        if literal_speech_media:
            # Never fall back to the original (unrendered) messages on the
            # literal speech lane: they would be read aloud as written.
            raise LiteralSpeechMediaError(
                _literal_speech_unreadable_message(model_name, error)
            ) from error
        if template_format == TEMPLATE_FORMAT_FSTRING:
            raise
        logger.error("message_processing_failed", category=type(error).__name__)
        if strict:
            # The original messages still hold their placeholders; never send them.
            raise PromptPreparationError() from None
        return messages


def process_list_content(
    content,
    column_info,
    context,
    image_counter,
    model_name,
    template_format=None,
    *,
    prepared_texts=None,
    strict=False,
    escape_mustache=True,
    literal_speech=False,
    prepared_text=None,
):
    """Process list-type content with proper media handling"""
    processed_content = []

    for item in content:
        if "text" in item:
            # Process text content with templates and media
            text_segments = (
                next(prepared_text)
                if prepared_text is not None
                else process_text_with_media(
                    item["text"],
                    column_info,
                    context,
                    image_counter,
                    model_name,
                    template_format=template_format,
                    prepared_texts=prepared_texts,
                    strict=strict,
                    escape_mustache=escape_mustache,
                    literal_speech=literal_speech,
                )
            )
            processed_content.extend(text_segments)
        else:
            # Handle other media types
            try:
                processed_content.append(handle_media(item, model_name))
            except MediaToolUnavailable:
                # The original audio_url item is not a provider input format.
                raise
            except Exception as e:
                logger.exception(f"Error handling media item: {e}")
                # Keep original item if processing fails
                processed_content.append(item)

    return processed_content


def process_string_content(
    content,
    column_info,
    context,
    image_counter,
    model_name,
    template_format=None,
    *,
    prepared_texts=None,
    strict=False,
    escape_mustache=True,
    literal_speech=False,
    prepared_text=None,
):
    """Process string-type content with proper media handling."""
    if prepared_text is not None:
        return next(prepared_text)
    return process_text_with_media(
        content,
        column_info,
        context,
        image_counter,
        model_name,
        template_format=template_format,
        prepared_texts=prepared_texts,
        strict=strict,
        escape_mustache=escape_mustache,
        literal_speech=literal_speech,
    )


@dataclass
class _PreparedText:
    text: str
    image_markers: dict = field(default_factory=dict)
    pdf_url: str = ""
    pdf_name: str = ""

    def prepare(self, column_info, image_counter):
        self.text = fix_double_quotes(self.text)

        # Replace image/audio placeholders with unique markers
        for col_id, info in column_info.items():
            if info["data_type"] in ["image", "audio"] and info["value"]:
                # Check for original UUID placeholder and column name placeholder
                placeholder = create_placeholder(col_id)
                alt_placeholder = create_placeholder(info["name"])

                for ph in [placeholder, alt_placeholder]:
                    if ph in self.text:
                        marker = (
                            f"__{info['data_type'].upper()}_MARKER_{uuid.uuid4()}__"
                        )
                        self.image_markers[marker] = {
                            "url": info["value"],
                            "counter": image_counter,
                            "type": info["data_type"],
                        }
                        self.text = self.text.replace(ph, marker)
                        image_counter += 1

            if info["data_type"] == "document" and info["value"]:
                # Check for original UUID placeholder and column name placeholder
                placeholder = create_placeholder(col_id)
                alt_placeholder = create_placeholder(info["name"])

                if placeholder in self.text or alt_placeholder in self.text:
                    self.pdf_url = info["value"]
                    self.pdf_name = info["name"]

                    # Replace both UUID and column name placeholders
                    self.text = self.text.replace(placeholder, self.pdf_name)
                    self.text = self.text.replace(alt_placeholder, self.pdf_name)

            # Handle multiple images (images data type)
            if info["data_type"] == "images" and info["value"]:
                try:
                    # Parse JSON array of image URLs
                    images_list = (
                        json.loads(info["value"])
                        if isinstance(info["value"], str)
                        else info["value"]
                    )
                    if not isinstance(images_list, list):
                        images_list = [images_list]

                    # Handle indexed syntax: {{column[0]}}, {{column[1]}}, etc.
                    for idx, img_url in enumerate(images_list):
                        indexed_patterns = [
                            f"{{{{{info['name']}[{idx}]}}}}",
                            f"{{{{{col_id}[{idx}]}}}}",
                        ]
                        for ph in indexed_patterns:
                            if ph in self.text:
                                marker = f"__IMAGE_MARKER_{uuid.uuid4()}__"
                                self.image_markers[marker] = {
                                    "url": img_url,
                                    "counter": image_counter,
                                    "type": "image",
                                }
                                self.text = self.text.replace(ph, marker)
                                image_counter += 1

                    # Handle full array syntax: {{column}} - include ALL images
                    placeholder = create_placeholder(col_id)
                    alt_placeholder = create_placeholder(info["name"])
                    for ph in [placeholder, alt_placeholder]:
                        if ph in self.text:
                            # Create markers for ALL images in array
                            all_markers = ""
                            for img_url in images_list:
                                marker = f"__IMAGE_MARKER_{uuid.uuid4()}__"
                                self.image_markers[marker] = {
                                    "url": img_url,
                                    "counter": image_counter,
                                    "type": "image",
                                }
                                all_markers += marker
                                image_counter += 1
                            self.text = self.text.replace(ph, all_markers)
                except json.JSONDecodeError:
                    logger.warning(
                        "Failed to parse images array for column %s",
                        col_id,
                    )

        self.text = sanitize_uuids_in_template(self.text)


def _message_texts(messages):
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            yield content
        elif isinstance(content, list):
            yield from (item["text"] for item in content if "text" in item)


def _prepare_named_texts(messages, column_info, context, image_counter):
    """Validate the exact templates that will be rendered after media substitution."""
    from tfc.utils.named_field_template import validate_named_fields

    prepared = {}
    for text in _message_texts(messages):
        if text not in prepared:
            part = _PreparedText(text)
            part.prepare(column_info, image_counter)
            try:
                validate_named_fields(part.text, context)
            except (KeyError, ValueError) as error:
                raise TemplateRenderError(type(error).__name__) from None
            prepared[text] = part
    return prepared


def process_text_with_media(
    text,
    column_info,
    context,
    image_counter,
    model_name,
    template_format=None,
    *,
    prepared_texts=None,
    strict=False,
    escape_mustache=True,
    literal_speech=False,
):
    """Process text content, handling both templates and media placeholders."""
    part = _PreparedText(text) if prepared_texts is None else prepared_texts[text]
    try:
        if prepared_texts is None:
            part.prepare(column_info, image_counter)
        # Render template using multi-format renderer
        # Map frontend format names to backend constants
        effective_format = template_format
        if effective_format == "jinja":
            effective_format = TEMPLATE_FORMAT_JINJA2
        try:
            # In Mustache, a placeholder without a value renders as empty text.
            processed_text = render_template(
                part.text,
                context,
                template_format=effective_format,
                escape_mustache=escape_mustache,
                literal_speech=literal_speech,
            )
        except _LiteralSpeechMediaRead as read:
            raise LiteralSpeechMediaError(
                _literal_speech_media_message(model_name, [read.column])
            ) from None
        except PromptRenderLimitError:
            if strict and effective_format in (None, "", TEMPLATE_FORMAT_JINJA2):
                # The bounded Jinja render reports a missing value as a size
                # limit. Name the value instead.
                render_template(
                    part.text,
                    context,
                    template_format=effective_format,
                    strict=True,
                )
            raise
        except Exception as error:  # noqa: BLE001 - renderers raise distinct errors
            if literal_speech:
                raise LiteralSpeechMediaError(
                    _literal_speech_unreadable_message(model_name, error)
                ) from error
            if template_format != TEMPLATE_FORMAT_FSTRING:
                # Jinja2 and Mustache text that does not parse is sent as written.
                raise
            raise TemplateRenderError(type(error).__name__) from None
        uuid_pattern = r"\{\{[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\}\}"
        # The template's own {{<column id>}} placeholders were sanitized before
        # rendering, so such text came from a value. Strict mode keeps it as
        # written.
        if not strict and re.search(uuid_pattern, processed_text, re.IGNORECASE):
            logger.warning("unreplaced_uuid_placeholders")
            processed_text = re.sub(
                uuid_pattern, "", processed_text, flags=re.IGNORECASE
            )
        # Process media markers and create segments
        if part.image_markers:
            return process_media_markers(processed_text, part.image_markers, model_name)
        else:
            response = []
            # No media, just return processed text
            if processed_text.strip():
                response.extend([{"type": "text", "text": processed_text}])
            else:
                response.extend([{"type": "text", "text": ""}])

            if part.pdf_url:
                response.append(
                    handle_media(
                        {
                            "type": "pdf_url",
                            "pdf_url": {
                                "url": part.pdf_url,
                                "pdf_name": part.pdf_name,
                                "file_name": part.pdf_name,
                            },
                        },
                        model_name,
                    )
                )

            return response
    except PromptRenderLimitError:
        raise
    except ValueError:
        raise
    except Exception as error:  # noqa: BLE001 - retain non-format media recovery
        if literal_speech:
            raise LiteralSpeechMediaError(
                _literal_speech_unreadable_message(model_name, error)
            ) from error
        if template_format == TEMPLATE_FORMAT_FSTRING:
            raise
        logger.error("text_media_processing_failed", category=type(error).__name__)
        response = [{"type": "text", "text": part.text}]
        if part.pdf_url:
            response.append(
                handle_media(
                    {
                        "type": "pdf_url",
                        "pdf_url": {
                            "url": part.pdf_url,
                            "pdf_name": part.pdf_name,
                            "file_name": part.pdf_name,
                        },
                    },
                    model_name,
                )
            )
        return response


def process_media_markers(text, image_markers, model_name):
    """Process media markers in text and create appropriate segments"""
    segments = []
    current_text = text

    # Sort markers by their position in the text to process them in order
    marker_positions = []
    for marker in image_markers:
        pos = current_text.find(marker)
        if pos != -1:
            marker_positions.append((pos, marker))

    # Sort by position
    marker_positions.sort(key=lambda x: x[0])

    # Process markers in order
    for _pos, marker in marker_positions:
        info = image_markers[marker]

        # Find the marker in current text
        marker_pos = current_text.find(marker)
        if marker_pos == -1:
            continue

        # Add text before marker
        text_before = current_text[:marker_pos]
        if text_before.strip():
            segments.append({"type": "text", "text": text_before})

        # Add media content
        if info["type"] == "image":
            if not litellm.utils.supports_vision(model=model_name):
                raise ValueError(f"Model {model_name} does not support image input.")
            segments.append(
                {
                    "type": "text",
                    "text": f"Image Input_{info['counter']} is given below:",
                }
            )
            try:
                # Convert image to base64
                segments.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": convert_image_from_url_to_base64(info["url"])
                        },
                    }
                )
            except Exception as e:
                logger.exception(f"Error converting image to base64: {e}")
                segments.append({"type": "image_url", "image_url": info["url"]})

        elif info["type"] == "audio":
            # Allow audio for models explicitly marked as audio (tts) or stt
            model_mode = get_model_mode(model_name)
            if model_mode not in (
                "audio",
                "stt",
                "tts",
            ) and not litellm.utils.supports_audio_input(model=model_name):
                raise ValueError(f"Model {model_name} does not support audio input.")
            segments.append(
                {
                    "type": "text",
                    "text": f"Audio Input_{info['counter']} is given below:",
                }
            )
            try:
                # SSRF-guarded: user-supplied URL; safe_fetch resolves + pins
                # IP and blocks private/link-local hosts before download.
                response = safe_fetch(info["url"], method="GET", timeout=120)
                response.raise_for_status()

                bytes_data = response.content
                encoded_string = base64.b64encode(bytes_data).decode("utf-8")
                audio_type = detect_audio_format(bytes_data)

                segments.append(
                    {
                        "type": "input_audio",
                        "input_audio": {"data": encoded_string, "format": audio_type},
                    }
                )
            except ValueError as e:
                raise e

            except Exception as e:
                logger.exception(f"Error processing audio from {info['url']}: {e}")
                # segments.append({
                #     "type": "input_audio",
                #     "input_audio": f"[Error loading audio from {info['url']}]"
                # })

        # Update current text to remaining part
        current_text = current_text[marker_pos + len(marker) :]

    # Add any remaining text
    if current_text.strip():
        segments.append({"type": "text", "text": current_text})

    return segments


class LitellmAPIView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def process_row(self, row, validated_data, dataset, column, request):
        # Call litellm with the validated data
        status = CellStatus.PASS.value
        try:
            messages = populate_placeholders(
                validated_data.get("messages"),
                dataset_id=dataset.id,
                row_id=row.id,
                col_id=column.id,
                model_name=validated_data.get("model"),
                output_format=validated_data.get("output_format"),
            )
            messages = remove_empty_text_from_messages(messages)

            organization = _request_organization(request)
            if organization is None:
                raise PermissionError("Organization context is required.")
            run_prompt = RunPrompt(
                model=validated_data.get("model"),
                organization_id=organization.id,
                messages=messages,
                temperature=validated_data.get("temperature"),
                frequency_penalty=validated_data.get("frequency_penalty"),
                presence_penalty=validated_data.get("presence_penalty"),
                max_tokens=validated_data.get("max_tokens"),
                top_p=validated_data.get("top_p"),
                response_format=validated_data.get("response_format"),
                tool_choice=validated_data.get("tool_choice"),
                tools=validated_data.get("tools"),
                output_format=validated_data.get("output_format"),
                run_prompt_config=validated_data.get("run_prompt_config"),
                workspace_id=dataset.workspace.id if dataset.workspace else None,
                dataset_id=str(dataset.id) if dataset else None,
                source="run_prompt",
            )

            response, value_info = run_prompt.litellm_response()
            value_info["reason"] = value_info.get("data", {}).get("response")

        except Exception as e:
            logger.exception(f"Error in processing the row: {str(e)}")
            error_message = get_specific_error_message(e)
            response = error_message
            value_info = {"reason": error_message}
            status = CellStatus.ERROR.value

        # Create a Cell object for each processed row
        Cell.objects.update_or_create(
            dataset=dataset,
            column=column,
            row=row,
            defaults={
                "value_infos": json.dumps(value_info) if value_info else json.dumps({}),
                "value": str(response),
                "status": status,
            },
        )

    @validated_request(
        request_serializer=LitellmSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from django.db import transaction

        from tfc.ee_gates import turing_oss_gate_response

        validated_data = request.validated_data

        gate_response = turing_oss_gate_response(validated_data.get("model"))
        if gate_response is not None:
            return gate_response

        # `validated_request` owns request-shape validation; from here the view
        # handles only domain execution errors.
        organization = _request_organization(request)
        organization_id = organization.id if organization else None
        model_name = validated_data.get("model")
        if model_name and not is_model_in_catalog(
            model_name, organization_id=organization_id
        ):
            return self._gm.bad_request(
                f"Model '{model_name}' is no longer available. "
                "Please update the column to use a supported model before running."
            )
        dataset = (
            _request_dataset_queryset(request)
            .filter(id=validated_data.get("dataset_id"))
            .first()
        )
        if not dataset:
            return self._gm.not_found("Dataset not found")
        try:
            tools = _resolve_tools_for_request(request, validated_data.get("tools"))
        except ValueError as e:
            return self._gm.bad_request(str(e))

        # Use transaction to ensure atomicity
        with transaction.atomic():
            run_prompter = RunPrompter.objects.create(
                name=validated_data.get("name"),
                model=validated_data.get("model"),
                organization=organization,
                messages=validated_data.get("messages"),
                temperature=validated_data.get("temperature"),
                frequency_penalty=validated_data.get("frequency_penalty"),
                presence_penalty=validated_data.get("presence_penalty"),
                max_tokens=validated_data.get("max_tokens"),
                top_p=validated_data.get("top_p"),
                response_format=validated_data.get("response_format"),
                tool_choice=validated_data.get("tool_choice"),
                output_format=validated_data.get("output_format"),
                dataset=dataset,
                workspace=dataset.workspace,
                concurrency=bounded_concurrency(validated_data.get("concurrency")),
                run_prompt_config=validated_data.get("run_prompt_config"),
                status=StatusType.NOT_STARTED.value,  # Start with NOT_STARTED
            )
            if tools:
                # Associate the tools with the RunPrompter instance
                run_prompter.tools.set(tools)

            run_prompter_id = str(run_prompter.id)

        # After transaction commits, trigger workflow and update status
        from model_hub.tasks.run_prompt import process_prompts_single

        try:
            # Set status to RUNNING before triggering workflow
            RunPrompter.objects.filter(
                id=run_prompter_id, updated_at=run_prompter.updated_at
            ).update(status=StatusType.RUNNING.value)

            result = process_prompts_single.apply_async(
                args=(
                    {
                        "type": "not_started",
                        "prompt_id": run_prompter_id,
                        "revision": run_prompter.updated_at.isoformat(),
                    },
                )
            )
            logger.info(
                "run_prompt_workflow_started",
                run_prompt_id=run_prompter_id,
                workflow_id=str(result.id) if result else "None",
            )
        except Exception as e:
            logger.exception(
                "run_prompt_workflow_start_failed",
                run_prompt_id=run_prompter_id,
                error=str(e),
            )
            # Dispatch may have succeeded before the response failed. Leave
            # this revision visible to its worker or the recovery sweep.
            return self._gm.internal_server_error_response(
                "Failed to start run prompt workflow"
            )

        return self._gm.success_response("success")


PENDING_CELL_MESSAGE = (
    "Run prompt was interrupted before this cell completed. Please rerun this cell."
)


def fail_pending_run_prompt_cells(run_prompt_ids, message=PENDING_CELL_MESSAGE) -> int:
    """Flip still-running cells of these prompts to ERROR; legacy "Running" matched because older reruns wrote the wrong enum."""
    return Cell.objects.filter(
        column__source=SourceChoices.RUN_PROMPT.value,
        column__source_id__in=[str(p) for p in run_prompt_ids],
        status__in=[CellStatus.RUNNING.value, StatusType.RUNNING.value],
        deleted=False,
    ).update(
        status=CellStatus.ERROR.value,
        value=message,
        value_infos=json.dumps({"reason": message}),
    )


def _persist_run_prompt_api_call_status(api_call_log_row, status):
    """Retry terminal status writes, then bypass model save hooks as a fallback."""
    api_call_pk = getattr(api_call_log_row, "pk", None)
    if api_call_pk is None:
        api_call_pk = getattr(api_call_log_row, "id", None)
    api_call_log_row.status = status
    for attempt in range(2):
        try:
            api_call_log_row.save(update_fields=["status"])
            return
        except Exception:
            logger.warning(
                "RunPrompts_api_call_status_save_failed",
                api_call_id=str(api_call_pk),
                status=status,
                attempt=attempt + 1,
                exc_info=True,
            )

    try:
        updated = (
            type(api_call_log_row).objects.filter(pk=api_call_pk).update(status=status)
        )
        if updated != 1:
            raise RuntimeError("API call row was not updated")
    except Exception as error:
        logger.exception(
            "RunPrompts_api_call_terminal_status_failed",
            api_call_id=str(api_call_pk),
            status=status,
        )
        raise RuntimeError("Unable to persist run-prompt API call status") from error


class RunPrompts:
    def __init__(self, run_prompt_id, run_token=None, fence=None, ownership_guard=None):
        self.run_prompt_id = run_prompt_id
        self.run_token = run_token  # identifies this run to owner-scoped cancel flags
        self._ownership_guard = ownership_guard
        self._fence = (
            fence  # threading.Event set by OwnershipLease when the lock is lost
        )
        self.run_prompt_model = None
        self.tools_config = []
        logger.info(
            "RunPrompts_init",
            run_prompt_id=str(run_prompt_id),
        )

    def load_run_prompt_id(self):
        """Load run_prompt_model based on ID."""
        logger.info(
            "RunPrompts_load_run_prompt_id_started",
            run_prompt_id=str(self.run_prompt_id),
        )
        try:
            self.run_prompt_model = RunPrompter.objects.get(id=self.run_prompt_id)
            logger.info(
                "RunPrompts_load_run_prompt_id_model_loaded",
                run_prompt_id=str(self.run_prompt_id),
                model=self.run_prompt_model.model,
                status=self.run_prompt_model.status,
            )
            tools = (
                self.run_prompt_model.tools.all()
            )  # This will give you the related Tools instances
            for tool in tools:
                self.tools_config.append(tool.as_openai_tool())
            logger.info(
                "RunPrompts_load_run_prompt_id_tools_loaded",
                run_prompt_id=str(self.run_prompt_id),
                tools_count=len(self.tools_config),
            )
        except ObjectDoesNotExist:
            logger.error(
                "RunPrompts_load_run_prompt_id_not_found",
                run_prompt_id=str(self.run_prompt_id),
            )
            raise ValueError("Invalid run prompt ID or  does not exist.")  # noqa: B904

    def run_prompt(self, edit_mode=False, row_ids=None):
        try:
            self.load_run_prompt_id()

            # Capture updated_at at start to detect if prompt was edited during processing
            start_updated_at = self.run_prompt_model.updated_at

            with self._write_guard():
                if self._fenced():
                    raise OwnershipLostError(str(self.run_prompt_id))
                dataset = Dataset.objects.filter(
                    id=self.run_prompt_model.dataset.id
                ).get()
                self.is_editing = True if edit_mode else False

                if not self.is_editing:
                    column_order = dataset.column_order
                    column, created = create_run_prompt_column(
                        dataset=dataset,
                        source_id=self.run_prompt_id,
                        name=self.run_prompt_model.name,
                        output_format=self.run_prompt_model.output_format,
                        response_format=self.run_prompt_model.response_format,
                    )
                    if created:
                        column_order.append(str(column.id))
                        dataset.column_order = column_order
                        dataset.save()
                elif self.is_editing:
                    column = Column.objects.filter(
                        source_id=self.run_prompt_id,
                        dataset=self.run_prompt_model.dataset,
                    ).get()
                    # Update column data_type in case response_format changed
                    update_column_for_rerun(
                        column=column,
                        output_format=self.run_prompt_model.output_format,
                        response_format=self.run_prompt_model.response_format,
                        status=None,  # Don't change status here
                    )

            rows = Row.objects.filter(
                dataset_id=self.run_prompt_model.dataset.id, deleted=False
            )
            if row_ids is not None:
                queued_row_ids = getattr(self.run_prompt_model, "queued_row_ids", None)
                rows = rows.filter(id__in=queued_row_ids or row_ids)
            rows = rows.order_by("order")

            # Execute with a maximum of 5 threads
            # Wrap process_row with OTel context propagation for thread safety
            # This ensures trace context flows from Temporal activity into thread pool workers
            wrapped_process_row = wrap_for_thread(self.process_row)

            with ThreadPoolExecutor(
                max_workers=bounded_concurrency(self.run_prompt_model.concurrency)
            ) as executor:
                futures = [
                    executor.submit(wrapped_process_row, row, column) for row in rows
                ]

                # Ensure all futures complete
                declined_rows = 0
                for future in as_completed(futures):
                    # This will raise exceptions if any occurred in a thread.
                    # True means the usage limiter declined the row.
                    if future.result() is True:
                        declined_rows += 1

            # A run whose every row the usage limiter declined did not succeed.
            all_rows_declined = bool(futures) and declined_rows == len(futures)

            if self._fenced():
                # Ownership lapsed: whoever reclaimed owns the status; fail this attempt so Temporal retries if nobody did.
                raise OwnershipLostError(str(self.run_prompt_id))

            with self._write_guard():
                # Check if prompt was edited during processing by comparing updated_at
                # This prevents this workflow from overwriting status when a new workflow was started
                current_prompt = (
                    RunPrompter.objects.filter(id=self.run_prompt_id)
                    .values("status", "updated_at")
                    .first()
                )

                if not current_prompt:
                    logger.warning(
                        f"run_prompt {self.run_prompt_id} was deleted during processing"
                    )
                    return

                current_status = current_prompt["status"]
                current_updated_at = current_prompt["updated_at"]

                # Only set COMPLETED (FAILED when every row was declined) if:
                # 1. Status is still RUNNING
                # 2. updated_at hasn't changed (no edit happened during processing)
                if (
                    current_status == StatusType.RUNNING.value
                    and current_updated_at == start_updated_at
                ):
                    if self._fenced():
                        raise OwnershipLostError(str(self.run_prompt_id))
                    from model_hub.tasks.run_prompt import run_prompt_tracker

                    cancellation = run_prompt_tracker.get_cancel_request(
                        self.run_prompt_id, self.run_token, strict=True
                    )
                    if cancellation is not None:
                        # An unchanged config timestamp does not mean no replacement
                        # exists: both jobs may have been queued before either began.
                        if cancellation.get("replacement") is True:
                            return
                        if self._fenced():
                            raise OwnershipLostError(str(self.run_prompt_id))
                        RunPrompter.objects.filter(id=self.run_prompt_id).update(
                            status=StatusType.FAILED.value
                        )
                        fail_pending_run_prompt_cells([self.run_prompt_id])
                    else:
                        if all_rows_declined:
                            logger.warning(
                                "RunPrompts_run_prompt_usage_declined",
                                run_prompt_id=str(self.run_prompt_id),
                                declined_rows=declined_rows,
                            )
                        RunPrompter.objects.filter(id=self.run_prompt_id).update(
                            status=(
                                StatusType.FAILED.value
                                if all_rows_declined
                                else StatusType.COMPLETED.value
                            )
                        )
                else:
                    # Either status changed or prompt was edited during processing
                    # Don't overwrite - let the new workflow handle final status
                    logger.info(
                        f"run_prompt {self.run_prompt_id} was modified during processing "
                        f"(status={current_status}, updated_at changed={current_updated_at != start_updated_at}). "
                        "Not setting to COMPLETED."
                    )

        except (OwnershipLostError, PromptSupersededError, RedisError):
            raise
        except Exception as e:
            if self._fenced():
                # A row failed while ownership lapsed; the status is the reclaiming run's to write, not ours.
                raise OwnershipLostError(str(self.run_prompt_id)) from e
            # Set status to FAILED so it doesn't get stuck in RUNNING
            logger.exception(f"run_prompt failed for {self.run_prompt_id}: {e}")
            try:
                with self._write_guard():
                    # Check current state before setting FAILED
                    current_prompt = (
                        RunPrompter.objects.filter(id=self.run_prompt_id)
                        .values("status", "updated_at")
                        .first()
                    )

                    if not current_prompt:
                        logger.warning(f"run_prompt {self.run_prompt_id} was deleted")
                        raise

                    current_status = current_prompt["status"]
                    current_updated_at = current_prompt["updated_at"]

                    # Only set FAILED if:
                    # 1. Status is still RUNNING
                    # 2. updated_at hasn't changed (if we captured it)
                    should_set_failed = current_status == StatusType.RUNNING.value
                    if should_set_failed and "start_updated_at" in dir():
                        should_set_failed = current_updated_at == start_updated_at

                    if should_set_failed:
                        RunPrompter.objects.filter(id=self.run_prompt_id).update(
                            status=StatusType.FAILED.value
                        )
                        fail_pending_run_prompt_cells([self.run_prompt_id])
                    else:
                        # Prompt was modified during processing - don't overwrite with FAILED
                        logger.info(
                            f"run_prompt {self.run_prompt_id} was modified during failed execution "
                            f"(status={current_status}). Not setting to FAILED."
                        )
            except (OwnershipLostError, PromptSupersededError, RedisError):
                raise
            except Exception:
                logger.exception(
                    "run_prompt_failure_status_not_written",
                    run_prompt_id=str(self.run_prompt_id),
                )
            raise

    def _write_guard(self):
        if self._ownership_guard is None:
            return nullcontext()
        return self._ownership_guard(self._loaded_model().updated_at)

    def _loaded_model(self):
        """The prompt this run loaded; guarded writes never run before it loads."""
        if self.run_prompt_model is None:
            raise ValueError("Run prompt is not loaded")
        return self.run_prompt_model

    def _cell_was_processed(self, row, column):
        cell = Cell.objects.filter(
            dataset=self.run_prompt_model.dataset,
            column=column,
            row=row,
            deleted=False,
            status__in=[CellStatus.PASS.value, CellStatus.ERROR.value],
            value__isnull=False,
            updated_at__gte=self._loaded_model().updated_at,
        ).first()
        return cell is not None

    def _save_result(
        self, row, column, response, value_info, status, fingerprints=None
    ):
        with self._write_guard():
            if self._fenced():
                raise OwnershipLostError(str(self.run_prompt_id))
            cell = (
                Cell.objects.filter(
                    dataset=self.run_prompt_model.dataset,
                    column=column,
                    row=row,
                    deleted=False,
                )
                .order_by("created_at", "id")
                .first()
            )
            info = value_info or {}
            usage = info.get("metadata", {}).get("usage", {})
            fields = {
                "value": str(response),
                "value_infos": json.dumps(info),
                "status": status,
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "response_time": info.get("metadata", {}).get("response_time"),
            }
            if cell is None:
                cell = Cell.objects.create(
                    dataset=self.run_prompt_model.dataset,
                    column=column,
                    row=row,
                    **fields,
                )
            else:
                for name, value in fields.items():
                    setattr(cell, name, value)
                cell.save()
            if fingerprints:
                self._save_fingerprints(column, fingerprints)
            logger.info(
                "cell_saved",
                cell_id=str(cell.id),
                row_id=str(row.id),
                run_prompt_id=str(self.run_prompt_id),
                status=status,
            )

    def _row_fingerprints(self, row, column):
        """Hash the row's inputs before the provider call; None if unavailable."""
        try:
            return input_fingerprints(column, [str(row.id)])
        except Exception:
            # No stored fingerprint only means the row counts as changed later.
            logger.exception(
                "RunPrompts_input_fingerprint_failed",
                run_prompt_id=str(self.run_prompt_id),
                row_id=str(row.id),
            )
            return None

    def _save_fingerprints(self, column, fingerprints):
        """Record the inputs of a written output without risking the write."""
        try:
            with transaction.atomic():
                save_fingerprints(column, fingerprints)
        except Exception:
            logger.exception(
                "RunPrompts_input_fingerprint_save_failed",
                run_prompt_id=str(self.run_prompt_id),
                column_id=str(column.id),
            )

    def _fenced(self) -> bool:
        """True once OwnershipLease reports the lock is gone."""
        return self._fence is not None and self._fence.is_set()

    def _should_stop(self) -> bool:
        """True if ownership was lost (local fence) or a cancel aimed at this run exists; Redis errors count as no."""
        if self._fenced():
            return True
        # Local import: tasks.run_prompt imports this module.
        from model_hub.tasks.run_prompt import run_prompt_tracker

        try:
            return run_prompt_tracker.should_cancel(
                self.run_prompt_id, run_token=self.run_token
            )
        except Exception:
            return False

    def process_row(self, row, column, edit_mode=False):
        api_call_log_row = None
        api_call_started = False
        api_call_succeeded = False
        usage_declined = False
        row_id = str(row.id)
        if self._should_stop():
            # Skip the LLM call; the run that requested the cancel will redo this cell.
            logger.info(
                "RunPrompts_process_row_skipped_cancelled",
                run_prompt_id=str(self.run_prompt_id),
                row_id=row_id,
            )
            return
        logger.info(
            "RunPrompts_process_row_started",
            run_prompt_id=str(self.run_prompt_id),
            row_id=row_id,
            column_id=str(column.id),
            edit_mode=edit_mode,
        )
        try:
            if self._ownership_guard is not None:
                with self._write_guard():
                    if self._cell_was_processed(row, column):
                        return
            fingerprints = self._row_fingerprints(row, column)
            # Call litellm with the validated data
            if edit_mode:
                self.is_editing = True
            status = CellStatus.PASS.value
            is_llm_error = False
            try:
                logger.info(
                    "RunPrompts_process_row_validating_api_call",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                if log_and_deduct_cost_for_api_request is not None:
                    try:
                        api_call_config = {"reference_id": str(self.run_prompt_id)}
                        api_call_log_row = log_and_deduct_cost_for_api_request(
                            self.run_prompt_model.organization,
                            APICallTypeChoices.DATASET_RUN_PROMPT.value,
                            config=api_call_config,
                            workspace=row.dataset.workspace,
                        )
                        logger.info(
                            "RunPrompts_process_row_api_call_logged",
                            run_prompt_id=str(self.run_prompt_id),
                            row_id=row_id,
                            api_call_log_row_id=(
                                str(api_call_log_row.id) if api_call_log_row else None
                            ),
                        )
                    except Exception as api_err:
                        logger.error(
                            "RunPrompts_process_row_api_call_validation_error",
                            run_prompt_id=str(self.run_prompt_id),
                            row_id=row_id,
                            error=str(api_err),
                        )
                        raise ValueError("Error in API call validation")  # noqa: B904
                    if not api_call_log_row:
                        logger.error(
                            "RunPrompts_process_row_api_call_log_row_none",
                            run_prompt_id=str(self.run_prompt_id),
                            row_id=row_id,
                        )
                        raise ValueError("Error in API call validation")
                    elif (
                        api_call_log_row.status
                        == APICallStatusChoices.RATE_LIMITED.value
                    ):
                        # The usage limiter declined this row: nothing is sent
                        # to the model and nothing is charged.
                        raise UsageLimitDeclined(api_call_log_row.status)
                    elif (
                        api_call_log_row.status != APICallStatusChoices.PROCESSING.value
                    ):
                        error_message = get_error_for_api_status(
                            api_call_log_row.status
                        )
                        logger.error(
                            "RunPrompts_process_row_api_call_status_invalid",
                            run_prompt_id=str(self.run_prompt_id),
                            row_id=row_id,
                            status=api_call_log_row.status,
                            error_message=error_message,
                        )
                        raise ValueError(error_message)
                    api_call_started = True

                logger.info(
                    "RunPrompts_process_row_populating_placeholders",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                messages = populate_placeholders(
                    self.run_prompt_model.messages,
                    dataset_id=self.run_prompt_model.dataset.id,
                    row_id=row.id,
                    col_id=column.id,
                    model_name=self.run_prompt_model.model,
                    template_format=resolve_prompt_template_format(
                        self.run_prompt_model.run_prompt_config
                    ),
                    output_format=getattr(self.run_prompt_model, "output_format", None),
                )
                messages = remove_empty_text_from_messages(messages)
                logger.info(
                    "RunPrompts_process_row_placeholders_populated",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    message_count=len(messages),
                )

                logger.info(
                    "RunPrompts_process_row_creating_run_prompt",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    model=self.run_prompt_model.model,
                )

                run_prompt = RunPrompt(
                    model=self.run_prompt_model.model,
                    organization_id=self.run_prompt_model.organization.id,
                    messages=messages,
                    temperature=self.run_prompt_model.temperature,
                    frequency_penalty=self.run_prompt_model.frequency_penalty,
                    presence_penalty=self.run_prompt_model.presence_penalty,
                    max_tokens=None,  # Let run_prompt_config handle this
                    top_p=self.run_prompt_model.top_p,
                    response_format=self.run_prompt_model.response_format,
                    tool_choice=self.run_prompt_model.tool_choice,
                    tools=self.tools_config,
                    output_format=self.run_prompt_model.output_format,
                    run_prompt_config=self.run_prompt_model.run_prompt_config,
                    workspace_id=(
                        self.run_prompt_model.dataset.workspace.id
                        if self.run_prompt_model
                        and self.run_prompt_model.dataset
                        and self.run_prompt_model.dataset.workspace
                        else None
                    ),
                    dataset_id=(
                        str(self.run_prompt_model.dataset.id)
                        if self.run_prompt_model and self.run_prompt_model.dataset
                        else None
                    ),
                    run_id=str(self.run_prompt_id) if self.run_prompt_id else None,
                    source="run_prompt",
                )
                is_llm_error = True
                logger.info(
                    "RunPrompts_process_row_calling_litellm_response",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                response, value_info = run_prompt.litellm_response()
                logger.info(
                    "RunPrompts_process_row_litellm_response_received",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    response_length=len(str(response)) if response else 0,
                )
                if _is_empty_run_prompt_response(response, value_info):
                    logger.warning(
                        "RunPrompts_process_row_empty_response",
                        run_prompt_id=str(self.run_prompt_id),
                        row_id=row_id,
                    )
                    if not isinstance(value_info, dict):
                        value_info = {}
                    response = EMPTY_RUN_PROMPT_RESPONSE_ERROR
                    value_info["reason"] = EMPTY_RUN_PROMPT_RESPONSE_ERROR
                    status = CellStatus.ERROR.value
                else:
                    value_info["reason"] = value_info.get("data", {}).get("response")

            except UsageLimitDeclined as declined:
                logger.warning(
                    "RunPrompts_process_row_usage_declined",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    status=declined.status,
                )
                response = str(declined)
                value_info = {
                    "reason": str(declined),
                    "error_code": declined.error_code,
                }
                status = CellStatus.ERROR.value
                usage_declined = True
            except TemplateRenderError as error:
                response = str(error)
                value_info = {"reason": response}
                status = CellStatus.ERROR.value
            except Exception as e:  # noqa: BLE001 - record row execution failures
                logger.exception(
                    "RunPrompts_process_row_error",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    error=str(e),
                    is_llm_error=is_llm_error,
                )
                error_message = get_specific_error_message(e, is_llm_error)
                logger.error(
                    "RunPrompts_process_row_error_message",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                    error_message=error_message,
                )
                response = str(e)
                value_info = {"reason": error_message}
                status = CellStatus.ERROR.value

            if self._should_stop():
                # Ownership lost or cancelled during the LLM call: another run owns this cell now, don't write it.
                logger.warning(
                    "RunPrompts_process_row_cell_write_fenced",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                return

            self._save_result(
                row, column, response, value_info, status, fingerprints=fingerprints
            )
            if (
                api_call_started
                and api_call_log_row is not None
                and status == CellStatus.PASS.value
            ):
                _persist_run_prompt_api_call_status(
                    api_call_log_row, APICallStatusChoices.SUCCESS.value
                )
                api_call_succeeded = True

            logger.info(
                "RunPrompts_process_row_completed",
                run_prompt_id=str(self.run_prompt_id),
                row_id=row_id,
                status=status,
            )
        except Exception as e:
            logger.exception(
                "RunPrompts_process_row_fatal_error",
                run_prompt_id=str(self.run_prompt_id),
                row_id=row_id,
                error=str(e),
            )
            raise
        finally:
            try:
                if (
                    api_call_started
                    and not api_call_succeeded
                    and api_call_log_row is not None
                ):
                    _persist_run_prompt_api_call_status(
                        api_call_log_row, APICallStatusChoices.ERROR.value
                    )
            finally:
                logger.info(
                    "RunPrompts_process_row_cleanup",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                close_old_connections()

        if api_call_succeeded and api_call_log_row is not None:
            event_key = (
                getattr(api_call_log_row, "log_id", None)
                or getattr(api_call_log_row, "pk", None)
                or getattr(api_call_log_row, "id", None)
            )
            usage_event_id = str(event_key or uuid.uuid4())

            # Read here: the callback runs after the commit and should not query.
            usage_workspace_id = getattr(self.run_prompt_model, "workspace_id", None)
            if not usage_workspace_id:
                try:
                    usage_workspace_id = self.run_prompt_model.dataset.workspace_id
                except Exception:  # noqa: BLE001 - a saved row must not fail on this
                    usage_workspace_id = None

            def emit_usage():
                try:
                    try:
                        from ee.usage.schemas.events import UsageEvent
                        from ee.usage.services.emitter import emit
                    except ImportError:
                        return

                    emit(
                        UsageEvent(
                            event_id=usage_event_id,
                            org_id=str(self.run_prompt_model.organization.id),
                            event_type=APICallTypeChoices.DATASET_RUN_PROMPT.value,
                            properties={
                                "source": "dataset_run_prompt",
                                "source_id": str(self.run_prompt_id),
                                "workspace_id": str(usage_workspace_id or ""),
                            },
                        )
                    )
                except Exception:
                    # A metering outage must not roll back or rerun a saved result.
                    logger.exception(
                        "RunPrompts_process_row_usage_event_failed",
                        run_prompt_id=str(self.run_prompt_id),
                        row_id=row_id,
                    )

            # Also honor any enclosing transaction: rolled-back cells are not usage.
            transaction.on_commit(emit_usage)

        # True tells the caller the usage limiter declined this row.
        return usage_declined

    def empty_column(self, column):
        cells = Cell.objects.filter(
            dataset=self.run_prompt_model.dataset,
            column=column,
            deleted=False,
            row__deleted=False,
        ).all()

        for cell in cells:
            cell.value = ""  # Empty string instead of None since it's a TextField
            cell.value_infos = json.dumps({})  # Default empty list for JSONField
            cell.status = CellStatus.RUNNING.value
            cell.save()


class AddRunPromptColumnResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    column_id = serializers.UUIDField()
    run_prompt_id = serializers.UUIDField()


class AddRunPromptColumnResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AddRunPromptColumnResultSerializer()


_PROMPT_SETTINGS = (
    "temperature",
    "frequency_penalty",
    "presence_penalty",
    "max_tokens",
    "top_p",
)


def _with_agent_prompt_settings(request, config, stored=None):
    """``config`` with its own ``temperature``, ``max_tokens``, ... in use.

    The run reads these only from ``run_prompt_config``. An agent (MCP or in-app)
    writes them where the schema documents them, beside ``model``. Other callers keep
    their answer: released SDKs send defaults there that nobody chose. ``stored`` is
    the saved ``run_prompt_config`` that a partial edit adds to.
    """
    if not getattr(request, "mcp_response", False):
        return config
    nested = config.get("run_prompt_config")
    settings = {
        key: config[key]
        for key in _PROMPT_SETTINGS
        if config.get(key) is not None and (nested or {}).get(key) is None
    }
    if not settings:
        return config
    base = (stored or {}) if nested is None else nested
    return {**config, "run_prompt_config": {**base, **settings}}


class AddRunPromptColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AddRunPromptSerializer,
        responses={
            200: AddRunPromptColumnResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        from django.db import transaction

        try:
            validated_data = request.validated_data
            dataset_id = validated_data["dataset_id"]
            name = validated_data["name"]
            # This is now a validated dict from PromptConfigSerializer
            config = _with_agent_prompt_settings(request, validated_data["config"])
            run_prompt_config = config.get("run_prompt_config", {})

            # Get dataset and enforce organization isolation
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            try:
                dataset = Dataset.objects.get(id=dataset_id)
            except Dataset.DoesNotExist:
                return self._gm.not_found("Dataset not found")

            if dataset.organization_id != organization.id:
                return self._gm.not_found("Dataset not found")

            if Column.objects.filter(
                name=name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            model_name = config.get("model")
            if model_name and not is_model_in_catalog(
                model_name, organization_id=organization.id
            ):
                return self._gm.bad_request(
                    f"Model '{model_name}' is no longer available. "
                    "Please select a supported model."
                )

            try:
                tools = _resolve_tools_for_request(request, config.get("tools"))
            except ValueError as e:
                return self._gm.bad_request(str(e))

            # Without these every row fails, and an agent would only see that later.
            # Other callers may add the column first and fill it in with an edit.
            for_agent = getattr(request, "mcp_response", False)
            if for_agent and not (config.get("model") or "").strip():
                return self._gm.bad_request(
                    "config.model is required: the model that writes the answers, "
                    "for example gpt-4o-mini."
                )
            if for_agent and not config.get("messages"):
                return self._gm.bad_request(
                    "config.messages is required, for example "
                    '[{"role": "user", "content": "Answer: {{question}}"}].'
                )

            output_format = config.get("output_format") or "string"
            messages = config.get("messages", [])
            if output_format != "audio":
                messages = remove_empty_text_from_messages(messages)

            # Use transaction to ensure atomicity of all DB operations
            # Create with NOT_STARTED first, then set RUNNING only after workflow starts
            with transaction.atomic():
                run_prompter = RunPrompter.objects.create(
                    name=name,
                    model=config.get(
                        "model", ""
                    ),  # Add default values for potentially None fields
                    organization=organization,
                    messages=messages,  # Default empty message
                    temperature=run_prompt_config.get("temperature"),
                    frequency_penalty=run_prompt_config.get("frequency_penalty"),
                    presence_penalty=run_prompt_config.get("presence_penalty"),
                    max_tokens=run_prompt_config.get("max_tokens"),
                    top_p=run_prompt_config.get("top_p"),
                    response_format=config.get("response_format"),
                    tool_choice=config.get("tool_choice"),
                    output_format=output_format,
                    dataset=dataset,
                    run_prompt_config=run_prompt_config,
                    concurrency=bounded_concurrency(config.get("concurrency", 5)),
                    status=StatusType.NOT_STARTED.value,  # Start with NOT_STARTED
                )
                column_order = dataset.column_order

                column, created = create_run_prompt_column(
                    dataset=dataset,
                    source_id=run_prompter.id,
                    name=run_prompter.name,
                    output_format=run_prompter.output_format,
                    response_format=run_prompter.response_format,
                )
                if created:
                    column_order.append(str(column.id))
                    dataset.column_order = column_order
                    dataset.save()

                if tools:
                    run_prompter.tools.set(tools)

                run_prompter_id = str(run_prompter.id)
                column_id = str(column.id)

            # After transaction commits, trigger workflow and update status
            from model_hub.tasks.run_prompt import process_prompts_single

            try:
                # Set status to RUNNING before triggering workflow
                RunPrompter.objects.filter(
                    id=run_prompter_id, updated_at=run_prompter.updated_at
                ).update(status=StatusType.RUNNING.value)

                result = process_prompts_single.apply_async(
                    args=(
                        {
                            "type": "not_started",
                            "prompt_id": run_prompter_id,
                            "revision": run_prompter.updated_at.isoformat(),
                        },
                    )
                )
                logger.info(
                    "run_prompt_workflow_started",
                    run_prompt_id=run_prompter_id,
                    workflow_id=str(result.id) if result else "None",
                )
            except Exception as e:
                logger.exception(
                    "run_prompt_workflow_start_failed",
                    run_prompt_id=run_prompter_id,
                    error=str(e),
                )
                # Dispatch may have succeeded before the response failed. Leave
                # this revision visible to its worker or the recovery sweep.
                return self._gm.internal_server_error_response(
                    "Failed to start run prompt workflow"
                )

            return self._gm.success_response(
                {
                    "message": "Run prompt column added successfully",
                    "column_id": column_id,
                    "run_prompt_id": run_prompter_id,
                }
            )

        except Exception as e:
            traceback.print_exc()
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in adding run prompt column: {error_message}")
            return self._gm.internal_server_error_response(error_message)


PREVIEW_RUN_PROMPT_DEFAULT_TIMEOUT_SECONDS = 280.0


def _preview_total_timeout(value: str | None) -> float:
    """Seconds one preview request may take: a positive number, else the default."""
    try:
        seconds = float(value or 0)
    except ValueError:
        return PREVIEW_RUN_PROMPT_DEFAULT_TIMEOUT_SECONDS
    if math.isfinite(seconds) and seconds > 0:
        return seconds
    return PREVIEW_RUN_PROMPT_DEFAULT_TIMEOUT_SECONDS


# All rows of one preview share this time, and one row of a chat model may use
# all of it. Image and speech models keep the time and the repeats of their own
# handler; no further row starts once the time is used. Behind a proxy with a
# shorter request limit, set the variable just under that limit.
PREVIEW_RUN_PROMPT_TOTAL_TIMEOUT_SECONDS = _preview_total_timeout(
    os.getenv("PREVIEW_RUN_PROMPT_TOTAL_TIMEOUT_SECONDS")
)
PREVIEW_RUN_PROMPT_MIN_ROW_TIMEOUT_SECONDS = 1.0
# Waits before a chat row the provider turned away at once is sent again.
PREVIEW_RUN_PROMPT_RETRY_WAITS_SECONDS = (1.0, 2.0)
PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE = (
    "Error: Preview timed out before this row could complete. "
    "Try testing fewer rows or a faster model. Running the column waits longer."
)


def _preview_monotonic() -> float:
    return time.monotonic()


def _preview_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _is_short_provider_refusal(error: BaseException) -> bool:
    """Whether the provider answered with a rate limit or a server error.

    A call that used up its time is never one.
    """
    refused = False
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, (openai.APITimeoutError, TimeoutError)):
            return False
        if isinstance(current, openai.APIStatusError) and current.status_code in (
            429,
            500,
            502,
            503,
            504,
        ):
            refused = True
        current = current.__cause__
    return refused


class PreviewRunPromptColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=PreviewRunPromptSerializer,
        responses={
            200: RunPromptColumnPreviewResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            dataset_id = validated_data["dataset_id"]
            config = validated_data["config"]

            first_n_rows = validated_data.get("first_n_rows")
            orders = list(
                Row.objects.filter(dataset_id=dataset_id, deleted=False)
                .order_by("order")
                .values_list("order", flat=True)
            )
            if first_n_rows:
                row_indices = orders[:first_n_rows]
            else:
                row_indices = []
                for index in validated_data["row_indices"]:
                    if 0 <= index - 1 < len(orders):
                        row_indices.append(orders[index - 1])

            # Get dataset and selected rows
            dataset = Dataset.objects.filter(id=dataset_id, deleted=False).first()

            # Enforce organization isolation
            if not dataset:
                return self._gm.not_found("Dataset not found")
            organization = _request_organization(request)
            if organization is None or dataset.organization_id != organization.id:
                return self._gm.not_found("Dataset not found")

            rows = list(
                Row.objects.filter(
                    dataset_id=dataset_id, order__in=row_indices, deleted=False
                ).order_by("order")
            )

            if not rows:
                return self._gm.bad_request(get_error_message("ROW_INDICES_NOT_EXIST"))

            try:
                tools = _resolve_tools_for_request(request, config.get("tools"))
            except ValueError as e:
                return self._gm.bad_request(str(e))
            tools_config = [tool.as_openai_tool() for tool in tools]

            rf = config.get("response_format")
            if rf and not isinstance(rf, dict):
                try:
                    uuid.UUID(rf, version=4)
                    rf = UserResponseSchema.objects.get(id=rf)
                    rf = rf.schema
                except Exception:
                    pass

            # Use the execution scope, including custom-model credentials and
            # workspace-over-organization precedence. Reject missing credentials
            # before executing any rows; later failures must preserve completed work.
            organization_id = dataset.organization_id
            workspace_id = dataset.workspace_id
            model_manager = LiteLLMModelManager(
                config.get("model", ""),
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            provider = model_manager.get_provider(
                model_name=config.get("model", ""),
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            try:
                model_manager.get_api_key(
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    provider=provider,
                )
            except (InvalidProviderKeyError, InvalidCustomModelKeyError):
                raise
            except MissingProviderKeyError as missing_key_err:
                if (
                    not organization_id
                    or config.get("output_format", "string") == "audio"
                ):
                    raise
                model_mode = model_manager.model_mode()
                if model_mode is None and getattr(
                    model_manager, "resolved_model_name", None
                ):
                    model_mode = model_manager.model_mode(
                        model_manager.resolved_model_name
                    )
                effective_ws_id = LiteLLMModelManager.resolve_effective_workspace_id(
                    organization_id, workspace_id
                )
                configured_gw = get_configured_gateway_provider_names(
                    organization_id, workspace_id=effective_ws_id
                )
                preview_model = config.get("model", "")
                excluded_providers = (
                    model_manager._excluded_provider_set()
                    if hasattr(model_manager, "_excluded_provider_set")
                    else ()
                )
                if provider in configured_gw or (
                    "openrouter" in configured_gw
                    and has_openrouter_catalog_route(
                        getattr(model_manager, "models", ()),
                        preview_model,
                        model_mode,
                        provider=provider,
                        excluded_providers=excluded_providers,
                    )
                ):
                    raise
                try:
                    bind_managed_route(
                        organization_id=organization_id,
                        workspace_id=effective_ws_id,
                        model_name=config.get("model", ""),
                        provider=provider,
                        operation=OP_RUN_PROMPT,
                        model_mode=model_mode,
                    )
                except ModelRouteUnavailable:
                    raise missing_key_err from None
                except ManagedRouteDenied as denied_err:
                    if denied_err.code in (
                        "MANAGED_ROUTE_UNAVAILABLE",
                        "MANAGED_ROUTE_SCOPE_INVALID",
                    ):
                        raise missing_key_err from None
                    raise

            responses: list[Any] = []
            value_infos: dict[str, Any] = {"metadata": {"usage": {}, "cost": {}}}
            handler_repeats = repeats_refused_calls(
                config.get("model", ""), config.get("output_format", "string")
            )
            preview_deadline = (
                _preview_monotonic() + PREVIEW_RUN_PROMPT_TOTAL_TIMEOUT_SECONDS
            )
            for row in rows:
                remaining_seconds = preview_deadline - _preview_monotonic()
                if remaining_seconds < PREVIEW_RUN_PROMPT_MIN_ROW_TIMEOUT_SECONDS:
                    remaining_rows = len(rows) - len(responses)
                    logger.warning(
                        "prompt_preview_timeout_budget_exhausted",
                        processed_rows=len(responses),
                        remaining_rows=remaining_rows,
                    )
                    responses.extend(
                        [PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE] * remaining_rows
                    )
                    break
                row_timeout = remaining_seconds
                failed_at: float | None = None
                try:
                    output_format = config.get("output_format", "string")
                    messages = populate_placeholders(
                        config.get("messages", []),
                        dataset_id=dataset_id,
                        row_id=row.id,
                        col_id=None,
                        model_name=config.get("model", ""),
                        template_format=(config.get("run_prompt_config") or {}).get(
                            "template_format"
                        ),
                        output_format=output_format,
                    )
                    if output_format != "audio":
                        messages = remove_empty_text_from_messages(messages)

                    for retry_wait in (*PREVIEW_RUN_PROMPT_RETRY_WAITS_SECONDS, None):
                        failed_at = None
                        run_prompt = RunPrompt(
                            model=config.get("model", ""),
                            organization_id=organization_id,
                            messages=messages,
                            temperature=config.get("temperature"),
                            frequency_penalty=config.get("frequency_penalty"),
                            presence_penalty=config.get("presence_penalty"),
                            max_tokens=config.get("max_tokens"),
                            top_p=config.get("top_p"),
                            response_format=rf,
                            tool_choice=config.get("tool_choice"),
                            tools=tools_config,
                            output_format=config.get("output_format", "string"),
                            run_prompt_config=config.get("run_prompt_config"),
                            workspace_id=workspace_id,
                            timeout=row_timeout,
                            num_retries=0,
                        )
                        try:
                            response, value_infos = run_prompt.litellm_response()
                            break
                        except Exception as refusal:
                            # Retried here, not by the client: the client would
                            # give every try the full time again.
                            if (
                                retry_wait is None
                                or handler_repeats
                                or not _is_short_provider_refusal(refusal)
                            ):
                                raise
                            failed_at = _preview_monotonic()
                            next_timeout = preview_deadline - failed_at - retry_wait
                            if (
                                next_timeout
                                < PREVIEW_RUN_PROMPT_MIN_ROW_TIMEOUT_SECONDS
                            ):
                                raise
                            row_timeout = next_timeout
                            _preview_sleep(retry_wait)

                    # Check if showReasoningProcess is enabled to include thinking content
                    run_prompt_config = config.get("run_prompt_config", {})
                    reasoning_config = run_prompt_config.get("reasoning", {})
                    show_reasoning = reasoning_config.get(
                        "showReasoningProcess"
                    ) or reasoning_config.get("show_reasoning_process")

                    if show_reasoning:
                        # Use value_infos["data"]["response"] which includes thinking content
                        response_with_thinking = value_infos.get("data", {}).get(
                            "response", response
                        )
                        responses.append(response_with_thinking)
                    else:
                        responses.append(response)

                except MissingProviderKeyError as exc:
                    # Provider calls cannot be rolled back. Retain completed
                    # outputs and mark every remaining row without retrying it.
                    remaining_rows = len(rows) - len(responses)
                    logger.warning(
                        "prompt_preview_configuration_changed",
                        error_type=type(exc).__name__,
                        processed_rows=len(responses),
                        remaining_rows=remaining_rows,
                    )
                    responses.extend(
                        [f"Error: {provider_key_error_message(exc)}"] * remaining_rows
                    )
                    break
                except Exception as e:
                    # The handlers reword a provider's timeout, so go by the clock.
                    ended_at = (
                        failed_at if failed_at is not None else _preview_monotonic()
                    )
                    row_seconds = remaining_seconds - (preview_deadline - ended_at)
                    responses.append(
                        PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE
                        if row_seconds >= row_timeout
                        else str(e)
                    )
                    value_infos = {"metadata": {"usage": {}, "cost": {}}}
            return self._gm.success_response(
                {
                    "responses": responses,
                    "token_usage": value_infos.get("metadata", {}).get("usage", {}),
                    "cost": value_infos.get("metadata", {}).get("cost", {}),
                }
            )

        except (MissingProviderKeyError, UnavailableModelError, ModelRouteError) as exc:
            logger.warning(
                "prompt_preview_configuration_invalid", error_type=type(exc).__name__
            )
            return self._gm.bad_request(str(exc))
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in preview run prompt column: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class EditRunPromptColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EditRunPromptColumnSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        from django.db import transaction

        try:
            validated_data = request.validated_data
            dataset_id = validated_data["dataset_id"]
            column_id = validated_data["column_id"]
            # The name is optional; an empty config keeps the saved settings.
            config = validated_data["config"]
            name = validated_data.get("name")
            scope = validated_data.get("scope", "all")
            # The edit form always sends its tools, so there a config without tools
            # has none. An agent leaves out what it does not change, or sends null.
            keep_tools = (
                getattr(request, "mcp_response", False) and config.get("tools") is None
            )

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            column = (
                _request_column_queryset(request)
                .filter(id=column_id, dataset=dataset)
                .first()
            )
            if not column:
                return self._gm.not_found("Column or dataset not found")

            model_name = config.get("model")
            if model_name and not is_model_in_catalog(
                model_name, organization_id=dataset.organization_id
            ):
                return self._gm.bad_request(
                    f"Model '{model_name}' is no longer available. "
                    "Please select a supported model."
                )

            # Verify column is a run prompt column
            if column.source != SourceChoices.RUN_PROMPT.value:
                return self._gm.bad_request(get_error_message("COLUMN_IS_IN_VALID"))

            # A second column of that name: {{name}} would no longer say which.
            if (
                getattr(request, "mcp_response", False)
                and name not in (None, column.name)
                and Column.objects.filter(
                    name=name, dataset=dataset, deleted=False
                ).exists()
            ):
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            try:
                tools = _resolve_tools_for_request(request, config.get("tools"))
            except ValueError as e:
                return self._gm.bad_request(str(e))

            # Lock the RunPrompter row to prevent race conditions
            # Use of=('self',) to avoid issues with nullable foreign keys causing outer joins
            with transaction.atomic():
                run_prompter = (
                    _request_run_prompter_queryset(request)
                    .select_for_update(of=("self",))
                    .filter(id=column.source_id, dataset=dataset)
                    .first()
                )
                if not run_prompter:
                    return self._gm.not_found(
                        "Column or run prompt configuration not found"
                    )

                # Check if currently running - warn but allow edit
                was_running = run_prompter.status == StatusType.RUNNING.value
                if was_running:
                    logger.warning(
                        "edit_run_prompt_while_running",
                        run_prompt_id=str(run_prompter.id),
                        message="Editing run prompt while it's running. Current run will be cancelled.",
                    )

                # Read before the edit below clears the prompt's queued rows.
                unfinished = (
                    unfinished_rows(column, run_prompter) if scope != "all" else []
                )
                if scope == "all":
                    Cell.objects.filter(column=column, row__deleted=False).update(
                        value="",
                        value_infos=json.dumps({}),
                        status=CellStatus.RUNNING.value,
                    )

                model = config.get("model") or run_prompter.model
                config = _with_agent_prompt_settings(
                    request,
                    config,
                    run_prompter.run_prompt_config,
                )
                run_prompt_config = config.get("run_prompt_config", {})
                messages = config.get("messages", run_prompter.messages)
                output_format = (
                    config.get("output_format") or run_prompter.output_format
                )

                if output_format != "audio":
                    messages = remove_empty_text_from_messages(messages)

                # Update RunPrompter instance
                run_prompter.name = name if name is not None else run_prompter.name
                run_prompter.model = model
                run_prompter.messages = messages
                run_prompter.temperature = run_prompt_config.get(
                    "temperature", run_prompter.temperature
                )
                run_prompter.frequency_penalty = run_prompt_config.get(
                    "frequency_penalty", run_prompter.frequency_penalty
                )
                run_prompter.presence_penalty = run_prompt_config.get(
                    "presence_penalty", run_prompter.presence_penalty
                )
                run_prompter.max_tokens = run_prompt_config.get(
                    "max_tokens", run_prompter.max_tokens
                )
                run_prompter.top_p = run_prompt_config.get("top_p", run_prompter.top_p)
                run_prompter.response_format = config.get(
                    "response_format", run_prompter.response_format
                )
                run_prompter.tool_choice = config.get(
                    "tool_choice", run_prompter.tool_choice
                )
                run_prompter.output_format = output_format
                run_prompter.concurrency = bounded_concurrency(
                    config.get("concurrency", run_prompter.concurrency)
                )
                run_prompter.queued_row_ids = None
                run_prompter.queued_request_id = None
                run_prompter.status = (
                    StatusType.RUNNING.value
                )  # Set to RUNNING immediately

                # The edit form always sends the whole run_prompt_config it
                # renders and removes keys by leaving them out, so the patch
                # stands alone: only a saved template_format (issue #5948)
                # carries over when the patch omits it. A patch that includes
                # "template_format": null clears it, and an empty dict is an
                # explicit clear.
                run_prompter.run_prompt_config = edit_run_prompt_config(
                    run_prompter.run_prompt_config,
                    config.get("run_prompt_config"),
                )

                if not keep_tools:
                    run_prompter.tools.set(tools)

                run_prompter.save()

                # Update column
                update_column_for_rerun(
                    column=column,
                    output_format=run_prompter.output_format,
                    response_format=run_prompter.response_format,
                    name=name if name is not None else run_prompter.name,
                    status=None,  # Don't update status here
                )

                # A partial rerun is selected against the saved settings, so
                # a settings change marks every row changed. Unchanged rows
                # keep their output and are not sent to the provider again.
                row_ids = None
                if scope != "all":
                    row_ids = selected_rows(column, scope)
                    chosen = set(row_ids)
                    # Take over the rows a superseded run had not finished.
                    row_ids += [row_id for row_id in unfinished if row_id not in chosen]
                    Cell.objects.filter(
                        column=column, row_id__in=row_ids, deleted=False
                    ).update(
                        value="",
                        value_infos=json.dumps({}),
                        status=CellStatus.RUNNING.value,
                    )
                    # update() keeps updated_at, the revision the worker checks.
                    RunPrompter.objects.filter(id=run_prompter.id).update(
                        queued_row_ids=row_ids or None,
                        status=(
                            StatusType.RUNNING.value
                            if row_ids
                            else StatusType.COMPLETED.value
                        ),
                    )

                run_prompter_id = str(run_prompter.id)

                if row_ids is not None and not row_ids:
                    return self._gm.success_response("No rows need rerunning")

                # Start the job before the commit: its worker waits for this
                # transaction (process_editing_prompt), and a job that cannot be
                # started leaves the prompt and its answers as they were.
                from model_hub.tasks.run_prompt import process_prompts_single

                try:
                    result = process_prompts_single.apply_async(
                        args=(
                            {
                                "type": "editing",
                                "prompt_id": run_prompter_id,
                                "revision": run_prompter.updated_at.isoformat(),
                                # The selected rows are persisted on the prompt.
                                **({"scope": scope} if row_ids is not None else {}),
                            },
                        ),
                        dispatch_timeout_seconds=10,
                    )
                    logger.info(
                        "run_prompt_edit_workflow_started",
                        run_prompt_id=run_prompter_id,
                        workflow_id=str(result.id) if result else "None",
                    )
                except Exception as e:
                    logger.exception(
                        "run_prompt_edit_workflow_start_failed",
                        run_prompt_id=run_prompter_id,
                        error=str(e),
                    )
                    # If it did start before the error, its revision never
                    # exists and the worker skips it.
                    transaction.set_rollback(True)
                    return self._gm.internal_server_error_response(
                        "Failed to start run prompt workflow"
                    )

            return self._gm.success_response("Run prompt column updated successfully")

        except Http404:
            return self._gm.not_found("Column or dataset not found")
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in updating run prompt column: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class RetrieveRunPromptColumnConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: RunPromptColumnConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        try:
            # Get the column and verify it's a run prompt column
            raw_column_id = request.query_params.get("column_id")
            if raw_column_id is None or not str(raw_column_id).strip():
                return self._gm.bad_request("column_id is required.")
            try:
                column_id = uuid.UUID(str(raw_column_id).strip())
            except (ValueError, AttributeError, TypeError):
                return self._gm.bad_request("column_id must be a valid UUID.")
            column = _request_column_queryset(request).filter(id=column_id).first()
            if not column:
                return self._gm.not_found(
                    "Column or run prompt configuration not found"
                )

            if column.source != SourceChoices.RUN_PROMPT.value:
                return self._gm.bad_request(get_error_message("COLUMN_IS_IN_VALID"))

            # Get associated RunPrompter instance
            run_prompter = (
                _request_run_prompter_queryset(request)
                .filter(id=column.source_id, dataset=column.dataset)
                .first()
            )
            if not run_prompter:
                return self._gm.not_found(
                    "Column or run prompt configuration not found"
                )

            # Get tools configuration
            tools = []
            for tool in run_prompter.tools.all():
                tools.append(
                    {"id": str(tool.id), "name": tool.name, "config": tool.config}
                )
            base_run_prompt_config = run_prompter.run_prompt_config or {}

            if not base_run_prompt_config.get("model_type"):
                # Determine model_type based on output_format
                model_type = "tts" if run_prompter.output_format == "audio" else "llm"
            else:
                model_type = run_prompter.run_prompt_config.get("model_type")

            run_prompt_config = {
                **base_run_prompt_config,
                "temperature": run_prompter.temperature,
                "frequency_penalty": run_prompter.frequency_penalty,
                "presence_penalty": run_prompter.presence_penalty,
                "top_p": run_prompter.top_p,
                "model_type": model_type,
            }

            # Convert any column UUIDs in messages back to column names for display in editor
            converted_messages = convert_uuids_to_column_names(
                run_prompter.messages, str(run_prompter.dataset.id)
            )

            config = {
                "dataset_id": str(run_prompter.dataset.id),
                "name": run_prompter.name,
                "model": run_prompter.model,
                "messages": converted_messages,
                "temperature": run_prompter.temperature,
                "frequency_penalty": run_prompter.frequency_penalty,
                "presence_penalty": run_prompter.presence_penalty,
                "max_tokens": run_prompter.max_tokens,
                "top_p": run_prompter.top_p,
                "response_format": run_prompter.response_format,
                "tool_choice": run_prompter.tool_choice,
                "tools": tools,
                "output_format": run_prompter.output_format,
                "concurrency": run_prompter.concurrency,
                "run_prompt_config": run_prompt_config,
            }

            return self._gm.success_response({"config": config})

        except Http404:
            return self._gm.not_found("Column or run prompt configuration not found")
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in fetching run prompt column: {error_message}")
            return self._gm.internal_server_error_response(error_message)


def _classify_byok_model_access(
    model_name: Any,
    provider: str,
    *,
    model_mode: Any,
    openrouter_chat_models: frozenset[str],
    custom_model_names: set[str],
    healthy_saved_providers: set[str],
    rejected_providers: set[str],
    usable_gateway_providers: set[str],
    unusable_gateway_providers: set[str],
    excluded_providers: set[str],
    allowed_providers: set[str] | None = None,
) -> tuple[bool, bool]:
    """Return ``(byok_credential, listed_available)`` matching runtime BYOK
    resolution in ``LiteLLMModelManager.get_api_key`` (including custom models,
    auth-rejected saved keys, active-but-unusable gateway credentials, and
    explicit catalog-backed OpenRouter ``vendor/model`` fallback).
    """
    if isinstance(model_name, str) and model_name in custom_model_names:
        return True, True

    if allowed_providers is None or provider in allowed_providers:
        if provider in rejected_providers:
            return True, False
        if provider in healthy_saved_providers or provider in usable_gateway_providers:
            return True, True
        if provider in unusable_gateway_providers:
            return True, False

    if has_openrouter_catalog_route(
        openrouter_chat_models,
        model_name,
        model_mode,
        provider=provider,
        excluded_providers=excluded_providers,
    ) and (allowed_providers is None or "openrouter" in allowed_providers):
        if "openrouter" in rejected_providers:
            return True, False
        if (
            "openrouter" in healthy_saved_providers
            or "openrouter" in usable_gateway_providers
        ):
            return True, True
        if "openrouter" in unusable_gateway_providers:
            return True, False

    return False, False


class RetrieveRunPromptOptionsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: RunPromptOptionsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            organization_id = getattr(organization, "id", organization)
            workspace = getattr(request, "workspace", None)
            workspace_id = getattr(workspace, "id", None)

            # Get available models from LiteLLM model manager (including live discovered models)
            model_manager = LiteLLMModelManager(
                model_name="",
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            available_models = []
            for model in model_manager.models:
                assert isinstance(model, dict)
                row = model.copy()
                if "pricing" in row:
                    row["pricing"] = _display_pricing(model)
                available_models.append(row)

            # Get provider status using workspace-first, organization-second precedence
            # across native ApiKeys and AI Gateway BYOK credentials
            from model_hub.services.gateway_provider_keys import (
                get_gateway_provider_names,
            )

            providers = LiteLlmModelProvider.get_choices()
            known_providers = {provider[0] for provider in providers}
            saved_keys = set(
                LiteLLMModelManager.get_available_providers(
                    organization_id,
                    workspace_id=workspace_id,
                )
            )
            rejected_keys = set(
                LiteLLMModelManager.get_auth_rejected_providers(
                    organization_id,
                    workspace_id=workspace_id,
                )
            )
            healthy_saved_keys = saved_keys - rejected_keys
            gateway_keys = set(
                get_gateway_provider_names(organization_id, workspace_id=workspace_id)
            )
            configured_gateway_keys = set(
                get_configured_gateway_provider_names(
                    organization_id, workspace_id=workspace_id
                )
            )
            unusable_gateway_keys = configured_gateway_keys - gateway_keys
            custom_models_qs = (
                CustomAIModel.no_workspace_objects.filter(
                    Q(workspace_id=workspace_id) | Q(workspace__isnull=True),
                    organization_id=organization_id,
                    deleted=False,
                )
                if workspace_id is not None
                else CustomAIModel.objects.filter(
                    organization_id=organization_id,
                    deleted=False,
                )
            )
            custom_model_names = set(
                custom_models_qs.values_list("user_model_id", flat=True)
            )
            openrouter_chat_models = openrouter_chat_model_names(model_manager.models)
            classified_models = [
                (
                    model,
                    _classify_byok_model_access(
                        model.get("model_name"),
                        str(model.get("providers") or ""),
                        model_mode=model.get("mode"),
                        openrouter_chat_models=openrouter_chat_models,
                        custom_model_names=custom_model_names,
                        healthy_saved_providers=healthy_saved_keys,
                        rejected_providers=rejected_keys,
                        usable_gateway_providers=gateway_keys,
                        unusable_gateway_providers=unusable_gateway_keys,
                        excluded_providers=set(),
                        allowed_providers=known_providers,
                    ),
                )
                for model in available_models
            ]
            managed_candidates = [
                model
                for model, (byok_credential, _) in classified_models
                if not byok_credential and model.get("mode") in MANAGED_MODEL_MODES
            ]
            managed_workspace = (
                workspace
                if workspace is not None
                else LiteLLMModelManager.resolve_effective_workspace_id(
                    organization_id, None
                )
            )
            managed_models = (
                managed_model_names(
                    organization=organization,
                    workspace=managed_workspace,
                    models=managed_candidates,
                )
                if managed_candidates
                else frozenset()
            )

            # Add is_available, credential_mode and payer based on BYOK-first
            # status (keeping rejected/unusable BYOK keys as unavailable BYOK)
            # and Future AGI managed-credit eligibility.
            for model, (byok_credential, listed_available) in classified_models:
                model_name_val = model.get("model_name")
                model.update(
                    availability_fields(
                        listed_available=listed_available,
                        byok_credential=byok_credential,
                        managed_available=model_name_val in managed_models,
                    )
                )

            # Get available tools for the organization
            given_tools = Tools.objects.filter(organization=organization).values(
                "id", "name", "config", "config_type", "description"
            )
            tools = []
            for tool in given_tools:
                yaml_config = None
                if tool.get("config_type") == "yaml":
                    yaml_config = yaml.dump(
                        tool.get("config"), default_flow_style=False
                    )
                    config = tool.get("config")
                else:
                    config = tool.get("config")
                tools.append(
                    {
                        "id": tool.get("id"),
                        "name": tool.get("name"),
                        "yaml_config": yaml_config,
                        "config": config,
                        "config_type": tool.get("config_type"),
                        "description": tool.get("description"),
                    }
                )

            # Get output format choices from RunPrompter model
            output_format_choices = [
                {"value": choice[0], "label": choice[1]}
                for choice in RunPrompter.OUTPUT_FORMAT_CHOICES
            ]

            # Get tool choice options from RunPrompter model
            tool_choices = [
                {"value": choice[0], "label": choice[1]}
                for choice in RunPrompter.TOOL_CHOICES
                if choice[0] is not None
            ]
            empty_tool = (
                Tools()
            )  # Creates a new empty Tools instance with default fields

            # Prepare data for serialization
            data = {
                "models": available_models,
                "tool_config": empty_tool.config,
                "available_tools": list(tools),
                "output_formats": output_format_choices,
                "tool_choices": tool_choices,
            }

            return self._gm.success_response(data)

        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in fetching run prompt options: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class DatasetRunPromptStatsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=DatasetSummaryQuerySerializer,
        responses={
            200: DatasetRunPromptStatsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id):
        try:
            # Enforce organization isolation - verify dataset belongs to user's org
            dataset = Dataset.objects.filter(id=dataset_id, deleted=False).first()
            organization = _request_organization(request)
            if (
                not dataset
                or organization is None
                or dataset.organization_id != organization.id
            ):
                return self._gm.not_found("Dataset not found")

            # None covers every row; a list (possibly empty) is the union of
            # the selected splits' live rows.
            row_ids = resolve_summary_row_ids(dataset, request.validated_query_data)

            # Get all run prompt columns for this dataset
            prompt_ids = request.query_params.get("prompt_ids", "")

            if prompt_ids and len(prompt_ids) > 0:
                prompt_ids = prompt_ids.split(",")
                run_prompters = RunPrompter.objects.filter(
                    id__in=prompt_ids, dataset_id=dataset_id, deleted=False
                )

                if len(run_prompters) == 0:
                    return self._gm.success_response(
                        {
                            "avg_tokens": 0,
                            "avg_cost": 0,
                            "avg_time": None,
                            "prompts": [],
                        }
                    )
            else:
                run_prompters = RunPrompter.objects.filter(
                    dataset_id=dataset_id, deleted=False
                )

            response = get_prompt_stats(run_prompters, dataset_id, row_ids=row_ids)

            return self._gm.success_response(response)

        except APIException as e:
            # Scope refusals: an unknown split or version, or a saved version
            # whose historical results are not kept.
            return self._gm.custom_error_response(e.status_code, str(e.detail))
        except (ValidationError, ValueError) as e:
            error_message = get_specific_error_message(e)
            logger.warning("invalid_run_prompt_stats_request", error=error_message)
            return self._gm.bad_request(error_message)
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in fetching run prompt data: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class LiteLLMModelListView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ModelListQuerySerializer,
        # DRF pagination reads the raw query string and owns page validation.
        manual_parameters=[
            openapi.Parameter(
                ExtendedPageNumberPagination.page_query_param,
                openapi.IN_QUERY,
                description="1-based page number. The URL also accepts `last`.",
                type=openapi.TYPE_INTEGER,
                required=False,
                minimum=1,
                default=1,
            ),
            openapi.Parameter(
                ExtendedPageNumberPagination.page_size_query_param,
                openapi.IN_QUERY,
                description=(
                    "Number of results per page. Invalid or non-positive values "
                    "use the default page size of 10."
                ),
                type=openapi.TYPE_INTEGER,
                required=False,
                minimum=1,
            ),
        ],
        responses={
            200: ModelListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, *args, **kwargs):
        # Get the organization from the request
        organization = _request_organization(request)
        query = request.validated_query_data
        if query.get("model_type") == "decision":
            from model_hub.selectors.decision_models import get_decision_catalog

            checked_organization = getattr(request, "organization", None)
            workspace = getattr(request, "workspace", None)
            paginator = ExtendedPageNumberPagination()
            page = paginator.paginate_queryset(
                get_decision_catalog(
                    organization_id=getattr(checked_organization, "id", None),
                    workspace_id=getattr(workspace, "id", None),
                    search=query.get("search", ""),
                ),
                request,
            )
            return paginator.get_paginated_response(
                DecisionModelGroupSerializer(page, many=True).data
            )
        if organization is None:
            return self._gm.forbidden_response("Organization context is required.")
        one_time_model_providers_update()
        exclude_providers = query.get("exclude_providers", [])

        # Use the same workspace-first, organization-second precedence as preview
        # execution to compute provider availability without reading key material.
        workspace = getattr(request, "workspace", None)
        workspace_id = getattr(workspace, "id", None)
        saved_providers = set(
            LiteLLMModelManager.get_available_providers(
                organization.id,
                workspace_id=workspace_id,
            )
        )
        rejected_providers = set(
            LiteLLMModelManager.get_auth_rejected_providers(
                organization.id,
                workspace_id=workspace_id,
            )
        )
        healthy_saved_providers = saved_providers - rejected_providers

        # The rows the model manager lists and runs in this workspace: its own
        # and the organization's rows saved without a workspace.
        custom_models = (
            CustomAIModel.no_workspace_objects.filter(
                Q(workspace=workspace) | Q(workspace__isnull=True),
                deleted=False,
            )
            if workspace is not None
            else CustomAIModel.objects.filter(deleted=False)
        )
        custom_model_names = {
            name
            for name in custom_models.filter(organization=organization).values_list(
                "user_model_id", flat=True
            )
            if name
        }

        from model_hub.services.gateway_provider_keys import (
            get_gateway_provider_names,
        )

        gateway_providers = set(
            get_gateway_provider_names(organization.id, workspace_id=workspace_id)
        )
        configured_gateway_providers = set(
            get_configured_gateway_provider_names(
                organization.id, workspace_id=workspace_id
            )
        )
        unusable_gateway_providers = configured_gateway_providers - gateway_providers

        # Single Model Details - if requesting a specific model, skip fetching all models
        model_name = query.get("name")
        if model_name:
            model_manager = LiteLLMModelManager(
                model_name=model_name,
                organization_id=organization.id,
                exclude_providers=exclude_providers,
                workspace_id=workspace_id,
            )
            matched_model = next(
                (
                    model
                    for model in model_manager.models
                    if model_name.lower() == model["model_name"].lower()
                ),
                None,
            )
            if matched_model is None:
                alias = model_manager.resolve_model_alias(
                    model_name,
                    organization_id=organization.id,
                    workspace_id=workspace_id,
                )
                if alias is not None:
                    _, canonical_name = alias
                    matched_model = next(
                        (
                            model
                            for model in model_manager.models
                            if canonical_name.lower() == model["model_name"].lower()
                        ),
                        None,
                    )
                    if matched_model is None:
                        matched_model = model_manager.find_hidden_model(canonical_name)
            if matched_model is None:
                # A saved prompt, experiment or eval naming an id hidden from
                # new choices (retired, or no longer listed by the provider)
                # still opens with its model shown.
                matched_model = model_manager.find_hidden_model(model_name)
            available_models = [matched_model]
        else:
            # Search functionality - only fetch all models if needed
            search_query = query.get("search")
            model_type = query.get("model_type")
            model_manager = LiteLLMModelManager(
                model_name="",
                organization_id=organization.id,
                exclude_providers=exclude_providers,
                workspace_id=workspace_id,
            )

            models_to_filter = iter(model_manager.models)

            if search_query:
                search_lower = search_query.strip().lower()

                def _matches_model_search(entry: dict) -> bool:
                    name_val = str(entry.get("model_name", "") or "").lower()
                    prov_val = str(entry.get("providers", "") or "").lower()
                    qualified = (
                        name_val
                        if "/" in name_val or not prov_val
                        else f"{prov_val}/{name_val}"
                    )
                    return (
                        search_lower in name_val
                        or search_lower in qualified
                        or (bool(prov_val) and search_lower in prov_val)
                    )

                models_to_filter = (
                    m for m in models_to_filter if _matches_model_search(m)
                )

            if model_type:
                allowed_modes = set()
                if model_type == "llm":
                    allowed_modes = {"chat"}
                elif model_type == "stt":
                    allowed_modes = {"stt", "audio_transcription"}
                elif model_type == "tts":
                    allowed_modes = {"tts", "audio"}
                elif model_type == "image":
                    allowed_modes = {"image_generation"}

                if allowed_modes:
                    models_to_filter = (
                        m for m in models_to_filter if m.get("mode") in allowed_modes
                    )

            available_models = list(models_to_filter)

        # Use list comprehension with direct attribute access for better performance
        # Cache provider logo URLs to avoid repeated lookups
        logo_cache = {}
        response_data: list[dict[str, Any]] = []

        # Pre-compute provider checks
        json_provider_set = set(PROVIDERS_WITH_JSON)

        from agentic_eval.core.utils.reasoning_capabilities import (
            get_model_reasoning_capabilities,
        )

        excluded_provider_set = {
            str(p).strip().lower() for p in (exclude_providers or ()) if p
        }
        listed_models = [
            model
            for model in available_models
            if model is not None
            and not (
                exclude_providers and model.get("providers", "") in exclude_providers
            )
        ]
        openrouter_chat_models = openrouter_chat_model_names(model_manager.models)
        classified_listed = [
            (
                model,
                _classify_byok_model_access(
                    model["model_name"],
                    str(model.get("providers", "") or ""),
                    model_mode=model.get("mode"),
                    openrouter_chat_models=openrouter_chat_models,
                    custom_model_names=custom_model_names,
                    healthy_saved_providers=healthy_saved_providers,
                    rejected_providers=rejected_providers,
                    usable_gateway_providers=gateway_providers,
                    unusable_gateway_providers=unusable_gateway_providers,
                    excluded_providers=excluded_provider_set,
                ),
            )
            for model in listed_models
        ]
        managed_candidates = [
            model
            for model, (byok_credential, _) in classified_listed
            if not byok_credential and model.get("mode") in MANAGED_MODEL_MODES
        ]
        managed_workspace = (
            workspace
            if workspace is not None
            else LiteLLMModelManager.resolve_effective_workspace_id(
                organization.id, None
            )
        )
        managed_models = (
            managed_model_names(
                organization=organization,
                workspace=managed_workspace,
                models=managed_candidates,
            )
            if managed_candidates
            else frozenset()
        )

        for model, (byok_credential, listed_available) in classified_listed:
            provider = model.get("providers", "")
            model_name_val = model["model_name"]

            # Cache logo URL lookup
            if provider not in logo_cache:
                logo_cache[provider] = ProviderLogoUrls.get_url_by_provider(provider)

            # Simplified key_type determination
            key_type = model.get("mode") if model.get("mode") else "text"

            supports_reasoning, reasoning_levels = get_model_reasoning_capabilities(
                model_name_val,
                provider=provider,
                mode=model.get("mode"),
            )
            access = availability_fields(
                listed_available=listed_available,
                byok_credential=byok_credential,
                managed_available=model_name_val in managed_models,
            )
            model_data: dict[str, Any] = {
                "model_name": model_name_val,
                "providers": provider,
                "is_available": access["is_available"],
                "credential_mode": access["credential_mode"],
                "payer": access["payer"],
                "logo_url": logo_cache[provider],
                "best_for": model.get("best_for"),
                "use_case": model.get("use_case"),
                "cutoff": model.get("cutoff"),
                "rate_limits": model.get("rate_limits"),
                "latency": model.get("latency"),
                "pricing": _display_pricing(model),
                "type": key_type,
                "supports_reasoning": supports_reasoning,
                "reasoning_levels": reasoning_levels,
            }
            response_data.append(model_data)

        # Sort by isAvailable (available models first)
        response_data.sort(key=lambda x: not x["is_available"])

        # Pagination
        paginator = ExtendedPageNumberPagination()
        paginated_models = paginator.paginate_queryset(response_data, request)

        return paginator.get_paginated_response(paginated_models)


class LiteLLMModelVoicesView(APIView):
    """
    API endpoint to get available voices and formats for a specific TTS model.
    Query params:
        - model: Model name (required)
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: LiteLLMModelVoicesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            model_name = request.query_params.get("model", None)

            if not model_name:
                return self._gm.bad_request(
                    "Model name is required. Use ?model=<model_name>"
                )

            # Get the organization and workspace from the request
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)
            workspace_id = getattr(workspace, "id", None)

            # Initialize model manager to get model details
            model_manager = LiteLLMModelManager(
                model_name=model_name,
                organization_id=organization.id,
                workspace_id=workspace_id,
            )

            # Find the specific model
            model_info = next(
                (
                    model
                    for model in model_manager.models
                    if model_name.lower() == model["model_name"].lower()
                ),
                None,
            )
            if model_info is None:
                model_info = model_manager.find_hidden_model(model_name)

            if not model_info:
                # A saved speech prompt may name a model the picker hides.
                model_info = model_manager.find_hidden_model(model_name)
            if not model_info:
                return self._gm.not_found(f"Model '{model_name}' not found")

            # Extract voice and format information
            system_voices = model_info.get("supported_voices", [])
            # Format system voices
            voices_list = [
                {"id": v, "name": v, "type": "system"} for v in system_voices
            ]

            # Fetch custom voices
            custom_voices = get_custom_voices(
                organization=organization,
                provider=model_info.get("providers", ""),
                workspace=workspace,
            )

            # Add custom voices
            for cv in custom_voices:
                voices_list.append(
                    {
                        "id": str(cv.id),  # Use UUID for custom voices
                        "name": cv.name,
                        "type": "custom",
                    }
                )

            provider = model_info.get("providers", "")
            custom_voice_supported = provider in ["elevenlabs", "cartesia"]

            response_data = {
                "model_name": model_info["model_name"],
                "provider": provider,
                "custom_voice_supported": custom_voice_supported,
                "supported_voices": voices_list,
                "supported_formats": model_info.get("supported_formats", []),
                "default_voice": (
                    model_info.get("supported_voices", ["alloy"])[0]
                    if model_info.get("supported_voices")
                    else None
                ),
                "default_format": (
                    model_info.get("supported_formats", ["mp3"])[0]
                    if model_info.get("supported_formats")
                    else None
                ),
            }

            return self._gm.success_response(response_data)

        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error fetching model voices: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class ModelParametersView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={200: ModelParametersResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            model_name = request.query_params.get("model")
            provider = request.query_params.get("provider")
            model_type = request.query_params.get("model_type")

            if not model_name or not provider or not model_type:
                return self._gm.bad_request(
                    "Missing required query parameters: 'model', 'provider', and 'model_type'"
                )

            parameters = get_model_parameters(provider, model_name, model_type)
            return self._gm.success_response(parameters)

        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error fetching model parameters: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class RunPromptForRowsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=RunPromptForRowsRequestSerializer,
        responses={
            200: ModelHubSuccessMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            data = request.validated_data
            run_prompt_ids = data.get("run_prompt_ids", [])
            row_ids = data.get("row_ids", [])
            selected_all_rows = data.get("selected_all_rows", False)

            if not run_prompt_ids:
                return self._gm.bad_request(
                    get_error_message("RUN_PROMPTS_IDS_MISSING")
                )
            if not row_ids and not selected_all_rows:
                return self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))

            # Enforce organization isolation - verify all run_prompts belong to user's org
            user_org = _request_organization(request)
            if user_org is None:
                return self._gm.forbidden_response("Organization context is required.")
            user_org_id = user_org.id if hasattr(user_org, "id") else user_org
            run_prompters = list(
                RunPrompter.objects.filter(id__in=run_prompt_ids, deleted=False)
            )
            if len(run_prompters) != len(set(map(str, run_prompt_ids))):
                return self._gm.not_found("Run prompt not found")
            for rp in run_prompters:
                if rp.organization_id != user_org_id:
                    return self._gm.not_found("Run prompt not found")

            dataset_ids = {rp.dataset_id for rp in run_prompters}
            if len(dataset_ids) != 1:
                return self._gm.bad_request(
                    "Run prompts must belong to the same dataset"
                )
            dataset_id = next(iter(dataset_ids))

            if row_ids and not selected_all_rows:
                requested_row_ids = set(map(str, row_ids))
                scoped_rows = Row.objects.filter(
                    id__in=row_ids, dataset_id=dataset_id, deleted=False
                ).values_list("id", flat=True)
                if set(map(str, scoped_rows)) != requested_row_ids:
                    return self._gm.not_found("Row not found")

            deprecated_models = [
                rp.model
                for rp in run_prompters
                if rp.model
                and not is_model_in_catalog(rp.model, organization_id=user_org_id)
            ]
            if deprecated_models:
                names = ", ".join(f"'{m}'" for m in set(deprecated_models))
                return self._gm.bad_request(
                    f"Model(s) {names} no longer available. "
                    "Please update the column(s) to use supported models before running."
                )

            run_prompt = None
            if selected_all_rows:
                run_prompt = RunPrompter.objects.get(id=run_prompt_ids[0])
                # The rows the unfiltered grid shows, minus the unticked ones.
                row_ids = list(
                    shown_rows(
                        Row.objects.filter(dataset=run_prompt.dataset, deleted=False)
                    )
                    .exclude(id__in=row_ids or [])
                    .values_list("id", flat=True)
                )
            # One unit: a job that cannot be started leaves the answers in place.
            with transaction.atomic():
                revisions = queue_prompt_rows(run_prompt_ids, row_ids)
                # The prompts hold the rows (queued_row_ids). Sent along as well,
                # a large selection would not fit in one job.
                run_all_prompts_task.apply_async(
                    args=(run_prompt_ids, []),
                    kwargs={"revisions": revisions},
                    dispatch_timeout_seconds=10,
                )
            return self._gm.success_response(
                {"success": "Run prompts queued for processing."}
            )
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in running prompt on rows: {error_message}")
            return self._gm.internal_server_error_response(error_message)


@temporal_activity(time_limit=4 * 3600, queue="tasks_l", max_retries=5, retry_delay=60)
def run_all_prompts_task(run_prompt_ids, row_ids, revisions=None):
    """Run selected rows through the same lease/ownership path as full runs."""
    from model_hub.tasks.run_prompt import process_editing_prompt

    # Compatibility for activities queued before revisions were included.
    if revisions is None:
        from tfc.logging.temporal.context import try_activity_info

        info = try_activity_info()
        legacy_request = {}
        if info is not None:
            legacy_request = {
                "request_id": uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{info.workflow_run_id}:{info.activity_id}",
                ).hex,
                "scheduled_at": info.scheduled_time,
            }
        revisions = queue_prompt_rows(run_prompt_ids, row_ids, **legacy_request)
    for run_prompt_id in run_prompt_ids:
        # This job can start before the request that queued it commits. The
        # revision is compared under the prompt's lock, which waits for that; a
        # prompt that was changed since, or never committed, is skipped there.
        revision = revisions.get(str(run_prompt_id))
        if revision:
            process_editing_prompt(run_prompt_id, row_ids=row_ids, revision=revision)
