from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentcc.services.url_safety import PROVIDER_PRIVATE_URL_ERROR, PROVIDER_URL_ERROR
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet


def _mock_response(payload=None):
    response = Mock()
    response.json.return_value = payload or {"models": []}
    return response


class TestAgentccProviderCredentialModelDiscovery:
    def test_custom_google_format_uses_configured_base_url(self):
        response = _mock_response({"models": [{"name": "models/gemini-custom"}]})
        safe_session = Mock()
        safe_session.get.return_value = response

        with (
            patch(
                "agentcc.views.provider_credential.private_provider_urls_allowed",
                return_value=False,
            ),
            patch(
                "agentcc.views.provider_credential.ensure_public_http_url"
            ) as mock_validate_url,
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=safe_session,
            ) as mock_safe_session,
        ):
            models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                None,
                "https://models.example.com",
                "custom-api-key",
                "google",
            )

        assert models == ["gemini-custom"]
        mock_validate_url.assert_called_once_with(
            "https://models.example.com",
            PROVIDER_URL_ERROR,
            allow_private=False,
            private_message=PROVIDER_PRIVATE_URL_ERROR,
        )
        mock_safe_session.assert_called_once_with(
            "Connection to private address blocked", allow_private=False
        )
        safe_session.get.assert_called_once_with(
            "https://models.example.com/v1beta/models",
            headers={"x-goog-api-key": "custom-api-key"},
            timeout=(3.05, 15),
        )

    @pytest.mark.parametrize(
        "base_url,expected",
        [
            ("https://models.example.com/", "https://models.example.com/v1beta/models"),
            # The gateway's Gemini provider calls {base}/v1beta/models/... with
            # no de-duplication, so discovery must not list models for a base
            # whose every runtime call would hit /v1beta/v1beta.
            (
                "https://models.example.com/v1beta",
                "https://models.example.com/v1beta/v1beta/models",
            ),
        ],
    )
    def test_custom_google_format_probes_the_path_the_gateway_calls(
        self, base_url, expected
    ):
        safe_session = Mock()
        safe_session.get.return_value = _mock_response()

        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=safe_session,
            ),
        ):
            AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                None,
                base_url,
                "custom-api-key",
                "google",
            )

        safe_session.get.assert_called_once_with(
            expected,
            headers={"x-goog-api-key": "custom-api-key"},
            timeout=(3.05, 15),
        )

    def test_google_preset_without_base_url_uses_official_endpoint(self):
        response = _mock_response()

        with patch(
            "agentcc.views.provider_credential.http_requests.get",
            return_value=response,
        ) as mock_get:
            AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                "google",
                "",
                "google-api-key",
                "google",
            )

        mock_get.assert_called_once_with(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": "google-api-key"},
            timeout=(3.05, 15),
        )

    def test_google_preset_with_official_base_url_uses_official_endpoint(self):
        safe_session = Mock()
        safe_session.get.return_value = _mock_response()

        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=safe_session,
            ),
        ):
            AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                "google",
                "https://generativelanguage.googleapis.com",
                "google-api-key",
                "google",
            )

        safe_session.get.assert_called_once_with(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": "google-api-key"},
            timeout=(3.05, 15),
        )

    def test_google_preset_on_openai_format_lists_models_at_google(self):
        # The Google preset saved in the openai format points at Google's
        # OpenAI-compatible base; the edit dialog's fetch-by-name lands here
        # and must still reach Google's real models route.
        safe_session = Mock()
        safe_session.get.return_value = _mock_response(
            {"models": [{"name": "models/gemini-2.5-flash"}]}
        )

        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=safe_session,
            ),
        ):
            models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                "google",
                "https://generativelanguage.googleapis.com/v1beta/openai",
                "google-api-key",
                "openai",
            )

        assert models == ["gemini-2.5-flash"]
        safe_session.get.assert_called_once_with(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": "google-api-key"},
            timeout=(3.05, 15),
        )

    @pytest.mark.parametrize(
        "bad_key",
        [
            "gemini-secret\r\nX-Extra: 1",
            "gemini-secret\nline2",
            "gemini-secret\x00tail",
            "gemini-secret\x1bseq",
            "gemini-secret\x7fdel",
            "gemini-secret\ttab",
            " gemini-secret",
            "gemini-secret ",
        ],
    )
    @pytest.mark.parametrize(
        "provider_name,api_format",
        [
            ("google", "google"),
            ("gemini", "gemini"),
            ("openai", "openai"),
        ],
    )
    def test_invalid_header_api_key_rejected_before_network_call(
        self, bad_key, provider_name, api_format
    ):
        with (
            patch(
                "agentcc.views.provider_credential.ensure_public_http_url"
            ) as mock_validate_url,
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session"
            ) as mock_safe_session,
            patch(
                "agentcc.views.provider_credential.http_requests.get"
            ) as mock_get,
        ):
            with pytest.raises(ValueError) as exc_info:
                AgentccProviderCredentialViewSet()._fetch_models_from_provider(
                    provider_name,
                    "https://models.example.com",
                    bad_key,
                    api_format,
                )

        assert str(exc_info.value) == "Invalid credential format."
        assert "gemini-secret" not in str(exc_info.value)
        mock_validate_url.assert_not_called()
        mock_safe_session.assert_not_called()
        mock_get.assert_not_called()

    @pytest.mark.parametrize(
        "bad_key",
        [
            "raw-gemini-marker\r\nX-Extra: 1",
            "raw-gemini-marker\x00tail",
            " raw-gemini-marker",
            "raw-gemini-marker ",
        ],
    )
    def test_fetch_models_refuses_invalid_raw_gemini_key_without_echoing_value(
        self, bad_key
    ):
        request = SimpleNamespace(
            data={
                "api_key": bad_key,
                "base_url": "https://models.example.com",
                "api_format": "google",
            }
        )
        with (
            patch(
                "agentcc.views.provider_credential.ensure_public_http_url"
            ) as mock_validate_url,
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session"
            ) as mock_safe_session,
            patch(
                "agentcc.views.provider_credential.http_requests.get"
            ) as mock_get,
            patch("agentcc.views.provider_credential.logger") as mock_logger,
        ):
            response = AgentccProviderCredentialViewSet().fetch_models(request)

        assert response.status_code == 400
        assert response.data["message"] == "Invalid credential format."
        assert "raw-gemini-marker" not in str(response.data)
        assert "raw-gemini-marker" not in str(mock_logger.mock_calls)
        mock_validate_url.assert_not_called()
        mock_safe_session.assert_not_called()
        mock_get.assert_not_called()

    def test_fetch_models_refuses_invalid_stored_gemini_key_without_echoing_value(
        self,
    ):
        stored_key = "stored-gemini-marker\r\nX-Extra: 1"
        cred = SimpleNamespace(
            encrypted_credentials="encrypted-blob",
            extra_config={},
            base_url="",
            api_format="gemini",
            models_list=[],
        )
        qs = Mock()
        qs.filter.return_value.first.return_value = cred
        request = SimpleNamespace(
            organization=SimpleNamespace(id="org-1"),
            data={"provider_name": "gemini"},
        )
        view = AgentccProviderCredentialViewSet()
        with (
            patch.object(view, "get_queryset", return_value=qs),
            patch(
                "agentcc.views.provider_credential.CredentialManager.decrypt",
                return_value={"api_key": stored_key},
            ),
            patch(
                "agentcc.views.provider_credential.http_requests.get"
            ) as mock_get,
            patch("agentcc.views.provider_credential.logger") as mock_logger,
        ):
            response = view.fetch_models(request)

        assert response.status_code == 400
        assert response.data["message"] == "Invalid credential format."
        assert "stored-gemini-marker" not in str(response.data)
        assert "stored-gemini-marker" not in str(mock_logger.mock_calls)
        mock_get.assert_not_called()

    def test_fetch_models_allows_valid_gemini_key(self):
        safe_session = Mock()
        safe_session.get.return_value = _mock_response(
            {"models": [{"name": "models/gemini-2.5-pro"}]}
        )
        request = SimpleNamespace(
            data={
                "api_key": "valid-gemini-key",
                "base_url": "https://models.example.com",
                "api_format": "google",
            }
        )
        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=safe_session,
            ),
        ):
            response = AgentccProviderCredentialViewSet().fetch_models(request)

        assert response.status_code == 200
        assert response.data["result"] == {"models": ["gemini-2.5-pro"]}
        safe_session.get.assert_called_once_with(
            "https://models.example.com/v1beta/models",
            headers={"x-goog-api-key": "valid-gemini-key"},
            timeout=(3.05, 15),
        )
