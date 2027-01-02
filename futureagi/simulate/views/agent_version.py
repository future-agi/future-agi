from typing import Any

from django.db import transaction
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.selectors.error_localizer import (
    list_error_localizer_tasks_for_call_executions,
)
from model_hub.utils.workspace_scope import request_organization
from simulate.models import AgentDefinition, AgentVersion, CallExecution
from simulate.models.agent_version import AgentVersionRestoreError
from simulate.serializers.requests.agent_definition import (
    stored_livekit_url,
    validate_livekit_url_value,
)
from simulate.serializers.requests.agent_version import (
    AgentVersionCreateRequestSerializer,
)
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
from simulate.services.agent_answers import (
    AGENT_VERSIONS_PAGE,
    compact_version,
    compact_version_row,
)
from simulate.services.agent_definition import (
    CredentialsNeedReentry,
    validate_agent_knowledge_base,
)
from simulate.services.agent_overview import version_list_context
from simulate.services.harness_agent_versions import (
    connected_agent,
    environment_owned,
    withhold_recorded_source_keys,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_limit_unit import CallersCreditUnitMixin
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import CURRENT
from simulate.services.voice_binding_writer import (
    clear_superseded_keys,
    keys_typed_in,
    lock_request_agent,
    merge_definition_identity,
    plan_write,
    provider_change_clears,
    writer_source,
)
from simulate.utils.eval_summary import (
    _build_template_statistics,
    _calculate_final_template_summaries,
    _get_completed_call_executions_for_agent_version,
    _get_readable_eval_configs_for_agent_version,
)
from simulate.utils.recording_visibility import recordings_kept_context
from simulate.utils.safe_errors import AgentOperation, unexpected_error_response
from simulate.utils.test_execution_utils import visible_transcripts_prefetch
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
    ObservabilityProjectError,
    ObservabilityRefused,
    agent_is_source,
    observability_is_on,
    refusal_body,
    set_agent_observability,
)


def _error_response(message, status_code, *, code=None, details=None):
    return Response(
        build_error_envelope(
            message, status_code=status_code, code=code, details=details
        ),
        status=status_code,
    )


def _managed_by_environment(agent):
    # Its environment decides which version is in use; a change here would move or
    # rewrite the environment's checked version.
    if not environment_owned(agent.id):
        return None
    return _error_response(
        "An environment manages this agent; change it from there",
        status.HTTP_409_CONFLICT,
        code="managed_by_environment",
    )


def _agents_page_only(agent):
    if not connected_agent(agent.id):
        return _managed_by_environment(agent)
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
            agents = limit_without_workspace(AgentDefinition.objects.all(), request)
            agent = agents.get(
                id=agent_id,
                organization=request_organization(request),
                deleted=False,
            )

            versions = agent.get_version_history().defer("configuration_snapshot")

            for_agent = getattr(request, "mcp_response", False)
            paginator = ExtendedPageNumberPagination()
            if for_agent:
                paginator.page_size = AGENT_VERSIONS_PAGE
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
            rows: Any = serializer.data
            if for_agent:
                rows = [compact_version_row(row) for row in rows]
            return paginator.get_paginated_response(rows)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except NotFound:
            raise
        except Exception as e:
            return unexpected_error_response(AgentOperation.LIST_VERSIONS, e)


class CreateAgentVersionView(RefusesSupportWritesMixin, APIView):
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
            with transaction.atomic():
                agent, workspace = lock_request_agent(request, agent_id)
                refused = _agents_page_only(agent)
                if refused is not None:
                    return refused
                validated = dict(request.validated_data)
                if "livekit_url" in validated:
                    cleaned_url = str(validated.get("livekit_url") or "").strip()
                    if cleaned_url:
                        is_unchanged = cleaned_url == stored_livekit_url(agent)
                        try:
                            validated["livekit_url"] = validate_livekit_url_value(
                                cleaned_url,
                                allow_legacy_schemes=is_unchanged,
                            )
                        except serializers.ValidationError as exc:
                            messages = (
                                [str(item) for item in exc.detail]
                                if isinstance(exc.detail, list)
                                else [str(exc.detail)]
                            )
                            return Response(
                                build_error_envelope(
                                    "Invalid data for agent update",
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    details={"livekit_url": messages},
                                ),
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                commit_message = validated.get("commit_message", "")
                observability_enabled = validated.get("observability_enabled")
                source = writer_source(
                    agent,
                    validated.get("source_version_id", CURRENT),
                    workspace=workspace,
                    lock_siblings=True,
                )
                data = ProviderCredentialsInput.from_request(
                    validated, request.data, source.provider or agent.provider or ""
                )
                plan = plan_write(source, data, copying=True)
                # A version a build recorded lends the copy no key, whether it is
                # the one selected or the owner of the row the copy reads: a copy
                # not typing afresh every key that row holds is refused, naming
                # the keys to type, as on the Agents page.
                withhold_recorded_source_keys(plan, source, data)
                typed_keys = keys_typed_in(validated)
                provider_before = agent.provider
                merge_definition_identity(agent, validated, plan)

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
                    if field in validated:
                        setattr(agent, field, validated[field])
                        changed_fields.append(field)

                if "knowledge_base" in validated:
                    kb_id = validated["knowledge_base"]
                    validate_agent_knowledge_base(kb_id, agent=agent)
                    agent.knowledge_base_id = kb_id
                    changed_fields.append("knowledge_base")
                if changed_fields:
                    # Only these columns: a full save would write back this
                    # request's stale copy of the observability link.
                    agent.save(update_fields=[*changed_fields, "updated_at"])

                version = agent.create_version(
                    description=agent.description,
                    commit_message=commit_message,
                    status=AgentVersion.StatusChoices.ACTIVE,
                    organization_id=agent.organization_id,
                    workspace=workspace,
                )
                from simulate.services.agent_skills import copy_version_skills

                copy_version_skills(getattr(source, "version", None), version)
                plan.apply(version)
                if plan.leaving_voice or provider_change_clears(
                    provider_before, agent.provider
                ):
                    # No version keeps a key saved for another provider, drafts
                    # included; only a key typed here stays.
                    clear_superseded_keys(
                        agent,
                        plan,
                        validated,
                        typed_keys,
                        providers=(provider_before, agent.provider),
                    )
                version.activate(
                    organization_id=agent.organization_id, workspace=workspace
                )

                if observability_enabled is None:
                    # An absent field leaves a code agent's switch as it is.
                    observability_enabled = observability_is_on(
                        agent
                    ) and agent_is_source(agent)
                set_agent_observability(
                    agent_definition=agent,
                    enabled=observability_enabled,
                    user_id=str(request.user.id),
                    organization=request_organization(request),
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
        except serializers.ValidationError as error:
            return _error_response(error.detail, status.HTTP_400_BAD_REQUEST)
        except ObservabilityRefused as error:
            return Response(refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except CredentialsNeedReentry as error:
            return _error_response(
                error.message,
                status.HTTP_400_BAD_REQUEST,
                code=error.code,
                details=error.details,
            )
        except ObservabilityProjectError:
            # The switch logs the reason itself; the client gets fixed text.
            return _error_response(
                "Failed to create agent version: "
                "observability project could not be created",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except Exception as e:
            return unexpected_error_response(AgentOperation.CREATE_VERSION, e)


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
                organization=request_organization(request),
                deleted=False,
            )

            version = AgentVersion.objects.get(id=version_id, agent_definition=agent)

            serializer = AgentVersionDetailResponseSerializer(
                version, context=version_list_context([version])
            )
            data: dict = serializer.data
            if getattr(request, "mcp_response", False):
                data = compact_version(data)
            return Response(data, status=status.HTTP_200_OK)

        except AgentDefinition.DoesNotExist:
            return _error_response(
                "Agent definition not found", status.HTTP_404_NOT_FOUND
            )
        except AgentVersion.DoesNotExist:
            return _error_response("Agent version not found", status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return unexpected_error_response(AgentOperation.GET_VERSION, e)


class ActivateAgentVersionView(RefusesSupportWritesMixin, APIView):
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
            return unexpected_error_response(AgentOperation.ACTIVATE_VERSION, e)


class RestoreAgentVersionView(
    RefusesSupportWritesMixin, CallersCreditUnitMixin, APIView
):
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
            409: ApiErrorWithDetailsResponseSerializer,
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
                refused = _managed_by_environment(agent)
                if refused is not None:
                    return refused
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
        except AgentVersionRestoreError as e:
            return _error_response(str(e), status.HTTP_400_BAD_REQUEST)
        except CredentialsNeedReentry as error:
            return _error_response(
                error.message, status.HTTP_400_BAD_REQUEST, code=error.code
            )
        except Exception as e:
            return unexpected_error_response(AgentOperation.RESTORE_VERSION, e)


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
                organization=request_organization(request),
                deleted=False,
            )

            eval_configs = _get_readable_eval_configs_for_agent_version(
                version,
                workspace=getattr(request, "workspace", None),
                user=request.user,
            )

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
            candidates = limit_without_workspace(AgentVersion.objects.all(), request)
            version = candidates.get(
                id=version_id,
                agent_definition__id=agent_id,
                organization=request_organization(request),
                deleted=False,
            )

            call_executions = (
                CallExecution.objects.filter(
                    agent_version=version,
                    status="completed",
                    eval_outputs__isnull=False,
                )
                .exclude(eval_outputs={})
                .select_related("scenario", "test_execution")
                .prefetch_related(visible_transcripts_prefetch())
            )

            paginator = ExtendedPageNumberPagination()
            # The call-log grid sends page_size, as it does to the trace lists;
            # limit is still read when that is what a caller sends.
            if "page_size" in request.query_params:
                paginator.page_size_query_param = "page_size"
            result_page = paginator.paginate_queryset(call_executions, request)
            # Whether each row's run keeps recordings, asked for the page at
            # once rather than once per row.
            context = recordings_kept_context(result_page or [])
            context["error_localizer_tasks_by_call"] = (
                list_error_localizer_tasks_for_call_executions(
                    [call.id for call in (result_page or ())], workspace=None
                )
            )
            serializer = CallExecutionSerializer(
                result_page,
                many=True,
                context=context,
            )

            return paginator.get_paginated_response(serializer.data)

        except AgentVersion.DoesNotExist:
            return self._gm.not_found("Agent version not found.")
        except NotFound:
            raise
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_CALL_EXECUTIONS")
            )
