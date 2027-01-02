"""Exercise the complete managed chain with real HTTPX response contexts."""

import asyncio
import json
import uuid
from contextlib import aclosing
from types import SimpleNamespace

import httpx
import pytest
from django.urls import get_resolver
from rest_framework.test import APIRequestFactory, force_authenticate

from ee.falcon_ai import views_quick_analysis
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.licensing import activation_client, managed_ai
from ee.usage.deployment import DeploymentMode
from ee.usage.schemas.events import CheckResult

CONTENT = {"choices": [{"delta": {"content": "Analysis"}, "finish_reason": None}]}
STOP = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
METADATA = {
    "choices": [],
    "usage": {"total_tokens": 5},
    "agentcc_metadata": {"cost": 0.25},
}
WHITESPACE = {"choices": [{"delta": {"content": " \n "}, "finish_reason": None}]}
QUICK_ANALYSIS_URL = "/falcon-ai/quick-analysis/"


class SSEBody(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False
        self.done = False
        self.stall = False
        self.malformed = False
        self.events = None
        self.truncated = False
        self.waiting = asyncio.Event()
        self.status = 200
        self.headers = {}

    async def __aiter__(self):
        if self.events is not None:
            for chunk in self.events:
                yield ("data: " + json.dumps(chunk) + "\n\n").encode()
            if self.truncated:
                # The connection ends before the gateway's terminator.
                return
            self.done = True
            yield b"data: [DONE]\n\n"
            return
        for chunk in (CONTENT, STOP):
            yield ("data: " + json.dumps(chunk) + "\n\n").encode()
        if self.stall:
            self.waiting.set()
            await asyncio.Event().wait()
        if self.malformed:
            yield b"data: not-json\n\n"
        yield ("data: " + json.dumps(METADATA) + "\n\n").encode()
        self.done = True
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


@pytest.fixture(params=[True, False], ids=["cloud", "licensed"])
def managed_transport(monkeypatch, request):
    body = SSEBody()
    clients = []
    # The routes load a client library that subclasses httpx.AsyncClient, so
    # they are loaded before the class is replaced.
    get_resolver().url_patterns  # noqa: B018
    real_client = httpx.AsyncClient

    def respond(req):
        return httpx.Response(body.status, headers=body.headers, stream=body)

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    monkeypatch.setattr(DeploymentMode, "is_cloud", lambda: request.param)
    monkeypatch.setattr(
        managed_ai,
        "_cloud_gateway_credentials",
        lambda: ("http://gateway.example.test", "synthetic-key"),
    )
    monkeypatch.setattr(
        activation_client,
        "get_service_token",
        lambda: activation_client.ServiceToken(
            "synthetic-token",
            "http://gateway.example.test",
            9999999999,
            ["falcon"],
            ["falcon_ai"],
            "enterprise",
        ),
    )
    return body, clients


@pytest.fixture
def falcon_allowed(monkeypatch):
    """The organization's plan includes Falcon AI and it has credit left.

    test_quick_analysis_access covers the plan and credit checks; the view
    tests here cover the managed transport behind them.
    """
    monkeypatch.setattr(
        views_quick_analysis,
        "check_ee_feature",
        lambda *_, **__: None,
    )
    monkeypatch.setattr(
        views_quick_analysis,
        "check_usage",
        lambda org_id, event_type: CheckResult(allowed=True),
    )


def assert_closed(body, clients):
    assert body.closed, "response must close before returning to the consumer"
    assert clients and all(client.is_closed for client in clients)


def test_quick_analysis_drains_metadata_before_loop_shutdown(
    managed_transport, monkeypatch
):
    body, clients = managed_transport
    client = FalconLLMClient()
    monkeypatch.setattr(views_quick_analysis, "FalconLLMClient", lambda: client)
    errors = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, ctx: errors.append(ctx)
        )
        result = await views_quick_analysis._run_analysis("Summarize this trace")
        assert result == "Analysis"
        assert body.done, "finish_reason is not the end of the SSE response"
        assert client._gateway_cost == 0.25
        assert_closed(body, clients)

    asyncio.run(run())
    assert not errors


@pytest.mark.parametrize(
    ("upstream", "expected", "retry_after"),
    [(429, 429, "12"), (500, 502, None)],
    ids=["rate-limited", "service-error"],
)
def test_quick_analysis_reports_managed_rate_limit_with_retry_after(
    managed_transport, falcon_allowed, upstream, expected, retry_after
):
    body, _ = managed_transport
    body.status = upstream
    body.headers = {"Retry-After": "12"}
    request = APIRequestFactory().post(
        "/quick-analysis/", {"prompt": "Summarize this trace."}, format="json"
    )
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    request.organization = SimpleNamespace(id=uuid.uuid4())

    response = views_quick_analysis.QuickAnalysisView.as_view()(request)

    assert response.status_code == expected
    assert response.get("Retry-After") == retry_after


@pytest.mark.parametrize("retry", [False, True])
def test_explicit_close_releases_nested_streams_before_loop_shutdown(
    managed_transport, retry
):
    body, clients = managed_transport
    errors = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, ctx: errors.append(ctx)
        )
        client = FalconLLMClient()
        factory = client.stream_with_retry if retry else client.stream_completion
        async with aclosing(factory([])) as stream:
            assert await anext(stream) == CONTENT
        assert_closed(body, clients)
        assert not body.done

    asyncio.run(run())
    assert not errors


def test_cancellation_closes_managed_response(managed_transport):
    body, clients = managed_transport
    body.stall = True

    async def run():
        async def consume():
            async with aclosing(FalconLLMClient().stream_with_retry([])) as stream:
                async for _ in stream:
                    pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(body.waiting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert_closed(body, clients)

    asyncio.run(run())


def test_malformed_sse_closes_response_and_propagates(managed_transport):
    body, clients = managed_transport
    body.malformed = True

    async def run():
        with pytest.raises(json.JSONDecodeError):
            await views_quick_analysis._run_analysis("Summarize")
        assert_closed(body, clients)

    asyncio.run(run())


def test_quick_analysis_deadline_cancels_stalled_trailing_stream(
    managed_transport, monkeypatch
):
    body, clients = managed_transport
    body.stall = True

    async def run():
        deadline = asyncio.timeout(None)
        deadlines = []

        def analysis_timeout(seconds):
            deadlines.append(seconds)
            return deadline

        monkeypatch.setattr(views_quick_analysis.asyncio, "timeout", analysis_timeout)
        task = asyncio.create_task(views_quick_analysis._run_analysis("Summarize"))
        await body.waiting.wait()
        deadline.reschedule(asyncio.get_running_loop().time())
        with pytest.raises(TimeoutError):
            await task
        assert_closed(body, clients)
        assert deadline.expired()
        assert deadlines == [45]

    asyncio.run(asyncio.wait_for(run(), timeout=2))


# The self-hosted variant is gated by license middleware before the view runs;
# the transport behaviour under test is the same in both modes.
@pytest.mark.django_db
@pytest.mark.parametrize("managed_transport", [True], ids=["cloud"], indirect=True)
@pytest.mark.parametrize(
    "events",
    [[], [METADATA], [WHITESPACE, STOP, METADATA]],
    ids=["terminator-only", "metadata-only", "whitespace-only"],
)
def test_quick_analysis_endpoint_fails_when_stream_has_no_text(
    auth_client, managed_transport, falcon_allowed, events
):
    body, clients = managed_transport
    body.events = events

    resp = auth_client.post(
        QUICK_ANALYSIS_URL, {"prompt": "Summarize this trace."}, format="json"
    )

    assert resp.status_code == 502
    assert body.done, "the stream must drain through [DONE] before failing"
    assert_closed(body, clients)


@pytest.mark.django_db
@pytest.mark.parametrize("managed_transport", [True], ids=["cloud"], indirect=True)
def test_quick_analysis_endpoint_returns_text_followed_by_metadata(
    auth_client, managed_transport, falcon_allowed
):
    body, clients = managed_transport
    # A reply that reaches [DONE] is complete even when no chunk carries a
    # finish reason, as some upstreams send it.
    body.events = [CONTENT, METADATA]

    resp = auth_client.post(
        QUICK_ANALYSIS_URL, {"prompt": "Summarize this trace."}, format="json"
    )

    assert resp.status_code == 200
    assert resp.data == {"status": True, "result": "Analysis"}
    assert body.done, "the stream must drain through [DONE]"
    assert_closed(body, clients)


@pytest.mark.django_db
@pytest.mark.parametrize("managed_transport", [True], ids=["cloud"], indirect=True)
@pytest.mark.parametrize(
    "events", [[CONTENT], [CONTENT, STOP]], ids=["no-finish-reason", "finish-reason"]
)
def test_quick_analysis_endpoint_fails_when_stream_ends_before_done(
    auth_client, managed_transport, falcon_allowed, events
):
    body, clients = managed_transport
    body.events = events
    body.truncated = True

    resp = auth_client.post(
        QUICK_ANALYSIS_URL, {"prompt": "Summarize this trace."}, format="json"
    )

    assert resp.status_code == 502
    assert not body.done
    assert_closed(body, clients)
