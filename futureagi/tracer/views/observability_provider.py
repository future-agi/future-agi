import math

import structlog
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from accounts.utils import get_request_organization
from common.utils.page_limits import clamp_page_size
from simulate.models import AgentDefinition
from simulate.services.agent_definition import (
    is_masked,
    resolve_stored_api_key,
)
from simulate.services.harness_agent_versions import environment_owned
from tfc.routers import force_primary
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import ProjectSourceChoices
from tracer.serializers.observability_provider import (
    ObservabilityProviderListResponseSerializer,
    ObservabilityProviderSerializer,
    VerifyApiKeyRequestSerializer,
    VerifyAssistantIdRequestSerializer,
    VerifyResponseSerializer,
)
from tracer.services.collector_ingest import collector_grants_enabled
from tracer.services.observability_providers import ObservabilityService
from tracer.services.observability_switch import (
    PROVIDER_IMPORT_DISABLED,
    ObservabilityRefused,
    check_observability_prerequisites,
    refusal_body,
)
from tracer.utils.otel import get_or_create_project

logger = structlog.get_logger(__name__)


def _linked_agent(provider, *, lock: bool = False) -> AgentDefinition | None:
    queryset = AgentDefinition.no_workspace_objects.filter(
        observability_provider=provider,
        organization_id=provider.organization_id,
        deleted=False,
    ).order_by("pk")
    if lock:
        queryset = queryset.select_for_update(no_key=True, of=("self",))
    return queryset.first()


def _project_environment_managed_refusal(project, organization_id) -> Response | None:
    if project is None or organization_id is None:
        return None
    provider_ids = ObservabilityProvider.no_workspace_objects.filter(
        project=project,
        organization_id=organization_id,
    ).values_list("pk", flat=True)
    agents = list(
        AgentDefinition.no_workspace_objects.filter(
            Q(production_project=project)
            | Q(observability_provider_id__in=provider_ids),
            organization_id=organization_id,
            deleted=False,
        )
        .order_by("pk")
        .select_for_update(no_key=True, of=("self",))
    )
    for agent in agents:
        refusal = _environment_managed_refusal(agent)
        if refusal is not None:
            return refusal
    return None


def _environment_managed_refusal(agent: AgentDefinition | None) -> Response | None:
    # The environment that made an agent decides its observability; turning off or
    # removing its poller here would also drop the poller its production link needs.
    if agent is None:
        return None
    with force_primary():
        owned = environment_owned(agent.pk)
    if not owned:
        return None
    return Response(
        build_error_envelope(
            "An environment manages this agent; change it from there",
            status_code=status.HTTP_409_CONFLICT,
            code="managed_by_environment",
        ),
        status=status.HTTP_409_CONFLICT,
    )


# Adds the refusal above to the documented responses; the defaults stay.
environment_managed_errors = swagger_auto_schema(
    responses={409: ApiErrorResponseSerializer}
)


@method_decorator(name="update", decorator=environment_managed_errors)
@method_decorator(name="partial_update", decorator=environment_managed_errors)
@method_decorator(name="destroy", decorator=environment_managed_errors)
class ObservabilityProviderViewSet(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    """
    API endpoints for managing Observability Providers.
    """

    serializer_class = ObservabilityProviderSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        queryset = super().get_queryset()
        project_id = self.request.query_params.get("project_id")
        if project_id:
            queryset = queryset.filter(project_id=project_id)
        return queryset

    @validated_request(responses={200: ObservabilityProviderListResponseSerializer})
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            total_count = queryset.count()

            page_number = max(0, int(request.query_params.get("page_number", 0)))
            page_size = clamp_page_size(
                int(request.query_params.get("page_size", 20)), default=20
            )

            start = page_number * page_size
            end = start + page_size

            total_pages = math.ceil(total_count / page_size)
            next_page_number = (
                page_number + 1 if (page_number + 1) < total_pages else None
            )

            paginated_queryset = queryset[start:end]
            serializer = self.get_serializer(paginated_queryset, many=True)

            response = {
                "metadata": {
                    "total_count": total_count,
                    "current_page": page_number,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "next_page": next_page_number,
                },
                "providers": serializer.data,
            }

            return self._gm.success_response(response)
        except Exception as e:
            logger.exception(f"Error listing observability providers: {e}")
            return self._gm.bad_request(
                get_error_message("ERROR_FETCHING_OBSERVABILITY_PROVIDERS")
            )

    def create(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            if (
                serializer.validated_data.get("enabled", True)
                and not collector_grants_enabled()
            ):
                return Response(
                    refusal_body(ObservabilityRefused((PROVIDER_IMPORT_DISABLED,))),
                    status=status.HTTP_400_BAD_REQUEST,
                )

            project_name = serializer.validated_data["project_name"]

            _org = get_request_organization(request)
            workspace = getattr(request, "workspace", None)
            project = get_or_create_project(
                project_name=project_name,
                organization_id=_org.id if _org else None,
                project_type="observe",
                user_id=str(request.user.id),
                workspace_id=str(workspace.id) if workspace else None,
                source=ProjectSourceChoices.SIMULATOR.value,
            )

            target_org = (
                getattr(request, "organization", None) or request.user.organization
            )
            with transaction.atomic():
                refusal = _project_environment_managed_refusal(
                    project, target_org.id if target_org else None
                )
                if refusal is not None:
                    return refusal
                serializer.save(
                    project=project,
                    organization=target_org,
                    workspace=workspace,
                )
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception(f"Error creating observability provider: {e}")
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_PROVIDER"))

    def _provider_not_found(self):
        return self._gm.not_found(get_error_message("OBSERVABILITY_PROVIDER_NOT_FOUND"))

    def retrieve(self, request, *args, **kwargs):
        try:
            return super().retrieve(request, *args, **kwargs)
        except (Http404, ObservabilityProvider.DoesNotExist):
            return self._provider_not_found()
        except Exception as e:
            logger.exception(f"Error retrieving observability provider: {e}")
            return self._gm.bad_request(
                get_error_message("OBSERVABILITY_PROVIDER_NOT_FOUND")
            )

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            with transaction.atomic():
                agent = _linked_agent(instance, lock=True)
                refusal = _environment_managed_refusal(agent)
                if refusal is not None:
                    return refusal
                serializer = self.get_serializer(
                    instance, data=request.data, partial=True
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                if serializer.validated_data.get("enabled") and not instance.enabled:
                    if agent is not None:
                        check_observability_prerequisites(agent)
                    elif not collector_grants_enabled():
                        raise ObservabilityRefused((PROVIDER_IMPORT_DISABLED,))
                self.perform_update(serializer)
            return self._gm.success_response(serializer.data)
        except (Http404, ObservabilityProvider.DoesNotExist):
            return self._provider_not_found()
        except ObservabilityRefused as error:
            return Response(refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except ValidationError as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:
            logger.exception(f"Error updating observability provider: {e}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_UPDATE_OBSERVABILITY_PROVIDER")
            )

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            with transaction.atomic():
                refusal = _environment_managed_refusal(
                    _linked_agent(instance, lock=True)
                )
                if refusal is not None:
                    return refusal
                self.perform_destroy(instance)
            return self._gm.success_response(
                "Observability provider deleted successfully."
            )
        except (Http404, ObservabilityProvider.DoesNotExist):
            return self._provider_not_found()
        except Exception as e:
            logger.exception(f"Error deleting observability provider: {e}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_DELETE_OBSERVABILITY_PROVIDER")
            )

    def perform_create(self, serializer):
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            workspace=getattr(self.request, "workspace", None),
        )

    @validated_request(
        request_serializer=VerifyApiKeyRequestSerializer,
        responses={200: VerifyResponseSerializer, 400: ApiErrorResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def verify_api_key(self, request):
        try:
            provider = request.data.get("provider")
            api_key = request.data.get("api_key")
            agent_id = request.data.get("agent_id")

            if is_masked(api_key):
                api_key = resolve_stored_api_key(
                    organization=get_request_organization(request),
                    workspace=getattr(request, "workspace", None),
                    agent_id=agent_id,
                    provider=provider,
                    masked_value=api_key,
                )
                if not api_key:
                    return self._gm.bad_request(
                        "Enter the API key for this provider and try again."
                    )

            # VAPI/RETELL/BLAND support key verification; reject the rest clearly.
            if provider in (
                ProviderChoices.VAPI,
                ProviderChoices.RETELL,
                ProviderChoices.BLAND,
            ):
                status_code = ObservabilityService.verify_api_key(
                    provider=provider,
                    api_key=api_key,
                )
                if status_code == 200:
                    return self._gm.success_response("API key verified successfully.")
                else:
                    return self._gm.bad_request("Invalid API key.")
            else:
                return self._gm.bad_request(
                    f"API key verification is not supported for provider: {provider}"
                )
        except Exception as e:  # noqa: BLE001 - provider boundary, logs the class only
            logger.error("verify_api_key_failed", error_type=type(e).__name__)
            return self._gm.bad_request(
                "Could not verify the API key. Check the key and try again."
            )

    @validated_request(
        request_serializer=VerifyAssistantIdRequestSerializer,
        responses={200: VerifyResponseSerializer, 400: ApiErrorResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def verify_assistant_id(self, request):
        try:
            assistant_id = request.data.get("assistant_id")
            api_key = request.data.get("api_key")
            provider = request.data.get("provider")
            agent_id = request.data.get("agent_id")
            if is_masked(api_key):
                api_key = resolve_stored_api_key(
                    organization=get_request_organization(request),
                    workspace=getattr(request, "workspace", None),
                    agent_id=agent_id,
                    provider=provider,
                    masked_value=api_key,
                )
                if not api_key:
                    return self._gm.bad_request(
                        "Enter the API key for this provider and try again."
                    )

            # VAPI/RETELL/BLAND have an assistant/pathway to verify against.
            if provider in (
                ProviderChoices.VAPI,
                ProviderChoices.RETELL,
                ProviderChoices.BLAND,
            ):
                status_code = ObservabilityService.verify_assistant_id(
                    provider=provider,
                    assistant_id=assistant_id,
                    api_key=api_key,
                )
                if status_code == 200:
                    return self._gm.success_response(
                        "Assistant ID verified successfully."
                    )
                else:
                    return self._gm.bad_request("Invalid assistant ID.")
            else:
                return self._gm.bad_request(
                    f"Assistant ID verification is not supported for provider: {provider}"
                )
        except Exception as e:  # noqa: BLE001 - provider boundary, logs the class only
            logger.error("verify_assistant_id_failed", error_type=type(e).__name__)
            return self._gm.bad_request(
                "Could not verify the assistant ID. Check the ID and API key and try again."
            )
