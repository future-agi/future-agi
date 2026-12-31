"""Async model proxy view, disconnect-safe metering, OpenAPI, and lifecycle tests."""

import asyncio
import json
import runpy
import threading
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIHandler
from django.urls import path
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator

from simulate.models import AgentFixRun
from simulate.selectors.agent_fix import committed_usd
from simulate.services import agent_fix_models
from simulate.services.hosted_harness import hash_secret
from simulate.tests.test_agent_fix_api import (
    ENGINE,
    ENGINE_MODEL,
    PLATFORM_KEY,
    TOKEN,
    _billed,
)
from simulate.tests.test_agent_fix_services import _fix_run
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    source_run as source_run,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage,
)
from simulate.views.agent_fix import AgentFixModelView

pytestmark = pytest.mark.django_db(transaction=True)


def _create_armed_run(
    base_run,
    *,
    expires_in: timedelta = timedelta(hours=1),
    token: str = TOKEN,
    **overrides,
) -> AgentFixRun:
    fix_run = _fix_run(base_run, **overrides)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        token_hash=hash_secret(token),
        token_expires_at=timezone.now() + expires_in,
    )
    fix_run.refresh_from_db()
    return fix_run


def _payload(**extra) -> bytes:
    return json.dumps({"model": ENGINE_MODEL, "messages": [], **extra}).encode()


def _auth_headers(token: str | None = TOKEN) -> dict[str, str]:
    headers = {"Accept": "*/*"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


@pytest.fixture
def gateway(settings, monkeypatch):
    settings.AGENT_FIX_ENGINE_MODELS = [ENGINE_MODEL]
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", PLATFORM_KEY)
    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://gateway.internal:8080/")
    reply = httpx.Response(
        200,
        json={"choices": [{"message": {"content": "diagnosis"}}]},
        headers={"x-agentcc-cost": "0.0123", "x-agentcc-request-id": "req-async-1"},
    )
    with patch.object(
        httpx.AsyncClient,
        "post",
        new_callable=AsyncMock,
        return_value=reply,
    ) as post:
        yield post


@pytest.fixture
def billed(monkeypatch):
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr("simulate.services.agent_fix_models.is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    return events


async def test_view_is_async_and_serves_authenticated_async_client(
    async_client, source_run, gateway, billed
):
    assert AgentFixModelView.view_is_async is True
    assert asyncio.iscoroutinefunction(AgentFixModelView.as_view()) is True

    fix_run = await sync_to_async(_create_armed_run)(source_run)
    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(),
    )

    assert response.status_code == 200, response.content
    assert response.json() == {"choices": [{"message": {"content": "diagnosis"}}]}
    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert fix_run.spent_usd == _billed(Decimal("0.0123"))
    assert await sync_to_async(committed_usd)(fix_run) == fix_run.spent_usd
    assert len(billed) == 1


PROPOSER = "openai/gpt-6.1-sol"


def _pin_proposer(fix_run: AgentFixRun, proposer: str) -> None:
    request = dict(fix_run.request)
    request["proposer_model"] = proposer
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(request=request)
    fix_run.refresh_from_db()


@pytest.mark.parametrize(
    ("engine_models", "expected"),
    [
        ([ENGINE_MODEL, PROPOSER], PROPOSER),
        # Taken off the engine list after launch: the engine's own choice stands.
        ([ENGINE_MODEL], ENGINE_MODEL),
    ],
    ids=["routed", "proposer-delisted"],
)
async def test_pinned_proposer_answers_every_engine_call(
    async_client, source_run, gateway, billed, settings, engine_models, expected
):
    settings.AGENT_FIX_ENGINE_MODELS = engine_models
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    await sync_to_async(_pin_proposer)(fix_run, PROPOSER)

    # The engine asks for its own planner model; the Epoch was launched with PROPOSER.
    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(),
    )

    assert response.status_code == 200, response.content
    sent = json.loads(gateway.await_args.kwargs["content"])
    assert sent["model"] == expected
    assert len(billed) == 1
    assert billed[0].properties["model"] == expected


async def test_no_proposer_keeps_the_engine_model(
    async_client, source_run, gateway, billed, settings
):
    settings.AGENT_FIX_ENGINE_MODELS = [ENGINE_MODEL, PROPOSER]
    fix_run = await sync_to_async(_create_armed_run)(source_run)

    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(),
    )

    assert response.status_code == 200, response.content
    assert json.loads(gateway.await_args.kwargs["content"])["model"] == ENGINE_MODEL


@pytest.mark.parametrize(
    ("token", "expires_in", "expected_error"),
    [
        (None, timedelta(hours=1), "authentication_required"),
        ("wrong-token", timedelta(hours=1), "authentication_invalid"),
        (TOKEN, timedelta(seconds=-1), "authentication_expired"),
    ],
    ids=["missing", "wrong", "expired"],
)
async def test_async_auth_rejections_return_401_without_gateway_call(
    async_client, source_run, gateway, token, expires_in, expected_error
):
    fix_run = await sync_to_async(_create_armed_run)(source_run, expires_in=expires_in)
    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(token),
    )

    assert response.status_code == 401
    assert response.json()["error"] == expected_error
    gateway.assert_not_awaited()


def test_openapi_schema_includes_agent_fix_model_view():
    generator = OpenAPISchemaGenerator(
        info=openapi.Info(title="Simulate", default_version="v1"),
        url="http://localhost:8000/",
        patterns=[
            path(
                "simulate/api/agent-fix-engine/<uuid:pk>/v1/chat/completions",
                AgentFixModelView.as_view(),
                name="agent-fix-engine-model",
            ),
            path("health/", AgentFixModelView.as_view(), name="health-anchor"),
        ],
    )
    schema = generator.get_schema(request=None, public=True)
    route = "/simulate/api/agent-fix-engine/{id}/v1/chat/completions"
    assert route in schema["paths"]
    operation = schema["paths"][route]["post"]
    assert (
        operation["operationId"]
        == "simulate_api_agent-fix-engine_v1_chat_completions_create"
    )
    assert operation["x-runtime-request-validation"] is True

    swagger_path = (
        Path(__file__).resolve().parents[3]
        / "api_contracts"
        / "openapi"
        / "swagger.json"
    )
    committed = json.loads(swagger_path.read_text())["paths"][route]["post"]
    assert operation["operationId"] == committed["operationId"]
    assert list(operation["responses"].keys()) == list(committed["responses"].keys())


async def test_cancel_mid_gateway_call_releases_hold_and_never_bills(
    source_run, gateway, billed
):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    in_flight = asyncio.Event()

    async def stall(*args, **kwargs):
        in_flight.set()
        await asyncio.Future()

    gateway.side_effect = stall
    task = asyncio.create_task(agent_fix_models.async_complete(fix_run, _payload()))
    await in_flight.wait()

    held_during_call = await sync_to_async(committed_usd)(fix_run)
    assert held_during_call > 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert "model_held_usd" not in (fix_run.engine_notes or {})
    assert await sync_to_async(committed_usd)(fix_run) == 0
    assert fix_run.spent_usd == 0
    assert billed == []


async def test_asgi_client_disconnect_aborts_gateway_and_releases_hold(
    source_run, gateway, billed
):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    in_flight = asyncio.Event()
    trigger_disconnect = asyncio.Event()
    gateway_cancelled = False

    async def stall(*args, **kwargs):
        nonlocal gateway_cancelled
        in_flight.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            gateway_cancelled = True
            raise

    gateway.side_effect = stall

    body = _payload()
    called = 0

    async def receive():
        nonlocal called
        called += 1
        if called == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        await trigger_disconnect.wait()
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        "raw_path": f"{ENGINE}/{fix_run.id}/v1/chat/completions".encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {TOKEN}".encode()),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    handler = ASGIHandler()
    request_task = asyncio.create_task(handler(scope, receive, send))
    await in_flight.wait()
    assert await sync_to_async(committed_usd)(fix_run) > 0

    trigger_disconnect.set()
    await request_task

    assert gateway_cancelled is True
    assert sent == []
    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert await sync_to_async(committed_usd)(fix_run) == 0
    assert fix_run.spent_usd == 0
    assert billed == []


async def test_cancel_during_metering_is_shielded_and_completes_settlement(
    source_run, gateway, billed, monkeypatch
):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    meter_started = threading.Event()
    allow_meter_finish = threading.Event()
    original_meter = agent_fix_models._meter

    def blocking_meter(*args, **kwargs):
        meter_started.set()
        assert allow_meter_finish.wait(timeout=5.0)
        return original_meter(*args, **kwargs)

    monkeypatch.setattr(agent_fix_models, "_meter", blocking_meter)

    task = asyncio.create_task(agent_fix_models.async_complete(fix_run, _payload()))
    while not meter_started.is_set():
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    allow_meter_finish.set()
    # Let the shielded background _meter task settle and commit.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        await sync_to_async(fix_run.refresh_from_db)()
        if not (fix_run.engine_notes or {}).get("model_holds"):
            break
        await asyncio.sleep(0.01)

    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert fix_run.spent_usd == _billed(Decimal("0.0123"))
    assert await sync_to_async(committed_usd)(fix_run) == fix_run.spent_usd
    assert len(billed) == 1


async def test_gateway_timeout_releases_hold_and_returns_502(
    async_client, source_run, gateway, billed
):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    gateway.side_effect = httpx.ReadTimeout("upstream timed out")

    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(),
    )

    assert response.status_code == 502
    assert response.json()["error"] == "fix_model_gateway_unreachable"
    assert response.json()["retryable"] is True
    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert await sync_to_async(committed_usd)(fix_run) == 0
    assert fix_run.spent_usd == 0
    assert billed == []


async def test_unexpected_base_exception_releases_hold(source_run, gateway, billed):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    gateway.side_effect = httpx.DecodingError("corrupt upstream payload")

    with pytest.raises(httpx.DecodingError):
        await agent_fix_models.async_complete(fix_run, _payload())

    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert await sync_to_async(committed_usd)(fix_run) == 0
    assert fix_run.spent_usd == 0
    assert billed == []


async def test_budget_exceeded_refuses_402_without_calling_gateway(
    async_client, source_run, gateway
):
    fix_run = await sync_to_async(_create_armed_run)(source_run, spent_usd=Decimal("5"))

    response = await async_client.post(
        f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        data=_payload(),
        content_type="application/json",
        headers=_auth_headers(),
    )

    assert response.status_code == 402
    assert response.json()["error"] == "fix_budget_exhausted"
    gateway.assert_not_awaited()


async def test_concurrent_slow_completions_run_without_serializing(
    source_run, gateway, billed
):
    fix_run = await sync_to_async(_create_armed_run)(source_run, budget_usd=5.0)
    concurrency = 15
    body = _payload(max_tokens=32)
    entered = 0
    all_entered = asyncio.Event()

    async def slow_reply(*args, **kwargs):
        nonlocal entered
        entered += 1
        if entered == concurrency:
            all_entered.set()
        # Allow xdist/Postgres contention while all 15 holds reach the stub;
        # any serialization across gateway calls still deadlocks the barrier.
        await asyncio.wait_for(all_entered.wait(), timeout=30.0)
        return httpx.Response(
            200,
            json={"ok": True},
            headers={"x-agentcc-cost": "0.0001"},
        )

    gateway.side_effect = slow_reply
    handler = ASGIHandler()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"{ENGINE}/{fix_run.id}/v1/chat/completions",
        "raw_path": f"{ENGINE}/{fix_run.id}/v1/chat/completions".encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {TOKEN}".encode()),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    async def call_one() -> int:
        called = 0
        sent = []
        done = asyncio.Event()

        async def receive():
            nonlocal called
            called += 1
            if called == 1:
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        try:
            await handler(scope, receive, send)
        finally:
            done.set()
        return sent[0]["status"]

    statuses = await asyncio.gather(*(call_one() for _ in range(concurrency)))

    assert entered == concurrency
    assert statuses == [200] * concurrency
    await sync_to_async(fix_run.refresh_from_db)()
    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert await sync_to_async(committed_usd)(fix_run) == fix_run.spent_usd
    assert len(billed) == concurrency


async def test_shared_async_client_bounds_and_lifespan_shutdown(settings, monkeypatch):
    settings.AGENT_FIX_MODEL_TIMEOUT_SECONDS = 900
    await agent_fix_models.close_async_clients()

    first = agent_fix_models._get_async_client()
    second = agent_fix_models._get_async_client()
    assert first is second
    assert not first.is_closed
    pool = first._transport._pool
    assert pool._max_connections == 500
    assert pool._max_keepalive_connections == 100
    assert first.timeout.read == 900.0

    # Execute tfc/asgi.py with OTel/URL warm-up stubbed (same isolation as
    # test_asgi_embedded_worker) so pytest workers are not instrumented globally.
    monkeypatch.setattr("tfc.telemetry.init_telemetry", lambda *, component: None)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: object())
    monkeypatch.setattr("tfc.asgi_startup.warm_http_urlconf", lambda: 0)
    monkeypatch.setattr("tfc.asgi_startup.warm_migration_modules", lambda: 0)
    module = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "tfc" / "asgi.py")
    )
    namespace = module["lifespan_handler"].__globals__
    namespace["get_embedded_worker"] = lambda: None
    namespace["_get_mcp_starlette_app"] = lambda: None

    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
    sent = []

    async def receive():
        return next(messages)

    async def send(msg):
        sent.append(msg)

    await module["lifespan_handler"]({"type": "lifespan"}, receive, send)
    assert sent == [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.shutdown.complete"},
    ]
    assert first.is_closed is True


async def test_cancel_during_reserve_releases_committed_hold(
    source_run, gateway, billed, monkeypatch
):
    fix_run = await sync_to_async(_create_armed_run)(source_run)
    reserve_committed = threading.Event()
    allow_reserve_return = threading.Event()
    original_reserve = agent_fix_models._reserve_call

    def blocking_reserve(*args, **kwargs):
        result = original_reserve(*args, **kwargs)
        reserve_committed.set()
        assert allow_reserve_return.wait(timeout=5.0)
        return result

    monkeypatch.setattr(agent_fix_models, "_reserve_call", blocking_reserve)

    task = asyncio.create_task(agent_fix_models.async_complete(fix_run, _payload()))
    deadline = time.monotonic() + 5.0
    while not reserve_committed.is_set():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)

    assert await sync_to_async(committed_usd)(fix_run) > 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    allow_reserve_return.set()
    loop = asyncio.get_running_loop()
    cleanup_deadline = time.monotonic() + 5.0
    while True:
        pending = [
            t for t in list(agent_fix_models._BACKGROUND_TASKS) if t.get_loop() is loop
        ]
        if pending:
            await asyncio.gather(*pending)
            continue
        await sync_to_async(fix_run.refresh_from_db)()
        if not (fix_run.engine_notes or {}).get("model_holds"):
            break
        assert time.monotonic() < cleanup_deadline
        await asyncio.sleep(0.01)

    assert not (fix_run.engine_notes or {}).get("model_holds")
    assert "model_held_usd" not in (fix_run.engine_notes or {})
    assert await sync_to_async(committed_usd)(fix_run) == 0
    assert fix_run.spent_usd == 0
    assert billed == []
    gateway.assert_not_awaited()
