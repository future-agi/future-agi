"""Session and CSRF cookies follow the scheme of the API's own address.

The admin site signs in with Django's session and CSRF cookies. They are
marked Secure when BASE_URL is https, and left usable on an install served
over plain http.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings

from tfc.settings.settings import _is_https_url

_PROJECT_DIR = Path(__file__).resolve().parents[2]
_READ_COOKIE_SETTINGS = (
    "from django.conf import settings; "
    "print(settings.SESSION_COOKIE_SECURE, settings.CSRF_COOKIE_SECURE)"
)


def _cookie_settings_for(base_url):
    """Load the settings in a fresh interpreter with the given BASE_URL."""
    env = {
        **os.environ,
        "BASE_URL": base_url,
        "DJANGO_SETTINGS_MODULE": "tfc.settings.test",
    }
    result = subprocess.run(
        [sys.executable, "-c", _READ_COOKIE_SETTINGS],
        cwd=_PROJECT_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return result.stdout.split()[-2:]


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
        "base_url, expected",
        [
            ("https://api.example.test", ["True", "True"]),
            ("http://api.example.test", ["False", "False"]),
        ],
    )
    def test_settings_follow_the_scheme_they_are_loaded_with(self, base_url, expected):
        assert _cookie_settings_for(base_url) == expected
