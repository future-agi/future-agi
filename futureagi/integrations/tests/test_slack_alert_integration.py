"""Slack OAuth, channel discovery, and message client coverage for alerts."""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services import slack_oauth
from integrations.services.slack_service import SlackApiError, SlackService, slack_api
from integrations.views.slack import SlackChannelsView, SlackInstallView


@pytest.fixture
def slack_connection(organization, workspace, user, encrypted_credentials):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.SLACK,
        display_name="FutureAGI engineering",
        host_url="https://slack.com",
        encrypted_credentials=encrypted_credentials,
        external_project_name="T123",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )


class TestSlackOAuthState:
    @pytest.mark.django_db
    def test_install_state_contains_a_signed_single_use_workspace_binding(
        self, settings, organization, workspace, user
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        settings.BASE_URL = "https://app.example.com"
        started = slack_oauth.start_slack_install(
            organization=organization, workspace=workspace, user=user
        )

        parsed = parse_qs(urlparse(started["authorization_url"]).query)
        assert parsed["client_id"] == ["client-id"]
        assert set(parsed["scope"][0].split(",")) == {
            "channels:read",
            "channels:join",
            "groups:read",
            "chat:write",
        }
        state = parsed["state"][0]
        browser = started["browser_value"]
        with pytest.raises(ValueError, match="different browser"):
            slack_oauth.consume_slack_state(state)
        with pytest.raises(ValueError, match="different browser"):
            slack_oauth.consume_slack_state(
                state, browser_value=slack_oauth.new_browser_value()
            )
        consumed = slack_oauth.consume_slack_state(state, browser_value=browser)
        assert consumed["organization_id"] == str(organization.id)
        assert consumed["workspace_id"] == str(workspace.id)
        assert consumed["user_id"] == str(user.id)
        assert browser not in str(consumed)
        with pytest.raises(ValueError, match="expired or was already used"):
            slack_oauth.consume_slack_state(state, browser_value=browser)

    def test_exchange_rejects_rotating_or_incomplete_bot_installations(self, settings):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "ok": True,
            "access_token": "xoxb-token",
            "refresh_token": "must-not-store",
            "team": {"id": "T1", "name": "Team"},
            "scope": "channels:read,channels:join,groups:read,chat:write",
        }
        with patch(
            "integrations.services.slack_oauth.requests.post", return_value=response
        ):
            with pytest.raises(ValueError, match="rotation is not supported"):
                slack_oauth.exchange_slack_code("code")

    def test_exchange_uses_configured_api_endpoint(self, settings):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        settings.SLACK_API_URL = "http://mock-slack:8080/api/"
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "ok": True,
            "access_token": "xoxb-token",
            "team": {"id": "T1", "name": "Team"},
            "scope": "channels:read,channels:join,groups:read,chat:write",
        }
        with patch(
            "integrations.services.slack_oauth.requests.post", return_value=response
        ) as post:
            slack_oauth.exchange_slack_code("code")
        assert post.call_args.args[0] == "http://mock-slack:8080/api/oauth.v2.access"


@pytest.mark.api
@pytest.mark.django_db
class TestSlackIntegrationAPI:
    def test_install_endpoint_returns_authorization_url_without_leaking_state_payload(
        self, settings, signed_in_client, organization, workspace, user
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        response = signed_in_client.post(
            "/integrations/slack/install/", {}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        authorization_url = response.json()["result"]["authorization_url"]
        assert authorization_url.startswith(slack_oauth.AUTHORIZE_URL)
        assert str(workspace.id) not in authorization_url
        assert str(user.id) not in authorization_url
        cookie = response.cookies[slack_oauth.browser_cookie_name()]
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        assert cookie.value not in authorization_url
        assert cookie.value not in str(response.json())

    def test_callback_exchanges_a_single_use_state_and_creates_action_connection(
        self, settings, api_client, organization, workspace, user
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        settings.APP_BASE_URL = "https://app.example.com"
        started = slack_oauth.start_slack_install(
            organization=organization, workspace=workspace, user=user
        )
        state_value = parse_qs(urlparse(started["authorization_url"]).query)["state"][0]
        credentials = {
            "bot_token": "xoxb-installed-token",
            "team_id": "T-NEW",
            "team_name": "FutureAGI",
            "bot_user_id": "U-BOT",
            "scope": "channels:read,channels:join,groups:read,chat:write",
        }

        # A browser that did not start the install cannot complete it, and the
        # refused attempt leaves the state usable by the right browser.
        with patch("integrations.views.slack.exchange_slack_code") as exchange:
            other = api_client.get(
                "/integrations/slack/callback/",
                {"state": state_value, "code": "temporary-code"},
            )
        assert "slack=error" in other["Location"]
        exchange.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.filter(
            organization=organization, platform=IntegrationPlatform.SLACK
        ).exists()

        api_client.cookies[slack_oauth.browser_cookie_name()] = started["browser_value"]
        with (
            patch(
                "integrations.views.slack.exchange_slack_code", return_value=credentials
            ),
            patch(
                "integrations.views.slack.SlackService.validate_credentials",
                return_value={"valid": True},
            ),
        ):
            response = api_client.get(
                "/integrations/slack/callback/",
                {"state": state_value, "code": "temporary-code"},
            )

        assert response.status_code == status.HTTP_302_FOUND
        assert "slack=connected" in response["Location"]
        # The popup that ran the install must stay linked to the page that opened it.
        assert response["Cross-Origin-Opener-Policy"] == "unsafe-none"
        connection = IntegrationConnection.no_workspace_objects.get(
            organization=organization,
            workspace=workspace,
            platform=IntegrationPlatform.SLACK,
        )
        assert connection.display_name == "FutureAGI"
        assert connection.status == ConnectionStatus.ACTIVE

        replay = api_client.get(
            "/integrations/slack/callback/",
            {"state": state_value, "code": "temporary-code"},
        )
        assert replay.status_code == status.HTTP_302_FOUND
        assert "slack=error" in replay["Location"]

    def test_callback_error_redirect_keeps_the_popup_linked_to_its_opener(
        self, settings, api_client
    ):
        # A denied or failed install returns through the same redirect; without
        # this header the Integrations page reads its popup as closed.
        settings.APP_BASE_URL = "https://app.example.com"
        response = api_client.get("/integrations/slack/callback/")

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].endswith(
            "/dashboard/settings/integrations?slack=error"
        )
        assert response["Cross-Origin-Opener-Policy"] == "unsafe-none"

    def test_callback_with_another_browsers_cookie_is_refused_and_stores_nothing(
        self, settings, api_client, organization, workspace, user
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        settings.APP_BASE_URL = "https://app.example.com"
        started = slack_oauth.start_slack_install(
            organization=organization, workspace=workspace, user=user
        )
        state_value = parse_qs(urlparse(started["authorization_url"]).query)["state"][0]

        api_client.cookies[slack_oauth.browser_cookie_name()] = (
            slack_oauth.new_browser_value()
        )
        with patch("integrations.views.slack.exchange_slack_code") as exchange:
            response = api_client.get(
                "/integrations/slack/callback/",
                {"state": state_value, "code": "temporary-code"},
            )

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].endswith(
            "/dashboard/settings/integrations?slack=error"
        )
        exchange.assert_not_called()
        assert not IntegrationConnection.no_workspace_objects.filter(
            organization=organization, platform=IntegrationPlatform.SLACK
        ).exists()
        # The refused attempt did not use up the state.
        context = slack_oauth.consume_slack_state(
            state_value, browser_value=started["browser_value"]
        )
        assert context["workspace_id"] == str(workspace.id)

    def test_install_keeps_a_valid_cookie_and_replaces_a_malformed_one(
        self, settings, signed_in_client
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        name = slack_oauth.browser_cookie_name()
        existing = slack_oauth.new_browser_value()

        signed_in_client.cookies[name] = existing
        kept = signed_in_client.post("/integrations/slack/install/", {}, format="json")
        assert kept.status_code == status.HTTP_200_OK
        assert kept.cookies[name].value == existing

        signed_in_client.cookies[name] = "not-a-valid-value"
        replaced = signed_in_client.post(
            "/integrations/slack/install/", {}, format="json"
        )
        assert replaced.status_code == status.HTTP_200_OK
        assert replaced.cookies[name].value != "not-a-valid-value"
        assert slack_oauth._BROWSER_VALUE.fullmatch(replaced.cookies[name].value)

    @pytest.mark.parametrize(
        ("base_url", "name", "secure"),
        [
            ("https://app.example.com", "__Host-fai_slack_b", True),
            ("http://localhost:8000", "fai_slack_b", False),
        ],
    )
    def test_install_cookie_flags_follow_the_scheme(
        self, settings, signed_in_client, base_url, name, secure
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        settings.BASE_URL = base_url

        response = signed_in_client.post(
            "/integrations/slack/install/", {}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert slack_oauth.browser_cookie_name() == name
        cookie = response.cookies[name]
        assert bool(cookie["secure"]) is secure
        assert cookie["httponly"]
        assert cookie["samesite"] == "Lax"
        assert cookie["path"] == "/"
        assert not cookie["domain"]
        assert int(cookie["max-age"]) == slack_oauth.STATE_TTL_SECONDS

    def test_channels_are_scoped_to_the_current_workspace_and_decrypt_server_side(
        self, monkeypatch, auth_client, slack_connection
    ):
        monkeypatch.setattr(
            "integrations.views.slack.CredentialManager.decrypt",
            lambda value: {"bot_token": "xoxb-test"},
        )
        with patch(
            "integrations.views.slack.SlackService.get_channels",
            return_value={
                "channels": [
                    {"id": "C1", "name": "production-alerts", "is_private": False}
                ],
                "next_cursor": None,
            },
        ) as channels:
            response = auth_client.get(
                f"/integrations/connections/{slack_connection.id}/slack/channels/"
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["channels"][0]["name"] == "production-alerts"
        channels.assert_called_once_with({"bot_token": "xoxb-test"}, cursor="")

    def test_channel_list_rejects_unknown_connection(self, auth_client):
        import uuid

        response = auth_client.get(
            f"/integrations/connections/{uuid.uuid4()}/slack/channels/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_install_does_not_fall_back_to_profile_organization(
        self, settings, workspace, user
    ):
        settings.SLACK_CLIENT_ID = "client-id"
        settings.SLACK_CLIENT_SECRET = "client-secret"
        request = APIRequestFactory().post(
            "/integrations/slack/install/", {}, format="json"
        )
        # A workspace without a request organization must not borrow the
        # user's profile organization.
        request.workspace = workspace
        force_authenticate(request, user=user)

        # Stand in for the user's own sign-in, so the view's organization
        # check, not the sign-in check, is what answers.
        with (
            patch("accounts.authentication.is_browser_session", return_value=True),
            patch("integrations.views.slack.start_slack_install") as start_install,
        ):
            response = SlackInstallView.as_view()(request)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "Workspace write access is required." in str(response.data)
        start_install.assert_not_called()

    def test_channels_do_not_fall_back_to_profile_organization(
        self, workspace, user, slack_connection
    ):
        request = APIRequestFactory().get(
            f"/integrations/connections/{slack_connection.id}/slack/channels/"
        )
        request.workspace = workspace
        force_authenticate(request, user=user)

        with patch("integrations.views.slack.SlackService.get_channels") as channels:
            response = SlackChannelsView.as_view()(
                request, connection_id=slack_connection.id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        channels.assert_not_called()


class TestSlackWebClient:
    def test_web_api_uses_configured_endpoint_for_local_slack_test_server(
        self, settings
    ):
        settings.SLACK_API_URL = "http://mock-slack:8080/api/"
        response = MagicMock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {"ok": True, "team_id": "T1"}
        with patch(
            "integrations.services.slack_service.requests.get", return_value=response
        ) as get:
            assert slack_api("auth.test", "xoxb-test")["team_id"] == "T1"
        assert get.call_args.args[0] == "http://mock-slack:8080/api/auth.test"

    def test_rate_limit_preserves_retry_after(self):
        response = MagicMock(status_code=429, headers={"Retry-After": "90"})
        with patch(
            "integrations.services.slack_service.requests.get", return_value=response
        ):
            with pytest.raises(SlackApiError, match="ratelimited") as error:
                slack_api("conversations.list", "xoxb-test")
        assert error.value.retry_after == 90

    def test_get_channels_includes_public_channels_and_joined_private_channels(self):
        client = SlackService()
        with patch(
            "integrations.services.slack_service.slack_api",
            return_value={
                "ok": True,
                "channels": [
                    {
                        "id": "C1",
                        "name": "alerts",
                        "is_member": True,
                        "is_private": False,
                    },
                    {
                        "id": "C2",
                        "name": "private",
                        "is_member": False,
                        "is_private": True,
                    },
                    {
                        "id": "C3",
                        "name": "public-not-joined",
                        "is_member": False,
                        "is_private": False,
                    },
                    {
                        "id": "G4",
                        "name": "joined-private",
                        "is_member": True,
                        "is_private": True,
                    },
                ],
                "response_metadata": {"next_cursor": "next"},
            },
        ) as api:
            result = client.get_channels({"bot_token": "xoxb-test"})
        assert result == {
            "channels": [
                {"id": "C1", "name": "alerts", "is_private": False, "is_member": True},
                {
                    "id": "C3",
                    "name": "public-not-joined",
                    "is_private": False,
                    "is_member": False,
                },
                {
                    "id": "G4",
                    "name": "joined-private",
                    "is_private": True,
                    "is_member": True,
                },
            ],
            "next_cursor": "next",
        }
        assert api.call_args.args[0] == "conversations.list"

    def test_validate_channel_joins_selected_public_channel(self):
        client = SlackService()

        def respond(method, token, **kwargs):
            if method == "conversations.info":
                return {
                    "channel": {
                        "id": "C123",
                        "name": "alerts",
                        "is_private": False,
                        "is_member": False,
                    }
                }
            assert method == "conversations.join"
            assert kwargs["payload"] == {"channel": "C123"}
            return {
                "channel": {
                    "id": "C123",
                    "name": "alerts",
                    "is_private": False,
                    "is_member": True,
                }
            }

        with patch(
            "integrations.services.slack_service.slack_api", side_effect=respond
        ) as api:
            result = client.validate_channel(
                {"bot_token": "xoxb-test"}, "C123", join_public=True
            )
        assert result == {"id": "C123", "name": "alerts", "is_private": False}
        assert [call.args[0] for call in api.call_args_list] == [
            "conversations.info",
            "conversations.join",
        ]

    def test_validate_channel_never_joins_private_channel(self):
        client = SlackService()
        with patch(
            "integrations.services.slack_service.slack_api",
            return_value={
                "channel": {
                    "id": "G123",
                    "name": "private",
                    "is_private": True,
                    "is_member": False,
                }
            },
        ) as api:
            with pytest.raises(SlackApiError, match="not_in_channel"):
                client.validate_channel(
                    {"bot_token": "xoxb-test"}, "G123", join_public=True
                )
        api.assert_called_once()

    def test_post_message_does_not_send_to_a_channel_without_bot_membership(self):
        client = SlackService()
        with (
            patch.object(
                client, "validate_channel", side_effect=SlackApiError("not_in_channel")
            ),
            patch("integrations.services.slack_service.slack_api") as api,
        ):
            with pytest.raises(SlackApiError, match="not_in_channel"):
                client.post_message({"bot_token": "xoxb-test"}, "C0123456789", "Alert")
        api.assert_not_called()
