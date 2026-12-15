# views.py
import re
import traceback

import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Lower
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.utils import get_request_organization
from agentic_eval.core_evals.run_prompt.available_models import (
    VERTEX_SDK_MISSING_MESSAGE,
    vertex_ai_sdk_available,
    vertex_model_requires_sdk,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from model_hub.models.metric import Metric
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    CustomAIModelBaselineRequestSerializer,
    CustomAIModelCreateRequestSerializer,
    CustomAIModelCreateResponseSerializer,
    CustomAIModelDefaultMetricRequestSerializer,
    CustomAIModelDeleteRequestSerializer,
    CustomAIModelEditRequestSerializer,
    CustomAIModelEditResponseSerializer,
    CustomAIModelPriceListResponseSerializer,
    CustomAIModelPriceRequestSerializer,
    CustomAIModelPriceResponseSerializer,
    CustomAIModelPriceSerializer,
    CustomAIModelUpdateRequestSerializer,
    ModelHubPaginatedResponseSerializer,
    ModelHubStatusMessageResponseSerializer,
    ModelHubStringResultResponseSerializer,
)
from model_hub.serializers.custom_models import (
    CustomAIModelSerializer,
    CustomAIModelsListSerializer,
)
from model_hub.services.custom_model_prices import (
    PriceRefused,
    add_price,
    custom_models_for_request,
)
from model_hub.utils.azure_endpoints import normalize_azure_custom_model_config
from model_hub.utils.clickhouse import get_model_volume
from model_hub.utils.custom_model_credentials import (
    BEDROCK_API_KEYS_CONFLICT,
    DISALLOWED_CREDENTIAL_FIELDS,
    MODEL_PROVIDER_MISMATCH,
    bedrock_api_keys,
    custom_model_credential_error,
    disallowed_credential_fields,
    model_name_provider_mismatch,
)
from model_hub.utils.model_endpoints import (
    INVALID_MODEL_CONFIGURATION,
    CustomModelConfigError,
    assert_model_config_endpoints_allowed,
    normalize_custom_model_config,
    submitted_config_not_valid,
    whitelist_model_config,
)
from model_hub.utils.utils import validate_model_working
from model_hub.utils.workspace_scope import (
    request_workspace,
    request_workspace_filter,
    request_workspace_or_org_filter,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.base_viewset import has_no_workspace_access, without_workspace
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.ssrf_guard import SsrfBlocked

logger = structlog.get_logger(__name__)


BEDROCK_MODEL_ID_MESSAGE = (
    "Enter the exact Bedrock model ID or supported inference-profile ID, "
    "not a display name such as Claude."
)

_BEDROCK_FAMILY_LABELS = {
    "claude",
    "my claude",
    "gpt",
    "llama",
    "titan",
    "nova",
    "mistral",
    "command",
}


def invalid_bedrock_model_id(model_name) -> bool:
    """A Bedrock model_name is an invocation ID, not a display label.

    Family names such as "Claude" reach LiteLLM Invoke with no vendor and
    fail as Unknown provider=None. Reject those before any provider call.
    Real IDs contain a vendor separator (dot, slash, or colon) and never
    contain whitespace, so "Claude 3.5 Sonnet" is a label even with a dot.
    A route prefix does not turn a label into an ID: "bedrock/Claude" is
    still the family name.
    """
    if not isinstance(model_name, str):
        return True
    stripped = model_name.strip()
    if not stripped or stripped != model_name or len(stripped) > 255:
        return True
    if not stripped.isprintable() or any(char.isspace() for char in stripped):
        return True
    if stripped.rsplit("/", 1)[-1].lower() in _BEDROCK_FAMILY_LABELS:
        return True
    return not any(separator in stripped for separator in (".", "/", ":"))


def _vertex_sdk_missing(provider, model_name) -> bool:
    """A Vertex AI model litellm can only call through the ``vertexai`` SDK,
    on an image built without it (the optional ``gcp`` extra)."""
    return (
        str(provider or "").strip().lower() == "vertex_ai"
        and vertex_model_requires_sdk(model_name, "vertex_ai")
        and not vertex_ai_sdk_available()
    )


def _restore_plain_key_config_for_save(ai_model):
    if ai_model.key_config:
        ai_model.key_config = ai_model.actual_json


def _checked_config(provider, config_json):
    """``config_json`` as it may be saved for ``provider``: a ``custom``
    configuration normalized to its one endpoint, an openai, azure, bedrock
    or sagemaker one cut down to the keys that provider needs (any other key
    would reach litellm as an argument: extra_headers, an endpoint
    override), and every base URL in it allowed by the deployment's address
    policy. Checked whatever validation path runs, since a key-only
    validation never looks at config_json. Raises CustomModelConfigError or
    SsrfBlocked, whose text is for the user.
    """
    if config_json and str(provider).strip().lower() == "custom":
        config_json = normalize_custom_model_config(config_json)
    elif config_json:
        config_json = whitelist_model_config(provider, config_json)
    assert_model_config_endpoints_allowed(config_json, allow_unresolvable=True)
    return config_json


def _rename_credential_error(ai_model, new_model_name):
    """The message when a custom model may not take ``new_model_name``.

    A rename keeps the saved credentials, so they are checked again, and the
    new name may not point to another provider than the model's own.
    """
    provider = str(ai_model.provider or "").strip().lower()
    if provider != "custom" and model_name_provider_mismatch(new_model_name, provider):
        return MODEL_PROVIDER_MISMATCH
    return custom_model_credential_error(provider, ai_model.actual_json or {})


def _workspace_scoped(queryset, request):
    if request_workspace(request) is None:
        return without_workspace(queryset, request)
    return queryset.filter(request_workspace_filter(request))


def _org_custom_ai_model_queryset(request):
    return CustomAIModel.no_workspace_objects.filter(
        organization=get_request_organization(request),
    )


def _custom_ai_model_queryset(request):
    return custom_models_for_request(request)


def _org_model_name_exists(request, model_name, *, exclude_id=None):
    """Check active custom model names across the whole organization.

    Matches ``CustomAIModel``'s unique constraint on
    ``(organization, user_model_id, deleted)``, which spans all workspaces and
    providers in the organization.
    """
    queryset = _org_custom_ai_model_queryset(request).filter(
        user_model_id=model_name,
    )
    if exclude_id is not None:
        queryset = queryset.exclude(id=exclude_id)
    return queryset.exists()


def _api_key_queryset(request):
    return _workspace_scoped(
        ApiKey.no_workspace_objects.filter(
            organization=get_request_organization(request),
        ),
        request,
    )


def _normalize_custom_model_environment(environment):
    if environment is None:
        return None
    canonical_values = {
        value.lower(): value for value, _label in CustomAIModel.EnvTypes.choices
    }
    return canonical_values.get(str(environment).lower(), environment)


ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE = (
    "Organization-level custom models are read-only within a workspace."
)


def _org_model_read_only_response():
    message = ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE
    return GeneralMethods().forbidden_response(message)


def _is_read_only_org_model(workspace_id, request) -> bool:
    """Organization-level custom models (workspace IS NULL) are read-only
    when accessed from any workspace."""
    return workspace_id is None and request_workspace(request) is not None


def _custom_ai_model_read_queryset(request):
    """Custom models usable in the caller's workspace: the workspace's own
    models plus organization-level models (``workspace IS NULL``)."""
    organization = get_request_organization(request)
    if organization is None:
        return CustomAIModel.no_workspace_objects.none()
    queryset = CustomAIModel.no_workspace_objects.filter(organization=organization)
    workspace = request_workspace(request)
    if workspace is None:
        if has_no_workspace_access(request):
            return queryset.none()
        return without_workspace(queryset, request)
    if (
        workspace.organization_id != organization.pk
        or getattr(workspace, "deleted", False)
        or not getattr(workspace, "is_active", True)
    ):
        return queryset.none()
    return queryset.filter(request_workspace_or_org_filter(request))


class CustomAIModelView(APIView):
    """Return all the models that belongs to a user organization"""

    serializer_class = CustomAIModelSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @staticmethod
    def _get_model_volume_or_default(model_id):
        try:
            return get_model_volume(model_ids=[model_id])
        except Exception as exc:
            logger.warning(
                "Error fetching custom model volume",
                model_id=str(model_id),
                error=str(exc),
            )
            return 0, 0

    @swagger_auto_schema(
        responses={
            200: ModelHubPaginatedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        sort_order = request.query_params.get("sort_order")
        search_query = request.query_params.get("search_query")

        ai_models = _custom_ai_model_read_queryset(request).order_by("-created_at")

        if sort_order:
            if sort_order == "asc":
                ai_models = ai_models.order_by(Lower("user_model_id"))
            elif sort_order == "desc":
                ai_models = ai_models.order_by(Lower(F("user_model_id")).desc())

        if search_query:
            pattern = rf"(?i){re.escape(search_query)}"
            ai_models = ai_models.filter(user_model_id__regex=pattern)

        paginator = ExtendedPageNumberPagination()
        page_models = list(paginator.paginate_queryset(ai_models, request) or [])
        is_workspace_request = request_workspace(request) is not None
        result_page = list(
            CustomAIModelSerializer(
                page_models,
                many=True,
                context={"omit_org_model_credentials": is_workspace_request},
            ).data
        )

        editable_providers = [
            res.get("provider")
            for model_obj, res in zip(page_models, result_page, strict=True)
            if not _is_read_only_org_model(model_obj.workspace_id, request)
        ]
        api_keys_all = (
            _api_key_queryset(request).filter(provider__in=editable_providers)
            if editable_providers
            else ApiKey.no_workspace_objects.none()
        )
        provider_key_map = {res.provider: res for res in api_keys_all}
        for model_obj, res in zip(page_models, result_page, strict=True):
            is_read_only = _is_read_only_org_model(model_obj.workspace_id, request)
            res["read_only"] = is_read_only
            res["volume"], res["total_count"] = self._get_model_volume_or_default(
                res["id"]
            )
            if is_read_only:
                res["config_json"] = None
            elif not res.get("config_json"):
                try:
                    api_key = provider_key_map.get(res.get("provider"))

                    if api_key:
                        keys = api_key.masked_actual_key
                        res.update(
                            {
                                "config_json": (
                                    {"key": keys} if isinstance(keys, str) else keys
                                )
                            }
                        )
                except Exception as e:
                    # Log the error but don't break the response
                    logger.warning(
                        f"Error fetching API keys for model {res.get('id')}: {e}"
                    )

            if res["provider"].startswith("custom_"):
                res["provider"] = "custom"

        return paginator.get_paginated_response(result_page)


class CustomAIModelCreateView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=CustomAIModelCreateRequestSerializer,
        responses={
            200: CustomAIModelCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            data = request.validated_data
            model_provider = data.get("model_provider")
            model_name = data.get("model_name")
            input_token_cost = data.get("input_token_cost")
            output_token_cost = data.get("output_token_cost")
            config_json = data.get("config_json", {})
            key = data.get("key", None)
            user_organization = get_request_organization(self.request)

            if not model_provider:
                return self._gm.bad_request("Model Provider Required!")
            # Every check below, validation and the saved row use one spelling,
            # so "Vertex_AI" cannot skip the Vertex AI branch.
            model_provider = str(model_provider).strip().lower()

            if (
                str(model_provider).strip().lower() == "bedrock"
                or str(model_provider).strip().lower() == "sagemaker"
            ):
                if str(model_provider).strip().lower() == "bedrock" and (
                    invalid_bedrock_model_id(model_name)
                ):
                    return self._gm.bad_request(
                        {"model_name": [BEDROCK_MODEL_ID_MESSAGE]}
                    )
                # A Bedrock API key comes with its region: in config_json as
                # {"key"|"api_key", "aws_region_name"}, or as the top-level key
                # with the region in config_json, which is then saved with it.
                # It is the bearer token and wins over AWS keys at run time, so
                # it is what is validated; two different keys are refused.
                bedrock_key = None
                if model_provider == "bedrock":
                    bedrock_keys = bedrock_api_keys(config_json, key)
                    if len(bedrock_keys) > 1:
                        return self._gm.bad_request(BEDROCK_API_KEYS_CONFLICT)
                    bedrock_key = bedrock_keys[0] if bedrock_keys else None
                has_aws_fields = all(
                    field in config_json
                    for field in (
                        "aws_access_key_id",
                        "aws_secret_access_key",
                        "aws_region_name",
                    )
                )
                if not (has_aws_fields or key or bedrock_key):
                    return self._gm.bad_request(get_error_message("MISSING_AWS_KEY"))
                if bedrock_key:
                    # Validated and saved as the same key and region.
                    api_key_params = {
                        "key": bedrock_key,
                        "aws_region_name": config_json.get("aws_region_name"),
                    }
                    if key:
                        config_json = {**config_json, "key": key}
                elif has_aws_fields:
                    api_key_params = {
                        "aws_access_key_id": config_json["aws_access_key_id"],
                        "aws_secret_access_key": config_json["aws_secret_access_key"],
                        "aws_region_name": config_json["aws_region_name"],
                    }
                else:
                    api_key_params = {"key": key}

            elif str(model_provider).strip().lower() == "azure":
                normalized = normalize_azure_custom_model_config(config_json)
                required_keys = ["api_base", "api_key"]
                if normalized.get("azure_endpoint_type") != "foundry":
                    required_keys.append("api_version")
                if (
                    not all(
                        normalized.get(required_key) for required_key in required_keys
                    )
                ) and (not key):
                    return self._gm.bad_request(get_error_message("MISSING_AZURE_KEY"))
                if not key:
                    api_key_params = {
                        "api_base": normalized["api_base"],
                        "api_key": normalized["api_key"],
                    }
                    if normalized.get("api_version"):
                        api_key_params["api_version"] = normalized["api_version"]
                    # Update config_json with normalized values and endpoint type
                    config_json = {
                        **config_json,
                        "api_base": normalized["api_base"],
                        "api_key": normalized["api_key"],
                        "azure_endpoint_type": normalized["azure_endpoint_type"],
                    }
                    if normalized.get("api_version"):
                        config_json["api_version"] = normalized["api_version"]
                else:
                    api_key_params = {"key": key}

            elif (str(model_provider).strip().lower() == "vertex_ai") or (
                str(model_provider).strip().lower() == "custom"
            ):
                if model_provider == "vertex_ai" and not model_name.startswith(
                    "vertex_ai/"
                ):
                    model_name = f"vertex_ai/{model_name}"
                if _vertex_sdk_missing(model_provider, model_name):
                    return self._gm.bad_request(VERTEX_SDK_MISSING_MESSAGE)
                if (not config_json) and (not key):
                    return self._gm.bad_request(get_error_message("MISSING_JSON_KEY"))
                if not key:
                    api_key_params = {
                        "config_json": config_json,
                    }
                else:
                    api_key_params = {"key": key}

            elif str(model_provider).strip().lower() == "openai":
                if not config_json:
                    return self._gm.bad_request(get_error_message("MISSING_OPENAI_KEY"))
                api_key_params = {"api_key": config_json.get("key")}
                if config_json.get("api_base"):
                    api_key_params.update({"api_base": config_json["api_base"]})

            if str(
                model_provider
            ).strip().lower() != "custom" and model_name_provider_mismatch(
                model_name, model_provider
            ):
                return self._gm.bad_request(MODEL_PROVIDER_MISMATCH)

            config_copy = config_json.copy()
            # Check both what is validated now and what later runs read back
            # before stripping any fields or running endpoint checks.
            for credentials in (api_key_params, config_copy):
                credential_error = custom_model_credential_error(
                    model_provider, credentials
                )
                if credential_error:
                    return self._gm.bad_request(credential_error)
                if disallowed_credential_fields(credentials):
                    return self._gm.bad_request(DISALLOWED_CREDENTIAL_FIELDS)

            if model_provider in ("bedrock", "sagemaker") and isinstance(
                config_json, dict
            ):
                aws_region = config_json.get("aws_region_name")
                if aws_region is not None and (
                    not isinstance(aws_region, str)
                    or not re.fullmatch(
                        r"[a-z]{2}(?:-gov|-iso[a-z]*)?-[a-z]+-\d+",
                        aws_region.strip(),
                    )
                ):
                    return self._gm.bad_request("Invalid AWS region name.")

            if submitted_config_not_valid([config_json, key], provider=model_provider):
                return self._gm.bad_request(INVALID_MODEL_CONFIGURATION)

            # The URLs saved below are checked whichever path validated.
            try:
                config_json = _checked_config(model_provider, config_json)
            except (CustomModelConfigError, SsrfBlocked) as e:
                return self._gm.bad_request(str(e))
            config_copy = config_json.copy()

            res = validate_model_working(
                model_name=model_name, api_key=api_key_params, provider=model_provider
            )
            if isinstance(res, Exception):
                return self._gm.bad_request(str(res))

            if _org_model_name_exists(request, model_name):
                return self._gm.bad_request(
                    get_error_message("MODEL_NAME_ALREADY_EXISTS")
                )

            try:
                with transaction.atomic():
                    model = CustomAIModel.objects.create(
                        user_model_id=model_name,
                        provider=str(model_provider).strip().lower(),
                        input_token_cost=input_token_cost,
                        output_token_cost=output_token_cost,
                        match_pattern=data.get("match_pattern", ""),
                        match_priority=data.get("match_priority", 0),
                        organization=user_organization,
                        workspace=request_workspace(request),
                        key_config=config_copy,
                        user=request.user,
                        deleted=False,
                    )
            except (IntegrityError, ValidationError):
                if _org_model_name_exists(request, model_name):
                    return self._gm.bad_request(
                        get_error_message("MODEL_NAME_ALREADY_EXISTS")
                    )
                raise
            detail_rates = {
                field: data[field]
                for field in (
                    "cache_read_token_cost",
                    "cache_write_token_cost",
                    "reasoning_token_cost",
                )
                if data.get(field) is not None
            }
            if detail_rates:
                # The initial price row was written with the model; give it
                # the submitted cache/reasoning rates in the same request.
                CustomAIModelPrice.objects.filter(
                    custom_model_id=model.id, effective_from=model.created_at
                ).update(**detail_rates)

            return self._gm.success_response(
                {
                    "status": "success",
                    "message": f"{model_name} Model created successfully",
                    "data": {"id": model.id},
                }
            )
        except Exception as e:
            logger.exception(f"Erro in CustomAIModelCreateView: {e}")
            return self._gm.bad_request(get_error_message("UNABLE_TO_CREATE_MODEL"))


class CustomAIModelDetailsView(APIView):
    serializer_class = CustomAIModelSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={200: CustomAIModelSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, id, *args, **kwargs):
        """Return details regarding a particular model, given his id"""
        ai_model = _custom_ai_model_read_queryset(request).filter(id=id).first()
        if not ai_model:
            return self._gm.not_found("Custom AI model not found")
        is_read_only = _is_read_only_org_model(ai_model.workspace_id, request)
        ai_model_serializer = CustomAIModelSerializer(
            ai_model,
            context={"omit_org_model_credentials": is_read_only},
        )
        data = {**ai_model_serializer.data, "read_only": is_read_only}
        if is_read_only:
            data["config_json"] = None
        return Response(data)

    @validated_request(
        request_serializer=CustomAIModelUpdateRequestSerializer,
        responses={200: CustomAIModelSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        """Update custom model details"""
        data = request.validated_data
        input_token_cost = data.get("input_token_cost")
        output_token_cost = data.get("output_token_cost")
        try:
            ai_model = _custom_ai_model_read_queryset(request).filter(id=id).first()
            if not ai_model:
                return self._gm.not_found("Custom AI model not found")
            if _is_read_only_org_model(ai_model.workspace_id, request):
                return _org_model_read_only_response()
            new_model_name = data.get("model_name")
            if new_model_name and _org_model_name_exists(
                request, new_model_name, exclude_id=ai_model.id
            ):
                return self._gm.bad_request(get_error_message("MODEL_NAME_IS_USED"))
            if input_token_cost is not None:
                ai_model.input_token_cost = input_token_cost
            if output_token_cost is not None:
                ai_model.output_token_cost = output_token_cost
            if new_model_name:
                if str(
                    ai_model.provider or ""
                ).strip().lower() == "bedrock" and invalid_bedrock_model_id(
                    new_model_name
                ):
                    return self._gm.bad_request(
                        {"model_name": [BEDROCK_MODEL_ID_MESSAGE]}
                    )
                rename_error = _rename_credential_error(ai_model, new_model_name)
                if rename_error:
                    return self._gm.bad_request(rename_error)
                ai_model.user_model_id = new_model_name
            _restore_plain_key_config_for_save(ai_model)
            for field in ("match_pattern", "match_priority"):
                if field in data:
                    setattr(ai_model, field, data[field])
            try:
                with transaction.atomic():
                    ai_model.save()
            except (IntegrityError, ValidationError):
                if new_model_name and _org_model_name_exists(
                    request, new_model_name, exclude_id=ai_model.id
                ):
                    msg = get_error_message("MODEL_NAME_IS_USED")
                    return self._gm.bad_request(msg)
                raise

            ai_model_serializer = CustomAIModelSerializer(ai_model)

            return Response({**ai_model_serializer.data}, status=200)

        except Exception as e:
            return Response(build_error_envelope(str(e), status_code=400), status=400)


class UpdateMetricCustomAIModelView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CustomAIModelDefaultMetricRequestSerializer,
        responses={
            200: ModelHubStatusMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        """Update default metric of the model given model id in request and information of metric in the body"""
        user_organization = get_request_organization(self.request)

        data = request.validated_data
        ai_model_id = id
        new_metrics_id = data.get("metric_id")

        try:
            ai_model = _custom_ai_model_read_queryset(request).get(id=ai_model_id)
            if _is_read_only_org_model(ai_model.workspace_id, request):
                return _org_model_read_only_response()
            new_metrics = (
                Metric.objects.select_related("model")
                .filter(
                    id=new_metrics_id,
                    model_id=ai_model_id,
                    model__organization=user_organization,
                )
                .filter(
                    request_workspace_filter(request, field_name="model__workspace")
                )
                .get()
            )
            ai_model.default_metric = new_metrics
            _restore_plain_key_config_for_save(ai_model)
            ai_model.save()

            return Response(
                {
                    "status": "success",
                    "message": "Custom AI model updated successfully",
                }
            )

        except CustomAIModel.DoesNotExist:
            return GeneralMethods().not_found("Custom AI model not found")
        except Metric.DoesNotExist:
            return GeneralMethods().not_found("Metric not found")


class UpdateBaselineDatasetCustomAIModelView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CustomAIModelBaselineRequestSerializer,
        responses={
            200: ModelHubStatusMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        data = request.validated_data
        ai_model_id = id
        environment = _normalize_custom_model_environment(data.get("environment"))
        version = data.get("model_version")

        try:
            ai_model = _custom_ai_model_read_queryset(request).get(id=ai_model_id)
            if _is_read_only_org_model(ai_model.workspace_id, request):
                return _org_model_read_only_response()
            ai_model.baseline_model_environment = environment
            ai_model.baseline_model_version = version
            _restore_plain_key_config_for_save(ai_model)
            ai_model.save()

            return Response(
                {
                    "status": "success",
                    "message": "AI model updated successfully",
                }
            )

        except CustomAIModel.DoesNotExist:
            return GeneralMethods().not_found("AI model not found")


class CustomAIModelListView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ModelHubPaginatedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        search_query = request.query_params.get("search_query")
        limit = request.query_params.get("limit")

        ai_models = (
            _custom_ai_model_read_queryset(request)
            .values(
                "id", "user_model_id", "match_pattern", "match_priority", "workspace_id"
            )
            .order_by("-created_at")
        )

        if search_query:
            pattern = rf"(?i){re.escape(search_query)}"
            ai_models = ai_models.filter(user_model_id__regex=pattern)

        paginator = ExtendedPageNumberPagination()
        paginator.page_size = int(limit) if limit else 10
        page_rows = list(paginator.paginate_queryset(ai_models, request) or [])
        result_page = list(CustomAIModelsListSerializer(page_rows, many=True).data)
        for row, serialized in zip(page_rows, result_page, strict=True):
            serialized["read_only"] = _is_read_only_org_model(
                row["workspace_id"], request
            )

        return paginator.get_paginated_response(result_page)


class DeleteCustomAIModelView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=CustomAIModelDeleteRequestSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def delete(self, request, *args, **kwargs):
        ai_model_ids = request.validated_data.get("ids", [])
        try:
            if (
                ai_model_ids
                and request_workspace(request) is not None
                and _custom_ai_model_read_queryset(request)
                .filter(id__in=ai_model_ids, workspace__isnull=True)
                .exists()
            ):
                return _org_model_read_only_response()
            write_queryset = _custom_ai_model_queryset(request)
            if request_workspace(request) is not None:
                write_queryset = write_queryset.filter(workspace__isnull=False)
            for model_id in ai_model_ids:
                # SECURITY: Only delete models belonging to user's organization
                write_queryset.filter(
                    id=model_id,
                ).update(deleted=True, user_model_id=self._gm.generate_random_text())

            return self._gm.success_response("AI model deleted successfully")

        except CustomAIModel.DoesNotExist:
            return self._gm.bad_request("AI model not found")
        except Exception as e:
            return self._gm.bad_request(str(e))


class EditCustomModel(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: CustomAIModelEditResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        model_id = request.query_params.get("id", None)

        if not model_id:
            return self._gm.bad_request("Model ID is required.")
        try:
            model = _custom_ai_model_read_queryset(request).get(id=model_id)
            if _is_read_only_org_model(model.workspace_id, request):
                return _org_model_read_only_response()
            # The columns go stale when a scheduled price takes effect, so the
            # form shows the price in effect now.
            price = model.price_at()
            data = {
                "model_name": model.user_model_id,
                "input_token_cost": price.input_token_cost,
                "output_token_cost": price.output_token_cost,
                "match_pattern": model.match_pattern,
                "match_priority": model.match_priority,
                "model_provider": (
                    model.provider
                    if not model.provider.startswith("custom_")
                    else "custom"
                ),
            }
            # Try to get API key if it exists (may not exist for all models)
            api_keys = (
                _api_key_queryset(request).filter(provider=model.provider).first()
            )
            if api_keys:
                keys = api_keys.masked_actual_key
                data.update({"key" if api_keys.actual_key else "config_json": keys})
            return self._gm.success_response(data)

        except CustomAIModel.DoesNotExist:
            return self._gm.bad_request("Model not found")
        except Exception as e:
            traceback.print_exc()
            return self._gm.bad_request(str(e))

    @validated_request(
        request_serializer=CustomAIModelEditRequestSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request, *args, **kwargs):
        model_id = request.validated_data.get("id", None)

        if not model_id:
            return self._gm.bad_request("Model ID is required")

        try:
            data = request.validated_data
            model_name = data.get("model_name", None)
            input_token_cost = data.get("input_token_cost", None)
            output_token_cost = data.get("output_token_cost", None)
            config_json = data.get("config_json", {})
            key = data.get("key", None)

            model = _custom_ai_model_read_queryset(request).get(id=model_id)
            if _is_read_only_org_model(model.workspace_id, request):
                return _org_model_read_only_response()
            # Check the ID only when it is about to be saved or sent to the
            # provider. A cost-only edit of an older row leaves it untouched,
            # as the details update does.
            checks_model_id = bool(model_name or key or config_json)
            if model_name and not (key or config_json):
                # A rename alone keeps the saved credentials: check them and
                # the new name's provider.
                rename_error = _rename_credential_error(model, model_name)
                if rename_error:
                    return self._gm.bad_request(rename_error)
            elif (
                model_name
                and str(model.provider or "").strip().lower() != "custom"
                and model_name_provider_mismatch(model_name, model.provider)
            ):
                return self._gm.bad_request(MODEL_PROVIDER_MISMATCH)
            if not model_name:
                model_name = model.user_model_id
            if (
                checks_model_id
                and str(model.provider or "").strip().lower() == "bedrock"
                and invalid_bedrock_model_id(model_name)
            ):
                return self._gm.bad_request({"model_name": [BEDROCK_MODEL_ID_MESSAGE]})
            if (key or config_json) and _vertex_sdk_missing(model.provider, model_name):
                return self._gm.bad_request(VERTEX_SDK_MISSING_MESSAGE)
            if key or config_json:
                if key:
                    validation_params = {"api_key": key}
                else:
                    validation_config = (
                        config_json.copy()
                        if isinstance(config_json, dict)
                        else config_json
                    )
                    validation_params = (
                        {"config_json": validation_config}
                        if model.provider in ["vertex_ai", "custom"]
                        else validation_config
                    )
                # Check both what is validated now and what is saved below:
                # with key and config_json both sent, config_json is saved.
                to_check = [validation_params]
                if key and config_json:
                    to_check.append(config_json)
                is_bedrock = str(model.provider or "").strip().lower() == "bedrock"
                saved_config = config_json if isinstance(config_json, dict) else {}
                if is_bedrock and len(bedrock_api_keys(saved_config, key)) > 1:
                    # The key validated now must be the key saved and run.
                    return self._gm.bad_request(BEDROCK_API_KEYS_CONFLICT)
                for credentials in to_check:
                    if disallowed_credential_fields(credentials):
                        return self._gm.bad_request(DISALLOWED_CREDENTIAL_FIELDS)
                if submitted_config_not_valid(
                    [config_json, key], provider=model.provider
                ):
                    return self._gm.bad_request(INVALID_MODEL_CONFIGURATION)
                if config_json:
                    try:
                        config_json = _checked_config(model.provider, config_json)
                    except (CustomModelConfigError, SsrfBlocked) as e:
                        return self._gm.bad_request(str(e))
                    if not key:
                        validation_config = (
                            config_json.copy()
                            if isinstance(config_json, dict)
                            else config_json
                        )
                        validation_params = (
                            {"config_json": validation_config}
                            if model.provider in ["vertex_ai", "custom"]
                            else validation_config
                        )
                checked_credentials = [validation_params]
                if key and config_json:
                    checked_credentials.append(config_json)
                for credentials in checked_credentials:
                    credential_error = custom_model_credential_error(
                        model.provider, credentials
                    )
                    if credential_error:
                        return self._gm.bad_request(credential_error)
                try:
                    res = validate_model_working(
                        model_name=model_name,
                        api_key=validation_params,
                        provider=model.provider,
                    )

                    if str(res) == INVALID_MODEL_CONFIGURATION:
                        # Refused before any call: the forms' plain sentence.
                        return self._gm.bad_request(INVALID_MODEL_CONFIGURATION)
                    if isinstance(res, Exception):
                        return self._gm.bad_request(
                            "Model_validation Failed. Please enter correct details."
                        )
                except Exception:
                    return self._gm.bad_request("Model Validation failed.")

            if model_name != model.user_model_id and _org_model_name_exists(
                request, model_name, exclude_id=model.id
            ):
                return self._gm.bad_request(
                    get_error_message("MODEL_NAME_ALREADY_EXISTS")
                )

            model.user_model_id = model_name if model_name else model.user_model_id
            if input_token_cost is not None:
                model.input_token_cost = input_token_cost
            if output_token_cost is not None:
                model.output_token_cost = output_token_cost
            if config_json:
                model.key_config = config_json
            elif key:
                model.key_config = {"key": key}
            else:
                _restore_plain_key_config_for_save(model)
            for field in ("match_pattern", "match_priority"):
                if field in data:
                    setattr(model, field, data[field])
            try:
                with transaction.atomic():
                    model.save()
            except (IntegrityError, ValidationError):
                if _org_model_name_exists(request, model_name, exclude_id=model.id):
                    return self._gm.bad_request(
                        get_error_message("MODEL_NAME_ALREADY_EXISTS")
                    )
                raise

            return self._gm.success_response("Model updated Successfully")

        except CustomAIModel.DoesNotExist:
            return self._gm.bad_request("AI model not found")
        except Exception as e:
            return self._gm.bad_request(str(e))


class CustomAIModelPriceHistoryView(APIView):
    """Effective-dated prices of a custom model (USD per 1M tokens).

    Rows are append-only: a new price applies to spans that start at or after
    its effective_from; stored span costs are never re-priced."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: CustomAIModelPriceListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, id, *args, **kwargs):
        ai_model = _custom_ai_model_queryset(request).filter(id=id).first()
        if not ai_model:
            return self._gm.not_found("Custom AI model not found")
        prices = ai_model.price_history.order_by("effective_from")
        return self._gm.success_response(
            CustomAIModelPriceSerializer(prices, many=True).data
        )

    @validated_request(
        request_serializer=CustomAIModelPriceRequestSerializer,
        responses={
            200: CustomAIModelPriceResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        data = request.validated_data
        ai_model = _custom_ai_model_queryset(request).filter(id=id).first()
        if not ai_model:
            return self._gm.not_found("Custom AI model not found")
        try:
            price = add_price(ai_model, data, created_by=request.user)
        except PriceRefused as exc:
            return self._gm.bad_request(str(exc))
        return self._gm.success_response(CustomAIModelPriceSerializer(price).data)
