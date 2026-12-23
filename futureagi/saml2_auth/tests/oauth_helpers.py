"""Start a social sign-in the way the sign-in page does."""

from urllib.parse import parse_qs, urlparse

from saml2_auth.oauth_state import TOKEN_TRANSPORT_CODE, browser_cookie_name

LOGIN_PATH = "/saml2_auth/login/"
# What the current sign-in page sends when it starts a sign-in, in the form the
# test client takes. A page loaded before one-time codes sends nothing.
CODE_PAGE = {"HTTP_X_FI_TOKEN_TRANSPORT": TOKEN_TRANSPORT_CODE}


def start_oauth_login(client, provider, *, code_page=True, **params):
    """Ask for the provider's authorize URL in ``client`` and return its query.

    The response's cookie lands in the client's jar, as it would in the
    browser that started the sign-in. The returned dict holds one value per
    query parameter, so ``["state"]`` is what the provider sends back.
    ``code_page=False`` starts it as a page loaded before one-time codes does.
    """
    response = client.get(
        LOGIN_PATH,
        {"provider": provider, **params},
        **(CODE_PAGE if code_page else {}),
    )
    assert response.status_code == 200, response.content
    assert browser_cookie_name() in response.cookies
    query = parse_qs(urlparse(response.json()["result"]["url"]).query)
    return {key: values[0] for key, values in query.items()}
