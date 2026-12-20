"""A credential that contains a NUL byte is refused as invalid, before any lookup.

PostgreSQL rejects NUL in a text value with a DataError. Reaching the database
with such a value turned a malformed credential into a 500; it must be a plain
authentication failure instead.
"""

import base64
from unittest.mock import patch

import pytest
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication


@pytest.mark.parametrize(
    "headers",
    [
        {"HTTP_AUTHORIZATION": "Bearer abc\x00def"},
        {"HTTP_X_API_KEY": "key\x00", "HTTP_X_SECRET_KEY": "secret"},
        {"HTTP_X_API_KEY": "key", "HTTP_X_SECRET_KEY": "sec\x00ret"},
    ],
    ids=["bearer-token", "api-key", "secret-key"],
)
def test_a_credential_with_a_nul_byte_is_refused_before_any_lookup(headers):
    request = APIRequestFactory().get("/", **headers)
    with (
        patch("accounts.authentication.decode_token") as decode,
        patch("accounts.authentication.OrgApiKey.objects") as keys,
    ):
        with pytest.raises(AuthenticationFailed):
            APIKeyAuthentication().authenticate(request)
    decode.assert_not_called()
    keys.select_related.assert_not_called()


@pytest.mark.parametrize(
    "credentials", ["public\x00:secret", "public:sec\x00ret"], ids=["public", "secret"]
)
def test_a_basic_auth_credential_with_a_nul_byte_is_refused_before_any_lookup(
    credentials,
):
    encoded = base64.b64encode(credentials.encode()).decode()
    request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Basic {encoded}")
    with patch("accounts.authentication.OrgApiKey.objects") as keys:
        with pytest.raises(AuthenticationFailed):
            LangfuseBasicAuthentication().authenticate(request)
    keys.select_related.assert_not_called()
