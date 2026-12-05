"""Start a social sign-in the way the sign-in page does."""

from urllib.parse import parse_qs, urlparse

from saml2_auth.oauth_state import OAUTH_BROWSER_COOKIE

LOGIN_PATH = "/saml2_auth/login/"


def start_oauth_login(client, provider, **params):
    """Ask for the provider's authorize URL in ``client`` and return its query.

    The response's cookie lands in the client's jar, as it would in the
    browser that started the sign-in. The returned dict holds one value per
    query parameter, so ``["state"]`` is what the provider sends back.
    """
    response = client.get(LOGIN_PATH, {"provider": provider, **params})
    assert response.status_code == 200, response.content
    assert OAUTH_BROWSER_COOKIE in response.cookies
    query = parse_qs(urlparse(response.json()["result"]["url"]).query)
    return {key: values[0] for key, values in query.items()}
