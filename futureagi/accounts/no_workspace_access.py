"""The routes a member with no workspace seat may still reach.

Authentication marks a request by a member below organization Admin who has
no seat in a workspace of the organization (``no_workspace_access``, see
tfc.utils.base_viewset). A marked request reads (GET, HEAD, OPTIONS) only the
routes named in ``NO_WORKSPACE_ALLOWED_URL_NAMES`` and writes (any other
method) only the routes named in ``NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES``,
matched by exact resolved URL name; every other marked request answers 403
with the code ``no_workspace_access`` before its view runs. For a marked
request this is the whole write check. A socket of such a member is checked
against the first list by the name ``SOCKET_ROUTE_NAMES`` gives its path.
Requests and sockets without the mark are never checked here.
"""

import re

from django.urls import Resolver404, resolve
from rest_framework.exceptions import PermissionDenied

#: The stable error code of the refusal: the 403 body's ``code`` and the close
#: reason of a refused socket.
NO_WORKSPACE_ACCESS_CODE = "no_workspace_access"

NO_WORKSPACE_ACCESS_MESSAGE = "Ask an admin to add you to a workspace."

#: Every route a marked request may read, by resolved URL name (namespace
#: included). Only exact names match: no prefix and no pattern.
NO_WORKSPACE_ALLOWED_URL_NAMES = frozenset(
    {
        # The workspace switcher's list: 200 with an empty list.
        "workspace_list",
        # The start-up user and first-checks fetches.
        "user-info",
        "first-checks",
        # The organization list, current organization, and switch.
        "organization_selection",
        "current_organization",
        "switch_organization",
        # Accepting an invite (the link check and the join).
        "accept_invitation_email",
        "rbac_invite_accept",
        # The first-sign-in profile step an accepted invite leads to. It reads
        # and writes the caller's own role and goals, and creates no
        # organization, workspace or membership.
        "user-onboarding",
        # The caller's own profile, read and update.
        "get-user-profile-details",
        "update-user-full-name",
        # The caller's own second factor: its status, the authenticator app
        # setup, confirm and turn-off, the sign-in code check, the count of
        # unused recovery codes, and new recovery codes. Each acts on the
        # caller's own account only.
        "2fa_status",
        "2fa_totp_setup",
        "2fa_totp_confirm",
        "2fa_totp_disable",
        "2fa_verify_totp",
        "2fa_recovery_codes",
        "2fa_recovery_regenerate",
        # Step-up re-authentication of the caller's own session: its status,
        # the password and passkey checks, and the SSO start. Each stamps only
        # the session the request carries.
        "step_up_status",
        "step_up_password",
        "step_up_passkey_options",
        "step_up_passkey",
        "step_up_passkey_verify",
        "step_up_sso_start",
        # Signing out.
        "user-logout",
        # Health checks.
        "health-check",
        "health-auth",
        # The deployment features the dashboard shell reads on every page. A
        # marked caller gets the feature flags only (tfc.capabilities.views).
        "capabilities",
    }
)

#: The routes of ``NO_WORKSPACE_ALLOWED_URL_NAMES`` a marked request may also
#: write to: the caller's own account records and the ways into an
#: organization. Only exact names match: no prefix and no pattern. A marked
#: write to any other route answers the ``no_workspace_access`` 403.
NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES = frozenset(
    {
        # The organization switch, and selecting an organization, which
        # stores only the caller's own selected organization.
        "switch_organization",
        "organization_selection",
        # Accepting an invite.
        "accept_invitation_email",
        "rbac_invite_accept",
        # The caller's own first-sign-in profile step and name.
        "user-onboarding",
        "update-user-full-name",
        # The caller's own second factor: the authenticator app setup,
        # confirm and turn-off, the sign-in code check, and new recovery codes.
        "2fa_totp_setup",
        "2fa_totp_confirm",
        "2fa_totp_disable",
        "2fa_verify_totp",
        "2fa_recovery_regenerate",
        # Step-up re-authentication of the caller's own session.
        "step_up_password",
        "step_up_passkey_options",
        "step_up_passkey",
        "step_up_passkey_verify",
        "step_up_sso_start",
        # Signing out.
        "user-logout",
    }
)

#: The methods that only read. A request with any other method writes.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Socket routes (sockets/routing.py) carry no Django URL name, so each socket
#: path is named here and checked against the same allowlist. None of these
#: names is on it.
SOCKET_ROUTE_NAMES = {
    "/ws/connect/": "socket-connect",
    "/ws/prompt-stream/": "socket-prompt-stream",
    "/ws/simulation-updates/": "socket-simulation-updates",
    "/ws/simulate/runs/<test_execution_id>/": "socket-simulate-run-live",
    "/ws/falcon-ai/": "socket-falcon-ai",
}

_SOCKET_PARAM_RE = re.compile(r"<[^>]+>")


def _compile_socket_route_pattern(route_path):
    parts = []
    pos = 0
    for match in _SOCKET_PARAM_RE.finditer(route_path):
        parts.append(re.escape(route_path[pos : match.start()]))
        parts.append(r"[^/]+")
        pos = match.end()
    parts.append(re.escape(route_path[pos:]))
    return re.compile("".join(parts))


_SOCKET_ROUTE_PATTERNS = tuple(
    (_compile_socket_route_pattern(route_path), name)
    for route_path, name in SOCKET_ROUTE_NAMES.items()
    if "<" in route_path
)


def request_url_name(request):
    """The resolved URL name of ``request``, namespace included, or None.

    Uses the resolver match Django attached to the request, and otherwise
    resolves its path. A path that resolves to nothing, or to a pattern with
    no name, has no name.
    """
    match = getattr(request, "resolver_match", None)
    if match is None:
        path = getattr(request, "path_info", None) or getattr(request, "path", "")
        try:
            match = resolve(str(path))
        except Resolver404:
            return None
    if not getattr(match, "url_name", None):
        return None
    return match.view_name


def refuse_without_workspace(request):
    """Raise the ``no_workspace_access`` 403 unless the route of ``request`` is
    on ``NO_WORKSPACE_ALLOWED_URL_NAMES`` and, for a write, also on
    ``NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES``. Called for marked requests only,
    for which it is the whole write check."""
    name = request_url_name(request)
    writes = (getattr(request, "method", "") or "").upper() not in _READ_METHODS
    if name not in NO_WORKSPACE_ALLOWED_URL_NAMES or (
        writes and name not in NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES
    ):
        raise PermissionDenied(
            NO_WORKSPACE_ACCESS_MESSAGE, code=NO_WORKSPACE_ACCESS_CODE
        )


def socket_route_name(scope):
    """The name ``SOCKET_ROUTE_NAMES`` gives the path of socket ``scope``, or
    None for any other path."""
    remainder = (scope.get("path") or "").removeprefix(scope.get("root_path") or "")
    normalized = "/" + remainder.lstrip("/")
    exact = SOCKET_ROUTE_NAMES.get(normalized)
    if exact is not None:
        return exact
    for pattern, name in _SOCKET_ROUTE_PATTERNS:
        if pattern.fullmatch(normalized):
            return name
    return None


def socket_allowed_without_workspace(scope):
    """Whether a marked socket ``scope`` is on an allowlisted route."""
    return socket_route_name(scope) in NO_WORKSPACE_ALLOWED_URL_NAMES
