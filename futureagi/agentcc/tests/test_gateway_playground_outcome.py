"""Playground request forwarding and guardrail outcomes at the gateway boundary."""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

TRIGGERED = {"x-agentcc-guardrail-triggered": "true"}


@pytest.fixture
def gateway_chat_post():
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key"),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-key", "sk-test-playground"),
        ),
    ):
        post = http_client.return_value.__enter__.return_value.post
        post.return_value = MagicMock(status_code=200, content=b"", headers={})
        yield post


def _post_prompt(auth_client, prompt):
    return auth_client.post(
        "/agentcc/gateways/default/test-playground/",
        {"prompt": prompt, "model": "gpt-4o-mini"},
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
class TestPlaygroundOutcome:
    @pytest.mark.parametrize(
        ("status_code", "headers", "expected"),
        [
            # A warn or log hit: the gateway answers 200 and marks it.
            (200, TRIGGERED, (False, True)),
            (200, {"X-Agentcc-Guardrail-Triggered": "true"}, (False, True)),
            # Nothing triggered.
            (200, {}, (False, False)),
            (200, {"x-agentcc-guardrail-triggered": "false"}, (False, False)),
            # A block is a block, whatever the header says.
            (403, TRIGGERED, (True, False)),
            (446, TRIGGERED, (True, False)),
            # Legacy warn status.
            (246, {}, (False, True)),
            # A provider error is not a guardrail warning.
            (502, TRIGGERED, (False, False)),
        ],
    )
    def test_reports_blocked_and_warned(
        self, auth_client, gateway_chat_post, status_code, headers, expected
    ):
        gateway_chat_post.return_value.status_code = status_code
        gateway_chat_post.return_value.headers = headers
        response = _post_prompt(auth_client, "hello")
        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert (result["blocked"], result["warned"]) == expected

    @pytest.mark.parametrize("prompt", ["OK\n", "  indented", "hello"])
    def test_forwards_user_message_verbatim(
        self, auth_client, gateway_chat_post, prompt
    ):
        response = _post_prompt(auth_client, prompt)
        assert response.status_code == status.HTTP_200_OK, response.json()
        gateway_chat_post.assert_called_once()
        messages = gateway_chat_post.call_args.kwargs["json"]["messages"]
        assert messages == [{"role": "user", "content": prompt}]

    def test_playground_key_is_minted_for_the_requesting_user(
        self, auth_client, user, gateway_chat_post
    ):
        with patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-key", "sk-test-playground"),
        ) as create_key:
            response = _post_prompt(auth_client, "hello")
        assert response.status_code == status.HTTP_200_OK, response.json()
        create_key.assert_called_once()
        assert create_key.call_args.kwargs["user_id"] == user.pk

    def test_a_support_session_cannot_mint_a_playground_key(
        self, user, organization, workspace, gateway_chat_post
    ):
        from accounts.services.sos_service import start_sos_session
        from tfc.tests.sign_in import SignedInClient, sign_in

        access = start_sos_session(user, source="test")["access"]
        support = SignedInClient()
        support.credentials(
            HTTP_AUTHORIZATION=f"Bearer {access}",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        with patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-key", "sk-test-playground"),
        ) as create_key:
            refused = _post_prompt(support, "hello")

            assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
            assert refused.json()["code"] == "support_session"
            create_key.assert_not_called()
            gateway_chat_post.assert_not_called()

            own = _post_prompt(sign_in(user, workspace=workspace), "hello")

            assert own.status_code == status.HTTP_200_OK, own.content
            create_key.assert_called_once()

    def test_rejects_whitespace_without_chat(self, auth_client, gateway_chat_post):
        response = _post_prompt(auth_client, " \t\n")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        gateway_chat_post.assert_not_called()
