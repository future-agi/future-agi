"""Direct drawer starts use the authenticated socket and a durable terminal log."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote
from uuid import UUID

import pytest
from channels.db import database_sync_to_async
from channels.routing import URLRouter

from accounts.services.token_service import issue_tokens
from ee.usage.models.usage import APICallLog
from model_hub.utils import async_generate_prompt_runner, async_improve_prompt_runner
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.routing import websocket_urlpatterns
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["generate", "improve"])
@pytest.mark.parametrize("stop", [False, True], ids=["done", "uncertain-stop"])
def test_direct_terminal_matches_committed_log(
    user, workspace, settings, monkeypatch, kind, stop
):
    settings.PROMPT_JOB_DELIVERY_V1 = False
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }
    token = issue_tokens(user)["access"]
    # Local doubles at the external boundaries. Token auth, membership, the
    # socket, runner, log lock/commit and terminal publication are all real.
    emit = Mock()
    monkeypatch.setattr("ee.usage.services.emitter.emit", emit)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.check_ee_feature",
        lambda *_args, **_kw: None,
    )

    def admit(organization, call_type, *, config, source, workspace):
        return APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            cost=0,
            config=config,
            source=source,
            status=APICallStatusChoices.PROCESSING.value,
        )

    monkeypatch.setattr(
        "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request", admit
    )
    # Tokenizer asset downloads are not part of this socket/log test.
    monkeypatch.setattr("ee.usage.utils.usage_entries.count_text_tokens", len)
    entered, release = asyncio.Event(), asyncio.Event()

    class LocalGenerator:
        async def stage(self, *, ws_manager, **kwargs):
            job = getattr(ws_manager, "direct_job", None)
            if job is not None:
                job.calls.append(
                    {
                        "ordinal": 1,
                        "model": "local-stub",
                        "actual_cost": None if stop else "0.01",
                    }
                )
            entered.set()
            await release.wait()
            return "Final synthetic prompt"

        _generate_prompt_async = _improve_prompt_async = stage

    runner = (
        async_generate_prompt_runner
        if kind == "generate"
        else async_improve_prompt_runner
    )
    monkeypatch.setattr(runner, "PromptGenerator", LocalGenerator)
    field = "generation_id" if kind == "generate" else "improve_id"
    payload = (
        {"statement": "Synthetic input"}
        if kind == "generate"
        else {
            "existing_prompt": "Synthetic input",
            "improvement_requirements": "Clarify it",
        }
    )

    async def run():
        socket = WebsocketCommunicator(
            JWTAuthMiddleware(URLRouter(websocket_urlpatterns)),
            f"/ws/prompt-stream/?workspace_id={workspace.pk}",
            subprotocols=[AUTH_PROTOCOL, "bearer." + quote(token, safe="")],
        )
        assert (await socket.connect())[0]
        try:
            await socket.send_json_to({"type": f"{kind}_prompt", **payload})
            started = await socket.receive_json_from(timeout=10)
            assert started["type"] == "execution_started"
            job_id = started[field]
            log_id = UUID(job_id.removeprefix(f"{kind}_"))
            # Admission precedes execution_started and fixes the identity used
            # for duplicate settlement, including when no state Redis exists.
            log = await database_sync_to_async(APICallLog.objects.get)(log_id=log_id)
            assert log.status == APICallStatusChoices.PROCESSING.value
            assert log.workspace_id == workspace.pk
            await asyncio.wait_for(entered.wait(), timeout=10)
            if stop:
                await socket.send_json_to(
                    {"type": f"stop_{kind}_prompt", field: job_id}
                )
            else:
                release.set()
            terminal = await socket.receive_json_from(timeout=10)
            assert terminal[field] == job_id
            assert terminal["session_uuid"] == started["session_uuid"]
            assert terminal["status"] == ("stopped" if stop else "completed")
            await database_sync_to_async(log.refresh_from_db)()
            config = (
                json.loads(log.config) if isinstance(log.config, str) else log.config
            )
            if stop:
                assert terminal["type"] == "error"
                assert terminal["code"] == "prompt_job_stopped"
                assert terminal["message"] == "Prompt run stopped"
                assert "chunk" not in terminal and "prompt" not in terminal
                assert log.status == APICallStatusChoices.ERROR.value
                assert config["outcome"] == "stopped_unresolved"
                emit.assert_not_called()
            else:
                # Cached drawers use the final activity; current clients can
                # use the canonical completion. Both must follow settlement.
                assert terminal["chunk"] == "Final synthetic prompt"
                completed = await socket.receive_json_from(timeout=10)
                assert completed["status"] == "completed"
                assert completed[field] == job_id
                assert completed["session_uuid"] == started["session_uuid"]
                assert completed["prompt"] == "Final synthetic prompt"
                assert log.status == APICallStatusChoices.SUCCESS.value
                assert config["outcome"] == "done"
                emit.assert_called_once()
        finally:
            release.set()
            await socket.disconnect()

    asyncio.run(run())
