import json
import re
from datetime import datetime
from typing import Any, cast

import requests
import structlog
from django.db import models, transaction
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from accounts.authentication import viewer_denied
from common.utils.page_limits import enforce_page_size
from model_hub.utils.workspace_scope import knowledge_base_in_scope
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.serializers.agent_definition import AgentDefinitionSerializer
from simulate.serializers.harness_job import CONNECTOR_ALIASES
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionBulkDeleteRequestSerializer,
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
    AgentDefinitionFilterSerializer,
    AgentRunsQuerySerializer,
    FetchAssistantRequestSerializer,
    configured_connector,
    connect_prompt,
    validate_agent_edit_changes,
)
from simulate.serializers.response.agent_definition import (
    AgentDefinitionBulkDeleteResponseSerializer,
    AgentDefinitionCreateResponseSerializer,
    AgentDefinitionDeleteResponseSerializer,
    AgentDefinitionDetailResponseSerializer,
    AgentDefinitionEditResponseSerializer,
    AgentDefinitionListPageSerializer,
    AgentDefinitionListResponseSerializer,
    AgentDefinitionResponseSerializer,
    AgentRunsResponseSerializer,
    FetchAssistantResponseSerializer,
    ProductionProjectConflictResponseSerializer,
)
from simulate.serializers.response.agent_version import (
    AgentVersionListResponseSerializer,
)
from simulate.services.agent_connect import found_check_required
from simulate.services.agent_definition import (
    CredentialsNeedReentry,
    WebsocketFields,
    delete_agent,
    delete_agents,
    is_masked,
    merge_websocket_secrets,
    resolve_stored_api_key,
    sync_provider_credentials,
)
from simulate.services.agent_epoch_constraints import set_epoch_constraints
from simulate.services.agent_overview import (
    agent_must_pass_summary,
    annotate_agent_rows,
    environment_refs,
    filter_agent_rows,
    observability_on,
    observe_project_detail,
    recent_agent_runs,
    version_list_context,
)
from simulate.services.agent_versions import (
    connected_payload,
    document_prompt,
    manual_version,
    store_provider_document,
)
from simulate.services.configured_agent import ensure_configured_document
from simulate.services.harness_agent_changes import poll_interval_seconds
from simulate.services.harness_agent_versions import (
    configured_prompt,
    connected_agent,
    create_agent_version,
    environment_owned,
    provider_agent,
    provider_agent_key,
    resnapshot_version,
)
from simulate.services.harness_provider import request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.production_project import (
    ProductionProjectConflict,
    ProductionProjectError,
    apply_production_project_selection,
    conflict_body,
    extract_project_selection,
    lock_project_row,
)
from simulate.services.provider_profile import (
    CONNECTOR_PROVIDERS,
    connect_document,
    profile_digest,
    reads_at_connect,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import CURRENT
from simulate.services.voice_binding_writer import edit_binding, lock_request_agent
from tfc.ee_stub import _ee_stub

try:
    from ee.voice.services.vapi_service import VapiService
except ImportError:
    VapiService = _ee_stub("VapiService")
from tfc.ee_gating import FeatureUnavailable
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorWithDetailsResponseSerializer
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination, PageSizeTooLarge
from tracer.constants.external_endpoints import ObservabilityRoutes
from tracer.models.observability_provider import ProviderChoices
from tracer.models.replay_session import ReplaySession
from tracer.services.observability_providers import (
    OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
)
from tracer.services.observability_switch import (
    ObservabilityRefused,
    lock_org_project_links,
    observability_is_on,
    refusal_body,
    set_agent_observability,
)
from tracer.utils.otel import ResourceLimitError
from tracer.utils.replay_session import (
    link_agent_to_replay_session,
    replay_session_for_agent_link,
)

logger = structlog.get_logger(__name__)


_CONFIGURED_CONNECTORS = ("livekit", "phone")


class _ChecksOnly(Exception):
    pass


class AgentInUse(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "agent_in_use"


def _conflict(exc: HostedHarnessError) -> Response:
    return Response(
        build_error_envelope(exc.message, status_code=exc.status_code, code=exc.code),
        status=exc.status_code,
    )


def _text(value) -> str:
    return str(value or "").strip()


def _connected_kind(validated) -> str | None:
    provider = _text(validated.get("provider"))
    voice = validated.get("agent_type") == AgentDefinition.AgentTypeChoices.VOICE
    if reads_at_connect(
        provider, _text(validated.get("assistant_id")), _text(validated.get("api_key"))
    ):
        return "retell_chat" if provider == "retell" and not voice else provider
    return configured_connector(validated)


def _provider_key(validated):
    if _connected_kind(validated) == "livekit":
        return provider_agent_key(
            "livekit",
            _text(validated.get("livekit_agent_name")),
            _text(validated.get("agent_type")),
            _text(validated.get("contact_number")),
            _text(validated.get("livekit_url")),
        )
    return provider_agent_key(
        _text(validated.get("provider")),
        _text(validated.get("assistant_id")),
        _text(validated.get("agent_type")),
        _text(validated.get("contact_number")),
    )


def _already_connected(agent, message="This agent is already connected") -> Response:
    return Response(
        {
            "message": message,
            "agent": AgentDefinitionResponseSerializer(agent).data,
            "exists": True,
        },
        status=status.HTTP_200_OK,
    )


def _stored_prompt(agent) -> str:
    versions = [
        v for v in (agent.active_version, agent.latest_version) if v is not None
    ]
    runtimes = {
        row.agent_version_id: row
        for row in HarnessAgentVersionRuntime.no_workspace_objects.defer(
            "credential_blob", "diff"
        ).filter(agent_version_id__in=[v.id for v in versions])
    }
    saw_configured_runtime = False
    for version in versions:
        runtime = runtimes.get(version.id)
        if runtime is None:
            continue
        if runtime.source_kind in (
            HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            HarnessAgentVersionRuntime.SourceKind.PHONE,
        ):
            saw_configured_runtime = True
            target_prompt = configured_prompt({"agent": runtime.agent_payload or {}})
            if target_prompt:
                return target_prompt
    if saw_configured_runtime:
        return ""
    prompts = [agent.description, *(getattr(v, "description", "") for v in versions)]
    return next((_text(p) for p in prompts if _text(p)), "")


def _reconnected(agent, validated, user) -> Response:
    prompt = _text(connect_prompt(validated))
    if not prompt or configured_connector(validated) is None:
        return _already_connected(agent)
    stored = _stored_prompt(agent)
    if stored == prompt:
        return _already_connected(agent)
    if stored:
        return _already_connected(
            agent,
            "This agent is already connected; its system prompt was left unchanged",
        )
    try:
        version = manual_version(agent, prompt=prompt, user=user)
    except HostedHarnessError as exc:
        if exc.code == "prompt_in_source":
            return _already_connected(
                agent,
                "This agent is already connected; its system prompt was left unchanged",
            )
        raise
    return _already_connected(
        agent,
        f"This agent is already connected; its system prompt was saved as v{version.version_number}. Set it as production once its check passes to build with it",
    )


def _connect_secrets(connector: str, validated) -> dict[str, str]:
    if connector == "livekit":
        values = {
            "LIVEKIT_URL": validated.get("livekit_url"),
            "LIVEKIT_API_KEY": validated.get("livekit_api_key"),
            "LIVEKIT_API_SECRET": validated.get("livekit_api_secret"),
        }
    elif connector in CONNECTOR_PROVIDERS:
        values = {CONNECTOR_ALIASES[connector][0]: validated.get("api_key")}
    else:
        values = {}
    return {name: _text(value) for name, value in values.items() if _text(value)}


def _connect_target(connector: str, validated) -> str:
    if connector == "livekit":
        return _text(validated.get("livekit_agent_name"))
    if connector == "phone":
        return _text(validated.get("contact_number"))
    return _text(validated.get("assistant_id"))


def _connect_version(request, agent, validated, connector, creds_input, document):
    description = connect_prompt(validated)
    source: dict = {}
    if connector in CONNECTOR_PROVIDERS:
        source = {"kind": "provider"}
        if document is not None:
            source["profile_digest"] = profile_digest(document["extension"]["profile"])
    prompt = (document_prompt(document) if document is not None else "") or description
    version = create_agent_version(
        agent,
        parent=None,
        env=None,
        source=source,
        prompt=prompt or None,
        agent_payload=connected_payload(
            connector,
            target=_connect_target(connector, validated),
            inbound=validated.get("inbound", True),
            speaks_first=validated.get("target_speaks_first"),
            prompt=description,
            livekit_url=_text(validated.get("livekit_url")),
        ),
        secret_values=_connect_secrets(connector, validated) or None,
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        user=request.user,
    )
    if connector != "phone":
        # A LiveKit connect keeps the submitted label (livekit or livekit_bridge):
        # call preparation reads it from the version's snapshot.
        label = (
            creds_input.provider
            if connector == "livekit"
            else CONNECTOR_PROVIDERS.get(connector, connector)
        )
        sync_provider_credentials(
            version, creds_input.model_copy(update={"provider": label})
        )
    AgentVersion.objects.filter(id=version.id).update(
        commit_message=validated["commit_message"]
    )
    version.refresh_from_db()
    return version


def soft_delete_agent_definition_and_versions(agent):
    deleted_at = timezone.now()
    AgentVersion.objects.filter(agent_definition=agent).update(
        deleted=True,
        deleted_at=deleted_at,
    )
    agent.deleted = True
    agent.deleted_at = deleted_at
    agent.save(update_fields=["deleted", "deleted_at", "updated_at"])


class AgentDefinitionView(APIView):
    """
    API View to list agent definitions for an organization with pagination and search,
    and to bulk-delete agent definitions.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=AgentDefinitionFilterSerializer,
        responses={
            200: AgentDefinitionListPageSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
        framework_query_params=("page", "limit"),
    )
    def get(self, request, *args, **kwargs):
        """
        Get paginated list of agent definitions for the user's organization.
        """
        try:
            enforce_page_size(request.query_params.get("limit"))
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            validated = request.validated_query_data
            search_query = validated.get("search", "").strip()
            required_agent_id = validated.get("agent_definition_id", None)

            # Use Subquery to get latest version info in a single query (avoid N+1)
            from django.db.models import OuterRef, Subquery

            latest_version_subquery = (
                AgentVersion.objects.filter(agent_definition=OuterRef("pk"))
                .order_by("-version_number")
                .values("version_number")[:1]
            )
            latest_version_id_subquery = (
                AgentVersion.objects.filter(agent_definition=OuterRef("pk"))
                .order_by("-version_number")
                .values("id")[:1]
            )

            agents = (
                filter_agent_rows(
                    annotate_agent_rows(
                        AgentDefinition.objects.filter(
                            organization=user_organization,
                        ),
                        workspace=request_workspace(request),
                    ),
                    validated,
                )
                .annotate(
                    _latest_version=Subquery(latest_version_subquery),
                    _latest_version_id=Subquery(latest_version_id_subquery),
                )
                .select_related("observability_provider__project", "production_project")
            )

            # Apply search filter
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                agents = agents.filter(
                    models.Q(agent_name__regex=pattern)
                    | models.Q(contact_number__regex=pattern)
                    | models.Q(description__regex=pattern)
                    | models.Q(assistant_id__regex=pattern)
                )

            # If required_agent_id is provided, fetch it separately to place it first
            required_agent = None
            if required_agent_id:
                required_agent_id_str = str(required_agent_id)
                try:
                    required_agent = agents.get(id=required_agent_id_str, deleted=False)
                except AgentDefinition.DoesNotExist:
                    pass

            page = int(request.query_params.get("page", 1))
            if required_agent and page == 1:
                agents = agents.exclude(id=required_agent.id).order_by("-created_at")
                paginator = ExtendedPageNumberPagination()
                result_page = paginator.paginate_queryset(agents, request)
                paginator.page.paginator.count += 1
                result_page = [required_agent] + result_page[
                    : paginator.get_page_size(request) - 1
                ]
            else:
                if required_agent:
                    agents = agents.exclude(id=required_agent.id)
                agents = agents.order_by("-created_at")
                paginator = ExtendedPageNumberPagination()
                result_page = paginator.paginate_queryset(agents, request)

            serializer = AgentDefinitionListResponseSerializer(
                result_page,
                many=True,
                context={
                    "environments": environment_refs(
                        result_page, workspace=request_workspace(request)
                    )
                },
            )
            return paginator.get_paginated_response(serializer.data)

        except (NotFound, PageSizeTooLarge):
            raise
        except APIException:
            raise
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to retrieve agent definitions: {str(e)}"
            )

    @viewer_denied("delete agents")
    @validated_request(
        request_serializer=AgentDefinitionBulkDeleteRequestSerializer,
        responses={
            200: AgentDefinitionBulkDeleteResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def delete(self, request):
        """
        Bulk soft-delete agent definitions.
        """
        try:
            agent_ids = request.validated_data["agent_ids"]

            updated_agents, updated_versions, skipped = delete_agents(
                getattr(request, "organization", None) or request.user.organization,
                agent_ids,
            )

            response_data = {
                "message": "Agents deleted successfully",
                "agents_updated": updated_agents,
                "versions_updated": updated_versions,
                "skipped_agent_ids": skipped,
            }
            return Response(
                AgentDefinitionBulkDeleteResponseSerializer(response_data).data,
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to delete agents: {str(e)}"
            )


class CreateAgentDefinitionView(APIView):
    """
    API View to create a new agent definition.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("create an agent")
    @validated_request(
        request_serializer=AgentDefinitionCreateRequestSerializer,
        responses={
            200: AgentDefinitionCreateResponseSerializer,
            201: AgentDefinitionCreateResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ProductionProjectConflictResponseSerializer,
            422: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def post(self, request, *args, **kwargs):
        """
        Create a new agent definition with its first version. A Vapi or Retell
        assistant, or a LiveKit agent name and URL, already connected in the
        workspace answers its agent instead.
        """
        try:
            validated = request.validated_data
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            workspace = getattr(request, "workspace", None) or getattr(
                request.user, "workspace", None
            )
            user_id = str(request.user.id)
            project_selection = extract_project_selection(validated, request.data)
            enable_observability = validated.get("observability_enabled", False)
            assistant_id = validated.get("assistant_id")
            api_key = validated.get("api_key")
            provider = validated.get("provider")
            replay_session_id = validated.get("replay_session_id")
            turn_on_observability = (
                enable_observability
                and assistant_id != ""
                and api_key != ""
                and provider
                in [
                    ProviderChoices.VAPI,
                    ProviderChoices.RETELL,
                    ProviderChoices.BLAND,
                    ProviderChoices.OTHERS,
                ]
            )
            if validated.get("knowledge_base") and not knowledge_base_in_scope(
                request, validated.get("knowledge_base")
            ):
                return self._gm.bad_request("Knowledge base not found")

            with transaction.atomic():
                # Refuse unknown/foreign targets before saving any agent,
                # version or credentials. Keep the target locked through link.
                if replay_session_id:
                    replay_session_for_agent_link(replay_session_id, request)

                # Create agent definition — livekit_* fields are NOT model
                # columns, they're routed to ProviderCredentials below.
                agent = AgentDefinition(
                    agent_name=validated["agent_name"],
                    agent_type=validated["agent_type"],
                    description=description,
                    provider=provider,
                    assistant_id=assistant_id,
                    authentication_method=validated.get("authentication_method") or "",
                    language=validated.get("language"),
                    languages=validated.get("languages") or ["en"],
                    contact_number=validated.get("contact_number"),
                    inbound=validated.get("inbound", True),
                    target_speaks_first=validated.get("target_speaks_first"),
                    knowledge_base_id=validated.get("knowledge_base"),
                    model=validated.get("model"),
                    model_details=validated.get("model_details") or {},
                    websocket_url=validated.get("websocket_url"),
                    websocket_headers=validated.get("websocket_headers") or {},
                    organization=organization,
                    workspace=workspace,
                    user_id=user_id,
                    turn_on_observability=turn_on_observability,
                    project_selection=project_selection,
                    document=document,
                )

                agent.set_api_key(api_key)
                agent.save()

                # Create the first version first so ProviderCredentials can link to it.
                version = agent.create_version(
                    description=description,
                    commit_message=commit_message,
                    status=AgentVersion.StatusChoices.ACTIVE,
                )

                # Route livekit/provider credentials to ProviderCredentials table,
                # now linked to the version instead of the agent definition.
                creds_input = ProviderCredentialsInput(
                    provider=provider or "",
                    api_key=api_key,
                    assistant_id=assistant_id,
                    livekit_url=validated.get("livekit_url"),
                    livekit_api_key=validated.get("livekit_api_key"),
                    livekit_api_secret=validated.get("livekit_api_secret"),
                    livekit_agent_name=validated.get("livekit_agent_name"),
                    livekit_config_json=validated.get("livekit_config_json"),
                    livekit_max_concurrency=validated.get("livekit_max_concurrency"),
                    vapi_public_key=validated.get("vapi_public_key") or None,
                    provider_was_provided="provider" in request.data,
                )
                sync_provider_credentials(version, creds_input)

                if turn_on_observability:
                    set_agent_observability(
                        agent_definition=agent,
                        enabled=True,
                        user_id=user_id,
                        organization=organization,
                        workspace=agent.workspace,
                    )
                if project_selection.has_any:
                    with transaction.atomic():
                        apply_production_project_selection(
                            agent_definition=found,
                            selection=project_selection,
                            workspace=workspace,
                            user_id=user_id,
                            existing_agent=True,
                        )
                if replay_session_id:
                    link_agent_to_replay_session(
                        replay_session_id=replay_session_id,
                        agent=found,
                        organization=organization,
                    )
                return _reconnected(found, validated, request.user)

            document = None
            if reads_at_connect(provider or "", assistant_id or "", api_key or ""):
                try:
                    with transaction.atomic():
                        create()
                        raise _ChecksOnly()
                except _ChecksOnly:
                    pass
                document = connect_document(
                    provider or "",
                    assistant_id=assistant_id or "",
                    api_key=api_key or "",
                    agent_type=validated["agent_type"],
                )

            with transaction.atomic():
                found = (
                    provider_agent(organization.id, workspace_id, key)
                    if key is not None
                    else None
                )
                if found is None:
                    agent, version = create(document)
                elif project_selection.has_any:
                    apply_production_project_selection(
                        agent_definition=found,
                        selection=project_selection,
                        workspace=workspace,
                        user_id=user_id,
                        existing_agent=True,
                    )
            if found is not None:
                if replay_session_id:
                    link_agent_to_replay_session(
                        replay_session_id=replay_session_id,
                        agent=found,
                        organization=organization,
                    )
                return _reconnected(found, validated, request.user)

            if document is not None:
                try:
                    store_provider_document(version, document, at_connect=True)
                except Exception:
                    logger.exception(
                        "connect_document_not_stored", agent_version_id=str(version.id)
                    )
            elif _connected_kind(validated) in _CONFIGURED_CONNECTORS:
                try:
                    ensure_configured_document(version.id)
                except Exception:
                    logger.exception(
                        "connect_document_not_stored", agent_version_id=str(version.id)
                    )

                if replay_session_id:
                    link_agent_to_replay_session(
                        replay_session_id=replay_session_id,
                        agent=agent,
                        request=request,
                    )

            response_data = {
                "message": "Agent definition created successfully",
                "agent": AgentDefinitionResponseSerializer(agent).data,
                "exists": False,
            }
            return Response(response_data, status=status.HTTP_201_CREATED)

        except CredentialsNeedReentry as error:
            return self._gm.bad_request(error)
        except HostedHarnessError as exc:
            return _conflict(exc)
        except ReplaySession.DoesNotExist:
            return self._gm.not_found(get_error_message("REPLAY_SESSION_NOT_FOUND"))
        except ResourceLimitError:
            return self._gm.bad_request("PROJECT CREATION LIMIT REACHED")
        except ObservabilityRefused as error:
            return Response(refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Failed to create agent definition")
            return self._gm.internal_server_error_response(
                "Agent definition creation could not be confirmed. Check the agent definitions before trying again."
            )

    def _create_agent(
        self,
        request,
        validated,
        *,
        organization,
        workspace,
        user_id,
        turn_on_observability,
        project_selection=None,
        document=None,
    ):
        description = connect_prompt(validated)
        provider = validated.get("provider")
        api_key = validated.get("api_key")
        assistant_id = validated.get("assistant_id")
        commit_message = validated["commit_message"]
        connector = _connected_kind(validated)
        # Create agent definition: livekit_* fields are NOT model
        # columns, they're routed to ProviderCredentials below.
        agent = AgentDefinition.objects.create(
            agent_name=validated["agent_name"],
            agent_type=validated["agent_type"],
            description=description,
            provider=provider,
            api_key=api_key,
            assistant_id=assistant_id,
            authentication_method=validated.get("authentication_method") or "",
            language=validated.get("language"),
            languages=validated.get("languages") or ["en"],
            contact_number=validated.get("contact_number"),
            inbound=validated.get("inbound", True),
            target_speaks_first=validated.get("target_speaks_first"),
            knowledge_base_id=validated.get("knowledge_base"),
            model=validated.get("model"),
            model_details=validated.get("model_details") or {},
            websocket_url=validated.get("websocket_url"),
            websocket_headers=validated.get("websocket_headers") or {},
            organization=organization,
            workspace=workspace,
            observability_provider=None,
        )

        creds_input = ProviderCredentialsInput.from_request(
            validated, request.data, provider or ""
        )
        if connector is not None:
            version = _connect_version(
                request, agent, validated, connector, creds_input, document
            )
        else:
            # Create the first version first so ProviderCredentials can link to it.
            version = agent.create_version(
                description=description,
                commit_message=commit_message,
                status=AgentVersion.StatusChoices.ACTIVE,
            )
            # Route livekit/provider credentials to ProviderCredentials table,
            # now linked to the version instead of the agent definition.
            sync_provider_credentials(version, creds_input)

        if project_selection is not None and project_selection.has_any:
            apply_production_project_selection(
                agent_definition=agent,
                selection=project_selection,
                workspace=workspace,
                user_id=user_id,
                existing_agent=False,
            )

        if turn_on_observability:
            set_agent_observability(
                agent_definition=agent,
                enabled=True,
                user_id=user_id,
                organization=organization,
                workspace=agent.workspace,
            )

        if connector is not None:
            resnapshot_version(version.id, agent.id)
            return agent, version
        # Re-snapshot now that ProviderCredentials exist (LiveKit fields)
        version.configuration_snapshot = version.create_snapshot(
            commit_message=version.commit_message or ""
        )
        version.save(update_fields=["configuration_snapshot"])
        return agent, version


class AgentDefinitionDetailView(APIView):
    """
    API View to retrieve a specific agent definition with version history.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: AgentDefinitionDetailResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, *args, **kwargs):
        """
        Get details of a specific agent definition with version information.
        """
        try:
            agent = (
                annotate_agent_rows(
                    AgentDefinition.objects.all(),
                    workspace=request_workspace(request),
                )
                .select_related(
                    "observability_provider__project",
                    "production_project",
                    "epoch_constraints_record",
                )
                .get(
                    id=agent_id,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    deleted=False,
                )
            )

            agent_data = AgentDefinitionResponseSerializer(agent).data

            # Get version information
            versions = list(agent.get_version_history().defer("configuration_snapshot"))
            active_version = agent.active_version
            context = {
                **version_list_context(
                    versions
                    + (
                        [active_version]
                        if active_version is not None and active_version not in versions
                        else []
                    )
                ),
                "latest_version_id": versions[0].id if versions else None,
            }
            versions_data = AgentVersionListResponseSerializer(
                versions, many=True, context=context
            ).data
            active_version_data = None
            if active_version:
                active_version_data = AgentVersionListResponseSerializer(
                    active_version, context=context
                ).data

            agent_kind = getattr(agent, "_agent_kind", None)
            source = getattr(agent, "_source", None)
            managed = environment_owned(agent.id)
            return Response(
                {
                    **agent_data,
                    "versions": versions_data,
                    "active_version": active_version_data,
                    "version_count": agent.version_count,
                    "agent_kind": agent_kind,
                    "source": source,
                    "environment_count": agent._environment_count,
                    "tested_by_environment": getattr(
                        agent, "_tested_by_environment", False
                    ),
                    "observability_enabled": observability_on(agent),
                    "observe_project": observe_project_detail(agent),
                    "connected": connected_agent(agent.id),
                    "managed_by": (
                        next(
                            iter(
                                environment_refs(
                                    [agent], workspace=request_workspace(request)
                                ).get(agent.id)
                                or []
                            ),
                            None,
                        )
                        if managed
                        else None
                    ),
                    # Whether an environment manages it, even where the page can't name
                    # that environment: the page then offers no production change.
                    "managed_by_environment": managed,
                    "found_check": {
                        "required": found_check_required(agent),
                        "done_at": agent.found_checked_at,
                    },
                    "source_checked_at": agent.source_checked_at,
                    "source_check_interval_seconds": (
                        poll_interval_seconds() if source == "github" else None
                    ),
                    "must_pass_summary": agent_must_pass_summary(
                        agent, workspace=request_workspace(request)
                    ),
                },
                status=status.HTTP_200_OK,
            )

        except AgentDefinition.DoesNotExist:
            return self._gm.not_found("Agent definition not found")
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to retrieve agent definition: {str(e)}"
            )


class AgentRunsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=AgentRunsQuerySerializer,
        responses={
            200: AgentRunsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, agent_id, *args, **kwargs):
        agent = AgentDefinition.objects.filter(
            id=agent_id,
            organization=getattr(request, "organization", None)
            or request.user.organization,
            deleted=False,
        ).first()
        if agent is None:
            return self._gm.not_found("Agent definition not found")
        runs = recent_agent_runs(agent, request.validated_query_data["limit"])
        return Response({"results": runs}, status=status.HTTP_200_OK)


class AgentDefinitionOperationsViewSet(BaseModelViewSetMixin, ModelViewSet):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    serializer_class = AgentDefinitionResponseSerializer

    def get_serializer_class(self):
        if getattr(self, "action", None) in {"create", "update", "partial_update"}:
            return AgentDefinitionSerializer
        return AgentDefinitionResponseSerializer

    def get_queryset(self):
        return super().get_queryset().select_related("epoch_constraints_record")

    @swagger_auto_schema(
        responses={
            400: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={
            400: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            workspace=getattr(self.request, "workspace", None)
            or getattr(self.request.user, "workspace", None),
        )

    @swagger_auto_schema(
        responses={
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={
            400: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        }
    )
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        try:
            delete_agent(instance.organization, instance.id)
        except HostedHarnessError as exc:
            raise AgentInUse(exc.message, code=exc.code) from exc

    @validated_request(
        request_serializer=FetchAssistantRequestSerializer,
        responses={
            200: FetchAssistantResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def fetch_assistant_from_provider(self, request):
        """
        Fetches the details of agent from the provider and sends them to the client.
        It DOES NOT create a new version.
        """

        try:
            validated = request.validated_data

            api_key = validated["api_key"]
            provider = validated["provider"]
            assistant_id = validated["assistant_id"]
            prompt = ""
            name = ""

            if is_masked(api_key):
                api_key = resolve_stored_api_key(
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    workspace=getattr(request, "workspace", None),
                    agent_id=validated.get("agent_id"),
                    provider=provider,
                    masked_value=api_key,
                )
                if not api_key:
                    msg = "Cannot sync with a masked API key. Please paste the actual key."
                    return self._gm.bad_request(msg)

            if provider == ProviderChoices.VAPI:
                from tfc.ee_gating import EEFeature, check_ee_feature

                org = (
                    getattr(request, "organization", None) or request.user.organization
                )
                check_ee_feature(
                    EEFeature.VOICE_SIM,
                    org_id=str(org.id) if org else None,
                )
                vapi_service = VapiService(api_key=api_key)
                assistant_json = vapi_service.get_assistant(assistant_id=assistant_id)

                model = assistant_json.get("model") or {}
                messages = model.get("messages") or []
                system_object: dict[str, Any] = next(
                    (
                        message
                        for message in messages
                        if message.get("role") == "system"
                    ),
                    {},
                )

                name = assistant_json.get("name")
                prompt = system_object.get("content") or ""

            elif provider == ProviderChoices.RETELL:
                from tfc.utils.lazy_extras import load_extra

                Retell = load_extra("retell", "voice").Retell
                client = Retell(api_key=api_key)

                assistant_json = None
                try:
                    assistant_raw = client.agent.retrieve(
                        agent_id=assistant_id
                    ).model_dump_json()
                    assistant_json = json.loads(assistant_raw)
                except Exception:
                    # Retell Chat agents live on /get-chat-agent/{id}, not /get-agent/{id}.
                    chat_resp = requests.get(
                        f"https://api.retellai.com/get-chat-agent/{assistant_id}",
                        headers={"Authorization": f"Bearer {api_key}"},
                        timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
                    )
                    if chat_resp.ok:
                        assistant_json = chat_resp.json()
                    else:
                        raise
                name = assistant_json.get("agent_name")
                response_engine = assistant_json.get("response_engine") or {}
                engine_type = response_engine.get("type")

                # Retell agents expose their prompt through different engines:
                # retell-llm carries an llm_id, conversation-flow carries a
                # conversation_flow_id, custom-llm has no fetchable prompt.
                if engine_type == "conversation-flow":
                    flow_id = response_engine.get("conversation_flow_id")
                    flow_json = json.loads(
                        client.conversation_flow.retrieve(
                            conversation_flow_id=flow_id
                        ).model_dump_json()
                    )
                    prompt = flow_json.get("global_prompt") or ""
                elif response_engine.get("llm_id"):
                    llm_json = json.loads(
                        client.llm.retrieve(
                            llm_id=response_engine["llm_id"]
                        ).model_dump_json()
                    )
                    prompt = llm_json.get("general_prompt") or ""
                else:
                    prompt = ""

            elif provider == ProviderChoices.BLAND:
                # Bland's "assistant" is a Conversational Pathway, fetched by id.
                resp = requests.get(
                    f"{ObservabilityRoutes.BLAND_PATHWAY_URL.value}/{assistant_id}",
                    headers={"authorization": api_key},
                    timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
                )
                resp.raise_for_status()
                pathway = resp.json()
                name = pathway.get("name") or ""
                # Pathways are node graphs, not a single prompt — surface the
                # description and each node's prompt so the synced agent carries
                # the pathway's behaviour.
                node_texts = [
                    (node.get("data") or {}).get("prompt")
                    or (node.get("data") or {}).get("text")
                    for node in pathway.get("nodes", [])
                ]
                prompt = "\n\n".join(
                    text for text in [pathway.get("description"), *node_texts] if text
                )

            response_data = {
                "assistant_id": assistant_id,
                "name": name,
                "prompt": prompt,
                "provider": provider,
                "commit_message": f"Synced at {datetime.now().strftime('%A, %B %d, %Y %I:%M %p')}",
            }

            return self._gm.success_response(
                FetchAssistantResponseSerializer(response_data).data
            )

        except FeatureUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 - provider boundary, logs the class only
            provider_status = getattr(e, "status_code", None) or getattr(
                getattr(e, "response", None), "status_code", None
            )
            logger.error(
                "fetch_assistant_from_provider_failed",
                error_type=type(e).__name__,
                provider_status=provider_status,
            )
            if provider_status == status.HTTP_429_TOO_MANY_REQUESTS:
                return self._gm.too_many_requests(
                    "The provider is limiting requests. Please try again shortly."
                )
            if (isinstance(provider_status, int) and provider_status >= 500) or (
                provider_status is None and isinstance(e, requests.RequestException)
            ):
                return self._gm.custom_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    "The provider could not be reached. Please try again later.",
                    code="provider_unavailable",
                )
            return self._gm.bad_request("Please recheck your API key and assistant ID")


class EditAgentDefinitionView(APIView):
    """
    API View to edit an existing agent definition.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("edit an agent")
    @validated_request(
        request_serializer=AgentDefinitionEditRequestSerializer,
        responses={
            200: AgentDefinitionEditResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ProductionProjectConflictResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def put(self, request, agent_id, *args, **kwargs):
        """
        Update an existing agent definition.
        """
        try:
            validated = dict(request.validated_data)
            project_selection = extract_project_selection(validated, request.data)
            request_org = (
                getattr(request, "organization", None) or request.user.organization
            )

            # Update agent fields directly from validated data. NOTE:
            # ``livekit_*`` fields are NOT model columns on AgentDefinition;
            # they live on the related ProviderCredentials row and are
            # routed below via ``_sync_provider_credentials``.
            validated = request.validated_data
            if validated.get("knowledge_base") and not knowledge_base_in_scope(
                request, validated.get("knowledge_base")
            ):
                return self._gm.bad_request("Knowledge base not found")
            incoming_api_key = validated.get("api_key")
            preserve_existing_api_key = incoming_api_key is not None and is_masked(
                incoming_api_key
            )
            update_fields = [
                "agent_name",
                "agent_type",
                "description",
                "provider",
                "api_key",
                "assistant_id",
                "authentication_method",
                "language",
                "languages",
                "contact_number",
                "inbound",
                "target_speaks_first",
                "model",
                "model_details",
                "websocket_url",
                "websocket_headers",
            ]
            changed_fields = []
            for field in update_fields:
                if field == "api_key" and preserve_existing_api_key:
                    continue
                if field in validated:
                    if field == "api_key":
                        agent.set_api_key(validated[field])
                        changed_fields.append("encrypted_api_key")
                    else:
                        setattr(agent, field, validated[field])
                        changed_fields.append(field)
            if "knowledge_base" in validated:
                agent.knowledge_base_id = validated["knowledge_base"]
                changed_fields.append("knowledge_base")
            # Only what this request set: a full save of this copy could undo an
            # observability link another request wrote meanwhile.
            with transaction.atomic():
                # Lock the same row through credential synchronization.
                AgentDefinition.objects.select_for_update(of=("self",)).get(pk=agent.pk)
                agent.save(update_fields=[*changed_fields, "updated_at"])

                # Route livekit_* fields to ProviderCredentials so they
                # actually persist (setattr on the model is a no-op for these
                # since they aren't real columns).
                if preserve_existing_api_key:
                    version = agent.active_version or agent.latest_version
                    existing_api_key = (
                        resolve_api_key_for_version(version) if version else None
                    )
                else:
                    existing_api_key = None
                version = agent.active_version or agent.latest_version

                creds_input = ProviderCredentialsInput(
                    provider=validated.get("provider") or agent.provider or "",
                    api_key=(
                        existing_api_key
                        if preserve_existing_api_key
                        else validated.get("api_key")
                    ),
                    assistant_id=validated.get("assistant_id"),
                    livekit_url=validated.get("livekit_url"),
                    livekit_api_key=validated.get("livekit_api_key"),
                    livekit_api_secret=validated.get("livekit_api_secret"),
                    livekit_agent_name=validated.get("livekit_agent_name"),
                    livekit_config_json=validated.get("livekit_config_json"),
                    livekit_max_concurrency=validated.get("livekit_max_concurrency"),
                    # Absent or blank keeps the saved Vapi public key; null
                    # removes it.
                    vapi_public_key=validated.get("vapi_public_key") or None,
                    remove_vapi_public_key=(
                        "vapi_public_key" in validated
                        and validated["vapi_public_key"] is None
                    ),
                    provider_was_provided="provider" in request.data,
                )
                with edit_binding(
                    agent,
                    validated,
                    request.data,
                    workspace=workspace,
                    selection=validated.get("source_version_id", CURRENT),
                ):
                    columns = {
                        "agent_name",
                        "agent_type",
                        "description",
                        "provider",
                        "api_key",
                        "assistant_id",
                        "authentication_method",
                        "language",
                        "languages",
                        "contact_number",
                        "inbound",
                        "target_speaks_first",
                        "model",
                        "model_details",
                        "websocket_url",
                        "websocket_headers",
                    }
                    changed_fields = columns.intersection(validated)
                    for name in changed_fields:
                        setattr(agent, name, validated[name])
                    if "knowledge_base" in validated:
                        agent.knowledge_base_id = validated["knowledge_base"]
                        changed_fields.add("knowledge_base")
                    constraints_updated = "epoch_constraints" in validated
                    if constraints_updated:
                        set_epoch_constraints(agent, validated["epoch_constraints"])
                    if changed_fields:
                        agent.save(update_fields=[*changed_fields, "updated_at"])
                    elif constraints_updated:
                        agent.save(update_fields=["updated_at"])
                if validated.get("observability_enabled") is False:
                    set_agent_observability(
                        agent_definition=agent,
                        enabled=False,
                        user_id=str(request.user.id),
                        organization=agent.organization,
                        workspace=agent.workspace,
                    )
                if project_selection.has_any:
                    apply_production_project_selection(
                        agent_definition=agent,
                        selection=project_selection,
                        workspace=workspace,
                        user_id=str(request.user.id),
                        existing_agent=False,
                    )
                if validated.get("observability_enabled") is True:
                    set_agent_observability(
                        agent_definition=agent,
                        enabled=True,
                        user_id=str(request.user.id),
                        organization=agent.organization,
                        workspace=agent.workspace,
                    )
                if "observability_enabled" in validated:
                    # The form saves from the latest copy; the active one may be older.
                    state = observability_is_on(agent)
                    pks = {
                        v.pk
                        for v in (agent.active_version, agent.latest_version)
                        if v is not None
                    }
                    locked = (
                        AgentVersion.no_workspace_objects.select_for_update()
                        .filter(pk__in=pks)
                        .order_by("pk")
                    )
                    for pk, raw in locked.values_list("pk", "configuration_snapshot"):
                        snapshot = dict(raw) if isinstance(raw, dict) else {}
                        snapshot["observability_enabled"] = state
                        AgentVersion.no_workspace_objects.filter(pk=pk).update(
                            configuration_snapshot=snapshot
                        )
            updated_agent = agent

            response_data = {
                "message": "Agent definition updated successfully",
                "agent": AgentDefinitionResponseSerializer(updated_agent).data,
            }
            return Response(response_data, status=status.HTTP_200_OK)

        except AgentDefinition.DoesNotExist:
            return self._gm.not_found("Agent definition not found")
        except serializers.ValidationError as error:
            return self._gm.bad_request(error.detail)
        except ObservabilityRefused as error:
            return Response(refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except CredentialsNeedReentry as error:
            return self._gm.bad_request(error)
        except ProductionProjectConflict as error:
            return Response(conflict_body(error), status=status.HTTP_409_CONFLICT)
        except ProductionProjectError as error:
            return self._gm.bad_request(str(error))
        except PydanticValidationError as error:
            first = error.errors()[0] if error.errors() else None
            detail = first.get("msg") if isinstance(first, dict) else str(error)
            return self._gm.bad_request(f"Invalid epoch constraints: {detail}")
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to update agent definition: {str(e)}"
            )


class DeleteAgentDefinitionView(APIView):
    """
    API View to delete an agent definition (soft delete).
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("delete an agent")
    @swagger_auto_schema(
        responses={
            200: AgentDefinitionDeleteResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def delete(self, request, agent_id, *args, **kwargs):
        """
        Soft delete an agent definition.
        """
        try:
            agent = AgentDefinition.objects.get(
                id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            delete_agent(agent.organization, agent.id)

            response_data = {"message": "Agent definition deleted successfully"}
            return Response(
                AgentDefinitionDeleteResponseSerializer(response_data).data,
                status=status.HTTP_200_OK,
            )

        except HostedHarnessError as exc:
            return _conflict(exc)
        except AgentDefinition.DoesNotExist:
            return self._gm.not_found("Agent definition not found")
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to delete agent definition: {str(e)}"
            )
