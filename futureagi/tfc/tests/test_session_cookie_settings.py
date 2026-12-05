"""Session and CSRF cookies follow the scheme of the API's own address.

The admin site signs in with Django's session and CSRF cookies. They are
marked Secure when BASE_URL is https, and left usable on an install served
over plain http.
"""

import pytest
from django.conf import settings

from tfc.settings.settings import _is_https_url


@pytest.mark.unit
class TestIsHttpsUrl:
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("https://api.futureagi.com", True),
            ("HTTPS://api.example.com/api", True),
            ("http://localhost:8000", False),
            ("http://api.example.com", False),
            ("api.example.com", False),
            ("", False),
            (None, False),
        ],
    )
    def test_only_an_https_address_counts(self, url, expected):
        assert _is_https_url(url) is expected


@pytest.mark.unit
class TestCookieSettings:
    def test_session_and_csrf_cookies_follow_the_api_scheme(self):
        expected = _is_https_url(settings.BASE_URL)
        assert settings.SESSION_COOKIE_SECURE is expected
        assert settings.CSRF_COOKIE_SECURE is expected

    def test_session_cookie_is_not_readable_by_scripts(self):
        assert settings.SESSION_COOKIE_HTTPONLY is True

    @pytest.mark.parametrize(
        "base_url, secure",
        [("https://api.example.test", True), ("http://api.example.test", False)],
    )
    def test_both_schemes(self, base_url, secure):
        assert _is_https_url(base_url) is secure
