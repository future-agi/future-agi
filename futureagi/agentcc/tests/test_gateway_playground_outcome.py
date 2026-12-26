"""Playground request forwarding and guardrail outcomes at the gateway boundary."""

import json
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

TRIGGERED = {"x-agentcc-guardrail-triggered": "true"}
GUARDRAIL_BLOCK_BODY = {
    "error": {
        "message": "Blocked by guardrail",
        "type": "guardrail_error",
        "param": None,
        "code": "content_blocked",
    }
}
PERMISSION_DENIED_BODY = {
    "error": {
        "message": "Model qa-unconfigured is not allowed for this API key",
        "type": "permission_error",
        "param": None,
        "code": "permission_denied",
    }
}
GUARDRAIL_UNAVAILABLE_BODY = {
    "error": {
        "message": "Guardrail service unavailable",
        "type": "guardrail_error",
        "param": None,
        "code": "guardrail_unavailable",
    }
}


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


def _post_prompt(auth_client, prompt, model="gpt-4o-mini"):
    return auth_client.post(
        "/agentcc/gateways/default/test-playground/",
        {"prompt": prompt, "model": model},
        format="json",
    )


def _set_gateway_response(post_mock, status_code, headers, body=None):
    post_mock.return_value.status_code = status_code
    post_mock.return_value.headers = headers
    if body is None:
        post_mock.return_value.content = b""
        post_mock.return_value.json.return_value = {}
    else:
        post_mock.return_value.content = json.dumps(body).encode()
        post_mock.return_value.json.return_value = body


@pytest.mark.integration
@pytest.mark.api
class TestPlaygroundOutcome:
    @pytest.mark.parametrize(
        ("status_code", "headers", "body", "expected"),
        [
            # A warn or log hit: the gateway answers 200 and marks it.
            (200, TRIGGERED, None, (False, True)),
            (200, {"X-Agentcc-Guardrail-Triggered": "true"}, None, (False, True)),
            # Nothing triggered.
            (200, {}, None, (False, False)),
            (200, {"x-agentcc-guardrail-triggered": "false"}, None, (False, False)),
            # A 403 is blocked only when error.type is guardrail_error.
            (403, TRIGGERED, GUARDRAIL_BLOCK_BODY, (True, False)),
            (403, {}, GUARDRAIL_BLOCK_BODY, (True, False)),
            (403, {}, PERMISSION_DENIED_BODY, (False, False)),
            (403, TRIGGERED, PERMISSION_DENIED_BODY, (False, False)),
            (403, TRIGGERED, None, (False, False)),
            (403, TRIGGERED, {"error": "permission_denied"}, (False, False)),
            (403, TRIGGERED, ["permission_denied"], (False, False)),
            # Legacy block and warn statuses.
            (446, TRIGGERED, None, (True, False)),
            (246, {}, None, (False, True)),
            # Provider and service errors are not guardrail blocks or warnings.
            (502, TRIGGERED, None, (False, False)),
            (503, TRIGGERED, GUARDRAIL_UNAVAILABLE_BODY, (False, False)),
        ],
    )
    def test_reports_blocked_and_warned(
        self, auth_client, gateway_chat_post, status_code, headers, body, expected
    ):
        _set_gateway_response(gateway_chat_post, status_code, headers, body)
        response = _post_prompt(auth_client, "hello")
        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert (result["blocked"], result["warned"]) == expected

    def test_preserves_paired_403_bodies_and_distinguishes_guardrail_blocks(
        self, auth_client, gateway_chat_post
    ):
        _set_gateway_response(gateway_chat_post, 403, {}, PERMISSION_DENIED_BODY)
        permission = _post_prompt(auth_client, "hello", model="qa-unconfigured")
        assert permission.status_code == status.HTTP_200_OK, permission.json()
        permission_result = permission.json()["result"]
        assert permission_result["status_code"] == 403
        assert permission_result["body"] == PERMISSION_DENIED_BODY
        assert permission_result["blocked"] is False
        assert permission_result["warned"] is False

        _set_gateway_response(gateway_chat_post, 403, TRIGGERED, GUARDRAIL_BLOCK_BODY)
        guardrail = _post_prompt(auth_client, "hello", model="qa-unconfigured")
        assert guardrail.status_code == status.HTTP_200_OK, guardrail.json()
        guardrail_result = guardrail.json()["result"]
        assert guardrail_result["status_code"] == 403
        assert guardrail_result["body"] == GUARDRAIL_BLOCK_BODY
        assert guardrail_result["blocked"] is True
        assert guardrail_result["warned"] is False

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
