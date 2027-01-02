"""A failed model call is told in a sentence, without the provider's address.

Customers read "LLM error: Client error '401 Unauthorized' for url 'https://...'", on
Vertex with the operator's cloud project in it.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from ee.falcon_ai import model_errors as texts
from ee.falcon_ai.llm_client import ClaudeReplyError, EmptyStreamError
from ee.falcon_ai.model_errors import model_error_text, text_for_log
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    text,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
)
from ee.licensing.managed_ai import ManagedServiceError

ADDRESS = (
    "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/acme-prod-771"
    "/locations/us-central1/endpoints/openapi/chat/completions?key=AIzaSyA1234567890abcd"
)


def refused(status: int, body: str = "{}") -> httpx.HTTPStatusError:
    """As httpx words it."""
    request = httpx.Request("POST", ADDRESS)
    response = httpx.Response(status, text=body, request=request)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    assert "acme-prod-771" in str(caught.value)
    return caught.value


def amazon(code: str) -> Exception:
    exc = Exception(f"An error occurred ({code}) when calling arn:aws:bedrock:123456")
    exc.response = {"Error": {"Code": code}}
    return exc


def caused(exc: Exception, cause: Exception) -> Exception:
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("error", "told"),
    [
        (refused(401), texts.KEY_REFUSED),
        (refused(403), texts.KEY_REFUSED),
        (refused(400, '{"error": "API key not valid."}'), texts.KEY_REFUSED),
        (refused(404), texts.NOT_FOUND),
        (refused(400), texts.REFUSED),
        (refused(422), texts.REFUSED),
        (refused(402), texts.NO_CREDIT),
        (refused(429, '{"error": {"code": "insufficient_quota"}}'), texts.NO_CREDIT),
        (refused(429), texts.BUSY),
        (refused(529), texts.BUSY),
        (refused(408), texts.TIMED_OUT),
        (refused(504), texts.TIMED_OUT),
        (refused(500), texts.OUTAGE),
        (refused(503), texts.OUTAGE),
        (httpx.ReadTimeout("read " + ADDRESS), texts.TIMED_OUT),
        (TimeoutError(), texts.TIMED_OUT),
        (httpx.ConnectError("no route to " + ADDRESS), texts.OUTAGE),
        (httpx.RemoteProtocolError("peer closed"), texts.BROKE_OFF),
        (EmptyStreamError("empty"), texts.BROKE_OFF),
        (ClaudeReplyError("overloaded_error: Overloaded"), texts.BUSY),
        (ClaudeReplyError("api_error: " + ADDRESS), texts.OUTAGE),
        (ClaudeReplyError("The reply broke off before its end."), texts.BROKE_OFF),
        (
            caused(ClaudeReplyError("An error"), amazon("ThrottlingException")),
            texts.BUSY,
        ),
        (
            caused(RuntimeError("An error"), amazon("AccessDeniedException")),
            texts.KEY_REFUSED,
        ),
        (amazon("ResourceNotFoundException"), texts.NOT_FOUND),
        # As Amazon writes them inside a stream.
        (amazon("throttlingException"), texts.BUSY),
        (amazon("serviceUnavailableException"), texts.OUTAGE),
        (amazon("modelTimeoutException"), texts.TIMED_OUT),
        (amazon("SomethingNew"), texts.OTHER),
        (ManagedServiceError("RATE_LIMITED", ADDRESS), texts.BUSY),
        (ManagedServiceError("GATEWAY_TIMEOUT", ADDRESS), texts.TIMED_OUT),
        (ManagedServiceError("SERVICE_ERROR", ADDRESS), texts.OUTAGE),
        (ManagedServiceError("NO_ENTERPRISE_LICENSE", ADDRESS), texts.NO_LICENSE),
        (ManagedServiceError("SOMETHING_NEW", ADDRESS), texts.OTHER),
        (RuntimeError(ADDRESS), texts.OTHER),
    ],
)
def test_each_kind_of_failure_has_its_sentence(error, told):
    assert model_error_text(error) == told


def test_what_we_wrote_for_the_person_stays():
    said = "The selected model cannot read audio. Choose another model or leave it out."
    assert model_error_text(ProviderRequestRefusalError(said)) == said


def test_the_log_keeps_the_address_and_no_key():
    line = text_for_log(
        f"{ADDRESS} | body: Incorrect API key provided: sk-proj-abcdefgh12345678"
    )
    assert "acme-prod-771" in line
    assert "AIzaSyA1234567890abcd" not in line
    assert "sk-proj-abcdefgh12345678" not in line


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize(
    ("error", "told"),
    [
        (refused(404), texts.NOT_FOUND),
        (ManagedServiceError("RATE_LIMITED", "Managed AI rate limit"), texts.BUSY),
    ],
    ids=["own-provider", "managed"],
)
async def test_the_browser_gets_the_sentence(
    chat,  # noqa: F811
    engine,
    error,
    told,
    monkeypatch,
):
    from ee.falcon_ai import agent

    logged = []
    monkeypatch.setattr(
        agent.logger, "error", lambda event, **fields: logged.append((event, fields))
    )
    chat.engine = engine
    await chat.say("Hello", [error])
    frames = [e["data"] for e in await chat.events() if e["type"] == "error"]
    [said] = [d.get("error") or d.get("message") for d in frames]
    assert said.removesuffix(" Any text shown is partial.") == told
    if isinstance(error, httpx.HTTPStatusError):
        [(event, fields)] = [
            entry for entry in logged if entry[0] == "llm_stream_error"
        ]
        assert "acme-prod-771" in fields["error"]
        assert "AIza" not in str(fields)
    # And the chat goes on.
    await chat.say("Hello?", text("Hello!"))
    assert (await chat.replies())[-1].content == "Hello!"


def test_the_namespace_of_a_stream_error_is_no_answer():
    # A class that has a ``response`` of another kind is none of Amazon's.
    exc = Exception(ADDRESS)
    exc.response = SimpleNamespace(status_code=500)
    assert model_error_text(exc) == texts.OTHER
