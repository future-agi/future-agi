import json
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils.html import escape
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.workspace import WorkspaceMembership
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.org_config_secrets import mask_url
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.models import CONNECTOR_CHANGED, ConnectorChanged, MCPConnector
from ee.falcon_ai.serializers_connectors import (
    MCPConnectorCreateSerializer,
    MCPConnectorDetailSerializer,
    MCPConnectorListSerializer,
    MCPConnectorToolsSerializer,
)
from ee.falcon_ai.serializers_contracts import (
    FalconEmptyRequestSerializer,
    FalconErrorResponseSerializer,
    MCPConnectorAuthenticateResponseSerializer,
    MCPConnectorDetailResponseSerializer,
    MCPConnectorDiscoverResponseSerializer,
    MCPConnectorListResponseSerializer,
    MCPConnectorTestResponseSerializer,
    MCPConnectorUpdateRequestSerializer,
    MCPOAuthCallbackQuerySerializer,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

CONNECTOR_MANAGE_DENIED = (
    "Only the person who added this connector or a workspace admin can manage it."
)
SERVER_URL_REENTRY_REQUIRED = (
    "The server URL has hidden parts. Enter the full URL to change it."
)


def _connector_changed_response():
    """The connector was changed mid-request; nothing from the call to its
    server was saved."""
    return _gm.custom_error_response(status.HTTP_502_BAD_GATEWAY, CONNECTOR_CHANGED)


# Organization roles that make someone an organization admin when their
# membership has no numeric level. Workspace role names stored there never
# count, though the shared role-to-level table maps "workspace_admin" to the
# same number as an organization admin.
_ORG_ADMIN_ROLES = (OrganizationRoles.OWNER, OrganizationRoles.ADMIN)


def _is_org_admin(user, organization):
    """Whether ``user`` is an admin or owner of ``organization``."""
    if user is None or not user.is_authenticated or organization is None:
        return False
    membership = user.get_membership(organization)
    if membership is not None and membership.level is not None:
        return membership.level >= Level.ADMIN
    return user.get_organization_role(organization) in _ORG_ADMIN_ROLES


def _is_workspace_admin(user, workspace_id):
    """Whether ``user`` holds an active Workspace Admin membership there."""
    membership = WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace_id=workspace_id, is_active=True
    ).first()
    return (
        membership is not None and membership.level_or_legacy >= Level.WORKSPACE_ADMIN
    )


def _can_manage_connector_user(user, connector):
    """Whether ``user`` may change, delete, test or sign in ``connector``.

    True for an organization admin or owner, for its creator while they can
    still open its workspace, and for a workspace admin of that workspace.
    The connector's own workspace is checked, never the request's, so a
    request without a workspace gets the same answer. A connector with no
    workspace has no workspace admins: only its creator and the
    organization's admins and owners may manage it.
    """
    if user is None or not user.is_authenticated or not user.is_active:
        return False
    organization = connector.organization
    if _is_org_admin(user, organization):
        return True
    if not user.can_access_organization(organization):
        return False
    is_creator = connector.created_by_id == user.id
    if connector.workspace_id is None:
        return is_creator
    if is_creator and user.can_access_workspace(connector.workspace):
        return True
    return _is_workspace_admin(user, connector.workspace_id)


def _can_manage_connector(request, connector):
    """Whether the requester may change, delete, test or sign in ``connector``."""
    return _can_manage_connector_user(getattr(request, "user", None), connector)


def _get_connector_for_request(request, connector_id, *, for_update=False):
    """The connector ``connector_id`` as seen by this request, or an error.

    A request without a workspace reaches a connector that belongs to a
    workspace only when the caller is an organization admin or owner; anyone
    else gets the same 404 as for a connector that does not exist. With
    ``for_update`` the row is locked until the surrounding transaction ends.
    """
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if not organization:
        return None, _gm.forbidden_response("No organization context")

    filters = {
        "id": connector_id,
        "organization": organization,
    }
    if workspace:
        filters["workspace"] = workspace

    connectors = MCPConnector.objects.all()
    if for_update:
        connectors = connectors.select_for_update(of=("self",))
    try:
        connector = connectors.get(**filters)
    except MCPConnector.DoesNotExist:
        return None, _gm.not_found("Connector not found")
    if (
        not workspace
        and connector.workspace_id is not None
        and not _is_org_admin(getattr(request, "user", None), organization)
    ):
        return None, _gm.not_found("Connector not found")
    return connector, None


def _name_conflict(name):
    return _gm.custom_error_response(
        status.HTTP_409_CONFLICT,
        f"Connector with name '{name}' already exists",
    )


def _release_deleted_name(workspace_id, name):
    """Rename deleted connectors that still hold ``name`` in the workspace.

    A deleted connector keeps its row, and the (workspace, name) unique
    constraint still counts it. Renaming it lets a new or renamed connector
    take the name without reviving the old row's credentials or tools.
    """
    for old in MCPConnector.all_objects.filter(
        workspace_id=workspace_id, name=name, deleted=True
    ):
        old.name = f"{old.id}:{old.name}"[:100]
        old.save(update_fields=["name", "updated_at"])


class MCPConnectorListView(APIView):
    """List and create MCP connectors."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: MCPConnectorListResponseSerializer,
            403: FalconErrorResponseSerializer,
        }
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not organization:
            return _gm.forbidden_response("No organization context")

        connectors = MCPConnector.objects.filter(
            organization=organization,
        )

        if workspace:
            connectors = connectors.filter(workspace=workspace)
        elif not _is_org_admin(request.user, organization):
            # Same rule as a single connector: without a workspace, only an
            # organization admin or owner sees connectors that have one.
            connectors = connectors.filter(workspace__isnull=True)

        serializer = MCPConnectorListSerializer(connectors, many=True)
        return Response({"status": True, "results": serializer.data})

    @swagger_auto_schema(
        request_body=MCPConnectorCreateSerializer,
        responses={
            201: MCPConnectorDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not organization or not workspace:
            return _gm.forbidden_response("Organization and workspace context required")

        serializer = MCPConnectorCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data

        # Check for name uniqueness within workspace
        if MCPConnector.objects.filter(workspace=workspace, name=data["name"]).exists():
            return _name_conflict(data["name"])

        try:
            with transaction.atomic():
                _release_deleted_name(workspace.id, data["name"])
                connector = MCPConnector.objects.create(
                    organization=organization,
                    workspace=workspace,
                    name=data["name"],
                    server_url=data["server_url"],
                    transport=data["transport"],
                    auth_type=data["auth_type"],
                    auth_header_name=data.get("auth_header_name", "Authorization"),
                    auth_header_value=encrypt_token(data.get("auth_header_value", "")),
                    created_by=request.user,
                )
        except IntegrityError:
            # A concurrent request took the name between the check and insert.
            return _name_conflict(data["name"])

        result_serializer = MCPConnectorDetailSerializer(connector)
        return Response(
            {"status": True, "result": result_serializer.data},
            status=status.HTTP_201_CREATED,
        )


class MCPConnectorDetailView(APIView):
    """Get, update, or delete an MCP connector."""

    permission_classes = [IsAuthenticated]

    def _get_connector(self, request, connector_id):
        return _get_connector_for_request(request, connector_id)

    @swagger_auto_schema(
        responses={
            200: MCPConnectorDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def get(self, request, connector_id):
        connector, error = self._get_connector(request, connector_id)
        if error:
            return error

        serializer = MCPConnectorDetailSerializer(connector)
        return Response({"status": True, "result": serializer.data})

    @validated_request(
        MCPConnectorUpdateRequestSerializer,
        responses={
            200: MCPConnectorDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        },
    )
    def patch(self, request, connector_id):
        connector, error = self._get_connector(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        data = request.validated_data
        new_name = data.get("name")
        if new_name is not None and new_name != connector.name:
            taken = MCPConnector.objects.filter(
                workspace_id=connector.workspace_id, name=new_name
            ).exists()
            if taken:
                return _name_conflict(new_name)

        updatable_fields = [
            "name",
            "server_url",
            "transport",
            "auth_type",
            "auth_header_name",
            "auth_header_value",
            "is_active",
        ]
        with transaction.atomic():
            # Read again under a row lock, so what follows compares against
            # what is stored now, not against a copy read before another edit.
            connector, error = _get_connector_for_request(
                request, connector_id, for_update=True
            )
            if error:
                return error
            if not _can_manage_connector(request, connector):
                return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

            previous_target = (connector.server_url, connector.transport)
            renaming = new_name is not None and new_name != connector.name
            update_fields = []
            for field in updatable_fields:
                if field not in data:
                    continue
                value = data[field]
                if field == "server_url" and value == mask_url(connector.server_url):
                    # A settings form can echo the displayed URL on a rename.
                    continue
                if field == "server_url" and ENCRYPTED_SENTINEL in value:
                    # An edited copy of the masked URL would store the
                    # placeholder in place of the hidden parts.
                    return _gm.bad_request(SERVER_URL_REENTRY_REQUIRED)
                unchanged = value == getattr(connector, field)
                if field in ("server_url", "transport") and unchanged:
                    # Repeating the stored server writes nothing.
                    continue
                if field == "auth_header_value":
                    value = encrypt_token(value)
                setattr(connector, field, value)
                update_fields.append(field)

            new_target = (connector.server_url, connector.transport)
            if MCPConnector.credentials_follow_url(previous_target, new_target):
                cleared = connector.clear_credentials(
                    keep_header_value="auth_header_value" in data
                )
                cleared += connector.reset_verification()
                update_fields += [f for f in cleared if f not in update_fields]

            if update_fields:
                update_fields.append("updated_at")
                try:
                    with transaction.atomic():
                        if renaming:
                            _release_deleted_name(connector.workspace_id, new_name)
                        connector.save(update_fields=update_fields)
                except IntegrityError:
                    if not renaming:
                        raise
                    # A concurrent request took the name between the check and save.
                    return _name_conflict(new_name)

        serializer = MCPConnectorDetailSerializer(connector)
        return Response({"status": True, "result": serializer.data})

    @swagger_auto_schema(
        responses={
            204: "Connector deleted",
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def delete(self, request, connector_id):
        connector, error = self._get_connector(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        # Soft delete via BaseModel.delete()
        connector.delete()
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)


class MCPConnectorDiscoverView(APIView):
    """Discover tools from an external MCP server."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorDiscoverResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        proxy = MCPConnectorProxy()
        result = proxy.discover_tools_sync(connector)
        if result.get("error") == CONNECTOR_CHANGED:
            return _connector_changed_response()

        if result["success"]:
            connector.refresh_from_db()
            serializer = MCPConnectorDetailSerializer(connector)
            return Response(
                {
                    "status": True,
                    "result": serializer.data,
                    "discovered_count": result["count"],
                }
            )
        else:
            return _gm.custom_error_response(
                status.HTTP_502_BAD_GATEWAY,
                result["error"],
            )


class MCPConnectorTestView(APIView):
    """Test connection to an external MCP server."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorTestResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        proxy = MCPConnectorProxy()
        result = proxy.test_connection_sync(connector)
        if result.get("error") == CONNECTOR_CHANGED:
            return _connector_changed_response()

        if result["success"]:
            return Response({"status": True, "result": result})
        else:
            return _gm.custom_error_response(
                status.HTTP_502_BAD_GATEWAY,
                result.get("error", "Connection failed"),
            )


class MCPConnectorAuthenticateView(APIView):
    """Initiate or re-initiate authentication for a connector.

    For OAuth connectors, returns the authorization URL to open in a browser.
    For API key connectors, tests the connection and returns status.
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorAuthenticateResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        # Every save below is skipped if the connector is pointed at another
        # server while a call to this one runs.
        loaded_target = (connector.server_url, connector.transport)

        # If auth_type is not set or "none", try to auto-detect by connecting
        if connector.auth_type in ("none", ""):
            from ee.falcon_ai import outbound

            try:
                if outbound.status_of(connector.server_url, timeout=10) == 401:
                    # Server requires auth — check if it supports OAuth
                    connector.auth_type = "oauth"
                    if not connector.save_if_target_unchanged(
                        loaded_target, ["auth_type"]
                    ):
                        return _connector_changed_response()
                    logger.info(
                        "oauth_auto_detected",
                        connector=connector.name,
                        url=connector.server_url,
                    )
            except Exception:
                pass  # Will fall through to test below

        # OAuth flow: discover metadata, build auth URL, return it
        if connector.auth_type == "oauth":
            from ee.falcon_ai.oauth_client import build_authorization_url

            redirect_uri = request.build_absolute_uri(
                f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/"
            )

            connector.oauth_initiated_by = request.user
            try:
                auth_url = build_authorization_url(connector, redirect_uri)
                return Response(
                    {
                        "status": True,
                        "auth_type": "oauth",
                        "authorization_url": auth_url,
                        "message": "Open the authorization URL to authenticate.",
                    }
                )
            except ConnectorChanged:
                return _connector_changed_response()
            except Exception as e:
                logger.error(
                    "oauth_auth_url_error",
                    connector=str(connector_id),
                    error=str(e),
                )
                from ee.falcon_ai import outbound

                return _gm.custom_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    f"OAuth setup failed: {outbound.oauth_failure_message(e)}",
                )

        # Non-OAuth: test the connection and discover tools
        proxy = MCPConnectorProxy()
        test_result = proxy.test_connection_sync(connector)
        if test_result.get("error") == CONNECTOR_CHANGED:
            # Nothing was sent; verification and the last error stay as stored.
            return _connector_changed_response()

        if test_result.get("success"):
            connector.is_verified = True
            connector.last_error = ""
            if not connector.save_if_target_unchanged(
                loaded_target, ["is_verified", "last_error"]
            ):
                return _connector_changed_response()

            # Also discover tools on successful auth
            discover_result = proxy.discover_tools_sync(connector)
            if discover_result.get("error") == CONNECTOR_CHANGED:
                return _connector_changed_response()
            if discover_result.get("success"):
                connector.discovered_tools = discover_result.get("tools", [])
                if not connector.save_if_target_unchanged(
                    loaded_target, ["discovered_tools"]
                ):
                    return _connector_changed_response()
        else:
            connector.is_verified = False
            connector.last_error = test_result.get("error", "Connection failed")
            if not connector.save_if_target_unchanged(
                loaded_target, ["is_verified", "last_error"]
            ):
                return _connector_changed_response()

        serializer = MCPConnectorDetailSerializer(connector)
        return Response(
            {
                "status": test_result.get("success", False),
                "result": serializer.data,
                "message": (
                    "Connected successfully"
                    if test_result.get("success")
                    else test_result.get("error", "Connection failed")
                ),
            }
        )


class MCPConnectorToolsView(APIView):
    """Enable or disable specific tools on a connector."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        request_body=MCPConnectorToolsSerializer,
        responses={
            200: MCPConnectorDetailResponseSerializer,
            400: FalconErrorResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        },
    )
    def patch(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        # The tools below were discovered from this server: the selection is
        # saved only while the connector still points at it.
        loaded_target = (connector.server_url, connector.transport)
        serializer = MCPConnectorToolsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Validate that the enabled tools are a subset of discovered tools
        discovered_names = {
            t.get("name", "") for t in (connector.discovered_tools or [])
        }
        requested_names = set(serializer.validated_data["enabled_tool_names"])
        invalid_names = requested_names - discovered_names

        if invalid_names:
            return _gm.bad_request(f"Unknown tools: {', '.join(sorted(invalid_names))}")

        connector.enabled_tool_names = list(requested_names)
        if not connector.save_if_target_unchanged(
            loaded_target, ["enabled_tool_names"]
        ):
            return _connector_changed_response()

        result_serializer = MCPConnectorDetailSerializer(connector)
        return Response({"status": True, "result": result_serializer.data})


class MCPConnectorOAuthCallbackView(APIView):
    """Handle the OAuth 2.1 redirect callback from an authorization server.

    This is a GET endpoint that the browser is redirected to after the user
    approves the OAuth consent. It exchanges the authorization code for
    tokens, then returns an HTML page that posts a message to the opener
    window and closes itself.

    Uses AllowAny because this is a browser redirect with state validation.
    """

    permission_classes = [AllowAny]

    @swagger_auto_schema(
        query_serializer=MCPOAuthCallbackQuerySerializer,
        responses={
            200: openapi.Response(
                description="HTML page that posts OAuth result to opener.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            400: openapi.Response(
                description="HTML page that posts OAuth failure to opener.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            502: openapi.Response(
                description="HTML page that posts OAuth token exchange failure to opener.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
        },
    )
    def get(self, request, connector_id):
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        error = request.query_params.get("error")
        error_description = request.query_params.get(
            "error_description", "Authorization denied"
        )

        # Handle error from authorization server
        if error:
            logger.warning(
                "oauth_callback_error",
                connector=str(connector_id),
                error=error,
                description=error_description,
            )
            return self._close_window_response(
                success=False,
                message=error_description,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        if not code or not state:
            return self._close_window_response(
                success=False,
                message="Missing code or state parameter",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        # Look up connector and validate state
        try:
            connector = MCPConnector.objects.select_related(
                "organization", "workspace", "oauth_initiated_by", "created_by"
            ).get(
                id=connector_id,
                oauth_state=state,
            )
        except MCPConnector.DoesNotExist:
            logger.warning(
                "oauth_callback_invalid_state",
                connector=str(connector_id),
                state=state,
            )
            return self._close_window_response(
                success=False,
                message="Invalid state parameter; possible CSRF attack",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        # Every save below is skipped if the connector is pointed at another
        # server while a call to this one runs.
        loaded_target = (connector.server_url, connector.transport)

        # Verify the user who initiated the OAuth flow still has permission to
        # manage this connector; refuse and clear pending state otherwise.
        # Flows started before oauth_initiated_by was recorded (no initiator
        # and unprefixed state) fall back to the connector's creator.
        if connector.oauth_initiated_by_id is not None or state.startswith("u."):
            initiator = connector.oauth_initiated_by
        else:
            initiator = connector.created_by
        if not _can_manage_connector_user(initiator, connector):
            logger.warning(
                "oauth_callback_initiator_ineligible",
                connector=str(connector.id),
            )
            connector.oauth_code_verifier = ""
            connector.oauth_state = ""
            connector.oauth_initiated_by = None
            connector.save_if_target_unchanged(
                loaded_target,
                ["oauth_code_verifier", "oauth_state", "oauth_initiated_by"],
                expected={"oauth_state": state},
            )
            return self._close_window_response(
                success=False,
                message="Authentication session is no longer valid",
                status_code=status.HTTP_403_FORBIDDEN,
            )

        # Exchange code for tokens
        from ee.falcon_ai.oauth_client import exchange_code_for_tokens

        redirect_uri = request.build_absolute_uri(
            f"/falcon-ai/mcp-connectors/{connector.id}/oauth/callback/"
        )

        try:
            exchange_code_for_tokens(connector, code, redirect_uri)
        except ConnectorChanged:
            return self._close_window_response(
                success=False,
                message=CONNECTOR_CHANGED,
                status_code=status.HTTP_502_BAD_GATEWAY,
            )
        except Exception as e:
            logger.error(
                "oauth_token_exchange_error",
                connector=connector.name,
                error=str(e),
            )
            from ee.falcon_ai import outbound

            message = outbound.oauth_failure_message(e)
            connector.last_error = message[:500]
            connector.save_if_target_unchanged(loaded_target, ["last_error"])
            return self._close_window_response(
                success=False,
                message=f"Token exchange failed: {message}",
                status_code=status.HTTP_502_BAD_GATEWAY,
            )

        # Token exchange succeeded — discover tools (best effort).
        # If discovery fails, connector is still verified with valid tokens;
        # the user can manually trigger discovery from the UI.
        changed = False
        try:
            proxy = MCPConnectorProxy()
            result = proxy.discover_tools_sync(connector)
            if result.get("success"):
                logger.info(
                    "oauth_callback_tools_discovered",
                    connector=connector.name,
                    count=result.get("count", 0),
                )
            elif result.get("error") == CONNECTOR_CHANGED:
                # Changed meanwhile (pointed elsewhere, or a newer sign-in):
                # nothing more is written.
                changed = True
            else:
                logger.warning(
                    "oauth_callback_discovery_failed",
                    connector=connector.name,
                    error=result.get("error"),
                )
                # Keep is_verified=True since tokens are valid
                connector.is_verified = True
                connector.last_error = ""
                changed = not connector.save_if_target_unchanged(
                    loaded_target, ["is_verified", "last_error"]
                )
        except Exception as e:
            logger.warning(
                "oauth_callback_discovery_error",
                connector=connector.name,
                error=str(e),
            )
            # Keep is_verified=True since tokens are valid
            connector.is_verified = True
            connector.last_error = ""
            changed = not connector.save_if_target_unchanged(
                loaded_target, ["is_verified", "last_error"]
            )

        if changed:
            return self._close_window_response(
                success=False,
                message=CONNECTOR_CHANGED,
                status_code=status.HTTP_502_BAD_GATEWAY,
            )
        logger.info("oauth_callback_success", connector=connector.name)
        return self._close_window_response(
            success=True, message="Connected successfully"
        )

    def _close_window_response(
        self,
        success: bool,
        message: str,
        status_code: int = status.HTTP_200_OK,
    ) -> HttpResponse:
        """Return an HTML page that posts a message to the opener and closes.

        ``message`` can come from the authorization server's redirect, so it is
        shortened, HTML-escaped for the page and JSON-encoded (with ``<``, ``>``
        and ``&`` escaped) for the inline script. The message is posted only to
        the configured frontend origin; with none configured, nothing is posted.
        """
        status_str = "success" if success else "error"
        text = str(message or "")[:_CALLBACK_MESSAGE_MAX_CHARS]
        payload = _json_for_inline_script(
            {"type": "falcon_oauth_callback", "status": status_str, "message": text}
        )
        target_origin = _json_for_inline_script(_frontend_origin())
        html = f"""<!DOCTYPE html>
<html>
<head><title>OAuth Callback</title></head>
<body>
<p>{escape(text)}</p>
<script>
(function() {{
    var msg = {payload};
    var targetOrigin = {target_origin};
    if (window.opener && targetOrigin) {{
        window.opener.postMessage(msg, targetOrigin);
    }}
    setTimeout(function() {{ window.close(); }}, 1500);
}})();
</script>
</body>
</html>"""
        return HttpResponse(html, content_type="text/html", status=status_code)


# The callback page shows at most this much of a message.
_CALLBACK_MESSAGE_MAX_CHARS = 300


def _json_for_inline_script(value) -> str:
    """``value`` as JSON that is safe inside an inline <script> element."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def _frontend_origin() -> str | None:
    """The origin (scheme://host[:port]) of the configured frontend, or None."""
    base = (getattr(settings, "FRONTEND_BASE_URL", "") or "").strip()
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"
