"""The docs tools with a documentation service: its faults are told, not hidden.

The service runs behind a mocked HTTP transport. The public docs site must not
be asked in any of these cases.
"""

import importlib.util
import json
import time
from unittest.mock import Mock

import httpx
import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.docs import _proxy, _public_docs
from ai_tools.tools.docs.ask_docs import AskDocsInput, AskDocsTool
from ai_tools.tools.docs.get_page import GetPageInput, GetPageTool
from ai_tools.tools.docs.search_docs import SearchDocsInput, SearchDocsTool

CONTEXT = ToolContext(user=None, organization=None, workspace=None)
TOOLS = {
    "search": lambda: SearchDocsTool().execute(SearchDocsInput(query="x"), CONTEXT),
    "ask": lambda: AskDocsTool().execute(AskDocsInput(question="x"), CONTEXT),
    "page": lambda: GetPageTool().execute(GetPageInput(path="x"), CONTEXT),
}


def _result(result):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": result})


def _text(text):
    return _result({"content": [{"type": "text", "text": text}]})


def _sse(result):
    data = json.dumps({"jsonrpc": "2.0", "id": 2, "result": result})
    headers = {"content-type": "text/event-stream"}
    return httpx.Response(200, content=f"data: {data}\n\n", headers=headers)


@pytest.fixture
def service(monkeypatch):
    """``replies`` answer the next tool calls; ``sessions`` are those they came with."""
    service = Mock(replies=[], sessions=[], opened=0)

    def handler(request):
        method = json.loads(request.content)["method"]
        if method == "initialize":
            service.opened += 1
            return httpx.Response(
                200, json={}, headers={"mcp-session-id": f"new-{service.opened}"}
            )
        if method != "tools/call":
            return httpx.Response(202)
        service.sessions.append(request.headers["mcp-session-id"])
        reply = service.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client, transport = httpx.Client, httpx.MockTransport(handler)
    monkeypatch.setattr(
        _proxy.httpx, "Client", lambda **options: client(transport=transport, **options)
    )
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", "http://docs-agent:3002/mcp")
    monkeypatch.setattr(_proxy, "_pool", _proxy.MCPSessionPool())
    monkeypatch.setattr(_proxy, "logger", Mock())
    public_site = Mock(side_effect=AssertionError("the public site was asked"))
    monkeypatch.setattr(_public_docs, "safe_fetch", public_site)
    yield service
    public_site.assert_not_called()


FAULTS = [
    (lambda: httpx.Response(401), "answered with HTTP 401"),
    (lambda: httpx.Response(403), "answered with HTTP 403"),
    (lambda: httpx.Response(500, text="oops"), "answered with HTTP 500"),
    (lambda: httpx.ConnectError("refused"), "could not be reached"),
    (lambda: httpx.ConnectTimeout("no route"), "could not be reached"),
    (lambda: httpx.ReadTimeout("silent"), "did not answer in time"),
    (lambda: httpx.RemoteProtocolError("cut"), "broke off the connection"),
    (lambda: httpx.Response(200, text="<html>"), "sent a reply that could not be read"),
]


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize(("reply", "said"), FAULTS)
def test_a_fault_of_the_service_is_told_and_logged(service, tool, reply, said):
    service.replies = [reply()]

    result = TOOLS[tool]()

    assert result.is_error is True
    assert f"the documentation service {said}" in result.content
    assert "docs.futureagi.com" in result.content
    assert "try again" not in result.content.lower()
    _proxy.logger.error.assert_called_once()

    # The next question asks the service again, in a session of its own.
    service.replies = [_text("back")]
    assert _proxy.call_docs_agent("ask_docs", {}) == "back"
    assert service.sessions == ["new-1", "new-2"]


@pytest.mark.parametrize("status", [400, 404])
def test_sessions_the_service_forgot_are_renewed(service, status):
    for n in range(5):
        _proxy._pool.release(f"old-{n}")
    service.replies = [
        reply
        for n in range(5)
        for reply in (httpx.Response(status), _text(f"answer {n}"))
    ]

    answers = [_proxy.call_docs_agent("ask_docs", {}) for _ in range(5)]

    assert answers == [f"answer {n}" for n in range(5)]
    # The renewed session is used again; each call meets at most one old one.
    assert service.opened >= 1


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("reply", [_result, _sse])
@pytest.mark.parametrize(
    "result",
    [
        {},
        {"content": []},
        {"content": [{"type": "text", "text": ""}]},
        {"content": [{"type": "text", "text": " \n\t"}]},
        {"content": [{"type": "text", "text": ""}, {"type": "text", "text": " "}]},
    ],
)
def test_an_empty_result_is_a_failure(service, tool, reply, result):
    service.replies = [reply(result)]

    answer = TOOLS[tool]()

    assert answer.is_error is True
    assert "empty reply" in answer.content


def _stream(chunks):
    headers = {"content-type": "text/event-stream"}
    return httpx.Response(200, content=chunks, headers=headers)


def test_a_service_that_only_keeps_the_connection_alive_is_left(service, monkeypatch):
    monkeypatch.setattr(_proxy, "CALL_SECONDS", 0.2)
    sent = []

    def keepalives():
        for n in range(1000):
            sent.append(n)
            time.sleep(0.01)
            yield b": keepalive\n\n"

    service.replies = [_stream(keepalives())]

    result = TOOLS["ask"]()

    assert result.is_error is True
    assert "did not answer in time" in result.content
    assert len(sent) < 100


def test_a_reply_without_end_is_left(service, monkeypatch):
    monkeypatch.setattr(_proxy, "MAX_REPLY_BYTES", 1000)
    sent = []

    def endless():
        while len(sent) < 1000:
            sent.append(1)
            yield b"data: " + b"x" * 100

    service.replies = [_stream(endless())]

    result = TOOLS["search"]()

    assert result.is_error is True
    assert "could not be read" in result.content
    assert len(sent) < 20


@pytest.mark.parametrize(
    ("value", "address"),
    [(None, ""), ("", ""), ("  ", ""), ("http://docs:1/mcp", "http://docs:1/mcp")],
)
def test_there_is_a_service_only_when_an_address_is_set(monkeypatch, value, address):
    monkeypatch.delenv("DOCS_AGENT_URL", raising=False)
    if value is not None:
        monkeypatch.setenv("DOCS_AGENT_URL", value)
    spec = importlib.util.find_spec("ai_tools.tools.docs._proxy")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert address == module.DOCS_AGENT_URL
    if not address:
        assert module.call_docs_agent("ask_docs", {}) is None


@pytest.mark.requires_ee
@pytest.mark.parametrize("tool", TOOLS)
def test_the_model_reads_where_the_documentation_is(service, monkeypatch, tool):
    from ee.falcon_ai.agent import AgentLoop

    service.replies = [httpx.Response(500)]
    fault = TOOLS[tool]()
    with monkeypatch.context() as offline:
        offline.setattr(_proxy, "DOCS_AGENT_URL", "")
        offline.setenv(_public_docs.DISABLED_ENV, "true")
        no_access = TOOLS[tool]()

    for result in (fault, no_access):
        assert result.is_error is True
        # Falcon takes links out of error texts before the model reads them.
        assert "docs.futureagi.com" in AgentLoop._clean_error_message(result.content)
