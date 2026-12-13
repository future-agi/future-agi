"""Start a social sign-in the way the sign-in page does, and finish it the way
the app does: by redeeming the one-time code its redirect carries."""

from urllib.parse import parse_qs, urlparse

from django.test import override_settings
from django.urls import reverse

from accounts.authentication import decode_token
from accounts.services.handoff_exchange import (
    BINDER_COOKIE_PREFIX,
    KIND_SSO,
    binder_cookie_name,
)
from saml2_auth.oauth_state import browser_cookie_name

LOGIN_PATH = "/saml2_auth/login/"
# The app origin the tests redeem from; APP_BASE_URL is set to it meanwhile.
APP_ORIGIN = "https://app.handoff.test"
# A sign-in redirect never carries any of these in its query.
TOKEN_QUERY_KEYS = frozenset({"sso_token", "access_token", "refresh_token"})


def start_oauth_login(client, provider, **params):
    """Ask for the provider's authorize URL in ``client`` and return its query.

    The response's cookie lands in the client's jar, as it would in the
    browser that started the sign-in. The returned dict holds one value per
    query parameter, so ``["state"]`` is what the provider sends back.
    """
    response = client.get(LOGIN_PATH, {"provider": provider, **params})
    assert response.status_code == 200, response.content
    assert browser_cookie_name() in response.cookies
    query = parse_qs(urlparse(response.json()["result"]["url"]).query)
    return {key: values[0] for key, values in query.items()}


def redirect_parts(response):
    """The redirect's query and fragment, each as one list of values per key."""
    location = urlparse(response["Location"])
    return parse_qs(location.query), parse_qs(location.fragment)


def assert_no_handoff(response):
    """A sign-in that did not complete carries no code and sets no binder."""
    query, fragment = redirect_parts(response)
    assert not TOKEN_QUERY_KEYS & set(query)
    assert "handoff" not in query
    assert "handoff" not in fragment
    assert not [name for name in response.cookies if BINDER_COOKIE_PREFIX in name]


def assert_handoff_redirect(response, kind=KIND_SSO):
    """A completed sign-in redirects with only a one-time code, in the fragment.

    The query holds no token, the fragment holds a 43-character ``handoff``
    code and its ``kind``, and the response sets that code's binder cookie.
    Returns the fragment, one list of values per key.
    """
    assert response.status_code == 302
    query, fragment = redirect_parts(response)
    assert not TOKEN_QUERY_KEYS & set(query)
    assert "handoff" not in query
    assert "denied" not in query
    assert fragment["kind"] == [kind]
    (code,) = fragment["handoff"]
    assert len(code) == 43
    assert binder_cookie_name(code) in response.cookies
    return fragment


def redeem_login_handoff(response, kind=KIND_SSO, client=None):
    """Redeem a completed sign-in's code in the browser it was issued to.

    ``client`` defaults to the test client that received ``response``, whose
    jar holds the binder cookie. The redeem is a JSON POST from the app's
    origin, as the app sends it. Returns the fragment, the redeemed session
    and the user its access token signs in.
    """
    fragment = assert_handoff_redirect(response, kind)
    browser = client if client is not None else response.client
    with override_settings(APP_BASE_URL=APP_ORIGIN):
        redeemed = browser.post(
            reverse("handoff-redeem"),
            {"code": fragment["handoff"][0], "kind": kind},
            format="json",
            HTTP_ORIGIN=APP_ORIGIN,
        )
    assert redeemed.status_code == 200, redeemed.content
    session = redeemed.json()
    assert set(session) == {"access", "refresh"}
    user, _, _ = decode_token(session["access"], touch=False)
    return fragment, session, user
