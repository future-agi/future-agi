"""No model-discovery URL repeats a version segment the Base URL already has.

The Base URL is used exactly as the operator entered it — for some providers the
version segment selects which API answers, so it is their choice to make. What
is guaranteed here is narrower: whatever they type, no branch emits "/v1/v1" or
a doubled slash.

Verified against the live Perplexity API on 2026-10-06, which is why the Base
URL is left alone: GET /v1/models -> 200 but GET /models -> 404, while
POST /chat/completions -> 200 but POST /v1/chat/completions -> 404. Its
catalogue and its chat endpoint sit on different APIs, so
"https://api.perplexity.ai/v1" and "https://api.perplexity.ai" are not two
spellings of one thing.
"""

from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
import requests as http_requests

from agentcc.views.provider_credential import AgentccProviderCredentialViewSet


def _models_url(
    base_url, api_format="openai", provider_name="custom", api_path_prefix=None
):
    """The URL discovery actually requests for this provider configuration."""
    session = MagicMock()
    # Discovery reads the status first (it refuses a 3xx), so the answer has one.
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {"data": []}
    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            provider_name, base_url, "sk-test", api_format, api_path_prefix
        )
    return session.get.call_args[0][0]


@pytest.mark.parametrize(
    "provider_name,api_format,base_url",
    [
        # The anthropic branch triggers on `api_format == "anthropic"` too, so a
        # Custom / Self-hosted provider reaches it — this is not preset-only.
        ("custom", "anthropic", "https://api.anthropic.com/v1"),
        ("custom", "anthropic", "https://api.anthropic.com/v1/"),
        ("custom", "anthropic", "https://my-proxy.internal/anthropic/v1"),
        ("anthropic", "anthropic", "https://api.anthropic.com/v1"),
        ("cohere", "openai", "https://api.cohere.com/v1"),
        ("cohere", "openai", "https://api.cohere.com/v1/"),
    ],
)
def test_discovery_url_never_doubles_the_version_segment(
    provider_name, api_format, base_url
):
    url = _models_url(base_url, api_format=api_format, provider_name=provider_name)
    assert "/v1/v1" not in url, url
    assert "//models" not in url, url


def test_anthropic_discovery_is_one_url_whatever_the_base_spelling():
    """Anthropic's catalogue is always /v1/models, so every spelling lands there
    — including the trailing slash, which used to give "//v1/models"."""
    urls = {
        _models_url(base, api_format="anthropic", provider_name="anthropic")
        for base in (
            "https://api.anthropic.com",
            "https://api.anthropic.com/",
            "https://api.anthropic.com/v1",
            "https://api.anthropic.com/v1/",
        )
    }
    assert urls == {"https://api.anthropic.com/v1/models"}


def test_cohere_compatibility_endpoint_is_unchanged():
    """The old code special-cased "/compatibility/v1"; stating "/v1" as the
    prefix must land on exactly the same URL."""
    assert (
        _models_url(
            "https://api.cohere.ai/compatibility/v1",
            api_format="openai",
            provider_name="cohere",
        )
        == "https://api.cohere.ai/compatibility/v1/models"
    )


def test_cohere_plain_base_still_gets_the_version_segment():
    assert (
        _models_url(
            "https://api.cohere.com", api_format="openai", provider_name="cohere"
        )
        == "https://api.cohere.com/v1/models"
    )


@pytest.mark.parametrize("api_format", ["cohere", "bedrock", "cartesia"])
@pytest.mark.parametrize("api_path_prefix", [None, "/any/path", ""])
def test_a_format_the_gateway_calls_without_the_prefix_is_listed_at_v1(
    api_format, api_path_prefix
):
    # The gateway applies the stated prefix only to the openai and System One
    # formats, so changing it on any other needs no new key. The listing
    # keeps such a row at "/v1", whatever prefix it states.
    assert (
        _models_url(
            "https://api.provider.example",
            api_format=api_format,
            api_path_prefix=api_path_prefix,
        )
        == "https://api.provider.example/v1/models"
    )


@pytest.mark.parametrize(
    ("api_path_prefix", "expected"),
    [
        (None, "https://api.provider.example/v1/models"),
        ("/any/path", "https://api.provider.example/any/path/models"),
        ("", "https://api.provider.example/models"),
    ],
)
def test_the_openai_format_is_listed_at_its_stated_prefix(api_path_prefix, expected):
    assert (
        _models_url(
            "https://api.provider.example",
            api_format="openai",
            api_path_prefix=api_path_prefix,
        )
        == expected
    )


def _deepgram_catalogue_response(catalogue):
    response = MagicMock()
    response.json.return_value = catalogue
    return response


def test_deepgram_lists_batch_transcription_models_and_speech_families():
    session = MagicMock()
    projects_response = MagicMock()
    models_response = _deepgram_catalogue_response(
        {
            "stt": [
                {"canonical_name": "nova-3-general", "batch": True},
                {"canonical_name": "nova-3-general", "batch": True},
                {"canonical_name": "streaming-only", "batch": False},
            ],
            "tts": [
                {"architecture": "aura-2"},
                {"architecture": "aura-2"},
                {"architecture": "aura"},
            ],
        }
    )
    session.get.side_effect = [projects_response, models_response]

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "deepgram", "https://api.deepgram.com", "sk-test", "deepgram"
        )

    assert models == ["aura", "aura-2", "nova-3-general"]
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://api.deepgram.com/v1/projects",
        "https://api.deepgram.com/v1/models",
    ]
    for call in session.get.call_args_list:
        assert call.kwargs["headers"] == {"Authorization": "Token sk-test"}


def test_deepgram_key_check_failure_stops_the_listing():
    session = MagicMock()
    projects_response = MagicMock(status_code=HTTPStatus.UNAUTHORIZED)
    projects_response.raise_for_status.side_effect = http_requests.HTTPError(
        "401 Unauthorized"
    )
    session.get.return_value = projects_response

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        pytest.raises(http_requests.HTTPError),
    ):
        AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "deepgram", "https://api.deepgram.com", "sk-bad", "deepgram"
        )

    assert session.get.call_count == 1
    assert session.get.call_args.args[0] == "https://api.deepgram.com/v1/projects"


def test_deepgram_projects_forbidden_still_lists_models():
    session = MagicMock()
    projects_response = MagicMock(status_code=HTTPStatus.FORBIDDEN)
    projects_response.raise_for_status.side_effect = http_requests.HTTPError(
        "403 Forbidden"
    )
    models_response = _deepgram_catalogue_response(
        {
            "stt": [{"canonical_name": "nova-3-general", "batch": True}],
            "tts": [{"architecture": "aura-2"}],
        }
    )
    session.get.side_effect = [projects_response, models_response]

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "deepgram", "https://api.deepgram.com", "sk-usage-only", "deepgram"
        )

    assert models == ["aura-2", "nova-3-general"]
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://api.deepgram.com/v1/projects",
        "https://api.deepgram.com/v1/models",
    ]
    for call in session.get.call_args_list:
        assert call.kwargs["headers"] == {"Authorization": "Token sk-usage-only"}


@pytest.mark.parametrize("api_path_prefix", [None, "/any/path", ""])
def test_deepgram_listing_ignores_the_api_path_prefix(api_path_prefix):
    session = MagicMock()
    session.get.side_effect = [
        MagicMock(),
        _deepgram_catalogue_response({"stt": [], "tts": []}),
    ]

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "custom",
            "https://api.provider.example",
            "sk-test",
            "deepgram",
            api_path_prefix,
        )

    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://api.provider.example/v1/projects",
        "https://api.provider.example/v1/models",
    ]


def test_deepgram_default_host_when_no_base_url():
    plain_http = MagicMock()
    plain_http.get.side_effect = [
        MagicMock(),
        _deepgram_catalogue_response(
            {
                "stt": [{"canonical_name": "nova-3-general", "batch": True}],
                "tts": [{"architecture": "aura-2"}],
            }
        ),
    ]

    with (
        patch("agentcc.views.provider_credential.http_requests", plain_http),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session"
        ) as mock_session,
    ):
        models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "deepgram", "", "sk-test", "deepgram"
        )

    assert models == ["aura-2", "nova-3-general"]
    mock_session.assert_not_called()
    assert [call.args[0] for call in plain_http.get.call_args_list] == [
        "https://api.deepgram.com/v1/projects",
        "https://api.deepgram.com/v1/models",
    ]
    for call in plain_http.get.call_args_list:
        assert call.kwargs["headers"] == {"Authorization": "Token sk-test"}
