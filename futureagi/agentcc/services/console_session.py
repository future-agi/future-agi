"""Whose session may use the organization's models from the Console.

The person's own, by the rules of the Console's own sign-in
(``accounts.views.omega_session``), read from the session itself:

- the request carries the person's access token, never an API key or a call that a
  connected app makes for them (``is_browser_session``);
- the Console's sign-in accepts that session now (``read_browser_session``): the person
  signed in themselves, in any way and however long ago, not support;
- a session bound to one organization acts in that organization only. The app's own
  sign-in binds a request by the session's origin, so a row with an organization but
  without a whole single sign-on binding comes here unbound, and is refused.

What the person may do in the workspace is asked where it is needed, with the app's
own check (``User.can_write_to_workspace``).
"""

from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.authentication import decrypt_message, is_browser_session
from accounts.omega_session_authentication import read_browser_session
from tfc.routers import primary_required


@primary_required
def signed_in_for_console(request) -> bool:
    """Whether the Console accepts this request's session, in the request's organization."""
    if not is_browser_session(request):
        return False
    try:
        _, credential = read_browser_session(
            decrypt_message(request.auth).get("id"), request.user.pk
        )
    except (AuthenticationFailed, PermissionDenied):
        return False
    scope = getattr(request, "auth_scope", None)
    if credential is None or scope is None:
        # Both or neither: the app and the Console must agree that it is bound.
        return credential is scope
    organization = getattr(request, "organization", None)
    return (
        organization is not None
        and credential.org_id == scope.org_id == organization.pk
    )
