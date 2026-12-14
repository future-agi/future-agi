import base64
import json
import re
import time
import traceback
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import update_wrapper
from typing import Any

import chevron
import litellm
import structlog
import yaml
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.http import Http404
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from jinja2 import Environment, nodes, pass_environment, pass_eval_context
from jinja2.compiler import CodeGenerator, Frame, optimizeconst
from jinja2.filters import (
    do_center,
    do_format,
    do_indent,
    do_join,
    do_replace,
    do_truncate,
    do_wordwrap,
    make_attrgetter,
)
from jinja2.nodes import EvalContext
from jinja2.runtime import Context
from jinja2.sandbox import SandboxedEnvironment, SandboxedFormatter
from markupsafe import EscapeFormatter, Markup, soft_str
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.generics import CreateAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Organization
from accounts.utils import get_request_organization
from agentic_eval.core.utils.jinja_utils import (
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    bind_spaced_placeholders,
    bind_spaced_placeholders_as_text,
    render_variables,
    replace_placeholders_literally,
)
from model_hub.serializers.decision_models import (
    DecisionModelGroupSerializer,
    ModelListQuerySerializer,
    ModelListResponseSerializer,
)
from model_hub.services.provider_key_auth import cleared_auth_state, replaces_saved_key
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    DISALLOWED_CREDENTIAL_FIELDS,
    custom_model_credential_error,
    disallowed_credential_fields,
    is_secret_reference,
    plain_key_credential_error,
)

logger = structlog.get_logger(__name__)

# (available_models always available)
from agentic_eval.core_evals.run_prompt.litellm_models import (  # noqa: E402
    LiteLLMModelManager,
    MissingProviderKeyError,
    UnavailableModelError,
    provider_key_error_message,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.other_services.manager import (
    get_model_parameters,
)
from model_hub.models.api_key import (  # noqa: E402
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
from model_hub.utils.llm_providers import is_model_in_catalog
from model_hub.utils.model_provider_update import (
    one_time_model_providers_update,
)
from model_hub.utils.utils import (
    get_model_mode,
    remove_empty_text_from_messages,
)
from model_hub.views.prompt_template import handle_media
from model_hub.views.utils.utils import (
    sanitize_uuid_for_jinja,
    sanitize_uuids_in_template,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.telemetry import wrap_for_thread
from tfc.temporal import temporal_activity
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import no_workspace_q, workspace_q  # noqa: E402
from tfc.utils.error_codes import (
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

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


def _request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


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
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=_request_organization(request),
        deleted=False,
    )


def _request_column_queryset(request):
    return Column.objects.filter(
        _request_workspace_filter(request, field_name="dataset__workspace"),
        dataset__organization=_request_organization(request),
        deleted=False,
        dataset__deleted=False,
    )


def _request_run_prompter_queryset(request):
    return RunPrompter.objects.filter(
        _request_workspace_filter(request),
        organization=_request_organization(request),
        deleted=False,
    )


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


class ApiKeyViewSet(viewsets.ModelViewSet):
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
        legacy_items = [
            {**item, "source": item.get("source") or "model_hub"}
            for item in self.get_serializer(queryset, many=True).data
        ]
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
            if not validated_data.get("config_json") and validated_data.get("key"):
                from model_hub.utils.provider_key_probe import (
                    ProviderKeyValidationError,
                    validate_provider_api_key,
                )

                try:
                    validate_provider_api_key(
                        validated_data["provider"], validated_data["key"]
                    )
                except ProviderKeyValidationError as error:
                    return self._gm.bad_request(str(error))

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
                    Organization.objects.select_for_update().get(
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
        """List the provider's models with the saved key and store them on it
        (OME-1626). A save rewrites config_json, so when the listing fails or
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
        self.perform_update(serializer)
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

_MAX_JINJA_RENDER_CHARS = 1_000_000
_MAX_JINJA_RANGE = 10_000
_MAX_JINJA_LOOP_ITERATIONS = 50_000
_MAX_JINJA_RENDER_SECONDS = 2.0

# Values whose size grows with "+" and "*" in a template.
_SIZED_VALUE_TYPES = (str, list, tuple)
# The part of a printf-style conversion after "%" and any "(key)":
# flags, width, precision, length modifier and conversion character.
_PRINTF_CONVERSION = re.compile(
    r"[-+ #0]*(\*|[0-9]+)?(?:\.(\*|[0-9]*))?[hlL]?(.?)", re.DOTALL
)
_FORMAT_SPEC_NUMBER = re.compile(r"\d+")


@dataclass
class _JinjaRenderBudget:
    deadline: float
    max_iterations: int
    iterations: int = 0

    def step(self) -> None:
        self.iterations += 1
        if self.iterations > self.max_iterations:
            raise PromptRenderLimitError(
                f"Prompt exceeds {_MAX_JINJA_LOOP_ITERATIONS} loop iterations."
            )
        if time.monotonic() > self.deadline:
            raise PromptRenderLimitError(
                f"Prompt rendering exceeded {_MAX_JINJA_RENDER_SECONDS:g}s time budget."
            )


_active_render_budget: ContextVar[_JinjaRenderBudget | None] = ContextVar(
    "_active_render_budget", default=None
)


class PromptRenderLimitError(ValueError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message or f"Prompt exceeds {_MAX_JINJA_RENDER_CHARS} characters."
        )


def _check_render_budget() -> None:
    budget = _active_render_budget.get()
    if budget is not None:
        budget.step()


def _bounded_range(*args: Any) -> Iterable[int]:
    rng = range(*args)
    if len(rng) > _MAX_JINJA_RANGE:
        raise PromptRenderLimitError(
            f"Prompt range exceeds maximum length of {_MAX_JINJA_RANGE}."
        )
    _check_render_budget()

    def _iter_bounded() -> Iterable[int]:
        for value in rng:
            _check_render_budget()
            yield value

    return _iter_bounded()


def _check_render_size(size: int) -> None:
    if size > _MAX_JINJA_RENDER_CHARS:
        raise PromptRenderLimitError()


def _check_render_size_text(digits: str) -> None:
    """Check a width or precision written as digits in a format string."""
    digits = digits.lstrip("0")
    if len(digits) > len(str(_MAX_JINJA_RENDER_CHARS)):
        raise PromptRenderLimitError()
    _check_render_size(int(digits or "0"))


def _check_printf_widths(template: str, values: Any) -> None:
    """Keep printf-style widths and precisions within the render limit."""
    args = values if isinstance(values, tuple) else (values,)
    arg_index = 0
    start = template.find("%")
    while start >= 0:
        position = start + 1
        if template.startswith("(", position):
            # Mapping key: skip to its matching close parenthesis.
            depth = 0
            while position < len(template):
                if template[position] == "(":
                    depth += 1
                elif template[position] == ")":
                    depth -= 1
                position += 1
                if not depth:
                    break
        match = _PRINTF_CONVERSION.match(template, position)
        if match is None:
            return
        width, precision, conversion = match.groups()
        for size in (width, precision):
            if size == "*":
                star_value = args[arg_index] if arg_index < len(args) else None
                if isinstance(star_value, int):
                    _check_render_size(abs(star_value))
                arg_index += 1
            elif size:
                _check_render_size_text(size)
        if conversion != "%":
            arg_index += 1
        start = template.find("%", match.end())


def _bounded_format_filter(value: Any, *args: Any, **kwargs: Any) -> str:
    _check_printf_widths(soft_str(value), kwargs or args)
    return do_format(value, *args, **kwargs)


class _BoundedFormatter(SandboxedFormatter):
    """Sandboxed str.format with widths and precisions within the limit."""

    def format_field(self, value: Any, format_spec: str) -> Any:
        for digits in _FORMAT_SPEC_NUMBER.findall(str(format_spec)):
            _check_render_size_text(digits)
        return super().format_field(value, format_spec)


class _BoundedEscapeFormatter(_BoundedFormatter, EscapeFormatter):
    pass


def _text_size(value: Any) -> int:
    return len(value) if isinstance(value, str) else len(soft_str(value))


def _measured_size(value: Any) -> int:
    """Text size of a value, counting the items of containers recursively.

    A string counts its length. A number counts its digits. A JSON cell counts
    the text it was stored with, which is what it prints. A container counts
    its leaves, each at least one, so a container of empty containers still
    grows with its element count. Measuring stops as soon as the total passes
    the render limit, so the measure itself stays bounded. Any other object
    counts one; its text form is not built.
    """
    limit = _MAX_JINJA_RENDER_CHARS
    total = 0
    steps = 0
    stack: list[tuple[Any, bool]] = [(value, True)]
    while stack:
        item, top = stack.pop()
        steps += 1
        if total > limit or steps > 2 * limit + 2:
            return limit + 1
        if isinstance(item, str):
            total += len(item) if top else max(1, len(item))
        elif isinstance(item, int):
            bits = item.bit_length()
            # Exact text length for ordinary numbers; an upper bound for long ones.
            total += len(str(item)) if bits <= 64 else bits * 30103 // 100000 + 2
        elif isinstance(item, (list, tuple, set, frozenset)):
            if item:
                stack.extend((child, False) for child in item)
            elif not top:
                total += 1
        elif isinstance(item, JsonStr):
            # A JSON cell is printed as the text it was stored with.
            size = _text_size(item._raw)
            total += size if top else max(1, size)
        elif isinstance(item, dict):
            if item:
                for key, child in item.items():
                    stack.append((key, False))
                    stack.append((child, False))
            elif not top:
                total += 1
        elif not top:
            total += 1
    return total


def _check_width(width: Any) -> None:
    if isinstance(width, int):
        _check_render_size(width)


@pass_eval_context
def _bounded_replace(
    eval_ctx: EvalContext, s: Any, old: Any, new: Any, count: Any = None
) -> Any:
    text, target, other = soft_str(s), soft_str(old), soft_str(new)
    matches = text.count(target) if target else len(text) + 1
    if isinstance(count, int) and count >= 0:
        matches = min(matches, count)
    # Escaping can lengthen each character up to six times.
    scale = 6 if eval_ctx.autoescape or eval_ctx.volatile else 1
    growth = matches * max(0, len(other) - len(target))
    _check_render_size(scale * (len(text) + growth))
    return do_replace(eval_ctx, s, old, new, count)


def _bounded_center(value: Any, width: Any = 80) -> str:
    _check_width(width)
    return do_center(value, width)


def _bounded_indent(s: Any, width: Any = 4, *args: Any, **kwargs: Any) -> Any:
    text = soft_str(s)
    pad = width if isinstance(width, int) else _text_size(width)
    _check_render_size(len(text) + max(pad, 0) * (text.count("\n") + 1))
    return do_indent(s, width, *args, **kwargs)


@pass_environment
def _bounded_wordwrap(
    environment: Environment,
    s: Any,
    width: Any = 79,
    break_long_words: bool = True,
    wrapstring: Any = None,
    break_on_hyphens: bool = True,
) -> str:
    _check_width(width)
    text = soft_str(s)
    separator = environment.newline_sequence if wrapstring is None else wrapstring
    step = width if isinstance(width, int) and width > 0 else 1
    lines = len(text) // step + text.count("\n") + 1
    _check_render_size(len(text) + lines * _text_size(separator))
    return do_wordwrap(
        environment, s, width, break_long_words, wrapstring, break_on_hyphens
    )


@pass_environment
def _bounded_truncate(
    environment: Environment,
    s: Any,
    length: Any = 255,
    killwords: bool = False,
    end: Any = "...",
    leeway: Any = None,
) -> str:
    _check_width(length)
    _check_render_size(_text_size(end))
    return do_truncate(environment, s, length, killwords, end, leeway)


@pass_eval_context
def _bounded_join(
    eval_ctx: EvalContext, value: Any, d: Any = "", attribute: Any = None
) -> Any:
    getter: Callable[[Any], Any] = (
        (lambda item: item)
        if attribute is None
        else make_attrgetter(eval_ctx.environment, attribute)
    )
    separator = _text_size(d)
    items: list[Any] = []
    total = 0
    for item in value:
        items.append(item)
        total += _measured_size(getter(item)) + separator
        _check_render_size(total)
    return do_join(eval_ctx, items, d, attribute)


class _BoundedCodeGenerator(CodeGenerator):
    """Checks the size of "~" joins, printed values, and per-render loop budgets."""

    def blockvisit(self, nodes_list: Iterable[nodes.Node], frame: Frame) -> None:
        if frame.loop_frame:
            self.writeline("environment.check_render_budget()")
        super().blockvisit(nodes_list, frame)

    def _output_child_pre(
        self,
        node: nodes.Expr,
        frame: Frame,
        finalize: CodeGenerator._FinalizeInfo,
    ) -> None:
        if frame.eval_ctx.volatile:
            convert = "(escape if context.eval_ctx.autoescape else str)"
        elif frame.eval_ctx.autoescape:
            convert = "escape"
        else:
            convert = "str"
        self.write(f"environment.bounded_text({convert}, ")
        if finalize.src is not None:
            self.write(finalize.src)

    @optimizeconst
    def visit_Concat(self, node: nodes.Concat, frame: Frame) -> None:
        if frame.eval_ctx.volatile:
            join = "(markup_join if context.eval_ctx.volatile else str_join)"
        elif frame.eval_ctx.autoescape:
            join = "markup_join"
        else:
            join = "str_join"
        self.write(f"environment.bounded_join({join}, (")
        for part in node.nodes:
            self.visit(part, frame)
            self.write(", ")
        self.write("))")


class _PromptSandbox(SandboxedEnvironment):
    """Sandbox that keeps values built by a template within the render limit."""

    intercepted_binops = frozenset({"*", "+", "%"})
    code_generator_class = _BoundedCodeGenerator

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.filters["format"] = _bounded_format_filter
        self.filters["replace"] = _bounded_replace
        self.filters["center"] = _bounded_center
        self.filters["indent"] = _bounded_indent
        self.filters["wordwrap"] = _bounded_wordwrap
        self.filters["truncate"] = _bounded_truncate
        self.filters["join"] = _bounded_join
        self.globals["range"] = _bounded_range
        # Compiled templates join every captured body (set blocks, filter
        # blocks, macro and caller bodies) with environment.concat.
        self.concat = self._bounded_concat  # type: ignore[method-assign]

    def check_render_budget(self) -> None:
        _check_render_budget()

    def _bounded_concat(self, parts: Iterable[str]) -> str:
        collected: list[str] = []
        total = 0
        for part in parts:
            collected.append(part)
            total += len(part)
            _check_render_size(total)
        return "".join(collected)

    def bounded_join(
        self, join: Callable[[Iterable[Any]], Any], parts: tuple[Any, ...]
    ) -> Any:
        _check_render_size(sum(_measured_size(part) for part in parts))
        return join(parts)

    def bounded_text(self, convert: Callable[[Any], str], value: Any) -> str:
        _check_render_size(_measured_size(value))
        return convert(value)

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        if operator == "*":
            value, count = left, right
            if isinstance(right, _SIZED_VALUE_TYPES):
                value, count = right, left
            if isinstance(value, _SIZED_VALUE_TYPES) and isinstance(count, int):
                _check_render_size(_measured_size(value) * count)
        elif operator == "+":
            if all(isinstance(side, _SIZED_VALUE_TYPES) for side in (left, right)):
                _check_render_size(_measured_size(left) + _measured_size(right))
        elif operator == "%" and isinstance(left, str):
            _check_printf_widths(left, right)
        elif operator == "%" and isinstance(left, (bytes, bytearray)):
            # latin-1 maps each byte to one character, so positions match.
            _check_printf_widths(left.decode("latin-1"), right)
        return super().call_binop(context, operator, left, right)

    def wrap_str_format(self, value: Any) -> Callable[..., str] | None:
        if super().wrap_str_format(value) is None:
            return None
        template: str = value.__self__
        formatter = (
            _BoundedEscapeFormatter(self, escape=template.escape)
            if isinstance(template, Markup)
            else _BoundedFormatter(self)
        )
        is_format_map = value.__name__ == "format_map"

        def wrapper(*args: Any, **kwargs: Any) -> str:
            if not is_format_map:
                return type(template)(formatter.vformat(template, args, kwargs))
            if kwargs or len(args) != 1:
                raise TypeError("format_map() takes exactly one argument")
            return type(template)(formatter.vformat(template, (), args[0]))

        return update_wrapper(wrapper, value)


_jinja2_env = _PromptSandbox()


class TemplateRenderError(ValueError):
    def __init__(self, category: str):
        self.category = category
        super().__init__(f"Template rendering failed: {category}.")


def _mustache_get_key(key: str, scopes: list[Any], warn: bool = False) -> Any:
    """Mustache key lookup over data only: dict keys and list indexes.

    Installed as chevron's key lookup (chevron is used only in this module).
    Attributes of a value are never read. "." is the current scope. Each
    scope is tried in turn, as in chevron, and a key found nowhere renders
    as "". A callable renders as "". 0, 0.0 and False are returned as
    themselves, and any other falsy value as "".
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
            else:
                break
        else:
            if callable(value):
                return ""
            if isinstance(value, (int, float)) and not value:
                return value
            return value or ""
    return ""


chevron.renderer._get_key = _mustache_get_key


def render_template(
    template_str: str, context: dict, template_format: str | None = None
) -> str:
    """
    Render a template string with the given context.
    Supports multiple formats: f-string, mustache, jinja2.

    Args:
        template_str: The template string
        context: Dictionary of variables to substitute
        template_format: One of 'f-string', 'mustache', 'jinja2' (default: jinja2)

    Returns:
        Rendered string
    """
    if not template_str:
        return template_str or ""

    if template_format in (None, ""):
        template_format = DEFAULT_TEMPLATE_FORMAT

    if template_format == TEMPLATE_FORMAT_FSTRING:
        from tfc.utils.named_field_template import render_named_fields

        # Named fields only: no attribute access, conversions or nested specs,
        # so a saved template reads only the row data in ``context``.
        return render_named_fields(template_str, context)

    elif template_format == TEMPLATE_FORMAT_MUSTACHE:
        # Keys are looked up as data only (_mustache_get_key). Partials are
        # not supported, so nothing is read from disk.
        return str(chevron.render(template_str, context, partials_path=None))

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
            # A template Jinja cannot read is sent as plain text with the
            # values filled in, never compiled. It is held to the same size
            # as a rendered template.
            processed, bindings = bind_spaced_placeholders_as_text(
                template_str, safe_ctx
            )
            rendered = replace_placeholders_literally(processed, safe_ctx, bindings)
            if len(rendered) > _MAX_JINJA_RENDER_CHARS:
                raise PromptRenderLimitError() from None
            return rendered
        remaining = _MAX_JINJA_RENDER_CHARS
        chunks = []
        budget_token = _active_render_budget.set(
            _JinjaRenderBudget(
                deadline=time.monotonic() + _MAX_JINJA_RENDER_SECONDS,
                max_iterations=_MAX_JINJA_LOOP_ITERATIONS,
            )
        )
        try:
            for chunk in _jinja2_env.from_string(processed).generate(
                **render_variables(safe_ctx, bindings, _jinja2_env)
            ):
                _check_render_budget()
                if len(chunk) > remaining:
                    raise PromptRenderLimitError()
                if chunk:
                    remaining -= len(chunk)
                    chunks.append(chunk)
        finally:
            _active_render_budget.reset(budget_token)
        return "".join(chunks)

    else:
        raise ValueError(
            f"Unknown template_format: {template_format}. "
            f"Supported: {TEMPLATE_FORMAT_FSTRING}, {TEMPLATE_FORMAT_MUSTACHE}, {TEMPLATE_FORMAT_JINJA2}"
        )


class JsonStr(dict):
    """Dict subclass that renders as its original JSON string via str()/Jinja.
    Allows {{col.key}} via dict attribute access while {{col}} outputs the raw JSON."""

    def __init__(self, data, raw):
        super().__init__(data)
        self._raw = raw

    def __str__(self):
        return self._raw


def populate_placeholders(
    messages: list[dict], dataset_id, row_id, col_id, model_name, template_format=None
):
    try:
        dataset = Dataset.objects.get(id=dataset_id)
        column_ids = dataset.column_order

        # Create context for Handlebars with proper nesting
        context: dict[str, Any] = {}
        column_info = {}  # For image handling

        # Collect column values
        for column_id in column_ids:
            try:
                if column_id != str(col_id):
                    column = Column.objects.get(id=column_id)
                    cell = Cell.objects.filter(
                        dataset=dataset, column=column, row__id=row_id
                    ).first()

                    if not cell:
                        continue

                    # Store column info for image handling
                    column_info[column_id] = {
                        "value": cell.value if cell.value is not None else "",
                        "data_type": column.data_type,
                        "name": column.name,
                    }

                    # Build nested structure based on column name (e.g., account.name)
                    parts = column.name.split(".")
                    current = context

                    # Determine the value to store - parse JSON for dot notation access.
                    # For any column with a JSON string value, parse it into a
                    # JsonStr dict so {{col.key}} works via Jinja attribute access
                    # while {{col}} still renders as the original JSON string.
                    cell_value = cell.value if cell.value is not None else ""
                    if cell_value and isinstance(cell_value, str):
                        from model_hub.utils.json_path_resolver import parse_json_safely

                        parsed_json, is_valid = parse_json_safely(cell_value)
                        if is_valid and isinstance(parsed_json, dict):
                            cell_value = JsonStr(parsed_json, cell_value)
                        elif (
                            is_valid
                            and isinstance(parsed_json, list)
                            and template_format in ("jinja", "jinja2")
                        ):
                            # Only parse lists for Jinja mode ({% for %} iteration).
                            # Mustache/default mode keeps the raw JSON string.
                            cell_value = parsed_json

                    # Create nested objects
                    for i, part in enumerate(parts):
                        if i == len(parts) - 1:
                            # Set the leaf value (parsed dict for JSON, string otherwise)
                            current[part] = cell_value
                        else:
                            # Create intermediate objects if they don't exist
                            if part not in current:
                                current[part] = {}
                            current = current[part]

                    # Store at sanitized column_id level (hyphens -> underscores for Jinja2)
                    sanitized_col_id = sanitize_uuid_for_jinja(column_id)
                    context[sanitized_col_id] = cell_value
            except Exception as e:
                logger.exception(
                    f"Error processing column {column_id} ({column.name if 'column' in locals() else 'unknown'}): {e}"
                )
                continue

        # All named-field paths must exist before the first part is formatted.
        image_counter = 0
        prepared_texts = None
        if template_format == TEMPLATE_FORMAT_FSTRING:
            prepared_texts = _prepare_named_texts(
                messages,
                column_info,
                context,
                image_counter,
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
                )

            if not processed_content and template_format != TEMPLATE_FORMAT_FSTRING:
                if isinstance(content, str):
                    processed_content = [{"type": "text", "text": content}]
                elif isinstance(content, list):
                    processed_content = content

            # Preserve all message keys (name, tool_calls, tool_call_id, etc.)
            processed_messages.append({**message, "content": processed_content})

        return processed_messages

    except TemplateRenderError as error:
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
        if template_format == TEMPLATE_FORMAT_FSTRING:
            raise
        logger.error("message_processing_failed", category=type(error).__name__)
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
):
    """Process list-type content with proper media handling"""
    processed_content = []

    for item in content:
        if "text" in item:
            # Process text content with templates and media
            text_segments = process_text_with_media(
                item["text"],
                column_info,
                context,
                image_counter,
                model_name,
                template_format=template_format,
                prepared_texts=prepared_texts,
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
):
    """Process string-type content with proper media handling."""
    return process_text_with_media(
        content,
        column_info,
        context,
        image_counter,
        model_name,
        template_format=template_format,
        prepared_texts=prepared_texts,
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
            processed_text = render_template(
                part.text,
                context,
                template_format=effective_format,
            )
        except PromptRenderLimitError:
            raise
        except Exception as error:  # noqa: BLE001 - renderers raise distinct errors
            if template_format != TEMPLATE_FORMAT_FSTRING:
                # Jinja2 and Mustache text that does not parse is sent as written.
                raise
            raise TemplateRenderError(type(error).__name__) from None
        uuid_pattern = r"\{\{[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}\}\}"
        if re.search(uuid_pattern, processed_text, re.IGNORECASE):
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
            )
            messages = remove_empty_text_from_messages(messages)

            run_prompt = RunPrompt(
                model=validated_data.get("model"),
                organization_id=getattr(request, "organization", None)
                or request.user.organization.id,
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
                concurrency=validated_data.get("concurrency"),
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
            RunPrompter.objects.filter(id=run_prompter_id).update(
                status=StatusType.RUNNING.value
            )

            result = process_prompts_single.apply_async(
                args=({"type": "not_started", "prompt_id": run_prompter_id},)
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
            # Set status to FAILED if workflow couldn't start
            RunPrompter.objects.filter(id=run_prompter_id).update(
                status=StatusType.FAILED.value
            )
            return self._gm.internal_server_error_response(
                "Failed to start run prompt workflow"
            )

        return self._gm.success_response("success")


class RunPrompts:
    def __init__(self, run_prompt_id):
        self.run_prompt_id = run_prompt_id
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

    def run_prompt(self, edit_mode=False):
        try:
            self.load_run_prompt_id()

            # Capture updated_at at start to detect if prompt was edited during processing
            start_updated_at = self.run_prompt_model.updated_at

            dataset = Dataset.objects.filter(id=self.run_prompt_model.dataset.id).get()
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
                    source_id=self.run_prompt_id, dataset=self.run_prompt_model.dataset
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
            ).order_by("order")

            # Execute with a maximum of 5 threads
            # Wrap process_row with OTel context propagation for thread safety
            # This ensures trace context flows from Temporal activity into thread pool workers
            wrapped_process_row = wrap_for_thread(self.process_row)

            with ThreadPoolExecutor(
                max_workers=self.run_prompt_model.concurrency
            ) as executor:
                futures = [
                    executor.submit(wrapped_process_row, row, column) for row in rows
                ]

                # Ensure all futures complete
                for future in as_completed(futures):
                    future.result()  # This will raise exceptions if any occurred in a thread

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

            # Only set COMPLETED if:
            # 1. Status is still RUNNING
            # 2. updated_at hasn't changed (no edit happened during processing)
            if (
                current_status == StatusType.RUNNING.value
                and current_updated_at == start_updated_at
            ):
                RunPrompter.objects.filter(id=self.run_prompt_id).update(
                    status=StatusType.COMPLETED.value
                )
            else:
                # Either status changed or prompt was edited during processing
                # Don't overwrite - let the new workflow handle final status
                logger.info(
                    f"run_prompt {self.run_prompt_id} was modified during processing "
                    f"(status={current_status}, updated_at changed={current_updated_at != start_updated_at}). "
                    "Not setting to COMPLETED."
                )

        except Exception as e:
            # Set status to FAILED so it doesn't get stuck in RUNNING
            logger.exception(f"run_prompt failed for {self.run_prompt_id}: {e}")
            try:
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
                else:
                    # Prompt was modified during processing - don't overwrite with FAILED
                    logger.info(
                        f"run_prompt {self.run_prompt_id} was modified during failed execution "
                        f"(status={current_status}). Not setting to FAILED."
                    )
            except Exception:
                pass
            raise

    def process_row(self, row, column, edit_mode=False):
        row_id = str(row.id)
        logger.info(
            "RunPrompts_process_row_started",
            run_prompt_id=str(self.run_prompt_id),
            row_id=row_id,
            column_id=str(column.id),
            edit_mode=edit_mode,
        )
        try:
            # Call litellm with the validated data
            if edit_mode:
                self.is_editing = True
            status = CellStatus.PASS.value
            is_llm_error = False
            # api_call_log_row = None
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
                    elif (
                        api_call_log_row.status == APICallStatusChoices.PROCESSING.value
                    ):
                        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
                        api_call_log_row.save()
                        logger.info(
                            "RunPrompts_process_row_api_call_status_set_success",
                            run_prompt_id=str(self.run_prompt_id),
                            row_id=row_id,
                        )

                # Dual-write: emit usage event for new billing system
                try:
                    try:
                        from ee.usage.schemas.events import UsageEvent
                    except ImportError:
                        UsageEvent = None
                    try:
                        from ee.usage.services.emitter import emit
                    except ImportError:
                        emit = None

                    if emit is not None and UsageEvent is not None:
                        emit(
                            UsageEvent(
                                org_id=str(self.run_prompt_model.organization.id),
                                event_type=APICallTypeChoices.DATASET_RUN_PROMPT.value,
                                properties={
                                    "source": "dataset_run_prompt",
                                    "source_id": str(self.run_prompt_id),
                                },
                            )
                        )
                except Exception:
                    pass  # Metering failure must not break the action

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
                    template_format=(self.run_prompt_model.run_prompt_config or {}).get(
                        "template_format"
                    ),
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
                        if self.run_prompt_model.dataset
                        and self.run_prompt_model.dataset.workspace
                        else None
                    ),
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
                value_info["reason"] = value_info.get("data", {}).get("response")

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

            # if status == CellStatus.ERROR.value:
            #     try:
            #         if api_call_log_row:
            #             api_call_log_row.status = APICallStatusChoices.ERROR.value
            #             api_call_log_row.save()
            #         refund_config = {"evaluation_id": str(self.user_eval_metric_id)}
            #         refund_cost_for_api_call(api_call_log_row, config=refund_config)
            #     except Exception as e:
            #         print(f"Error refunding cost for api call: {str(e)}")
            # else:
            #     try:
            #         if api_call_log_row:
            #             api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            #             api_call_log_row.save()
            #             print(
            #                 f"Updated api call status to processed: {api_call_log_row.id}"
            #             )
            #     except Exception as e:
            #         print(f"Error updating api call status to processed: {str(e)}")

            if self.is_editing:
                logger.info(
                    "RunPrompts_process_row_editing_mode_saving_cell",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                try:
                    # First try to get the existing cell
                    cell = Cell.objects.get(
                        dataset=self.run_prompt_model.dataset,
                        column=column,
                        row=row,
                        deleted=False,  # Add this to ensure we only get active cells
                    )
                    logger.info(
                        "RunPrompts_process_row_existing_cell_found",
                        run_prompt_id=str(self.run_prompt_id),
                        row_id=row_id,
                        cell_id=str(cell.id),
                    )
                    # Update the existing cell
                    # Note: Media (image/audio) is already uploaded to S3 in litellm_response()
                    cell.value = str(response)
                    cell.value_infos = (
                        json.dumps(value_info) if value_info else json.dumps({})
                    )
                    cell.status = status

                    if value_info:
                        cell.prompt_tokens = (
                            value_info.get("metadata", {})
                            .get("usage", {})
                            .get("prompt_tokens", None)
                        )
                        cell.completion_tokens = (
                            value_info.get("metadata", {})
                            .get("usage", {})
                            .get("completion_tokens", None)
                        )
                        cell.response_time = value_info.get("metadata", {}).get(
                            "response_time", None
                        )

                    cell.save()
                    logger.info(
                        "cell_updated",
                        cell_id=str(cell.id),
                        row_id=row_id,
                        run_prompt_id=str(self.run_prompt_id),
                        status=status,
                    )
                except Cell.DoesNotExist:
                    logger.info(
                        "RunPrompts_process_row_cell_not_found_creating_new",
                        run_prompt_id=str(self.run_prompt_id),
                        row_id=row_id,
                    )
                    # Create a new cell if none exists
                    prompt_tokens = None
                    completion_tokens = None
                    response_time = None
                    if value_info:
                        prompt_tokens = (
                            value_info.get("metadata", {})
                            .get("usage", {})
                            .get("prompt_tokens", None)
                        )
                        completion_tokens = (
                            value_info.get("metadata", {})
                            .get("usage", {})
                            .get("completion_tokens", None)
                        )
                        response_time = value_info.get("metadata", {}).get(
                            "response_time", None
                        )

                    cell = Cell.objects.create(
                        dataset=self.run_prompt_model.dataset,
                        column=column,
                        row=row,
                        value=str(response),
                        value_infos=(
                            json.dumps(value_info) if value_info else json.dumps({})
                        ),
                        status=status,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        response_time=response_time,
                    )
                    logger.info(
                        "cell_created_in_edit_mode",
                        cell_id=str(cell.id),
                        row_id=row_id,
                        run_prompt_id=str(self.run_prompt_id),
                        status=status,
                    )
            else:
                logger.info(
                    "RunPrompts_process_row_creating_new_cell",
                    run_prompt_id=str(self.run_prompt_id),
                    row_id=row_id,
                )
                prompt_tokens = None
                completion_tokens = None
                response_time = None
                if value_info:
                    prompt_tokens = (
                        value_info.get("metadata", {})
                        .get("usage", {})
                        .get("prompt_tokens", None)
                    )
                    completion_tokens = (
                        value_info.get("metadata", {})
                        .get("usage", {})
                        .get("completion_tokens", None)
                    )
                    response_time = value_info.get("metadata", {}).get(
                        "response_time", None
                    )

                # Create a Cell object for each processed row
                # Note: Media (image/audio) is already uploaded to S3 in litellm_response()
                cell = Cell.objects.create(
                    dataset=self.run_prompt_model.dataset,
                    column=column,
                    row=row,
                    value=str(response),
                    value_infos=(
                        json.dumps(value_info) if value_info else json.dumps({})
                    ),
                    status=status,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    response_time=response_time,
                )
                logger.info(
                    "cell_created",
                    cell_id=str(cell.id),
                    row_id=row_id,
                    run_prompt_id=str(self.run_prompt_id),
                    status=status,
                )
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
            logger.info(
                "RunPrompts_process_row_cleanup",
                run_prompt_id=str(self.run_prompt_id),
                row_id=row_id,
            )
            close_old_connections()

    def empty_column(self, column):
        cells = Cell.objects.filter(
            dataset=self.run_prompt_model.dataset, column=column, deleted=False
        ).all()

        for cell in cells:
            cell.value = ""  # Empty string instead of None since it's a TextField
            cell.value_infos = json.dumps({})  # Default empty list for JSONField
            cell.status = CellStatus.RUNNING.value
            cell.save()


class AddRunPromptColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=AddRunPromptSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from django.db import transaction

        try:
            validated_data = request.validated_data
            dataset_id = validated_data["dataset_id"]
            name = validated_data["name"]
            config = validated_data[
                "config"
            ]  # This is now a validated dict from PromptConfigSerializer
            run_prompt_config = config.get("run_prompt_config", {})

            # Get dataset and enforce organization isolation
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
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

            output_format = config.get("output_format")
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
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    messages=messages,  # Default empty message
                    temperature=run_prompt_config.get("temperature"),
                    frequency_penalty=run_prompt_config.get("frequency_penalty"),
                    presence_penalty=run_prompt_config.get("presence_penalty"),
                    max_tokens=run_prompt_config.get("max_tokens"),
                    top_p=run_prompt_config.get("top_p"),
                    response_format=config.get("response_format"),
                    tool_choice=config.get("tool_choice"),
                    output_format=config.get(
                        "output_format", "string"
                    ),  # Default to string if not specified
                    dataset=dataset,
                    run_prompt_config=run_prompt_config,
                    concurrency=config.get("concurrency", 5),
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

            # After transaction commits, trigger workflow and update status
            from model_hub.tasks.run_prompt import process_prompts_single

            try:
                # Set status to RUNNING before triggering workflow
                RunPrompter.objects.filter(id=run_prompter_id).update(
                    status=StatusType.RUNNING.value
                )

                result = process_prompts_single.apply_async(
                    args=({"type": "not_started", "prompt_id": run_prompter_id},)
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
                # Set status to FAILED if workflow couldn't start
                RunPrompter.objects.filter(id=run_prompter_id).update(
                    status=StatusType.FAILED.value
                )
                return self._gm.internal_server_error_response(
                    "Failed to start run prompt workflow"
                )

            return self._gm.success_response("Run prompt column added successfully")

        except Exception as e:
            traceback.print_exc()
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in adding run prompt column: {error_message}")
            return self._gm.internal_server_error_response(error_message)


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
            if (
                dataset.organization_id
                != (
                    getattr(request, "organization", None) or request.user.organization
                ).id
            ):
                return self._gm.not_found("Dataset not found")

            rows = Row.objects.filter(
                dataset_id=dataset_id, order__in=row_indices, deleted=False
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
                model_name=config.get("model", ""), organization_id=organization_id
            )
            model_manager.get_api_key(
                organization_id=organization_id,
                workspace_id=workspace_id,
                provider=provider,
            )

            responses = []
            value_infos: dict[str, Any] = {"metadata": {"usage": {}, "cost": {}}}
            for row in rows:
                try:
                    output_format = config.get("output_format", "string")
                    messages = populate_placeholders(
                        config.get("messages", []),
                        dataset_id=dataset_id,
                        row_id=row.id,
                        col_id=None,
                        model_name=config.get("model", ""),
                    )
                    if output_format != "audio":
                        messages = remove_empty_text_from_messages(messages)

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
                    )
                    response, value_infos = run_prompt.litellm_response()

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
                    responses.append(str(e))
                    value_infos = {"metadata": {"usage": {}, "cost": {}}}
            return self._gm.success_response(
                {
                    "responses": responses,
                    "token_usage": value_infos.get("metadata", {}).get("usage", {}),
                    "cost": value_infos.get("metadata", {}).get("cost", {}),
                }
            )

        except (MissingProviderKeyError, UnavailableModelError) as exc:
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
    )
    def post(self, request, *args, **kwargs):
        from django.db import transaction

        try:
            validated_data = request.validated_data
            dataset_id = validated_data["dataset_id"]
            column_id = validated_data["column_id"]
            config = validated_data["config"]
            name = validated_data["name"]
            run_prompt_config = config.get("run_prompt_config", {})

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

                Cell.objects.filter(column=column).update(
                    value="",
                    value_infos=json.dumps({}),
                    status=CellStatus.RUNNING.value,
                )

                messages = config.get("messages", run_prompter.messages)
                output_format = config.get("output_format", run_prompter.output_format)

                if output_format != "audio":
                    messages = remove_empty_text_from_messages(messages)

                # Update RunPrompter instance
                run_prompter.name = name if name is not None else run_prompter.name
                run_prompter.model = config.get("model", run_prompter.model)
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
                run_prompter.output_format = config.get(
                    "output_format", run_prompter.output_format
                )
                run_prompter.concurrency = config.get(
                    "concurrency", run_prompter.concurrency
                )
                run_prompter.status = (
                    StatusType.RUNNING.value
                )  # Set to RUNNING immediately

                run_prompter.run_prompt_config = config.get(
                    "run_prompt_config", run_prompter.run_prompt_config
                )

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

                # Store run_prompter id for triggering workflow after transaction
                run_prompter_id = str(run_prompter.id)

            # Directly trigger the Temporal workflow after transaction commits
            from model_hub.tasks.run_prompt import process_prompts_single

            try:
                result = process_prompts_single.apply_async(
                    args=({"type": "editing", "prompt_id": run_prompter_id},)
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
                # Set status to FAILED if workflow couldn't start
                RunPrompter.objects.filter(id=run_prompter_id).update(
                    status=StatusType.FAILED.value
                )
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
            column_id = request.query_params.get("column_id")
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


class RetrieveRunPromptOptionsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: RunPromptOptionsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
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
                available_models.append(model.copy())

            # Get provider status across native ApiKeys and AI Gateway BYOK credentials
            from model_hub.services.gateway_provider_keys import (
                get_gateway_provider_names,
            )

            providers = LiteLlmModelProvider.get_choices()
            existing_keys = set(
                ApiKey.objects.filter(organization=organization).values_list(
                    "provider", flat=True
                )
            )
            existing_keys.update(
                get_gateway_provider_names(organization_id, workspace_id=workspace_id)
            )

            # Create provider lookup dictionary directly
            provider_has_key = {
                provider[0]: provider[0] in existing_keys for provider in providers
            }

            # Add is_available based on provider status
            for model in available_models:
                provider = model.get("providers")
                model["is_available"] = provider_has_key.get(provider, False)

            # Get available tools for the organization
            given_tools = Tools.objects.filter(
                organization=getattr(request, "organization", None)
                or request.user.organization
            ).values("id", "name", "config", "config_type", "description")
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

    @swagger_auto_schema(
        responses={
            200: DatasetRunPromptStatsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id):
        try:
            # Enforce organization isolation - verify dataset belongs to user's org
            dataset = Dataset.objects.filter(id=dataset_id, deleted=False).first()
            if (
                not dataset
                or dataset.organization_id
                != (
                    getattr(request, "organization", None) or request.user.organization
                ).id
            ):
                return self._gm.not_found("Dataset not found")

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

            response = get_prompt_stats(run_prompters, dataset_id)

            return self._gm.success_response(response)

        except (ValidationError, ValueError) as e:
            error_message = get_specific_error_message(e)
            logger.warning("invalid_run_prompt_stats_request", error=error_message)
            return self._gm.bad_request(error_message)
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in fetching run prompt data: {error_message}")
            return self._gm.internal_server_error_response(error_message)


class LiteLLMModelListView(APIView):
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
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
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
        one_time_model_providers_update()
        exclude_providers = query.get("exclude_providers", [])

        # Optimization: Fetch all ApiKeys for the org and build a set of providers with valid keys/configs
        # Do this early to avoid unnecessary model processing if we need to filter by availability
        valid_providers = set(
            ApiKey.objects.filter(organization=organization)
            .filter(
                Q(key__regex=r"^(?!\s*$).+")
                | Q(config_json__regex=r"^(?!(\s*|{}|null)$).+")
            )
            .values_list("provider", flat=True)
        )

        valid_providers.update(
            CustomAIModel.objects.filter(organization=organization).values_list(
                "provider", flat=True
            )
        )

        workspace = getattr(request, "workspace", None)
        workspace_id = getattr(workspace, "id", None)

        from model_hub.services.gateway_provider_keys import (
            get_gateway_provider_names,
        )

        valid_providers.update(
            get_gateway_provider_names(organization.id, workspace_id=workspace_id)
        )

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
                        matched_model = model_manager.find_hidden_model(
                            canonical_name
                        )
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
        response_data = []

        # Pre-compute provider checks
        json_provider_set = set(PROVIDERS_WITH_JSON)

        for model in available_models:
            if model is None:
                continue

            provider = model.get("providers", "")

            # Combine provider exclusion checks
            if exclude_providers and provider in exclude_providers:
                continue

            # Cache logo URL lookup
            if provider not in logo_cache:
                logo_cache[provider] = ProviderLogoUrls.get_url_by_provider(provider)

            # Simplified key_type determination
            key_type = model.get("mode") if model.get("mode") else "text"

            # Use dict comprehension for model data
            model_data = {
                "model_name": model["model_name"],
                "providers": provider,
                "is_available": provider in valid_providers,
                "logo_url": logo_cache[provider],
                "best_for": model.get("best_for"),
                "use_case": model.get("use_case"),
                "cutoff": model.get("cutoff"),
                "rate_limits": model.get("rate_limits"),
                "latency": model.get("latency"),
                "pricing": model.get("pricing"),
                "type": key_type,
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

            # Get the organization from the request
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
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
                workspace=getattr(request, "workspace", None),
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
            user_org = (
                getattr(request, "organization", None) or request.user.organization
            )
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
                if row_ids and len(row_ids) > 0:
                    row_ids = list(
                        Row.objects.filter(dataset=run_prompt.dataset, deleted=False)
                        .exclude(id__in=row_ids)
                        .values_list("id", flat=True)
                    )
                else:
                    row_ids = list(
                        Row.objects.filter(
                            dataset=run_prompt.dataset, deleted=False
                        ).values_list("id", flat=True)
                    )
            run_all_prompts_task.apply_async(args=(run_prompt_ids, row_ids))
            return self._gm.success_response(
                {"success": "Run prompts queued for processing."}
            )
        except Exception as e:
            error_message = get_specific_error_message(e)
            logger.exception(f"Error in running prompt on rows: {error_message}")
            return self._gm.internal_server_error_response(error_message)


@temporal_activity(time_limit=3600, queue="tasks_l")
def run_all_prompts_task(run_prompt_ids, row_ids):
    try:
        for run_prompt_id in run_prompt_ids:
            run_prompt = RunPrompter.objects.get(id=run_prompt_id)
            run_prompt.status = StatusType.RUNNING.value
            run_prompt.save(update_fields=["status"])

            # Initialize the RunPrompts with the provided run_prompt_id
            run_prompts = RunPrompts(run_prompt_id=run_prompt_id)
            run_prompts.load_run_prompt_id()

            # Update the status of the cells to RUNNING
            Cell.objects.filter(
                row_id__in=row_ids, column__source_id=run_prompt_id, deleted=False
            ).update(
                status=StatusType.RUNNING.value, value=None, value_infos=json.dumps({})
            )

            # Run the prompt for each row ID
            for row_id in row_ids:
                try:
                    row = Row.objects.get(id=row_id)
                    column = Column.objects.get(source_id=run_prompt_id)
                    run_prompts.process_row(row, column, edit_mode=True)
                except Exception as e:
                    run_prompt.status = StatusType.FAILED.value
                    run_prompt.save(update_fields=["status"])
                    raise e

            run_prompt.status = StatusType.COMPLETED.value
            run_prompt.save(update_fields=["status"])

    except Exception as e:
        # Handle exceptions and log errors
        error_message = get_specific_error_message(e)
        logger.exception(f"Error in run all prompts task: {error_message}")
        # Optionally update the run prompt status to FAILED
        try:
            run_prompt = RunPrompter.objects.get(id=run_prompt_id)
            run_prompt.status = StatusType.FAILED.value
            run_prompt.save(update_fields=["status"])
        except Exception:
            pass
