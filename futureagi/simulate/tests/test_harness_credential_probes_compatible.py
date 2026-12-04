"""The OpenAI preflight probe against an OpenAI-compatible base that has no OpenAI-style model list.

Another vendor's OpenAI-compatible API (for example Anthropic's at https://api.anthropic.com/v1/) answers
``GET /models`` with a request error (400) while serving ``POST /chat/completions``, the call the agent makes.
Preflight must not block a valid key there, and must still fail a key the base rejects.
"""

from unittest.mock import Mock, patch

import pytest

from simulate.services.harness_credential_probes import probe

BASE = {"OPENAI_BASE_URL": "https://compat.example.com/v1/", "OPENAI_API_KEY": "k"}


@pytest.fixture
def compat_dns():
    with patch(
        "simulate.services.harness_credential_probes.ensure_public_http_url",
        return_value=None,
    ):
        yield


def _answers(*statuses):
    return patch(
        "simulate.services.harness_credential_probes._request",
        side_effect=[Mock(status_code=s) for s in statuses],
    )


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize("chat_status", [200, 400, 422])
def test_a_compatible_base_without_a_model_list_accepts_a_working_key(chat_status):
    with _answers(400, chat_status) as request:
        result = probe("openai", BASE)

    assert result.ok is True
    assert "accepted OPENAI_API_KEY" in result.message
    first, second = request.call_args_list
    assert first.args[:2] == ("GET", "https://compat.example.com/v1/models")
    assert second.args[:2] == ("POST", "https://compat.example.com/v1/chat/completions")
    assert second.kwargs["headers"]["Authorization"] == "Bearer k"


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize("chat_status", [401, 403])
def test_a_compatible_base_still_fails_a_rejected_key(chat_status):
    with _answers(400, chat_status):
        result = probe("openai", BASE)

    assert result.ok is False
    assert f"rejected OPENAI_API_KEY (HTTP {chat_status})" in result.message


@pytest.mark.usefixtures("compat_dns")
def test_a_base_that_serves_neither_call_is_still_the_base_fault():
    with _answers(404, 404):
        result = probe("openai", BASE)

    assert result.ok is False
    assert result.aliases == ("OPENAI_BASE_URL",)


def test_the_openai_api_itself_is_never_asked_twice():
    # Without a configured base a request error from api.openai.com stays a failure: no fallback call.
    with _answers(400) as request:
        result = probe("openai", {"OPENAI_API_KEY": "k"})

    assert result.ok is False
    assert request.call_count == 1


# Below the probe's own request helper: the fallback must actually reach the checked connection. Patching
# `_request` above hid that the helper refused every POST to a configured base, so the fallback never ran
# live (Northwind on Anthropic's OpenAI-compatible API kept failing preflight with the model list's 400).


def _fetches(*statuses):
    return patch(
        "simulate.services.harness_credential_probes.safe_fetch",
        side_effect=[Mock(status_code=s) for s in statuses],
    )


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize("chat_status", [200, 400])
def test_the_fallback_post_goes_through_the_checked_connection_with_its_body(chat_status):
    with _fetches(400, chat_status) as fetch:
        result = probe("openai", BASE)

    assert result.ok is True
    first, second = fetch.call_args_list
    assert (first.kwargs["method"], first.kwargs.get("body")) == ("GET", None)
    assert second.args[0] == "https://compat.example.com/v1/chat/completions"
    assert second.kwargs["method"] == "POST"
    assert second.kwargs["body"] == b"{}"
    assert second.kwargs["headers"]["Content-Type"] == "application/json"
    assert second.kwargs["follow_redirects"] is False


@pytest.mark.usefixtures("compat_dns")
def test_a_rejected_key_on_the_checked_fallback_still_fails():
    with _fetches(400, 401):
        result = probe("openai", BASE)

    assert result.ok is False
