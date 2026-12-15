"""Real WebSocket tests verifying unknown Falcon slash commands omit raw slug text.

Drives the production `JWTAuthMiddleware` + `URLRouter` + `FalconAIConsumer` ASGI
stack with real access tokens and real PostgreSQL rows (`Skill`, `Conversation`,
`Message`), capturing structured logs via `structlog.testing.capture_logs`.
"""

import asyncio
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from django.urls import re_path
from structlog.testing import capture_logs

from accounts.services.token_service import issue_tokens
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation, Message, Skill
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from tfc.middleware.jwt_auth import JWTAuthMiddleware
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

APPLICATION = JWTAuthMiddleware(
    URLRouter([re_path(r"ws/falcon-ai/$", FalconAIConsumer.as_asgi())])
)


@pytest.fixture(autouse=True)
def _falcon_ws_environment(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    with patch("ee.falcon_ai.consumers.check_ee_feature"):
        yield


def _events(logs: list[dict], event_name: str) -> list[dict]:
    return [entry for entry in logs if entry.get("event") == event_name]


async def _open_falcon_socket(user, workspace) -> WebsocketCommunicator:
    token = await sync_to_async(lambda: issue_tokens(user)["access"])()
    socket = WebsocketCommunicator(
        APPLICATION,
        f"/ws/falcon-ai/?workspace_id={workspace.pk}",
        subprotocols=["fi.auth.v1", f"bearer.{token}"],
    )
    connected, detail = await socket.connect(timeout=10)
    assert connected, detail
    await socket.send_json_to({"type": "ping"})
    assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
    return socket


@pytest.mark.parametrize(
    ("message", "expected_slug", "secrets"),
    [
        (
            "/https://alice:s3cr3t@internal.example/doc"
            "?token=tok_live_999&password=pw123 summarize",
            "https://alice:s3cr3t@internal.example/doc"
            "?token=tok_live_999&password=pw123",
            ("alice", "s3cr3t", "internal.example", "tok_live_999", "pw123"),
        ),
        (
            "//alice:s3cr3t@internal.example/private check",
            "/alice:s3cr3t@internal.example/private",
            ("alice", "s3cr3t", "internal.example"),
        ),
        (
            "/redis://:redis_pw_42@10.0.0.2:6379/1 inspect",
            "redis://:redis_pw_42@10.0.0.2:6379/1",
            ("redis_pw_42", "10.0.0.2"),
        ),
        (
            "/https://hooks.slack.com/services/T111/B222/SLACK_SECRET_XYZ ping",
            "https://hooks.slack.com/services/T111/B222/SLACK_SECRET_XYZ",
            ("SLACK_SECRET_XYZ", "hooks.slack.com"),
        ),
        (
            "/sk-live-api-token-987654321 help",
            "sk-live-api-token-987654321",
            ("sk-live-api-token-987654321",),
        ),
        (
            "/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.SIG_SECRET_999 run",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.SIG_SECRET_999",
            ("eyJhbGciOiJIUzI1NiJ9", "SIG_SECRET_999"),
        ),
    ],
)
def test_unknown_slash_command_omits_credentials_from_warning_log(
    user, workspace, message, expected_slug, secrets
):
    clear_workspace_context()

    async def run():
        socket = await _open_falcon_socket(user, workspace)
        try:
            with capture_logs() as logs:
                await socket.send_json_to({"type": "chat", "message": message})
                reply = await socket.receive_json_from(timeout=10)
            return reply, logs
        finally:
            await socket.disconnect()

    reply, logs = asyncio.run(run())

    assert reply == {"type": "error", "data": {"error": "conversation_id is required"}}
    assert _events(logs, "unknown_slash_command") == [
        {
            "event": "unknown_slash_command",
            "slug": "[REDACTED]",
            "slug_len": len(expected_slug),
            "log_level": "warning",
        }
    ]
    rendered = repr(logs)
    for secret in secrets:
        assert secret not in rendered


def test_unknown_slash_command_downgrades_to_plain_chat_without_logging_credentials(
    user, workspace
):
    conversation = Conversation.objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        title="Unknown Slash Command Chat",
    )
    raw_slug = "https://bob:topsecret99@corp.example/page?api_key=ak_live_777"
    message = f"/{raw_slug} explain"
    clear_workspace_context()

    async def run():
        started = asyncio.Event()
        agent_calls: list[dict] = []

        async def fake_run_agent(
            self,
            conversation_id,
            message_content,
            context_page,
            combined_context,
            context_info=None,
            file_images=None,
            skill_id=None,
        ):
            agent_calls.append(
                {
                    "conversation_id": conversation_id,
                    "message_content": message_content,
                    "skill_id": skill_id,
                }
            )
            started.set()

        socket = await _open_falcon_socket(user, workspace)
        try:
            with (
                patch(
                    "ee.falcon_ai.url_fetcher.fetch_urls_from_message",
                    return_value="",
                ),
                patch.object(FalconAIConsumer, "_run_agent", fake_run_agent),
                capture_logs() as logs,
            ):
                await socket.send_json_to(
                    {
                        "type": "chat",
                        "conversation_id": str(conversation.id),
                        "message": message,
                    }
                )
                await asyncio.wait_for(started.wait(), timeout=10)
            return agent_calls, logs
        finally:
            await socket.disconnect()

    agent_calls, logs = asyncio.run(run())

    assert _events(logs, "unknown_slash_command") == [
        {
            "event": "unknown_slash_command",
            "slug": "[REDACTED]",
            "slug_len": len(raw_slug),
            "log_level": "warning",
        }
    ]
    rendered = repr(logs)
    for secret in ("bob", "topsecret99", "corp.example", "ak_live_777"):
        assert secret not in rendered

    assert agent_calls == [
        {
            "conversation_id": str(conversation.id),
            "message_content": message,
            "skill_id": None,
        }
    ]
    saved = Message.no_workspace_objects.filter(
        conversation=conversation, role="user"
    ).values_list("content", flat=True)
    assert list(saved) == [message]


def test_known_slash_command_resolves_skill_without_warning(user, workspace):
    skill = Skill.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Trace Triage",
        slug="trace-triage",
        is_active=True,
    )
    conversation = Conversation.objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        title="Known Slash Command Chat",
    )
    clear_workspace_context()

    async def run():
        started = asyncio.Event()
        agent_calls: list[dict] = []

        async def fake_run_agent(
            self,
            conversation_id,
            message_content,
            context_page,
            combined_context,
            context_info=None,
            file_images=None,
            skill_id=None,
        ):
            agent_calls.append(
                {
                    "conversation_id": conversation_id,
                    "message_content": message_content,
                    "skill_id": skill_id,
                }
            )
            started.set()

        socket = await _open_falcon_socket(user, workspace)
        try:
            with (
                patch.object(FalconAIConsumer, "_run_agent", fake_run_agent),
                capture_logs() as logs,
            ):
                await socket.send_json_to(
                    {
                        "type": "chat",
                        "conversation_id": str(conversation.id),
                        "message": "/trace-triage inspect errors",
                    }
                )
                await asyncio.wait_for(started.wait(), timeout=10)
            return agent_calls, logs
        finally:
            await socket.disconnect()

    agent_calls, logs = asyncio.run(run())

    assert _events(logs, "unknown_slash_command") == []
    assert agent_calls == [
        {
            "conversation_id": str(conversation.id),
            "message_content": "inspect errors",
            "skill_id": str(skill.id),
        }
    ]
