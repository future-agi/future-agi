from django.conf import settings
from django.db import transaction
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.utils.page_limits import enforce_page_size
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models import AgentDefinition, AgentVersion, CallExecution
from simulate.serializers.requests.agent_version import (
    AgentVersionCreateRequestSerializer,
)
from accounts.authentication import viewer_denied
from simulate.serializers.response.agent_definition import (
    AgentDefinitionResponseSerializer,
)
from simulate.serializers.response.agent_version import (
    AgentVersionActivateResponseSerializer,
    AgentVersionCreateResponseSerializer,
    AgentVersionDetailResponseSerializer,
    AgentVersionListResponseSerializer,
    AgentVersionResponseSerializer,
    AgentVersionRestoreResponseSerializer,
)
from simulate.serializers.response.run_test_evals import (
    EvalErrorResponseSerializer,
    EvalSummaryResponseSerializer,
)
from simulate.serializers.test_execution import CallExecutionSerializer
from simulate.services.agent_definition import (
    is_masked,
    resolve_api_key_for_version,
    resolve_api_secret_for_version,
    resolve_vapi_public_key_for_version,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import CURRENT
from simulate.services.voice_binding_writer import (
    lock_request_agent,
    merge_definition_identity,
    plan_write,
    writer_source,
)
from simulate.utils.eval_summary import (
    _build_template_statistics,
    _calculate_final_template_summaries,
    _get_completed_call_executions_for_agent_version,
    _get_eval_config_for_agent_version,
)
from simulate.utils.recording_visibility import recordings_kept_context
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiErrorWithDetailsResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_viewset import limit_without_workspace
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.services.observability_switch import (
    ObservabilityRefused,
    agent_is_source,
    observability_is_on,
    refusal_body,
    set_agent_observability,
)
from simulate.services.agent_definition import CredentialsNeedReentry
from simulate.services.agent_overview import version_list_context
from simulate.services.harness_agent_versions import connected_agent
from simulate.services.hosted_harness import HostedHarnessError


def _error_response(message, status_code, *, code=None):
    return Response(
        build_error_envelope(message, status_code=status_code, code=code),
        status=status_code,
    )


def _agents_page_only(agent):
    if not connected_agent(agent.id):
        return None
    return Response(
        build_error_envelope(
            "This agent's versions are managed on its agent page",
            status_code=status.HTTP_409_CONFLICT,
            code="use_agents_page",
        ),
        status=status.HTTP_409_CONFLICT,
    )


class AgentVersionListView(APIView):
    """
    API View to list all versions of an agent definition.
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: AgentVersionListResponseSerializer(many=True),
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, *args, **kwargs):
        """
        Get all versions of a specific agent definition.
        """
        try:
            enforce_page_size(request.query_params.get("limit"))
            agents = limit_without_workspace(AgentDefinition.objects.all(), request)
            agent = agents.get(
                id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            versions = agent.get_version_history().defer("configuration_snapshot")

            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(versions, request)

            page_number = getattr(getattr(paginator, "page", None), "number", None)
            latest_version_id = (
                result_page[0].id
                if page_number == 1 and result_page
                else versions.values_list("id", flat=True).first()
            )
            serializer = AgentVersionListResponseSerializer(
                result_page,
                many=True,
                context={
                    **version_list_context(result_page or []),
                    "latest_version_id": latest_version_id,
                },
            )
            return paginator.get_paginated_response(serializer.data)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except NotFound:
            raise
        except APIException:
            raise
        except Exception as e:
            return _error_response(
                f"Failed to retrieve agent versions: {str(e)}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class CreateAgentVersionView(APIView):
    """
    API View to create a new version of an agent definition.
    """

    permission_classes = [IsAuthenticated]

    @viewer_denied("create an agent version")
    @validated_request(
        request_serializer=AgentVersionCreateRequestSerializer,
        responses={
            201: AgentVersionCreateResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def post(self, request, agent_id, *args, **kwargs):
        """
        Create a new version of an agent definition.
        """
        try:
            agent = AgentDefinition.objects.get(
                id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
            )

            validated = request.validated_data
            commit_message = validated.get("commit_message", "")
            observability_enabled = validated.get("observability_enabled")

            incoming_api_key = validated.get("api_key")
            preserve_existing_api_key = incoming_api_key is not None and is_masked(
                incoming_api_key
            )
            incoming_livekit_api_key = validated.get("livekit_api_key")
            preserve_livekit_api_key = (
                incoming_livekit_api_key is not None
                and is_masked(incoming_livekit_api_key)
            )
            incoming_livekit_api_secret = validated.get("livekit_api_secret")
            preserve_livekit_api_secret = (
                incoming_livekit_api_secret is not None
                and is_masked(incoming_livekit_api_secret)
            )
            # Vapi public key: null removes it; absent or blank carries the
            # active version's saved key to the new version.
            remove_vapi_public_key = (
                "vapi_public_key" in validated and validated["vapi_public_key"] is None
            )
            incoming_vapi_public_key = (validated.get("vapi_public_key") or "").strip()
            carry_vapi_public_key = (
                not remove_vapi_public_key and not incoming_vapi_public_key
            )

            # Update agent definition fields directly from validated data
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
                kb_id = validated["knowledge_base"]
                if kb_id is not None:
                    # Validate knowledge base belongs to organization
                    organization = (
                        getattr(request, "organization", None)
                        or request.user.organization
                    )
                    if not KnowledgeBaseFile.objects.filter(
                        id=kb_id, organization=organization
                    ).exists():
                        return Response(
                            build_error_envelope(
                                "Invalid data for agent update",
                                status_code=status.HTTP_400_BAD_REQUEST,
                                details={
                                    "knowledge_base": [
                                        "Knowledge base not found in your organization."
                                    ]
                                },
                            ),
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                agent.knowledge_base_id = kb_id
                changed_fields.append("knowledge_base")
            with transaction.atomic():
                AgentDefinition.objects.select_for_update(of=("self",)).get(pk=agent.pk)
                if changed_fields:
                    # Only these columns: a full save would write back this
                    # request's stale copy of the observability link.
                    agent.save(update_fields=[*changed_fields, "updated_at"])

                # Resolve masked secrets *before* creating the new version so we read
                # them from the active version rather than the brand-new one. The UI
                # resends the LiveKit key/secret masked (it never holds the real
                # value), so without this a new version blanks them → the hosted
                # runner authenticates with empty creds and room create returns 401.
                existing_api_key = None
                existing_livekit_api_key = None
                existing_livekit_api_secret = None
                existing_vapi_public_key = None
                if (
                    preserve_existing_api_key
                    or preserve_livekit_api_key
                    or preserve_livekit_api_secret
                    or carry_vapi_public_key
                ):
                    active_version = agent.active_version or agent.latest_version
                    if active_version:
                        if carry_vapi_public_key:
                            existing_vapi_public_key = (
                                resolve_vapi_public_key_for_version(active_version)
                            )
                        if preserve_existing_api_key:
                            existing_api_key = resolve_api_key_for_version(
                                active_version
                            )
                        if preserve_livekit_api_key:
                            existing_livekit_api_key = resolve_api_key_for_version(
                                active_version
                            )
                        if preserve_livekit_api_secret:
                            existing_livekit_api_secret = (
                                resolve_api_secret_for_version(active_version)
                            )

                workspace = getattr(request, "workspace", None) or agent.workspace
                version = agent.create_version(
                    description=agent.description,
                    commit_message=commit_message,
                    status=AgentVersion.StatusChoices.ACTIVE,
                    organization_id=agent.organization_id,
                    workspace=workspace,
                )
                from simulate.services.agent_skills import copy_version_skills

                creds_input = ProviderCredentialsInput(
                    provider=validated.get("provider") or agent.provider or "",
                    api_key=existing_api_key
                    if preserve_existing_api_key
                    else validated.get("api_key"),
                    assistant_id=validated.get("assistant_id"),
                    livekit_url=validated.get("livekit_url"),
                    livekit_api_key=(
                        existing_livekit_api_key
                        if preserve_livekit_api_key
                        else validated.get("livekit_api_key")
                    ),
                    livekit_api_secret=(
                        existing_livekit_api_secret
                        if preserve_livekit_api_secret
                        else validated.get("livekit_api_secret")
                    ),
                    livekit_agent_name=validated.get("livekit_agent_name"),
                    livekit_config_json=validated.get("livekit_config_json"),
                    livekit_max_concurrency=validated.get("livekit_max_concurrency"),
                    vapi_public_key=(
                        existing_vapi_public_key
                        if carry_vapi_public_key
                        else incoming_vapi_public_key or None
                    ),
                    remove_vapi_public_key=remove_vapi_public_key,
                    provider_was_provided="provider" in request.data,
                )
                # The page always sends the provider and LiveKit settings, so a code
                # agent saved with every credential blank would get an empty row.
                # A request with no credential fields writes no row, so the agent is
                # only read when fields were sent.
                sent_fields = creds_input.provider_was_provided or any(
                    value is not None
                    for value in (
                        creds_input.api_key,
                        creds_input.assistant_id,
                        creds_input.livekit_url,
                        creds_input.livekit_api_key,
                        creds_input.livekit_api_secret,
                        creds_input.livekit_agent_name,
                        creds_input.livekit_config_json,
                        creds_input.livekit_max_concurrency,
                    )
                )
                # Only the fields the provider's row would save count, so a LiveKit
                # agent's leftover key or assistant id does not make a blank row.
                if (creds_input.provider or "").strip() in (
                    "livekit",
                    "livekit_bridge",
                ):
                    saved_values = (
                        creds_input.livekit_url,
                        creds_input.livekit_api_key,
                        creds_input.livekit_api_secret,
                        creds_input.livekit_agent_name,
                    )
                    saved_config = creds_input.livekit_config_json
                else:
                    saved_values = (
                        creds_input.api_key,
                        creds_input.assistant_id,
                        creds_input.vapi_public_key,
                    )
                    saved_config = None
                has_credential_value = any(
                    (value or "").strip() for value in saved_values
                )
                # Max Concurrency and Room Config are kept only on this row, and the
                # page sends the default when nothing was changed.
                has_setting_value = bool(saved_config) or (
                    creds_input.livekit_max_concurrency is not None
                    and creds_input.livekit_max_concurrency
                    != settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
                )
                if not (
                    sent_fields
                    and not has_credential_value
                    and not has_setting_value
                    and agent_is_source(agent)
                ):
                    sync_provider_credentials(version, creds_input)

                if observability_enabled is None:
                    # An absent field leaves a code agent's switch as it is.
                    observability_enabled = observability_is_on(
                        agent
                    ) and agent_is_source(agent)
                set_agent_observability(
                    agent_definition=agent,
                    enabled=observability_enabled,
                    user_id=str(request.user.id),
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    workspace=agent.workspace,
                )

                version.refresh_from_db(using="default")
                version.configuration_snapshot = version.create_snapshot(
                    commit_message=version.commit_message or ""
                )
                version.save(update_fields=["configuration_snapshot"])

            response_data = {
                "message": "Agent version created successfully",
                "version": AgentVersionResponseSerializer(version).data,
            }
            return Response(response_data, status=status.HTTP_201_CREATED)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except ObservabilityRefused as error:
            return Response(refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except CredentialsNeedReentry as error:
            return _error_response(
                error.message, status.HTTP_400_BAD_REQUEST, code=error.code
            )
        except Exception as e:
            return _error_response(
                f"Failed to create agent version: {str(e)}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class AgentVersionDetailView(APIView):
    """
    API View to retrieve a specific agent version.
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: AgentVersionDetailResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        """
        Get details of a specific agent version.
        """
        try:
            agents = limit_without_workspace(AgentDefinition.objects.all(), request)
            agent = agents.get(
                id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            version = AgentVersion.objects.get(id=version_id, agent_definition=agent)

            serializer = AgentVersionDetailResponseSerializer(
                version, context=version_list_context([version])
            )
            return Response(serializer.data, status=status.HTTP_200_OK)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except AgentVersion.DoesNotExist:
            return _error_response("Agent version not found", status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return _error_response(
                f"Failed to retrieve agent version: {str(e)}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class ActivateAgentVersionView(APIView):
    """
    API View to activate a specific agent version.
    """

    permission_classes = [IsAuthenticated]

    @viewer_denied("change the production version")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentVersionActivateResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def post(self, request, agent_id, version_id, *args, **kwargs):
        """
        Activate a specific agent version.
        """
        try:
            with transaction.atomic():
                agent, workspace = lock_request_agent(request, agent_id)
                refused = _agents_page_only(agent)
                if refused is not None:
                    return refused
                version = AgentVersion.objects.get(
                    id=version_id, agent_definition=agent
                )
                version.activate(
                    organization_id=agent.organization_id, workspace=workspace
                )

            response_data = {
                "message": "Agent version activated successfully",
                "version": AgentVersionResponseSerializer(version).data,
            }
            return Response(response_data, status=status.HTTP_200_OK)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except AgentVersion.DoesNotExist:
            return _error_response("Agent version not found", status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return _error_response(
                f"Failed to activate agent version: {str(e)}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class RestoreAgentVersionView(APIView):
    """
    API View to restore an agent definition from a specific version.
    """

    permission_classes = [IsAuthenticated]

    @viewer_denied("restore an agent version")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentVersionRestoreResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def post(self, request, agent_id, version_id, *args, **kwargs):
        """
        Restore agent definition from a specific version.
        """
        try:
            with transaction.atomic():
                agent, workspace = lock_request_agent(request, agent_id)
                version = AgentVersion.objects.get(
                    id=version_id, agent_definition=agent
                )
                restored_agent = version.restore_from_snapshot(
                    organization_id=agent.organization_id, workspace=workspace
                )
                restored_version = getattr(version, "_restored_version", version)

            response_data = {
                "message": "Agent definition restored successfully from version",
                "agent": AgentDefinitionResponseSerializer(restored_agent).data,
                "version": AgentVersionResponseSerializer(
                    restored_version,
                    context=version_list_context([restored_version]),
                ).data,
            }
            return Response(response_data, status=status.HTTP_200_OK)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except AgentVersion.DoesNotExist:
            return _error_response("Agent version not found", status.HTTP_404_NOT_FOUND)
        except HostedHarnessError as e:
            return _error_response(e.message, e.status_code, code=e.code)
        except ValueError as e:
            return _error_response(str(e), status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return _error_response(
                f"Failed to restore agent version: {str(e)}",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class AgentVersionEvalSummaryView(APIView):
    """
    API View to get the eval summary of an agent version.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: EvalSummaryResponseSerializer,
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        """
        Get the eval summary of an agent version.
        """
        try:
            candidates = limit_without_workspace(AgentVersion.objects.all(), request)
            version = candidates.get(
                id=version_id,
                agent_definition__id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            eval_configs = _get_eval_config_for_agent_version(version)

            if not eval_configs:
                return self._gm.success_response([])

            call_executions = _get_completed_call_executions_for_agent_version(version)
            template_stats = _build_template_statistics(eval_configs, call_executions)
            final_data = _calculate_final_template_summaries(template_stats)

            return self._gm.success_response(final_data)

        except AgentVersion.DoesNotExist:
            return self._gm.not_found("Agent version not found.")
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_EVAL_SUMMARY")
            )


class AgentVersionCallExecutionView(APIView):
    """
    API View to get the call executions of an agent version.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: CallExecutionSerializer(many=True),
            404: ApiErrorWithDetailsResponseSerializer,
            500: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        """
        Get the call executions of an agent version.
        """
        try:
            enforce_page_size(
                request.query_params.get("page_size", request.query_params.get("limit"))
            )
            candidates = limit_without_workspace(AgentVersion.objects.all(), request)
            version = candidates.get(
                id=version_id,
                agent_definition__id=agent_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            call_executions = CallExecution.objects.filter(
                agent_version=version, status="completed", eval_outputs__isnull=False
            ).exclude(eval_outputs={})

            paginator = ExtendedPageNumberPagination()
            # The call-log grid sends page_size, as it does to the trace lists;
            # limit is still read when that is what a caller sends.
            if "page_size" in request.query_params:
                paginator.page_size_query_param = "page_size"
            result_page = paginator.paginate_queryset(call_executions, request)
            # Whether each row's run keeps recordings, asked for the page at
            # once rather than once per row.
            serializer = CallExecutionSerializer(
                result_page,
                many=True,
                context=recordings_kept_context(result_page or []),
            )

            return paginator.get_paginated_response(serializer.data)

        except AgentVersion.DoesNotExist:
            return self._gm.not_found("Agent version not found.")
        except NotFound:
            raise
        except APIException:
            raise
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_CALL_EXECUTIONS")
            )
