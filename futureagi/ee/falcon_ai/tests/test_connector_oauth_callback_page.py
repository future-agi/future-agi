"""The connector OAuth callback page shows the authorization server's message.

The message arrives in the redirect's query string, so the page escapes it for
the markup and JSON-encodes it for the inline script, and posts the result only
to the configured frontend origin. All values here are synthetic.
"""

import json
import re
import uuid

import pytest
from rest_framework.test import APIClient

PAYLOAD = "</p></script><script>window.synthetic_marker=1</script><img src=x>"


def _callback(**params):
    url = f"/falcon-ai/mcp-connectors/{uuid.uuid4()}/oauth/callback/"
    return APIClient().get(url, params)


def _script(body: str) -> str:
    match = re.search(r"<script>(.*?)</script>", body, re.S)
    assert match, body
    return match.group(1)


@pytest.mark.django_db
class TestCallbackPage:
    def test_error_description_is_escaped_in_markup_and_script(self, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.com/some/path"
        response = _callback(error="access_denied", error_description=PAYLOAD)

        assert response.status_code == 400
        body = response.content.decode()
        # The page holds exactly the one script element it writes itself.
        assert body.count("<script") == 1
        assert body.count("</script>") == 1
        assert "<img" not in body
        assert "synthetic_marker=1</script>" not in body
        assert "&lt;/script&gt;&lt;script&gt;" in body

        script = _script(body)
        assert "<" not in script.split("var msg = ", 1)[1].split(";", 1)[0]
        payload = json.loads(script.split("var msg = ", 1)[1].split(";\n", 1)[0])
        assert payload == {
            "type": "falcon_oauth_callback",
            "status": "error",
            "message": PAYLOAD,
        }

    def test_message_is_posted_only_to_the_frontend_origin(self, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.com/some/path"
        body = _callback(error="access_denied").content.decode()

        script = _script(body)
        assert 'var targetOrigin = "https://app.example.com";' in script
        assert "'*'" not in script and '"*"' not in script

    def test_nothing_is_posted_without_a_configured_frontend(self, settings):
        settings.FRONTEND_BASE_URL = ""
        body = _callback(error="access_denied").content.decode()

        script = _script(body)
        assert "var targetOrigin = null;" in script
        assert "if (window.opener && targetOrigin)" in script

    def test_long_messages_are_shortened(self, settings):
        settings.FRONTEND_BASE_URL = "https://app.example.com"
        body = _callback(
            error="access_denied", error_description="x" * 5000
        ).content.decode()

        assert "x" * 300 in body
        assert "x" * 301 not in body
