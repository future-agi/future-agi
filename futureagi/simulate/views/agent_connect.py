"""Connecting a code agent with no environment: scan a source for its agents, connect
the one picked, and confirm what its first reading found."""

from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from accounts.permissions import RefusesSupportSession
from simulate.credential_validation import (
    filter_user_environment_names,
    user_agent_env_names,
    user_env_choices,
)
from simulate.models import AgentDefinition, AgentScan
from simulate.serializers.agent_reading import clean_entry_options
from simulate.serializers.requests.agent_connect import (
    AgentConnectRequestSerializer,
    AgentSourceRequestSerializer,
    ConnectedAgentQuerySerializer,
)
from simulate.serializers.requests.production_project import (
    PRODUCTION_PROJECT_FIELD_NAMES,
)
from simulate.serializers.response.agent_connect import (
    AgentConnectAvailabilityResponseSerializer,
    AgentConnectResponseSerializer,
    AgentFoundCheckResponseSerializer,
    AgentScanResponseSerializer,
    AgentScanStartedResponseSerializer,
    ConnectedAgentResponseSerializer,
)
from simulate.serializers.response.agent_definition import (
    ProductionProjectConflictResponseSerializer,
)
from simulate.services import agent_connect
from simulate.services.agent_reading_sandbox import expire_stale_scan, stop_scan
from simulate.services.agent_version_steps import reading_enabled
from simulate.services.harness_provider import request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.production_project import (
    ProductionProjectConflict,
    ProductionProjectError,
    conflict_body,
    extract_project_selection,
)
from simulate.views.scoping import request_read_scope
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope, error_details
from tfc.utils.api_serializers import (
    ApiErrorWithDetailsResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.base_viewset import reads_every_workspace, withholds_workspace_rows


class _ConnectView(APIView):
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
        if isinstance(exc, ProductionProjectConflict):
            return Response(conflict_body(exc), status=status.HTTP_409_CONFLICT)
        if isinstance(exc, ProductionProjectError):
            return Response(
                build_error_envelope(str(exc), status_code=status.HTTP_400_BAD_REQUEST),
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().handle_exception(exc)

    @staticmethod
    def _scope(request):
        """The organization and workspace the request resolved for the caller;
        never the ones stored on the account."""
        organization = getattr(request, "organization", None)
        if organization is None:
            raise HostedHarnessError(
                "organization_not_found", "Organization not found", status_code=404
            )
        workspace = request_workspace(request)
        workspace_org_id = getattr(workspace, "organization_id", None)
        if (
            workspace is not None
            and workspace_org_id is not None
            and workspace_org_id != organization.id
        ):
            raise PermissionDenied("Access denied to this workspace")
        return organization, workspace

    @staticmethod
    def _has_no_workspace_access(request, workspace) -> bool:
        return withholds_workspace_rows(request) or (
            workspace is None and not reads_every_workspace(request)
        )

    @classmethod
    def _write_scope(cls, request):
        organization, workspace = cls._scope(request)
        if cls._has_no_workspace_access(request, workspace):
            raise PermissionDenied("Access denied to this workspace")
        return organization, workspace


def _with_connected(scan: AgentScan, agents: list) -> list:
    """Each agent found, with the agent already connected from it, if any."""
    matches = agent_connect.existing_connected_agents(
        scan.organization_id,
        scan.workspace_id,
        scan.source or {},
        agents,
    )
    enriched = []
    for found, connected in zip(agents, matches, strict=True):
        env_names, required_env_names = user_agent_env_names(
            found.get("env_names") or (), found.get("required_env_names") or ()
        )
        enriched.append(
            {
                **found,
                "env_names": env_names,
                "required_env_names": required_env_names,
                "required_env_choices": user_env_choices(
                    found.get("required_env_choices") or (), required_env_names
                ),
                "instrumentation": found.get("instrumentation") or "none",
                "code_project": (
                    (code_project.strip() or None)
                    if isinstance((code_project := found.get("code_project")), str)
                    else None
                ),
                "entry_options": clean_entry_options(found.get("entry_options")),
                "connected_agent_id": (
                    connected[0].id if connected is not None else None
                ),
            }
        )
    return enriched


def _scan_body(scan: AgentScan) -> dict:
    source = scan.source or {}
    report = scan.report or {}
    failure = scan.failure or {}
    return {
        "id": scan.id,
        "status": scan.status,
        "kind": source.get("kind"),
        "repository": source.get("repository"),
        "ref": source.get("ref"),
        "commit_sha": report.get("commit_sha") or source.get("commit_sha"),
        "agents": _with_connected(scan, report.get("agents") or []),
        "truncated": bool(report.get("truncated")),
        "error": report.get("error"),
        "failure": (
            {
                "code": str(failure.get("code") or ""),
                "message": str(failure.get("message") or ""),
                "retryable": bool(failure.get("retryable")),
            }
            if failure
            else None
        ),
    }


class AgentScanView(_ConnectView):
    """POST /agents/scan/: find the agents in a source; the drawer polls the result."""

    @viewer_denied("scan a source for agents")
    @validated_request(
        request_serializer=AgentSourceRequestSerializer,
        responses={
            202: AgentScanStartedResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            422: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        organization, workspace = self._write_scope(request)
        scan = agent_connect.start_scan(
            organization=organization,
            workspace=workspace,
            user=request.user,
            source=request.validated_data,
        )
        return Response(
            AgentScanStartedResponseSerializer(scan).data,
            status=status.HTTP_202_ACCEPTED,
        )


class AgentScanDetailView(_ConnectView):
    """GET /agents/scan/{id}/."""

    @validated_request(
        responses={
            200: AgentScanResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, scan_id, *args, **kwargs):
        scope = request_read_scope(request)
        scan = None
        if scope is not None:
            organization, in_workspace = scope
            scan = AgentScan.no_workspace_objects.filter(
                in_workspace, id=scan_id, organization=organization
            ).first()
        if scan is None:
            raise HostedHarnessError(
                "scan_not_found", "Scan not found", status_code=404
            )
        scan = expire_stale_scan(scan)
        return Response(AgentScanResponseSerializer(_scan_body(scan)).data)


class AgentScanStopView(_ConnectView):
    """POST /agents/scan/{id}/stop/: stop a scan its starter no longer needs."""

    @viewer_denied("stop a scan")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentScanStartedResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, scan_id, *args, **kwargs):
        organization, workspace = self._scope(request)
        scan = AgentScan.no_workspace_objects.filter(
            id=scan_id,
            organization=organization,
            workspace=workspace,
            created_by=request.user,
        ).first()
        if scan is None:
            raise HostedHarnessError(
                "scan_not_found", "Scan not found", status_code=404
            )
        stop_scan(scan)
        scan.refresh_from_db(fields=["status"])
        return Response(AgentScanStartedResponseSerializer(scan).data)


class AgentConnectView(_ConnectView):
    """POST /agents/connect/: the agent and its first version, read on their own."""

    @viewer_denied("connect an agent")
    @validated_request(
        request_serializer=AgentConnectRequestSerializer,
        responses={
            200: AgentConnectResponseSerializer,
            201: AgentConnectResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            409: ProductionProjectConflictResponseSerializer,
            422: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from simulate.services.harness_agent_versions import staged_credential_files
        from simulate.services.harness_credentials import request_scope

        organization, workspace = self._write_scope(request)
        data = dict(request.validated_data)
        name = data.pop("name")
        env_values = data.pop("env_values", None)
        required_names = data.pop("required_env_names", None)
        required_choices = data.pop("required_env_choices", None)
        staged = data.pop("files", None)
        secret_files = None
        if staged:
            scope_org, scope_workspace = request_scope(request)
            secret_files = staged_credential_files(
                scope_org, staged, workspace=scope_workspace
            )
        project_selection = extract_project_selection(data, request.data)
        for field_name in PRODUCTION_PROJECT_FIELD_NAMES:
            data.pop(field_name, None)
        connected = agent_connect.connect_agent(
            organization=organization,
            workspace=workspace,
            user=request.user,
            source=data,
            name=name,
            env_values=env_values,
            secret_files=secret_files,
            project_selection=project_selection,
            required_names=required_names,
            required_choices=required_choices,
        )
        body = {
            "agent_id": connected.definition.id,
            "version_id": connected.version.id,
            "exists": not connected.created,
        }
        return Response(
            AgentConnectResponseSerializer(body).data,
            status=status.HTTP_201_CREATED if connected.created else status.HTTP_200_OK,
        )


class ConnectedAgentView(_ConnectView):
    """GET /agents/connected/: the connected agent a Vapi, Retell or LiveKit build
    would run on, so the build form stops asking for its keys."""

    @validated_request(
        query_serializer=ConnectedAgentQuerySerializer,
        responses={
            200: ConnectedAgentResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        from simulate.services.harness_agent_versions import (
            agent_version_secret_ref,
            reused_agent_runtime,
            version_credential_names,
        )

        organization, workspace = self._scope(request)
        if self._has_no_workspace_access(request, workspace):
            empty: dict[str, object] = {
                "agent_id": None,
                "agent_name": None,
                "secret_refs": {},
            }
            return Response(ConnectedAgentResponseSerializer(empty).data)
        query = request.validated_query_data
        config = {
            "assistant_id": query.get("assistant_id") or "",
            "agent_name": query.get("agent_name") or "",
            "livekit_url": query.get("livekit_url") or "",
            "phone_number": query.get("phone_number") or "",
        }
        runtime = reused_agent_runtime(
            organization.id,
            getattr(workspace, "id", None),
            {
                "source": {"kind": "provider"},
                "agent": {"connector": query["connector"], "config": config},
                "metadata": {},
            },
        )
        definition = (
            AgentDefinition.no_workspace_objects.filter(
                id=runtime.agent_definition_id
            ).first()
            if runtime is not None
            else None
        )
        body = {
            "agent_id": getattr(definition, "id", None),
            "agent_name": getattr(definition, "agent_name", None),
            "secret_refs": (
                {
                    name: agent_version_secret_ref(name)
                    for name in filter_user_environment_names(
                        version_credential_names(runtime)
                    )
                }
                if definition is not None and runtime is not None
                else {}
            ),
        }
        return Response(ConnectedAgentResponseSerializer(body).data)


class AgentConnectAvailabilityView(_ConnectView):
    @validated_request(
        responses={200: AgentConnectAvailabilityResponseSerializer},
    )
    def get(self, request, *args, **kwargs):
        from integrations.services.github_app import github_app_configured
        from simulate.services.hosted_harness_ingress import (
            hosted_runner_preflight_blockers,
        )

        blockers = hosted_runner_preflight_blockers()
        return Response(
            AgentConnectAvailabilityResponseSerializer(
                {
                    "reading_enabled": reading_enabled(),
                    "github_app_configured": github_app_configured(),
                    "hosted_runner_ready": len(blockers) == 0,
                    "hosted_runner_blockers": blockers,
                }
            ).data
        )


class AgentFoundCheckView(_ConnectView):
    """POST /agent-definitions/{id}/found-check/: what the first reading found is
    confirmed; the agent can be built from now."""

    @viewer_denied("confirm what a reading found")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentFoundCheckResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request, agent_id, *args, **kwargs):
        organization, workspace = self._write_scope(request)
        agents = AgentDefinition.no_workspace_objects.filter(
            id=agent_id, organization=organization, deleted=False
        )
        if workspace is not None:
            agents = agents.filter(workspace_scope_q(AgentDefinition, workspace))
        agent = agents.first()
        if agent is None:
            raise HostedHarnessError(
                "agent_not_found", "Agent definition not found", status_code=404
            )
        agent = agent_connect.found_check(agent, request.user)
        return Response(AgentFoundCheckResponseSerializer(agent).data)
