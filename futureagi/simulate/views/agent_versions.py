"""Versions of a connected agent from the Agents page: one change endpoint by kind,
production, retry and discard."""

import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from accounts.permissions import RefusesSupportSession
from model_hub.utils.workspace_scope import request_organization
from simulate.models import AgentDefinition, AgentVersion
from simulate.serializers.requests.agent_version import (
    AgentVersionChangeRequestSerializer,
)
from simulate.serializers.response.agent_version import (
    AgentBuildPreflightResponseSerializer,
    AgentVersionActionResponseSerializer,
    AgentVersionChangeResponseSerializer,
    AgentVersionCompatibilityResponseSerializer,
    AgentVersionProductionResponseSerializer,
    AgentVersionValuesResponseSerializer,
)
from simulate.services import agent_versions
from simulate.services.agent_answers import compact_version
from simulate.services.agent_compatibility import built_from, environment_compatibility
from simulate.services.agent_overview import version_list_context
from simulate.services.harness_provider import request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope, error_details
from tfc.utils.api_serializers import (
    ApiErrorWithDetailsResponseSerializer,
    EmptyRequestSerializer,
    StrictInputSerializer,
)
from tfc.utils.base_viewset import limit_without_workspace

logger = structlog.get_logger(__name__)


class EnvironmentQuerySerializer(StrictInputSerializer):
    environment_id = serializers.UUIDField()


class VersionQuerySerializer(StrictInputSerializer):
    version_id = serializers.UUIDField(required=False)


class _AgentVersionView(APIView):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            body = build_error_envelope(
                exc.message,
                status_code=exc.status_code,
                code=exc.code,
                details=error_details(exc.details) if exc.details else None,
                extra={"retryable": exc.retryable},
            )
            return Response(body, status=exc.status_code, headers=exc.headers())
        return super().handle_exception(exc)

    def _agent(self, request, agent_id) -> AgentDefinition:
        agents = limit_without_workspace(AgentDefinition.objects.all(), request)
        agent = agents.filter(
            id=agent_id,
            organization=request_organization(request),
            deleted=False,
        ).first()
        if agent is None:
            raise HostedHarnessError(
                "agent_not_found", "Agent definition not found", status_code=404
            )
        return agent

    def _version(self, agent: AgentDefinition, version_id) -> AgentVersion:
        version = AgentVersion.objects.filter(
            id=version_id, agent_definition=agent
        ).first()
        if version is None:
            raise HostedHarnessError(
                "version_not_found", "Agent version not found", status_code=404
            )
        return version

    @staticmethod
    def _shown(request, data):
        """A change's answer as its caller reads it: an agent's with the version in short."""
        if getattr(request, "mcp_response", False):
            return {**data, "version": compact_version(data["version"])}
        return data


class RemovedAgentVersionDeleteView(_AgentVersionView):
    """DELETE /agent-definitions/{id}/versions/{version_id}/delete/: removed.

    Versions are kept so environments can stay pinned to them; this answers 410
    for one release so a caller learns why, and is then removed."""

    @swagger_auto_schema(
        deprecated=True,
        responses={
            404: ApiErrorWithDetailsResponseSerializer,
            410: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def delete(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        self._version(agent, version_id)
        logger.warning(
            "agent_version_delete_called",
            agent_id=str(agent.id),
            version_id=str(version_id),
            user_id=str(getattr(request.user, "id", "")),
        )
        response = Response(
            build_error_envelope(
                "Agent versions can't be deleted any more; environments stay pinned"
                " to them. Discard a version that hasn't passed its check instead.",
                status_code=status.HTTP_410_GONE,
                code="version_delete_removed",
            ),
            status=status.HTTP_410_GONE,
        )
        response["Deprecation"] = "true"
        return response


class AgentVersionChangeView(_AgentVersionView):
    """POST /agent-definitions/{id}/versions/change/: a new version by kind."""

    @viewer_denied("create an agent version")
    @validated_request(
        request_serializer=AgentVersionChangeRequestSerializer,
        responses={
            200: AgentVersionChangeResponseSerializer,
            202: AgentVersionChangeResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            422: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, agent_id, *args, **kwargs):
        from simulate.services.harness_agent_versions import staged_credential_files
        from simulate.services.harness_credentials import request_scope

        agent = self._agent(request, agent_id)
        changes = dict(request.validated_data)
        staged = changes.pop("files", None)
        if staged:
            organization, scope_workspace = request_scope(request)
            changes["secret_files"] = staged_credential_files(
                organization, staged, workspace=scope_workspace
            )
        change = agent_versions.change_version(
            agent,
            user=request.user,
            workspace=request_workspace(request),
            **changes,
        )
        body = {
            "version": change.version,
            "created": change.created,
            "up_to_date": not change.created,
            "missing_required_names": agent_versions.missing_required(change.version),
            "missing_required_choices": agent_versions.missing_choices(change.version),
            "followers_to_rebuild": (
                agent_versions.followers_to_rebuild(change.version)
                if request.validated_data["kind"] == agent_versions.KIND_CREDENTIALS
                else 0
            ),
        }
        data = AgentVersionChangeResponseSerializer(
            body,
            context={
                "request": request,
                **version_list_context([change.version]),
            },
        ).data
        return Response(
            self._shown(request, data),
            status=status.HTTP_202_ACCEPTED if change.created else status.HTTP_200_OK,
        )


class AgentVersionProductionView(_AgentVersionView):
    """POST /agent-definitions/{id}/versions/{vid}/production/."""

    @viewer_denied("change the production version")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentVersionProductionResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        version = self._version(agent, version_id)
        moved = agent_versions.set_production(version)
        version.refresh_from_db()
        body = {
            "version": version,
            "moved_environment_ids": [str(one) for one in moved],
        }
        data = AgentVersionProductionResponseSerializer(
            body,
            context={"request": request, **version_list_context([version])},
        ).data
        return Response(self._shown(request, data))


class AgentVersionRetryView(_AgentVersionView):
    """POST /agent-definitions/{id}/versions/{vid}/retry/."""

    @viewer_denied("retry an agent version check")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            202: AgentVersionActionResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        settled = agent_versions.retry_version(self._version(agent, version_id))
        message = "Connector settled" if settled else "Check queued"
        return Response(
            AgentVersionActionResponseSerializer({"message": message}).data,
            status=status.HTTP_202_ACCEPTED,
        )


class AgentVersionDiscardView(_AgentVersionView):
    """POST /agent-definitions/{id}/versions/{vid}/discard/."""

    @viewer_denied("discard an agent version")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentVersionActionResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        agent_versions.discard_version(self._version(agent, version_id))
        return Response(
            AgentVersionActionResponseSerializer({"message": "Version discarded"}).data
        )


class AgentVersionCompatibilityView(_AgentVersionView):
    """GET /agent-definitions/{id}/versions/{vid}/compatibility/?environment_id=."""

    @validated_request(
        query_serializer=EnvironmentQuerySerializer,
        responses={
            200: AgentVersionCompatibilityResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        version = self._version(agent, version_id)
        environment_id = request.validated_query_data["environment_id"]
        environment = agent_versions.environment_of(agent, environment_id)
        # Against another agent's environment every tool would read as removed, which
        # misleads an agent. Other callers may compare any two they can read.
        tested = {
            one.agent_definition_id
            for one in (built_from(environment), environment.agent_version)
            if one is not None
        }
        if (
            getattr(request, "mcp_response", False)
            and tested
            and agent.id not in tested
        ):
            raise HostedHarnessError(
                "environment_not_found",
                "This agent has no such environment",
                status_code=404,
            )
        body = {"environment_id": str(environment.id), "version_id": str(version.id)}
        body.update(environment_compatibility(environment, version))
        return Response(AgentVersionCompatibilityResponseSerializer(body).data)


class AgentVersionValuesView(_AgentVersionView):
    """GET /agent-definitions/{id}/versions/{vid}/values/: the version's value names."""

    @validated_request(
        responses={
            200: AgentVersionValuesResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        version = self._version(agent, version_id)
        return Response(
            AgentVersionValuesResponseSerializer(
                agent_versions.version_values(version)
            ).data
        )


class AgentBuildPreflightView(_AgentVersionView):
    """GET /agent-definitions/{id}/build-preflight/?version_id=."""

    @validated_request(
        query_serializer=VersionQuerySerializer,
        responses={
            200: AgentBuildPreflightResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, agent_id, *args, **kwargs):
        agent = self._agent(request, agent_id)
        version_id = request.validated_query_data.get("version_id")
        version = self._version(agent, version_id) if version_id else None
        return Response(
            AgentBuildPreflightResponseSerializer(
                agent_versions.build_preflight(agent, version)
            ).data
        )
