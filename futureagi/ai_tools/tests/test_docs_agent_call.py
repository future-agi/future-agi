"""The call to the documentation service: its faults, its time, and nobody there.

The service is a real server on this machine, so connections, timeouts and
broken replies are real. The public docs site must not be asked in any of these
cases but the last ones: a fault of the service is not hidden behind it.
"""

import importlib.util
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import httpcore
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


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """No session, no memory of an unreachable service, and no public site."""
    monkeypatch.setattr(_proxy, "_pool", _proxy.MCPSessionPool())
    monkeypatch.setattr(_proxy, "_next_try", 0.0)
    monkeypatch.setattr(_proxy, "logger", Mock())
    monkeypatch.setattr(_public_docs, "_index", _public_docs._PageIndex())
    site = Mock(side_effect=ValueError("no route"))
    monkeypatch.setattr(_public_docs, "safe_fetch", site)
    return site


@pytest.fixture
def service(monkeypatch):
    """A documentation service whose ``tools/call`` answers what a test sets."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.methods.append(body["method"])
            if body["method"] == "initialize":
                sessions = server.methods.count("initialize")
                self.reply(200, b"{}", session=f"session-{sessions}")
            elif body["method"] == "tools/call":
                server.sessions.append(self.headers["mcp-session-id"])
                self.reply(*server.replies.pop(0))
            else:
                self.reply(202, b"")

        def reply(self, status, body, session=None):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if session:
                self.send_header("mcp-session-id", session)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.methods, server.sessions, server.replies = [], [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/mcp"
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", url)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def raw_service(monkeypatch):
    """Accepts a connection and leaves it to ``behave(connection, stop)``."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", url)

    def start(behave):
        def serve():
            try:
                connection, _ = listener.accept()
                with connection:
                    behave(connection, stop)
            except OSError:
                pass  # the client went away, as it should

        threading.Thread(target=serve, daemon=True).start()

    yield start
    stop.set()
    listener.close()


def _text(text):
    result = {"content": [{"type": "text", "text": text}]}
    return json.dumps({"jsonrpc": "2.0", "id": 2, "result": result}).encode()


def test_a_session_is_kept_and_replaced_when_it_has_expired(service):
    service.replies = [(200, _text("one")), (400, b"{}"), (200, _text("two"))]

    assert _proxy.call_docs_agent("ask_docs", {}) == "one"
    assert _proxy.call_docs_agent("ask_docs", {}) == "two"
    assert service.sessions == ["session-1", "session-1", "session-2"]


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize(
    ("reply", "said"),
    [
        ((401, b"{}"), "answered with HTTP 401"),
        ((403, b"{}"), "answered with HTTP 403"),
        ((500, b"oops"), "answered with HTTP 500"),
        ((503, b""), "answered with HTTP 503"),
        ((200, b"<html>busy</html>"), "sent a reply that could not be read"),
        ((200, _text("")[:-9]), "sent a reply that could not be read"),
    ],
)
def test_a_fault_of_the_service_is_told_and_not_hidden(
    service, fresh, tool, reply, said
):
    service.replies = [reply]

    result = TOOLS[tool]()

    assert result.is_error is True
    assert f"the documentation service {said}" in result.content
    assert "docs.futureagi.com" in result.content
    assert "try again" not in result.content.lower()
    fresh.assert_not_called()
    # The service is there, so the next question asks it again.
    service.replies = [(200, _text("back"))]
    assert _proxy.call_docs_agent("ask_docs", {}) == "back"


def test_a_dropped_connection_is_a_fault(raw_service, fresh):
    raw_service(lambda connection, stop: connection.recv(1))

    result = TOOLS["search"]()

    assert result.is_error is True
    assert "broke off the connection" in result.content
    fresh.assert_not_called()


def _silent(connection, stop):
    stop.wait(20)


def _one_byte_at_a_time(connection, stop):
    connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    while not stop.wait(0.05):
        connection.sendall(b"x")


@pytest.mark.parametrize("behave", [_silent, _one_byte_at_a_time])
def test_a_slow_service_ends_with_the_budget_of_the_call(
    raw_service, fresh, monkeypatch, behave
):
    monkeypatch.setattr(_proxy, "CALL_SECONDS", 0.6)
    raw_service(behave)

    started = time.monotonic()
    result = TOOLS["ask"]()

    assert time.monotonic() - started < 8
    assert "did not answer in time" in result.content
    fresh.assert_not_called()


@pytest.fixture
def nobody(monkeypatch):
    """An address where nobody listens; counts the attempts."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", f"http://127.0.0.1:{port}/mcp")
    attempts = []
    connect = httpcore.SyncBackend.connect_tcp

    def connect_tcp(self, host, *args, **kwargs):
        attempts.append(host)
        return connect(self, host, *args, **kwargs)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    return attempts


def test_an_unreachable_service_is_left_alone_for_a_while(nobody, monkeypatch):
    monkeypatch.setattr(_proxy, "RETRY_SECONDS", 0.5)

    assert _proxy.call_docs_agent("ask_docs", {}) is None
    assert _proxy.call_docs_agent("search_docs", {}) is None
    assert len(nobody) == 1
    _proxy.logger.warning.assert_called_once()

    time.sleep(0.6)
    assert _proxy.call_docs_agent("ask_docs", {}) is None
    assert len(nobody) == 2


def test_in_the_cloud_an_unreachable_service_is_logged_as_an_error(nobody, settings):
    settings.CLOUD_DEPLOYMENT = "US"

    assert _proxy.call_docs_agent("ask_docs", {}) is None

    _proxy.logger.error.assert_called_once()


def test_a_name_lookup_that_hangs_does_not_hold_up_the_call(monkeypatch):
    answered = threading.Event()
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", "http://docs-agent.invalid:3002/mcp")
    monkeypatch.setattr(_proxy, "CONNECT_SECONDS", 0.2)
    monkeypatch.setattr(_proxy.socket, "getaddrinfo", lambda *args: answered.wait(20))

    started = time.monotonic()
    try:
        assert _proxy.call_docs_agent("ask_docs", {}) is None
        assert time.monotonic() - started < 8
    finally:
        answered.set()


def test_all_addresses_share_the_time_to_connect(monkeypatch):
    waits = []

    def connect_tcp(self, host, port, timeout, *args):
        waits.append(timeout)
        time.sleep(timeout)
        raise httpcore.ConnectTimeout("nothing")

    found = [(0, 1, 6, "", (f"192.0.2.{n}", 3002)) for n in range(4)]
    monkeypatch.setattr(_proxy, "CONNECT_SECONDS", 0.2)
    monkeypatch.setattr(_proxy.socket, "getaddrinfo", lambda *args: found)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)

    assert _proxy.call_docs_agent("ask_docs", {}) is None
    assert sum(waits) <= 0.25


def test_an_empty_address_means_the_usual_one(monkeypatch):
    # Compose files hand over DOCS_AGENT_URL="" when nobody has set it.
    monkeypatch.setenv("DOCS_AGENT_URL", "")
    spec = importlib.util.find_spec("ai_tools.tools.docs._proxy")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.DOCS_AGENT_URL == "http://docs-agent:3002/mcp"


@pytest.mark.requires_ee
def test_every_way_ends_before_falcon_gives_up():
    from ee.falcon_ai.agent import BUILTIN_TOOL_TIMEOUT_SECONDS

    assert _proxy.CALL_SECONDS <= BUILTIN_TOOL_TIMEOUT_SECONDS - 5
    # Nobody there: then the list of pages is downloaded, and one page.
    fallback = _proxy.CONNECT_SECONDS + 2 * _public_docs.FETCH_TIMEOUT_SECONDS
    assert fallback <= BUILTIN_TOOL_TIMEOUT_SECONDS / 2


@pytest.mark.requires_ee
@pytest.mark.parametrize("tool", TOOLS)
def test_the_model_reads_where_the_documentation_is(nobody, service, tool):
    from ee.falcon_ai.agent import AgentLoop

    service.replies = [(500, b"")]
    fault = TOOLS[tool]()
    _proxy.DOCS_AGENT_URL = "http://127.0.0.1:1/mcp"  # the fixtures restore it
    offline = TOOLS[tool]()

    for result in (fault, offline):
        assert result.is_error is True
        assert "docs.futureagi.com" in AgentLoop._clean_error_message(result.content)
