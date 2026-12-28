"""Whose session may use the organization's models from the Console.

The person's own, by the rules of the Console's own sign-in
(``accounts.views.omega_session``), read from the session itself:

- the request carries the person's access token, never an API key or a call that a
  connected app makes for them (``is_browser_session``);
- the person signed in themselves and not too long ago: not support, not an
  organization's single sign-on (``is_fresh``).

What the person may do in the workspace is asked where it is needed, with the app's
own check (``User.can_write_to_workspace``).
"""

from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import decrypt_message, is_browser_session
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.omega_session_authentication import is_fresh
from tfc.routers import primary_required


@primary_required
def signed_in_for_console(request) -> bool:
    """Whether the Console accepts this request's session as the person's own sign-in."""
    if not is_browser_session(request):
        return False
    try:
        token_id = decrypt_message(request.auth).get("id")
    except AuthenticationFailed:
        return False
    return is_fresh(
        AuthToken.no_workspace_objects.filter(
            pk=token_id,
            user_id=request.user.pk,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        ).first()
    )
