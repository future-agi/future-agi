import json
from urllib.parse import urlsplit, urlunsplit

import structlog
from django.conf import settings
from django.http import HttpResponse
from django.utils.html import escape
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS, AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.workspace import (
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from accounts.permissions import RefusesSupportSession
from agentcc.services.org_config_secrets import mask_url
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from ee.falcon_ai._permissions import FalconAILicenseRequired
from ee.falcon_ai._ssrf_compat import (
    check_endpoint_url,
    guarded_httpx_client,
    is_stripped_endpoint_header,
)
from ee.falcon_ai.credential_responses import (
    FalconCredentialAPIView,
    credential_auth_required_response,
)
from ee.falcon_ai.credentials import (
    AUTH_REQUIRED,
    FalconCredentialError,
    encrypt_falcon_token,
)
from ee.falcon_ai.mcp_proxy import (
    NOT_A_CONNECTOR,
    MCPConnectorProxy,
    check_connector_call_address,
)
from ee.falcon_ai.models import CONNECTOR_CHANGED, MCPConnector
from ee.falcon_ai.oauth_browser_binding import (
    OAUTH_BROWSER_BINDING_TTL_SECONDS,
    OAUTH_BROWSER_MISMATCH_MESSAGE,
    bind_oauth_browser,
    consume_oauth_browser_binding,
    oauth_browser_cookie_name,
    oauth_cookie_secure,
)
from ee.falcon_ai.oauth_registration import create_connector, save_connector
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
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

CONNECTOR_MANAGE_DENIED = (
    "Only the person who added this connector or a workspace admin can manage it."
)
SERVER_URL_REENTRY_REQUIRED = (
    "The server URL has hidden parts. Enter the full URL to change it."
)

logger = structlog.get_logger(__name__)


_gm = GeneralMethods()

SERVER_ADDRESS_REFUSED = "This server address can't be used for a connector."
HEADER_NAME_REFUSED = (
    "This header name can't be used for a connector's credential. "
    "Choose another header name."
)
ADD_NEEDS_OWNER_OR_ADMIN = (
    "Only an organization owner or admin can add a connector. "
    "Ask one of them to add it."
)
CHANGE_NEEDS_OWNER_OR_ADMIN = (
    "Only an organization owner or admin can change a connector. "
    "Ask one of them to change it."
)


def _server_address_refusal(url):
    """None when a connector may be saved at ``url``; otherwise the answer.

    The address is one this deployment calls (https:// on Future AGI Cloud, a
    public name where only public addresses are allowed), and every address
    its host resolves to is allowed. The answer is one sentence for every
    reason and names neither the address nor the host.
    """
    try:
        check_connector_call_address(url)
        check_endpoint_url(url)
    except ValueError as exc:
        logger.warning("connector_address_refused", error_class=type(exc).__name__)
        return _gm.bad_request(SERVER_ADDRESS_REFUSED)
    return None


def _cleared_sign_in():
    """The fields disconnecting or moving a connector clears: its credential,
    its sign-in, the sign-in addresses its server advertised and its tools."""
    from ee.falcon_ai.disconnect import CREDENTIAL_FIELDS

    return {
        **dict.fromkeys(CREDENTIAL_FIELDS, ""),
        "oauth_client_id": "",
        "oauth_server_metadata": {},
        "oauth_token_expires_at": None,
        "oauth_initiated_by": None,
        "is_verified": False,
        "discovered_tools": [],
        "enabled_tool_names": [],
        "last_discovery_at": None,
        "last_error": "",
    }


CLIENT_SECRET_NEEDS_CLIENT_ID = "Enter the OAuth client ID for this secret."

# What a new OAuth client ID replaces: the secret and the sign-in the old
# client issued. The sign-in addresses its server advertised stay.
_CLIENT_REPLACED_CLEARS = {
    "oauth_client_secret": "",
    "oauth_access_token": "",
    "oauth_refresh_token": "",
    "oauth_code_verifier": "",
    "oauth_state": "",
    "oauth_token_expires_at": None,
    "is_verified": False,
    "last_error": "",
}


def _oauth_client_changes(data, stored_client_id):
    """The stored changes for the OAuth client fields of a change request, and
    the sentence refusing it (or None).

    A blank or missing secret keeps the saved one and ``null`` removes it. A
    different client ID drops the old client's secret and sign-in. A secret
    needs a client ID to belong to.
    """
    changes = {}
    if "oauth_client_id" in data and data["oauth_client_id"] != stored_client_id:
        changes = {
            **_CLIENT_REPLACED_CLEARS,
            "oauth_client_id": data["oauth_client_id"],
        }
    secret = data.get("oauth_client_secret", "")
    if secret is None:
        changes["oauth_client_secret"] = ""
    elif secret:
        if not changes.get("oauth_client_id", stored_client_id):
            return {}, CLIENT_SECRET_NEEDS_CLIENT_ID
        changes["oauth_client_secret"] = encrypt_falcon_token(secret)
    return changes, None


def _owner_or_admin_refusal(request, view, sentence):
    """None when the person is an owner or admin of the request's organization;
    otherwise the answer, which says who can.

    Adding, changing, removing, discovering, testing and signing a connector in
    are for an organization owner or admin. Each of them asks here first,
    before the connector is read and before any call is made.
    """
    if IsOrganizationAdmin().has_permission(request, view):
        return None
    return _gm.forbidden_response(sentence)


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
    return seat_admits_workspace_admin(membership)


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


def _oauth_redirect_uri(request, connector_id) -> str:
    """Build the OAuth callback URI, preserving https when BASE_URL serves this host over TLS."""
    uri = str(
        request.build_absolute_uri(
            f"/falcon-ai/mcp-connectors/{connector_id}/oauth/callback/"
        )
    )
    parts = urlsplit(uri)
    if parts.scheme.lower() != "http":
        return uri
    base_parts = urlsplit(getattr(settings, "BASE_URL", "") or "")
    base_host = (base_parts.hostname or "").rstrip(".").lower()
    req_host = (parts.hostname or "").rstrip(".").lower()
    if base_parts.scheme.lower() == "https" and base_host and req_host == base_host:
        netloc = base_parts.netloc.rpartition("@")[2]
        return str(urlunsplit(parts._replace(scheme="https", netloc=netloc)))
    return uri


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
    """Rename deleted connectors that still hold ``name`` in the workspace."""
    from ee.falcon_ai.oauth_registration import release_deleted_connector_name

    release_deleted_connector_name(workspace_id, name)


class MCPConnectorListView(FalconAILicenseRequired, FalconCredentialAPIView):
    """List and create MCP connectors."""

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permission_classes.append(RefusesSupportSession)
        return [permission() for permission in permission_classes]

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
        refusal = _owner_or_admin_refusal(request, self, ADD_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal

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

        # A credential header name the address check drops is refused.
        from ee.falcon_ai.outbound import header_name_allowed

        header_name = data.get("auth_header_name", "Authorization")
        if is_stripped_endpoint_header(header_name) or (
            header_name and not header_name_allowed(header_name)
        ):
            return _gm.bad_request(HEADER_NAME_REFUSED)

        refusal = _server_address_refusal(data["server_url"])
        if refusal:
            return refusal

        _release_deleted_name(workspace.id, data["name"])

        connector = create_connector(
            organization=organization,
            workspace=workspace,
            name=data["name"],
            server_url=data["server_url"],
            transport=data["transport"],
            auth_type=data["auth_type"],
            auth_header_name=data.get("auth_header_name", "Authorization"),
            auth_header_value=encrypt_falcon_token(data.get("auth_header_value", "")),
            oauth_client_id=data.get("oauth_client_id", ""),
            oauth_client_secret=encrypt_falcon_token(
                data.get("oauth_client_secret") or ""
            ),
            created_by=request.user,
        )

        result_serializer = MCPConnectorDetailSerializer(connector)
        return Response(
            {"status": True, "result": result_serializer.data},
            status=status.HTTP_201_CREATED,
        )


class MCPConnectorDetailView(FalconAILicenseRequired, FalconCredentialAPIView):
    """Get, update, or delete an MCP connector."""

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permission_classes.append(RefusesSupportSession)
        return [permission() for permission in permission_classes]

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
            409: FalconErrorResponseSerializer,
        },
    )
    def patch(self, request, connector_id):
        connector, error = self._get_connector(request, connector_id)
        if error:
            return error
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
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
            _release_deleted_name(connector.workspace_id, new_name)

        # A new credential header name the address check drops is refused.
        from ee.falcon_ai.outbound import header_name_allowed

        header_name = request.validated_data.get("auth_header_name")
        if (
            header_name is not None
            and header_name != connector.auth_header_name
            and (
                is_stripped_endpoint_header(header_name)
                or (header_name and not header_name_allowed(header_name))
            )
        ):
            return _gm.bad_request(HEADER_NAME_REFUSED)

        new_url = request.validated_data.get("server_url")
        echoed_masked_url = new_url is not None and new_url == mask_url(
            connector.server_url
        )
        if (
            new_url is not None
            and not echoed_masked_url
            and ENCRYPTED_SENTINEL in new_url
        ):
            # An edited copy of the masked URL would store the placeholder in
            # place of the hidden parts.
            return _gm.bad_request(SERVER_URL_REENTRY_REQUIRED)
        url_moved = (
            new_url is not None
            and not echoed_masked_url
            and new_url != connector.server_url
        )
        if url_moved:
            refusal = _server_address_refusal(new_url)
            if refusal:
                return refusal
        new_transport = request.validated_data.get("transport")
        transport_moved = (
            new_transport is not None and new_transport != connector.transport
        )
        moved = url_moved or transport_moved

        updatable_fields = [
            "name",
            "server_url",
            "transport",
            "auth_type",
            "auth_header_name",
            "auth_header_value",
            "is_active",
        ]
        changes = {}
        for field in updatable_fields:
            if field in request.validated_data:
                value = request.validated_data[field]
                if field == "server_url" and echoed_masked_url:
                    # A settings form can echo the displayed URL on a rename.
                    continue
                if field == "auth_header_value":
                    value = encrypt_falcon_token(value)
                changes[field] = value

        # A connector moved to another address has no saved client to compare.
        client_changes, client_refusal = _oauth_client_changes(
            request.validated_data, "" if moved else connector.oauth_client_id
        )
        if client_refusal:
            return _gm.bad_request(client_refusal)
        if (
            not moved
            and "oauth_client_id" in client_changes
            and isinstance(connector.oauth_server_metadata, dict)
            and "_registered_redirect_uri" in connector.oauth_server_metadata
        ):
            client_changes = {
                **client_changes,
                "oauth_server_metadata": {
                    k: v
                    for k, v in connector.oauth_server_metadata.items()
                    if k != "_registered_redirect_uri"
                },
            }
        changes = {**changes, **client_changes}

        # A connector moved to another address keeps none of the old sign-in;
        # a credential sent with the move is the one kept.
        if moved:
            changes = {**_cleared_sign_in(), **changes}

        if changes:
            save_connector(connector, changes)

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
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        from ee.falcon_ai.disconnect import disconnect_mcp

        disconnect_mcp(connector)
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)


class MCPConnectorDiscoverView(FalconAILicenseRequired, APIView):
    """Discover tools from an external MCP server."""

    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorDiscoverResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        proxy = MCPConnectorProxy()
        result = proxy.discover_tools_sync(connector)
        if result.get("code") == AUTH_REQUIRED:
            return credential_auth_required_response()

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


class MCPConnectorTestView(FalconAILicenseRequired, APIView):
    """Test connection to an external MCP server."""

    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorTestResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        proxy = MCPConnectorProxy()
        result = proxy.test_connection_sync(connector)
        if result.get("code") == AUTH_REQUIRED:
            return credential_auth_required_response()

        if result["success"]:
            return Response({"status": True, "result": result})
        else:
            if result.get("error") == NOT_A_CONNECTOR:
                proxy._save_error(connector, NOT_A_CONNECTOR)
            return _gm.custom_error_response(
                status.HTTP_502_BAD_GATEWAY,
                result.get("error", "Connection failed"),
            )


class MCPConnectorAuthenticateView(FalconAILicenseRequired, FalconCredentialAPIView):
    """Initiate or re-initiate authentication for a connector.

    For OAuth connectors, returns the authorization URL to open in a browser.
    For API key connectors, tests the connection and returns status.
    """

    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @swagger_auto_schema(
        request_body=FalconEmptyRequestSerializer,
        responses={
            200: MCPConnectorAuthenticateResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
            502: FalconErrorResponseSerializer,
        },
    )
    def post(self, request, connector_id):
        connector, error = _get_connector_for_request(request, connector_id)
        if error:
            return error
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        # Every save below is skipped if the connector is pointed at another
        # server while a call to this one runs.

        # If auth_type is not set or "none", try to auto-detect by connecting
        if connector.auth_type in ("none", ""):
            try:
                from ee.falcon_ai import outbound

                # Only the status is read: the answer's body never is.
                check_connector_call_address(connector.server_url)
                if outbound.pinned_client is not outbound._DEFAULT_PINNED_CLIENT:
                    status_code = outbound.status_of(connector.server_url, timeout=10)
                else:
                    with guarded_httpx_client(timeout=10) as client:
                        with client.stream(
                            "GET",
                            connector.server_url,
                            headers={"Accept": "text/event-stream"},
                        ) as resp:
                            status_code = resp.status_code
                if status_code == 401:
                    # Server requires auth — check if it supports OAuth
                    save_connector(connector, {"auth_type": "oauth"})
                    logger.info("oauth_auto_detected", connector=connector.name)
            except FalconCredentialError:
                return credential_auth_required_response()
            except Exception:
                pass  # Will fall through to test below

        # OAuth flow: discover metadata, build auth URL, return it
        if connector.auth_type == "oauth":
            from ee.falcon_ai.oauth_client import build_authorization_url

            redirect_uri = _oauth_redirect_uri(request, connector.id)

            connector.oauth_initiated_by = request.user
            try:
                auth_url = build_authorization_url(connector, redirect_uri)
                cookie_name = oauth_browser_cookie_name()
                browser_value = bind_oauth_browser(
                    connector.id,
                    connector.oauth_state,
                    request.COOKIES.get(cookie_name),
                )
                response = Response(
                    {
                        "status": True,
                        "auth_type": "oauth",
                        "authorization_url": auth_url,
                        "message": "Open the authorization URL to authenticate.",
                    }
                )
                response.set_cookie(
                    cookie_name,
                    browser_value,
                    max_age=OAUTH_BROWSER_BINDING_TTL_SECONDS,
                    path="/",
                    secure=oauth_cookie_secure(),
                    httponly=True,
                    samesite="Lax",
                )
                return response
            except FalconCredentialError:
                return credential_auth_required_response()
            except Exception as e:  # noqa: BLE001 - fail closed; value-free message only
                logger.error(
                    "oauth_auth_url_error",
                    connector=str(connector_id),
                    error="OAuth request failed",
                )
                from ee.falcon_ai import outbound

                detail = (
                    f"OAuth setup failed: {outbound.oauth_failure_message(e)}"
                    if isinstance(
                        e, (outbound.ResponseTooLarge, outbound.ResponseEncoded)
                    )
                    or (
                        type(e) is RuntimeError
                        and str(e).startswith("The OAuth server's ")
                    )
                    else "OAuth setup failed"
                )
                return _gm.custom_error_response(
                    status.HTTP_502_BAD_GATEWAY,
                    detail,
                )

        # Non-OAuth: test the connection and discover tools
        proxy = MCPConnectorProxy()
        test_result = proxy.test_connection_sync(connector)
        if test_result.get("code") == AUTH_REQUIRED:
            return credential_auth_required_response()

        if test_result.get("success"):
            save_connector(connector, {"is_verified": True, "last_error": ""})

            # Also discover tools on successful auth
            discover_result = proxy.discover_tools_sync(connector)
            if discover_result.get("code") == AUTH_REQUIRED:
                return credential_auth_required_response()
            if discover_result.get("success"):
                save_connector(
                    connector, {"discovered_tools": discover_result.get("tools", [])}
                )
        else:
            last_error = (
                NOT_A_CONNECTOR
                if test_result.get("error") == NOT_A_CONNECTOR
                else "Connection failed"
            )
            save_connector(connector, {"is_verified": False, "last_error": last_error})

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


class MCPConnectorToolsView(FalconAILicenseRequired, FalconCredentialAPIView):
    """Enable or disable specific tools on a connector."""

    permission_classes = [IsAuthenticated, RefusesSupportSession]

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
        refusal = _owner_or_admin_refusal(request, self, CHANGE_NEEDS_OWNER_OR_ADMIN)
        if refusal:
            return refusal
        if not _can_manage_connector(request, connector):
            return _gm.forbidden_response(CONNECTOR_MANAGE_DENIED)

        # The tools below were discovered from this server: the selection is
        # saved only while the connector still points at it.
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

        save_connector(connector, {"enabled_tool_names": list(requested_names)})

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
            409: openapi.Response(
                description="HTML page that posts CONNECTOR_AUTH_REQUIRED to opener.",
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

        # Handle error from authorization server
        if error:
            logger.warning(
                "oauth_callback_error",
                connector=str(connector_id),
            )
            description = request.query_params.get("error_description")
            return self._close_window_response(
                success=False,
                message=description or "Authorization denied",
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
            connector = MCPConnector.objects.get(
                id=connector_id,
                oauth_state=state,
            )
        except MCPConnector.DoesNotExist:
            logger.warning(
                "oauth_callback_invalid_state",
                connector=str(connector_id),
            )
            return self._close_window_response(
                success=False,
                message="Invalid state parameter; possible CSRF attack",
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        cookie_value = request.COOKIES.get(oauth_browser_cookie_name(), "")
        if not consume_oauth_browser_binding(connector.id, state, cookie_value):
            logger.warning(
                "oauth_callback_browser_mismatch",
                connector=str(connector.id),
            )
            return self._close_window_response(
                success=False,
                message=OAUTH_BROWSER_MISMATCH_MESSAGE,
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
            must_check_initiator = True
        else:
            initiator = connector.created_by
            must_check_initiator = initiator is not None
        if must_check_initiator and not _can_manage_connector_user(
            initiator, connector
        ):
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

        redirect_uri = _oauth_redirect_uri(request, connector.id)

        try:
            exchange_code_for_tokens(connector, code, redirect_uri)
        except FalconCredentialError as error:
            # Registration mismatch is a static sentinel, not exception text.
            # A superseded callback must not even overwrite the current error.
            if error.args != (AUTH_REQUIRED,):
                MCPConnectorProxy()._save_error(connector, AUTH_REQUIRED)
            return self._close_window_response(
                success=False,
                message=AUTH_REQUIRED,
                status_code=status.HTTP_409_CONFLICT,
            )
        except Exception as e:  # noqa: BLE001 - fail closed; the cause is not exposed
            from ee.falcon_ai import outbound

            logger.error(
                "oauth_token_exchange_error",
                connector=connector.name,
                error="OAuth request failed",
            )
            err_msg = (
                outbound.oauth_failure_message(e)
                if isinstance(e, (outbound.ResponseTooLarge, outbound.ResponseEncoded))
                else "OAuth request failed"
            )
            save_connector(connector, {"last_error": err_msg}, discard_stale=True)
            return self._close_window_response(
                success=False,
                message="Token exchange failed",
                status_code=status.HTTP_502_BAD_GATEWAY,
            )

        # Token exchange succeeded — discover tools (best effort).
        # If discovery fails, connector is still verified with valid tokens;
        # the user can manually trigger discovery from the UI. A server whose
        # tool list is not a connector answer is not verified, and the page
        # says so.
        changed = False
        try:
            proxy = MCPConnectorProxy()
            result = proxy.discover_tools_sync(connector)
            if result.get("code") == AUTH_REQUIRED:
                return self._close_window_response(
                    success=False,
                    message=AUTH_REQUIRED,
                    status_code=status.HTTP_409_CONFLICT,
                )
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
                if result.get("error") == NOT_A_CONNECTOR:
                    # Discovery saved the connector as not verified, with the
                    # sentence as its last error, unless the row changed
                    # meanwhile; the sign-in's tokens stay.
                    return self._close_window_response(
                        success=False, message=NOT_A_CONNECTOR
                    )
                # Keep is_verified=True since tokens are valid
                save_connector(
                    connector,
                    {"is_verified": True, "last_error": ""},
                    discard_stale=True,
                )
        except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
            logger.warning(
                "oauth_callback_discovery_error",
                connector=connector.name,
                error="OAuth request failed",
            )
            # Preserve verification only if this is still the same live grant.
            save_connector(
                connector, {"is_verified": True, "last_error": ""}, discard_stale=True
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
