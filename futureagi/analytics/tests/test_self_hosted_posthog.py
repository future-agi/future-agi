"""PostHog on a self-hosted install (analytics/self_hosted.py).

On by default; FUTURE_AGI_TELEMETRY_DISABLED turns it off whatever else is
set; POSTHOG_API_KEY sends to the install's own project instead; events carry
the install's tags, name route patterns instead of paths, and go through the
same key scrubber as the browser. No database or network needed.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.http import HttpResponse
from django.test import RequestFactory

import analytics.self_hosted as self_hosted
from analytics.self_hosted import (
    install_key,
    is_credential_like_key,
    is_free_text_key,
    resolve_posthog_settings,
    route_pattern,
    scrub_properties,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_SELF_HOSTED = REPO_ROOT / "frontend/src/utils/PostHog/selfHosted.js"
OSS_KEY = "phc_selfhostedtest"


@pytest.fixture
def self_hosted_mode(monkeypatch):
    """A self-hosted install with telemetry on and no key of its own."""
    import tfc.deployment_telemetry.config as telemetry_config

    monkeypatch.setattr(telemetry_config, "is_self_hosted_deployment", lambda: True)
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)
    monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
    monkeypatch.delenv("POSTHOG_HOST", raising=False)
    monkeypatch.setattr(self_hosted, "SELF_HOSTED_POSTHOG_KEY", OSS_KEY)
    monkeypatch.setattr(self_hosted, "current_install_key", lambda: "install-1")


@pytest.fixture
def outbound_calls(monkeypatch):
    calls: list[str] = []

    def fake_request(self, method, url, *args, **kwargs):
        calls.append(str(url))
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(requests.sessions.Session, "request", fake_request)
    return calls


class TestWhichProject:
    def test_on_by_default_with_the_self_hosted_project(self, self_hosted_mode):
        settings = resolve_posthog_settings()

        assert settings.self_hosted is True
        assert settings.api_key == OSS_KEY
        assert settings.host == self_hosted.SELF_HOSTED_POSTHOG_HOST

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_the_telemetry_switch_turns_it_off(
        self, self_hosted_mode, monkeypatch, value
    ):
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", value)

        assert resolve_posthog_settings().api_key is None

    def test_the_switch_wins_over_the_installs_own_key(
        self, self_hosted_mode, monkeypatch
    ):
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
        monkeypatch.setenv("POSTHOG_API_KEY", "phc_own")

        assert resolve_posthog_settings().api_key is None

    def test_the_installs_own_key_and_host_are_used(
        self, self_hosted_mode, monkeypatch
    ):
        monkeypatch.setenv("POSTHOG_API_KEY", "phc_own")
        monkeypatch.setenv("POSTHOG_HOST", "https://eu.i.posthog.com")

        settings = resolve_posthog_settings()

        assert (settings.api_key, settings.host) == (
            "phc_own",
            "https://eu.i.posthog.com",
        )

    def test_nothing_is_sent_while_the_project_key_is_empty(
        self, self_hosted_mode, monkeypatch
    ):
        monkeypatch.setattr(self_hosted, "SELF_HOSTED_POSTHOG_KEY", "")

        assert resolve_posthog_settings().api_key is None

    def test_the_hosted_service_ignores_the_switch(self, monkeypatch):
        import tfc.deployment_telemetry.config as telemetry_config

        monkeypatch.setattr(
            telemetry_config, "is_self_hosted_deployment", lambda: False
        )
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
        monkeypatch.setenv("POSTHOG_API_KEY", "phc_cloud")

        settings = resolve_posthog_settings()

        assert (settings.api_key, settings.self_hosted) == ("phc_cloud", False)

    def test_the_hosted_service_never_falls_back_to_the_self_hosted_key(
        self, monkeypatch
    ):
        import tfc.deployment_telemetry.config as telemetry_config

        monkeypatch.setattr(
            telemetry_config, "is_self_hosted_deployment", lambda: False
        )
        monkeypatch.setattr(self_hosted, "SELF_HOSTED_POSTHOG_KEY", OSS_KEY)
        monkeypatch.delenv("POSTHOG_API_KEY", raising=False)

        assert resolve_posthog_settings().api_key is None


class TestTracker:
    def test_switched_off_no_client_and_no_request(
        self, self_hosted_mode, monkeypatch, outbound_calls
    ):
        from analytics.posthog_util import PostHogTracker

        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
        user = MagicMock(id="user-1", email="lead@example.com")
        with patch("analytics.posthog_util.Posthog") as client:
            tracker = PostHogTracker()
            tracker.identify_user(user)
            tracker.capture("user-1", "api_request", {"route": "/x/"})

        client.assert_not_called()
        assert tracker.is_enabled is False
        assert outbound_calls == []

    def test_events_carry_the_install_tags_and_are_scrubbed(self, self_hosted_mode):
        from analytics.posthog_util import PostHogTracker

        with patch("analytics.posthog_util.Posthog") as client:
            tracker = PostHogTracker()
            tracker.capture(
                "user-1",
                "Dataset_created",
                {
                    "$user_id": "user-1",
                    "org_name": "Acme",
                    "row_count": 3,
                    "api_key": "synthetic-key",
                    "system_prompt": "synthetic prompt",
                    "form_fields": {"description": "synthetic text", "kind": "csv"},
                },
            )

        client.assert_called_once_with(
            OSS_KEY, host=self_hosted.SELF_HOSTED_POSTHOG_HOST
        )
        properties = client.return_value.capture.call_args.kwargs["properties"]
        assert properties.pop("version")
        assert properties.pop("deployment_type")
        assert properties == {
            "$user_id": "user-1",
            "org_name": "Acme",
            "row_count": 3,
            "form_fields": {"kind": "csv"},
            "deploy": "oss",
            "install_key": "install-1",
        }

    def _signup(self, monkeypatch):
        """ProductEventTracker.set_details, the identification path signup and
        login take (accounts/utils.py), for one user in one organization."""
        from analytics.posthog_util import PostHogTracker
        from analytics.product_events import ProductEventTracker

        user = MagicMock(id=uuid.uuid4(), email="lead@example.com")
        user.name = "Ada Lovelace"
        org = MagicMock(id=uuid.uuid4(), display_name="Analytical Engines")
        monkeypatch.setattr(
            "analytics.product_events.get_current_organization", lambda: org
        )
        monkeypatch.setattr("analytics.product_events.OrganizationSubscription", None)
        with patch("analytics.posthog_util.Posthog") as client:
            ProductEventTracker(posthog=PostHogTracker()).set_details(user)
        return client, user, org

    def test_identification_matches_the_hosted_service(
        self, self_hosted_mode, monkeypatch
    ):
        """Same person and organization properties as the hosted service."""
        client, user, org = self._signup(monkeypatch)

        person = client.return_value.set_once.call_args.kwargs
        assert person["distinct_id"] == str(user.id)
        assert person["properties"]["email"] == "lead@example.com"
        assert person["properties"]["name"] == "Ada Lovelace"
        group = client.return_value.group_identify.call_args.kwargs
        assert group["group_key"] == str(org.id)
        assert group["properties"]["name"] == "Analytical Engines"

    def test_no_identification_when_switched_off(self, self_hosted_mode, monkeypatch):
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")

        client, _, _ = self._signup(monkeypatch)

        client.assert_not_called()
        client.return_value.set_once.assert_not_called()
        client.return_value.group_identify.assert_not_called()


class TestApiRequestEvent:
    def _capture(self, path, resolver_match):
        from analytics.posthog_util import PostHogTracker
        from tfc.middleware.posthog_middleware import PostHogMiddleware

        user = MagicMock(id=uuid.uuid4(), is_authenticated=True, organization=None)
        user.organization_id = "org-1"
        user.default_workspace_id = "ws-1"
        request = RequestFactory().get(path, {"token": "synthetic-code"})
        request.user = user
        request.resolver_match = resolver_match
        with patch("analytics.posthog_util.Posthog") as client:
            middleware = PostHogMiddleware(lambda r: HttpResponse("ok"))
            middleware._tracker = PostHogTracker()
            middleware._capture_api_event(request, HttpResponse("ok"), 4.0)
        return client.return_value.capture.call_args.kwargs["properties"]

    def test_names_the_route_pattern_never_the_path(self, self_hosted_mode):
        project_id = str(uuid.uuid4())
        match = SimpleNamespace(
            route="tracer/project/<uuid:pk>/",
            view_name="tracer:project-detail",
            url_name="project-detail",
        )

        properties = self._capture(f"/tracer/project/{project_id}/", match)

        assert properties["route"] == "/tracer/project/{pk}/"
        assert "path" not in properties
        assert project_id not in repr(properties)
        assert "synthetic-code" not in repr(properties)
        assert properties["query_param_count"] == 1
        assert properties["deploy"] == "oss"

    def test_an_unmatched_request_sends_no_part_of_its_path(self, self_hosted_mode):
        properties = self._capture("/shared/synthetic-share-code/", None)

        assert properties["route"] == "unmatched"
        assert "synthetic-share-code" not in repr(properties)


class TestHelpers:
    @pytest.mark.parametrize(
        ("route", "expected"),
        [
            ("tracer/project/<uuid:pk>/", "/tracer/project/{pk}/"),
            (
                "api/traces/<str:trace_id>/spans/<int:n>/",
                "/api/traces/{trace_id}/spans/{n}/",
            ),
            ("model-hub/<slug>/", "/model-hub/{slug}/"),
            (r"^auth/(?P<uid>[0-9a-f-]+)/(?P<token>[^/]+)/$", "/auth/{uid}/{token}/"),
            ("api/capabilities/", "/api/capabilities/"),
        ],
    )
    def test_route_pattern(self, route, expected):
        assert route_pattern(SimpleNamespace(route=route)) == expected

    def test_no_route_no_pattern(self):
        assert route_pattern(None) is None
        assert route_pattern(SimpleNamespace(route="")) is None

    def test_current_install_key_waits_for_the_row_then_caches(self, monkeypatch):
        from tfc.deployment_telemetry import models

        instance_id = uuid.uuid4()
        rows = [None, instance_id]
        reads = []

        def first():
            reads.append(1)
            return rows[min(len(reads) - 1, 1)]

        query = MagicMock()
        query.values_list.return_value.first.side_effect = first
        manager = MagicMock()
        manager.filter.return_value = query
        monkeypatch.setattr(models.DeploymentTelemetryState, "objects", manager)
        monkeypatch.setattr(self_hosted, "_install_key_cache", {})

        assert self_hosted.current_install_key() is None
        assert self_hosted.current_install_key() == install_key(instance_id)
        assert self_hosted.current_install_key() == install_key(instance_id)
        assert len(reads) == 2

    def test_install_key_is_stable_and_does_not_reveal_the_instance_id(self):
        instance_id = uuid.uuid4()

        key = install_key(instance_id)

        assert key == install_key(str(instance_id))
        assert key != install_key(uuid.uuid4())
        assert str(instance_id) not in key
        assert instance_id.hex not in key
        assert len(key) == 32


DISCLOSURE_FILES = (
    ".env.example",
    "futureagi/.env.example",
    "INSTALLATION.md",
    "deploy/helm/futureagi/README.md",
)
IDENTIFIED = "identified\nby each user's email address and name"
MASKED_REPLAYS = "Replays and click events mask all page text and typed input."


def _prose(path: str) -> str:
    """The file's text with comment markers and line breaks folded away."""
    text = (REPO_ROOT / path).read_text()
    text = re.sub(r"^\s*# ?", "", text, flags=re.M)
    return re.sub(r"\s+", " ", text)


class TestDisclosure:
    """The install's own files say what the telemetry page says, in the same
    words, and say only what the code does."""

    @pytest.mark.parametrize("path", DISCLOSURE_FILES)
    def test_names_the_identification_and_the_switch(self, path):
        prose = _prose(path)

        assert " ".join(IDENTIFIED.split()) in prose
        assert "FUTURE_AGI_TELEMETRY_DISABLED=true" in prose
        assert "your own PostHog project" in prose

    @pytest.mark.parametrize("path", DISCLOSURE_FILES)
    def test_replay_wording_matches_the_browser_masking(self, path):
        browser = FRONTEND_SELF_HOSTED.read_text()
        masks_everything = (
            'maskTextSelector: "*"' in browser
            and "maskAllInputs: true" in browser
            and "mask_all_text: true" in browser
        )

        assert masks_everything
        assert MASKED_REPLAYS in _prose(path)

    @pytest.mark.parametrize("path", DISCLOSURE_FILES)
    def test_says_nothing_is_sent_while_the_release_has_no_key(self, path):
        """The release that adds the project key also changes this sentence."""
        not_yet = "so nothing is sent to Future AGI's PostHog project yet"
        has_key = bool(self_hosted.SELF_HOSTED_POSTHOG_KEY.strip())

        assert (not_yet in _prose(path)) is not has_key


class TestScrubMatchesTheBrowser:
    """The cases of frontend/src/utils/__tests__/analytics-scrub.test.js."""

    @pytest.mark.parametrize(
        "key",
        [
            "api_key",
            "apiKey",
            "API_KEY",
            "x-api-key",
            "livekitApiKey",
            "client_secret",
            "secretRef",
            "token",
            "accessToken",
            "onboarding_token",
            "confirmPassword",
            "Authorization",
            "headers",
            "Set-Cookie",
            "credentials",
            "key",
            "private_key",
            "awsSecretAccessKey",
            "aws_access_key_id",
            "accessKeyId",
            "bearer_token",
            "tokenValue",
            "headersValue",
            "apiKeys",
        ],
    )
    def test_drops_credential_like_keys(self, key):
        assert is_credential_like_key(key) is True
        assert scrub_properties({key: "synthetic", "kept": 1}) == {"kept": 1}

    @pytest.mark.parametrize(
        "key",
        [
            "agent_type",
            "provider",
            "authentication_method",
            "model_name",
            "max_tokens",
            "maxTokens",
            "input_token_cost",
            "outputTokenCost",
            "key_id",
            "keyId",
            "headerName",
            "form_fields",
            "id",
        ],
    )
    def test_keeps_descriptive_keys(self, key):
        assert is_credential_like_key(key) is False
        assert scrub_properties({key: "x"}) == {key: "x"}

    @pytest.mark.parametrize(
        "key",
        [
            "prompt",
            "system_prompt",
            "previousPrompt",
            "ImprovedPrompt",
            "promptTemplate",
            "messages",
            "initialMessage",
            "content",
            "instructions",
            "description",
            "prop_desc",
            "query",
            "searchTerm",
            "useCase",
            "objective",
            "Property_Value",
            "filterValue",
        ],
    )
    def test_drops_free_text_keys_at_any_depth(self, key):
        assert is_free_text_key(key) is True
        assert scrub_properties(
            {"form_fields": {key: "synthetic", "other": [{key: ["x"]}]}, "kept": 1}
        ) == {"form_fields": {"other": [{}]}, "kept": 1}

    def test_keeps_counts_and_flags_under_those_names(self):
        assert scrub_properties({"prompt": 3, "messages": 0, "text": True}) == {
            "prompt": 3,
            "messages": 0,
            "text": True,
        }
        assert scrub_properties({"password_match": True}) == {"password_match": True}

    def test_leaves_the_input_unchanged_and_stops_at_cycles(self):
        properties: dict = {"name": "loop", "api_key": "synthetic"}
        properties["self"] = properties

        scrubbed = scrub_properties(properties)

        assert scrubbed == {"name": "loop"}
        assert properties["api_key"] == "synthetic"
        assert scrub_properties({"values": ["first", "second"]}) == {
            "values": ["first", "second"]
        }
