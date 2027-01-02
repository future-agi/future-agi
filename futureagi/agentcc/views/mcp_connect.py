"""Per-user upstream OAuth connect routes (M25x), under /agentcc/mcp/connect/.

- ``GET {server_id}/start/?binding=`` is where a gateway connect link points.
  It starts nothing and sets nothing: it sends the browser to the console,
  which signs the member in and makes the authenticated start. (The API
  authenticates by bearer token only, so a plain browser visit to it is never
  signed in.)
- ``POST {server_id}/start/`` (a member of the org) starts the connect for the
  member's own account and sets the ``__Host-`` cookie on that browser.
- ``GET callback/`` is the one redirect URI vendors call back (AM-C19). It
  reads no credential: the connect row and the cookie decide.
- ``GET client.json`` is our client metadata document (CIMD).
- ``DELETE {server_id}/`` disconnects the member's own account; with
  ``?mode=shared`` (an Owner or Admin) the organization's one account there.
- ``GET`` (the list) answers the member's own accounts on the org's
  per-person servers and whether a sign-in can start for each
  (``mcp_connections``). It fetches nothing and names no one else's account.

``POST {server_id}/start/`` with ``mode: shared`` signs in the
organization's one account on a shared server whose credential kind is
oauth (CN24): an Owner or Admin only.
"""

import html
import logging
import re
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET
from django_structlog import signals as request_log_signals
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentcc import mcp_features
from agentcc.mcp_personal_auth import (
    IsIndividualPrincipal,
    PersonalConnectionAuthentication,
)
from agentcc.permissions import RefusesSupportWritesMixin, is_gateway_admin
from agentcc.serializers.contracts import (
    AgentccEmptyRequestSerializer,
    AgentccErrorResponseSerializer,
)
from agentcc.serializers.mcp_connect import (
    MCPAccountToolsResponseSerializer,
    MCPConnectStartRequestSerializer,
    MCPConnectStartResponseSerializer,
    MCPDisconnectQuerySerializer,
    MCPDisconnectResponseSerializer,
    MCPOwnConnectionListQuerySerializer,
    MCPOwnConnectionListResponseSerializer,
)
from agentcc.services import mcp_account_tools, mcp_connections
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.services.mcp_connection_cleanup import upstream_outcome
from agentcc.services.mcp_credentials import SERVER_ID
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_ERRORS = {
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    409: AgentccErrorResponseSerializer,
    502: AgentccErrorResponseSerializer,
}
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    # The page's own styles only: no script, no frame, nothing fetched.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
}
_RETURN_PATH = "/dashboard/gateway/integrations"
_START_AGAIN = "The sign-in didn't finish. Start a new sign-in."
_REASONS = {
    "access_denied": "You declined access to {app}. This sign-in did not connect a new account.",
    "denied": "This sign-in did not finish. It did not connect a new account.",
    "gateway_unreachable": _START_AGAIN,
    "connect_cancelled": "Sign-in setup changed. Start a new sign-in.",
    "issuer_mismatch": _START_AGAIN,
    "invalid_response": _START_AGAIN,
    "not_member": "You aren't a member of this organization. Ask an admin for access.",
    "individual_required": "Start from your own signed-in session.",
    "server_changed": "Sign-in setup changed. Start a new sign-in.",
    "exchange_failed": _START_AGAIN,
    "client_refused": (
        "{app} didn't accept the OAuth app used for this sign-in. Ask an admin to check the setup."
    ),
    "client_changed": "Sign-in setup changed. Start a new sign-in.",
    "not_admin": "Only an Owner or Admin signs in the organization's account.",
    "confirm_required": "The organization has not confirmed this connection.",
    "cleanup_pending": "Wait for the previous disconnect to finish before signing in again.",
    "microsoft_coming_soon": microsoft.MESSAGE,
}


def _is_callback_path(path):
    # Match slashless redirects and SCRIPT_NAME prefixes as well as the routes,
    # and whatever else is asked for below the callback's address. The path of an
    # end user's callback is also the end of the console's.
    return isinstance(path, str) and connect.HOSTED_CALLBACK_PATH in f"{unquote(path)}/"


def _redact_callback_request(sender, request, log_kwargs, **kwargs):
    if _is_callback_path(request.path_info):
        log_kwargs["request"] = f"{request.method} {request.path}"


class _CallbackAccessLogFilter(logging.Filter):
    def filter(self, record):
        args = record.args
        if isinstance(args, dict):  # Granian has separate path and query atoms.
            path = args.get("path")
            if isinstance(path, str) and _is_callback_path(path.partition("?")[0]):
                record.args = {
                    **args,
                    "path": path.partition("?")[0],
                    "query_string": "",
                }
        elif isinstance(args, tuple) and args and isinstance(args[0], str):
            # Django runserver's first argument is a full HTTP request line.
            method, _, rest = args[0].partition(" ")
            target, sep, protocol = rest.partition(" ")
            path, _, _ = target.partition("?")
            if _is_callback_path(path):
                record.args = (f"{method} {path}{sep}{protocol}", *args[1:])
        return True


# Both deployed entry points warm the URLconf before taking requests. Source
# redaction covers request_started (before the view) and server access logs,
# without changing the request delivered to either callback branch.
for _signal in (
    request_log_signals.bind_extra_request_metadata,
    request_log_signals.bind_extra_request_finished_metadata,
    request_log_signals.bind_extra_request_failed_metadata,
):
    _signal.connect(
        _redact_callback_request, dispatch_uid="agentcc.mcp_connect.callback_request"
    )
for _logger_name in ("granian.access", "django.server"):
    logging.getLogger(_logger_name).addFilter(_CallbackAccessLogFilter())


class _ConnectView(RefusesSupportWritesMixin, APIView):
    authentication_classes = [PersonalConnectionAuthentication]
    _gm = GeneralMethods()

    def _refused(self, refused: connect.ConnectRefused):
        return self._gm.custom_error_response(
            refused.status, str(refused), code=refused.code
        )


class MCPOwnConnectionListView(_ConnectView):
    """The member's own accounts on the org's per-person MCP servers."""

    permission_classes = [IsAuthenticated, IsIndividualPrincipal]

    @validated_request(
        query_serializer=MCPOwnConnectionListQuerySerializer,
        responses={200: MCPOwnConnectionListResponseSerializer, **_ERRORS},
        request_methods=["GET"],
        reject_unknown_fields=True,
    )
    def get(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        try:
            rows = mcp_connections.own_connections(
                org, request.user, request.validated_query_data.get("server_id")
            )
        except connect.ConnectRefused as refused:
            return self._refused(refused)
        response = self._gm.success_response({"connections": rows})
        response["Cache-Control"] = "no-store"
        return response


class MCPConnectStartView(_ConnectView):
    """GET sends a connect link to the console; POST starts the connect."""

    permission_classes = [IsAuthenticated, IsIndividualPrincipal]

    def get_authenticators(self):
        # This public redirect starts nothing. Never run provisioning-capable
        # authentication merely because a connect link was opened.
        if self.request.method == "GET":
            return []
        return super().get_authenticators()

    def get_permissions(self):
        if self.request.method == "GET":
            return []
        return super().get_permissions()

    def get(self, request, server_id):
        if not SERVER_ID.fullmatch(server_id):
            return self._gm.not_found("No such MCP server.")
        binding = request.GET.get("binding", "")
        if len(binding) > connect._MAX_BINDING_CHARS:
            binding = ""
        response = HttpResponseRedirect(connect.console_connect_url(server_id, binding))
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

    @validated_request(
        request_serializer=MCPConnectStartRequestSerializer,
        responses={200: MCPConnectStartResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, server_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        binding = request.validated_data.get("binding")
        mode = request.validated_data.get("mode") or "user"
        try:
            started = connect.start(
                org,
                request.user,
                server_id,
                binding,
                mode,
                individual_authenticated=True,
            )
        except connect.ConnectRefused as refused:
            return self._refused(refused)
        response = self._gm.success_response(
            {"authorize_url": started.authorize_url, "expires_in": started.max_age}
        )
        response["Cache-Control"] = "no-store"
        response.set_cookie(
            started.cookie_name,
            started.cookie_value,
            max_age=started.max_age,
            path="/",
            secure=True,
            httponly=True,
            samesite="Lax",
        )
        return response


class MCPAccountToolsView(_ConnectView):
    """The tools on the member's own account at a per-person MCP server."""

    permission_classes = [IsAuthenticated, IsIndividualPrincipal]

    @validated_request(
        responses={200: MCPAccountToolsResponseSerializer, **_ERRORS},
        request_methods=["GET"],
        reject_unknown_fields=True,
    )
    def get(self, request, server_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        if not SERVER_ID.fullmatch(server_id):
            return self._gm.not_found("No such MCP server.")
        if mcp_features.hidden_server(org.pk, server_id):
            return mcp_features.not_found()
        try:
            tools = mcp_account_tools.own_tools(org, request.user, server_id)
        except mcp_account_tools.AccountToolsRefused as refused:
            return self._gm.custom_error_response(
                refused.status, str(refused), code=refused.code
            )
        response = self._gm.success_response(
            {"server_id": server_id, "tools": [tool.body() for tool in tools]}
        )
        response["Cache-Control"] = "no-store"
        return response


class MCPDisconnectView(_ConnectView):
    permission_classes = [IsAuthenticated, IsIndividualPrincipal]

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        query_serializer=MCPDisconnectQuerySerializer,
        responses={200: MCPDisconnectResponseSerializer, **_ERRORS},
        request_methods=["DELETE"],
        reject_unknown_fields=True,
    )
    def delete(self, request, server_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")
        if not SERVER_ID.fullmatch(server_id):
            return self._gm.not_found("No such MCP server.")
        if mcp_features.hidden_server(org.pk, server_id):
            return mcp_features.not_found()
        mode = request.validated_query_data["mode"]
        if mode == "shared" and not is_gateway_admin(request):
            return self._gm.custom_error_response(
                403,
                "Only an Owner or Admin signs the organization's account out.",
                code="not_admin",
            )
        if not connect.is_member(request.user, org):
            return self._refused(
                connect.ConnectRefused(
                    "not_member", "not a member of this organization", 403
                )
            )
        found, synced, cleanup_pending = connect.disconnect(
            org, request.user, server_id, mode
        )
        if not found:
            if mode == "shared":
                return self._gm.not_found(
                    "The organization's account is not signed in on this MCP server."
                )
            return self._gm.not_found("You have no connection to this MCP server.")
        return self._gm.success_response(
            {
                "server_id": server_id,
                "disconnected": True,
                "gateway_synced": synced,
                "cleanup_pending": cleanup_pending,
                "upstream_revocation": upstream_outcome(
                    org, request.user, server_id, mode
                ),
            }
        )


_END_USER_REASONS = {
    "invalid_state": "This sign-in link was already used or is not valid.",
    "expired": "This sign-in link has expired.",
    "browser_mismatch": "This sign-in was started in another browser.",
    "denied": "You declined access, so nothing was connected.",
    "issuer_mismatch": "The sign-in came back from a different server.",
    "invalid_response": "The server's answer was incomplete.",
    "server_changed": "The server changed while you were signing in.",
    "exchange_failed": "The server did not issue a token.",
    "client_changed": "The sign-in settings changed while you were signing in.",
    "confirm_required": "The app has not confirmed this connection yet.",
    "microsoft_coming_soon": microsoft.MESSAGE,
}


_RETRY_PATH = re.compile(r"/agentcc/hosted-connect/[\w-]+/[\w-]+/continue/")


def _end_user_callback_page(result, status):
    """The page after an organization's end user signs in at the vendor. It
    names the organization they came from and the vendor, never the console:
    they have no Future AGI account. A return button appears for the URL the
    organization's backend chose when it minted the link."""
    from agentcc.views.hosted_connect import (  # noqa: PLC0415
        _end_page,
        _ident,
        _nobr,
        _nw,
    )

    org = _nobr(html.escape(result.end_user_org))
    server = html.escape(result.end_user_server)
    vendor = _nw(server) if server else "your account"
    if result.ok:
        ident = _ident(org, server, result.end_user_icon)
        heading = f"{org} is connected to {vendor}" if server else f"{org} is connected"
        account = getattr(result, "end_user_account", "") or ""
        text = (
            f"<p>Connected as <strong>{html.escape(account)}</strong>.</p>"
            if account
            else ""
        )
        owned = f"your {vendor} account" if server else "your account"
        text += (
            f"<p>{org} can now use {owned}. To disconnect later, go to "
            f"{org or 'the app'}.</p>"
        )
        return _end_page(
            heading,
            text,
            app=org,
            return_to=result.return_to,
            closing=False,
            status=status,
            ident=ident,
            state="ok",
            after='<p class="muted">You can close this tab.</p>',
        )
    ident = _ident(org, server, result.end_user_icon, off=True)
    reason = _END_USER_REASONS.get(result.reason, "The sign-in did not complete.")
    declined = result.reason == "denied"
    retry = (getattr(result, "end_user_retry", "") or "") if declined else ""
    if not _RETRY_PATH.fullmatch(retry):
        retry = ""
    if declined:
        account = f"your {vendor} account" if server else "your account"
        text = f"<p>You chose not to let {org} access {account}.</p>"
        if not retry:
            text += (
                f'<p class="muted">To connect later, go back to {org} and choose '
                "Connect.</p>"
            )
    else:
        text = (
            f"<p>{html.escape(reason)}</p>"
            f'<p class="muted">Go back to {org} and start again.</p>'
        )
    return _end_page(
        "Not connected",
        text,
        app=org,
        return_to=result.return_to,
        action=html.escape(retry, quote=True),
        action_label="Try again",
        action_secondary=True,
        status=status,
        ident=ident,
        state="neutral" if declined else "error",
    )


def _console_origin():
    try:
        console = urlsplit(getattr(settings, "FRONTEND_BASE_URL", "") or "")
        if (
            console.scheme in {"http", "https"}
            and console.hostname
            and console.username is None
        ):
            return (console.scheme, console.netloc)
    except ValueError:
        pass
    return ("", "")


def _console_callback_copy(result, *, app_id="", app_name=""):
    resolved_name = app_name or result.app_name
    app = resolved_name or "this app"
    if result.stored and result.reason in {"gateway_unreachable", "cleanup_pending"}:
        subject = "The organization's" if result.account_mode == "shared" else "Your"
        account = f"{app} account" if resolved_name else "account for this app"
        return (
            "Connection not confirmed",
            f"{subject} {account} has a saved sign-in, but the gateway can't use it. "
            "Ask an admin to check the gateway connection.",
            "failure",
            "gateway_unreachable",
        )
    if result.stored and result.ok:
        if app_id and resolved_name:
            return (
                f"{resolved_name} account connected",
                f"Opening your {resolved_name} MCP page.",
                "saved",
                "saved",
            )
        return (
            "Account saved",
            "We haven't checked whether agents can use this account.",
            "saved",
            "saved",
        )
    detail = _REASONS.get(result.reason)
    if detail is None:
        return (
            "Sign-in not checked",
            "We couldn't check whether your sign-in was saved.",
            "pending",
            "failed",
        )
    return (
        "Sign-in did not finish",
        detail.replace("{app}", app),
        "failure",
        result.reason if result.reason != "microsoft_coming_soon" else "failed",
    )


def _console_callback_return(app_id, outcome, *, return_to=""):
    # The API and Console may have different deployment origins. The path is
    # fixed (or an HMAC-signed cookie value restricted under /dashboard/gateway/)
    # and the only variation is an authorized app and an allowlisted outcome.
    # No header or query string can supply origin, path or app.
    origin = _console_origin()
    if (
        isinstance(return_to, str)
        and return_to.startswith("/dashboard/gateway/")
        and "//" not in return_to
    ):
        base_path, _, existing_q = return_to.partition("?")
        if app_id:
            extra = urlencode({"app": app_id, "signin": outcome})
            query = f"{existing_q}&{extra}" if existing_q else extra
        else:
            query = existing_q
        return urlunsplit((*origin, base_path, query, ""))
    query = urlencode({"app": app_id, "signin": outcome}) if app_id else ""
    return urlunsplit((*origin, _RETURN_PATH, query, ""))


def _console_managed_return(app_id):
    if not app_id or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", str(app_id)):
        return ""
    origin = _console_origin()
    return urlunsplit((*origin, f"/dashboard/gateway/connectors/{app_id}", "", ""))


@require_GET
def connect_callback(request, part=""):
    """The vendor's redirect back. Answers a page, never a redirect, so the
    code in this URL goes nowhere else. ``part`` tells which vendor's address
    was called (``connect.issuer_part``)."""
    from agentcc.services.connector_quick_connect import (  # noqa: PLC0415
        QUICK_CONNECT_CTX_COOKIE,
        read_quick_connect_context_cookie,
    )

    if connect.callback_hidden(request.GET.get("state")):
        return mcp_features.not_found()
    qc_ctx = read_quick_connect_context_cookie(
        request.COOKIES, request.GET.get("state")
    )
    try:
        result = connect.complete(request.GET, request.COOKIES, part)
        status = 200 if result.ok else 400
        if not result.ok and result.reason == "gateway_unreachable":
            status = 502
        elif not result.ok and result.reason == "storage_unknown":
            status = 500
    except connect.ConnectRefused as refused:
        result = connect.CompleteResult(False, refused.code)
        status = refused.status
    if result.end_user_org:
        response = _end_user_callback_page(result, status)
        if result.cookie_name:
            response.delete_cookie(result.cookie_name, path="/", samesite="Lax")
        return response
    effective_app_id = result.app_id or (qc_ctx["app_id"] if qc_ctx else "")
    effective_app_name = result.app_name or (qc_ctx["app_name"] if qc_ctx else "")
    effective_return_to = (qc_ctx.get("return_to") or "") if qc_ctx else ""
    heading, detail, icon, outcome = _console_callback_copy(
        result,
        app_id=effective_app_id,
        app_name=effective_app_name,
    )
    managed_url = (
        _console_managed_return(effective_app_id)
        if icon == "saved" and effective_app_id
        else ""
    )
    body = render_to_string(
        "agentcc/mcp_connect_callback.html",
        {
            "heading": heading,
            "detail": detail,
            "icon": icon,
            "brand_app": effective_app_name if effective_app_id else "",
            "app": (effective_app_name or "this app")
            if icon == "saved" or result.server_host
            else "",
            "server_host": result.server_host,
            "return_url": _console_callback_return(
                effective_app_id, outcome, return_to=effective_return_to
            ),
            "managed_url": managed_url,
        },
    )
    response = HttpResponse(
        body,
        status=status,
        content_type="text/html; charset=utf-8",
    )
    for name, value in _PAGE_HEADERS.items():
        response[name] = value
    if result.cookie_name:
        response.delete_cookie(result.cookie_name, path="/", samesite="Lax")
    if QUICK_CONNECT_CTX_COOKIE in request.COOKIES:
        response.delete_cookie(QUICK_CONNECT_CTX_COOKIE, path="/", samesite="Lax")
    return response


@require_GET
def client_metadata_document(request, part=""):
    """Our client metadata document: the client id is this URL. ``part``: the
    document for one authorization server (``connect.issuer_part``)."""
    response = JsonResponse(connect.client_metadata(part))
    response["Cache-Control"] = "public, max-age=300"
    return response
