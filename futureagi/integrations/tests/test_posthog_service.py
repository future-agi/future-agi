"""Tests for the PostHog export service host handling."""

from unittest.mock import patch

import pytest
import requests

from integrations.services.posthog_service import (
    DEFAULT_POSTHOG_HOST,
    PostHogService,
    resolve_posthog_host,
)


def _accepted() -> requests.Response:
    """What ``outbound.request`` returns for a 200 from PostHog."""
    response = requests.Response()
    response.status_code = 200
    response._content = b"{}"
    return response


@pytest.mark.unit
class TestResolvePostHogHost:
    @pytest.mark.parametrize("host_url", [None, "", "   "])
    def test_missing_host_uses_the_default(self, host_url):
        assert resolve_posthog_host(host_url) == DEFAULT_POSTHOG_HOST

    @pytest.mark.parametrize(
        "host_url",
        ["https://posthog.com", "https://posthog.com/", "HTTPS://POSTHOG.COM"],
    )
    def test_saved_placeholder_host_uses_the_default(self, host_url):
        """Connections created without a host were saved with a placeholder
        that is not a PostHog API host; they were validated against the
        default host, so that is where their events go."""
        assert resolve_posthog_host(host_url) == DEFAULT_POSTHOG_HOST

    @pytest.mark.parametrize(
        "host_url, expected",
        [
            ("https://eu.i.posthog.com", "https://eu.i.posthog.com"),
            ("https://eu.i.posthog.com/", "https://eu.i.posthog.com"),
            ("https://posthog.internal.example", "https://posthog.internal.example"),
        ],
    )
    def test_explicit_host_is_kept(self, host_url, expected):
        assert resolve_posthog_host(host_url) == expected

    def test_service_default_matches_the_validation_default(self):
        assert PostHogService.default_host_url == DEFAULT_POSTHOG_HOST

    def test_service_normalizes_the_host_it_saves_like_the_host_it_calls(self):
        service = PostHogService()
        assert service.normalize_host_url("https://posthog.com") == DEFAULT_POSTHOG_HOST
        custom = service.normalize_host_url("https://eu.i.posthog.com/")
        assert custom == "https://eu.i.posthog.com"


@pytest.mark.unit
class TestPostHogExportHost:
    @patch("integrations.services.posthog_service.outbound.request")
    def test_export_for_placeholder_host_goes_to_the_default_host(self, mock_request):
        mock_request.return_value = _accepted()

        PostHogService().export_events(
            "https://posthog.com",
            {"api_key": "phc_test"},
            [{"event": "agentcc_request", "properties": {}}],
        )

        assert mock_request.call_args.args == (
            "POST",
            f"{DEFAULT_POSTHOG_HOST}/batch/",
        )

    @patch("integrations.services.posthog_service.outbound.request")
    def test_export_uses_the_saved_host(self, mock_request):
        mock_request.return_value = _accepted()

        PostHogService().export_events(
            "https://eu.i.posthog.com",
            {"api_key": "phc_test"},
            [{"event": "agentcc_request", "properties": {}}],
        )

        assert mock_request.call_args.args == (
            "POST",
            "https://eu.i.posthog.com/batch/",
        )
