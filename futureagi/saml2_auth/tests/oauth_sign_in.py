"""Start an OAuth sign-in the way the browser does, for callback tests.

The callback issues a session only to the browser that started the sign-in:
the start view sets a nonce cookie and sends the same nonce as `state`. These
helpers run the real start view and hand back what that browser would carry
to the callback.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.test import RequestFactory

from saml2_auth import views

OAUTH_STATE_COOKIE_PATH = "/"
LOCAL_ENV_TYPES = ("local", "test", "development")


def oauth_state_cookie(provider, secure=None):
    """The binding cookie's name: __Host- prefixed whenever it is sent Secure.

    ``secure`` defaults to what the current ENV_TYPE gives.
    """
    if secure is None:
        secure = getattr(settings, "ENV_TYPE", "") not in LOCAL_ENV_TYPES
    name = f"fai_oauth_state_{provider}"
    return f"__Host-{name}" if secure else name


@dataclass(frozen=True)
class StartedSignIn:
    provider: str
    state: str
    cookie_name: str
    cookie_value: str
    start_response: object

    @property
    def cookie_header(self):
        return {"HTTP_COOKIE": f"{self.cookie_name}={self.cookie_value}"}


def start_sign_in(provider, onboarding_token=None):
    """Run the real start view for ``provider`` and return what the browser holds."""
    query = {"provider": provider}
    if onboarding_token:
        query["onboarding_token"] = onboarding_token
    response = views.Auth0LoginView.as_view()(
        RequestFactory().get("/saml2_auth/login/", query)
    )
    assert response.status_code == 200, response.data
    url = response.data["result"]["url"]
    states = parse_qs(urlsplit(url).query).get("state")
    assert states and len(states) == 1, url
    names = [
        name
        for name in (
            oauth_state_cookie(provider, secure=True),
            oauth_state_cookie(provider, secure=False),
        )
        if name in response.cookies
    ]
    assert len(names) == 1, "the start set no single browser binding cookie"
    name = names[0]
    return StartedSignIn(
        provider=provider,
        state=states[0],
        cookie_name=name,
        cookie_value=response.cookies[name].value,
        start_response=response,
    )
