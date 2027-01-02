"""Chat endpoints connected over SSE, a WebSocket in the agent's own frames, or a process
(TH-8883): the stored config, the URL each transport takes, and the two-turn connection check."""

from __future__ import annotations

import gzip
import json
import re
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, AgentVersion
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.services import harness_fit
from simulate.services.agent_versions import connected_payload
from simulate.services.chat_endpoint_check import check_chat_endpoint
from simulate.services.connected_agent_config import (
    PROCESS_NEEDS_CODE,
    ChatTransportError,
    chat_transport_config,
    chat_transport_of,
    is_chat_endpoint,
    is_chat_url,
)
from simulate.services.harness_releases import (
    HostedHarnessError,
    chat_endpoint_config,
    http_chat_digest,
    http_chat_profile,
)

CREATE = "/simulate/agent-definitions/create/"
FRAMES = {
    "completion": {"path": "data.type", "values": ["done"]},
    "text": [
        {
            "mode": "delta",
            "path": "data.text",
            "when": {"path": "data.type", "values": ["delta"]},
        }
    ],
}
_CODE = re.compile(r"FAGI-[0-9A-F]+")


def _reply(memory: list[str], text: str) -> str:
    found = _CODE.search(text)
    if found:
        memory.append(found.group(0))
        return "Noted."
    if "what was" in text.lower():
        return memory[-1] if memory else "I do not know."
    return "echo: " + text


# --- the stored config ---------------------------------------------------------------------


def test_plain_http_stores_nothing_extra():
    assert chat_transport_config(None) == {}
    assert chat_transport_config({"transport": "http"}) == {}
    assert chat_transport_of({}) == "http"


def test_websocket_mapping_is_checked_and_stored():
    config = chat_transport_config(
        {
            "transport": "websocket",
            "request_template": '{"text": "{{new_message_content}}"}',
            "frames": FRAMES,
            "session_path": "data.session",
        }
    )
    assert config == {
        "transport": "websocket",
        "request_template": {"text": "{{new_message_content}}"},
        "frames": FRAMES,
        "session_path": "data.session",
    }
    assert chat_transport_config({"transport": "wss"}) == {"transport": "websocket"}


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        ({"transport": "carrier-pigeon"}, "transport"),
        ({"transport": "sse", "sse": FRAMES}, "request_template"),
        ({"transport": "sse", "request_template": {"t": "x"}}, "sse"),
        ({"transport": "websocket", "frames": FRAMES}, "request_template"),
        ({"transport": "websocket", "request_template": {"t": "x"}}, "frames"),
        (
            {
                "transport": "websocket",
                "request_template": {"t": "x"},
                "frames": {**FRAMES, "text": [{"mode": "sideways", "path": "data.t"}]},
            },
            "frames.text.0",
        ),
        ({"transport": "process"}, "command"),
        (
            {"transport": "process", "command": "python agent.py", "mode": "once"},
            "mode",
        ),
        (
            {
                "transport": "process",
                "command": ["python", "agent.py"],
                "end_marker": "a\nb",
            },
            "end_marker",
        ),
    ],
)
def test_mapping_mistakes_name_their_field(raw, field):
    with pytest.raises(ChatTransportError) as caught:
        chat_transport_config(raw)
    assert caught.value.field == field


def test_process_config_runs_in_persistent_mode():
    assert chat_transport_config(
        {
            "transport": "process",
            "command": "python agent.py --repl",
            "end_marker": "<<END>>",
        }
    ) == {
        "transport": "process",
        "command": ["python", "agent.py", "--repl"],
        "mode": "persistent",
        "end_marker": "<<END>>",
    }


def test_each_transport_takes_its_own_url():
    assert is_chat_url("https://agent.example.com", "http")
    assert is_chat_url("https://agent.example.com", "sse")
    assert not is_chat_url("wss://agent.example.com", "http")
    assert is_chat_url("wss://agent.example.com", "websocket")
    assert not is_chat_url("https://agent.example.com", "websocket")
    assert not is_chat_url("https://agent.example.com", "process")
    assert is_chat_endpoint("others", "text", "wss://agent.example.com", "websocket")
    assert not is_chat_endpoint("others", "text", "wss://agent.example.com")


def test_connected_payload_stores_the_transport_beside_the_url():
    payload = connected_payload(
        "http",
        target="wss://agent.example.com/chat",
        inbound=True,
        speaks_first=None,
        prompt="Banking assistant",
        chat_transport={"transport": "websocket"},
    )
    assert payload["config"] == {
        "url": "wss://agent.example.com/chat",
        "transport": "websocket",
        "target_system_prompt": "Banking assistant",
    }
    plain = connected_payload(
        "http", target="https://agent.example.com", inbound=True, speaks_first=None
    )
    assert "transport" not in plain["config"]


def test_profile_and_digest_of_an_http_agent_are_unchanged():
    http = {"url": "https://agent.example.com/v1/chat/completions", "model": "m"}
    assert "transport" not in http_chat_profile(http)
    assert http_chat_digest(http) == http_chat_digest({**http, "transport": "http"})
    websocket = {"url": "wss://agent.example.com/chat", "transport": "websocket"}
    assert http_chat_profile(websocket)["transport"] == "websocket"
    with pytest.raises(HostedHarnessError):
        http_chat_profile(
            {"url": "https://agent.example.com", "transport": "websocket"}
        )
    with pytest.raises(HostedHarnessError, match="uploaded code"):
        http_chat_profile({"transport": "process", "command": ["python", "a.py"]})


def _version(transport_config, url):
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_definition=SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url=url,
            model="",
            description="Banking assistant",
        ),
    ), {
        "connector": "http",
        "mode": "connect_only",
        "config": {"url": url, **transport_config},
    }


@pytest.mark.parametrize(
    ("transport_config", "url", "reached"),
    [
        ({}, "https://agent.example.com/chat", True),
        ({"transport": "websocket"}, "wss://agent.example.com/chat", True),
        ({}, "wss://agent.example.com/chat", False),
        (
            {"transport": "sse", "request_template": {"t": "x"}, "sse": FRAMES},
            "https://a.example.com",
            True,
        ),
    ],
)
def test_a_pinned_transport_decides_whether_the_url_is_reached(
    transport_config, url, reached
):
    version, payload = _version(transport_config, url)
    with patch(
        "simulate.services.harness_releases.HarnessAgentVersionRuntime"
    ) as runtimes:
        runtimes.no_workspace_objects.filter.return_value.only.return_value.first.return_value = SimpleNamespace(
            agent_payload=payload
        )
        config = chat_endpoint_config(version)
        assert config["url"] == url
        for name, value in transport_config.items():
            assert config[name] == value
        assert harness_fit.is_chat_endpoint_agent(version) is reached


@pytest.mark.parametrize(
    ("payload", "served"),
    [
        ({"connector": "http", "config": {"url": "https://a.example.com"}}, "http"),
        (
            {
                "connector": "http",
                "config": {"url": "https://a.example.com", "transport": "sse"},
            },
            "sse",
        ),
        (
            {
                "connector": "http",
                "config": {"url": "wss://a.example.com", "transport": "websocket"},
            },
            "websocket",
        ),
        ({"connector": "vapi", "config": {"assistant_id": "a1"}}, None),
    ],
)
def test_the_version_detail_says_how_a_chat_endpoint_is_talked_to(payload, served):
    from simulate.serializers.response.agent_version import (
        AgentVersionDetailResponseSerializer,
    )

    provider = "others" if payload["connector"] == "http" else payload["connector"]
    version = SimpleNamespace(
        id=uuid.uuid4(),
        agent_definition=SimpleNamespace(
            provider=provider,
            agent_type="text" if provider == "others" else "voice",
            websocket_url=payload["config"].get("url"),
            model="",
            description="",
        ),
    )
    with patch(
        "simulate.services.harness_releases.HarnessAgentVersionRuntime"
    ) as runtimes:
        runtimes.no_workspace_objects.filter.return_value.only.return_value.first.return_value = SimpleNamespace(
            agent_payload=payload
        )
        assert (
            AgentVersionDetailResponseSerializer().get_chat_transport(version) == served
        )


def _job(config):
    return HarnessJobCreateSerializer(
        data={
            "agent": {"connector": "http", "mode": "connect_only", "config": config},
            "artifacts": {"level": "traces"},
            "scenarios": [{"name": "balance", "goal": "Check the balance"}],
        }
    )


def test_job_accepts_a_websocket_agent_and_refuses_a_process_one():
    websocket = _job(
        {
            "url": "wss://agent.example.com/chat",
            "transport": "websocket",
            "request_template": {"text": "{{new_message_content}}"},
            "frames": FRAMES,
        }
    )
    assert websocket.is_valid(), websocket.errors
    wrong_scheme = _job(
        {"url": "https://agent.example.com/chat", "transport": "websocket"}
    )
    assert not wrong_scheme.is_valid()
    assert "ws://" in str(wrong_scheme.errors)
    process = _job({"transport": "process", "command": ["python", "agent.py"]})
    assert not process.is_valid()
    assert PROCESS_NEEDS_CODE in str(process.errors)


def test_job_forwards_the_checked_config_so_aliases_resolve():
    """`http_chat_profile` reads `transport` without the alias map, so the job hands on the
    normalized copy: "ws" becomes "websocket", and SSE rules given as `frames` become `sse`."""
    websocket = _job(
        {"url": "wss://agent.example.com/chat", "transport": "ws", "model": "m-1"}
    )
    assert websocket.is_valid(), websocket.errors
    assert websocket.validated_data["agent"]["config"] == {
        "url": "wss://agent.example.com/chat",
        "model": "m-1",
        "transport": "websocket",
    }
    sse = _job(
        {
            "url": "https://agent.example.com/stream",
            "transport": "SSE",
            "request_template": {"text": "{{new_message_content}}"},
            "frames": FRAMES,
        }
    )
    assert sse.is_valid(), sse.errors
    config = sse.validated_data["agent"]["config"]
    assert config["transport"] == "sse"
    assert (
        config["sse"]
        == chat_transport_config(
            {"transport": "sse", "request_template": "{}", "sse": FRAMES}
        )["sse"]
    )
    assert "frames" not in config
    plain = _job({"url": "https://agent.example.com/v1", "transport": "https"})
    assert plain.is_valid(), plain.errors
    assert plain.validated_data["agent"]["config"] == {
        "url": "https://agent.example.com/v1"
    }


# --- the two-turn connection check, one tiny echo agent per transport -----------------------


@pytest.fixture
def loopback(monkeypatch):
    """The echo agents listen on 127.0.0.1, which the check's pinned client always refuses."""
    import httpx

    from simulate.services import chat_endpoint_check

    monkeypatch.setattr(
        chat_endpoint_check,
        "_client",
        lambda: httpx.Client(timeout=10, trust_env=False),
    )


@contextmanager
def _http_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _openai_agent(stateless=False):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            memory: list[str] = []
            for message in [] if stateless else messages[:-1]:
                found = _CODE.search(message["content"])
                if found and message["role"] == "user":
                    memory.append(found.group(0))
            reply = _reply(memory, messages[-1]["content"])
            data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    return Handler


def _sse_agent():
    memories: dict[str, list[str]] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = _reply(memories.setdefault(body["conversation"], []), body["text"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for word in reply.split(" "):
                event = json.dumps({"type": "delta", "text": word + " "})
                self.wfile.write(f"data: {event}\n\n".encode())
            self.wfile.write(b'data: {"type": "done"}\n\n')
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *_args):
            pass

    return Handler


@contextmanager
def _websocket_agent(forgetful=False):
    from websockets.sync.server import serve

    state = {"connections": 0}

    def handler(connection):
        state["connections"] += 1
        memory: list[str] = []
        session = f"session-{state['connections']}"
        for raw in connection:
            request = json.loads(raw)
            reply = _reply([] if forgetful else memory, request["text"])
            for word in reply.split(" "):
                connection.send(json.dumps({"type": "delta", "text": word + " "}))
            connection.send(json.dumps({"type": "done", "session": session}))

    server = serve(
        handler, sock=socket.create_server(("127.0.0.1", 0)), compression=None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with server:
            yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/chat", state
    finally:
        thread.join(timeout=5)


def test_check_passes_for_an_http_agent_that_reads_its_history(loopback):
    with _http_server(_openai_agent()) as base:
        result = check_chat_endpoint({"url": f"{base}/v1/chat/completions"})
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    assert result["capabilities"] == {
        "start": "ok",
        "one_turn": "ok",
        "multi_turn": "ok",
        "streaming": "not_supported",
        "cancel": "not_supported",
    }


def test_check_fails_multi_turn_for_an_agent_that_forgets_turn_one(loopback):
    with _http_server(_openai_agent(stateless=True)) as base:
        result = check_chat_endpoint({"url": f"{base}/v1/chat/completions"})
    assert result["passed"] is False
    assert result["capabilities"]["one_turn"] == "ok"
    assert result["capabilities"]["multi_turn"] == "failed"


def test_check_passes_for_an_sse_agent(loopback):
    with _http_server(_sse_agent()) as base:
        result = check_chat_endpoint(
            {
                "url": f"{base}/stream",
                "transport": "sse",
                "request_template": {
                    "conversation": "{{thread_id}}",
                    "text": "{{new_message_content}}",
                },
                "sse": FRAMES,
            }
        )
    assert result["passed"] is True
    assert result["capabilities"]["streaming"] == "ok"


def test_check_keeps_one_socket_for_a_websocket_agent(loopback):
    with _websocket_agent() as (url, state):
        result = check_chat_endpoint(
            {
                "url": url,
                "transport": "websocket",
                "request_template": {"text": "{{new_message_content}}"},
                "frames": FRAMES,
            }
        )
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    assert state["connections"] == 1
    assert result["capabilities"]["streaming"] == "ok"
    assert result["capabilities"]["cancel"] == "ok"


def test_check_accepts_an_echoed_session_id(loopback):
    with _websocket_agent(forgetful=True) as (url, _state):
        result = check_chat_endpoint(
            {
                "url": url,
                "transport": "websocket",
                "request_template": {"text": "{{new_message_content}}"},
                "frames": FRAMES,
                "session_path": "data.session",
            }
        )
    assert result["passed"] is True
    assert result["method"] == "session_id"


def test_check_never_reaches_a_loopback_address():
    with _http_server(_openai_agent()) as base:
        result = check_chat_endpoint({"url": f"{base}/v1/chat/completions"})
    assert result["passed"] is False
    assert result["capabilities"]["start"] == "failed"
    assert "can't be reached" in result["turns"][0]["error"]


# --- the connect API -------------------------------------------------------------------------


def _connect_body(**changes):
    body = {
        "agent_name": f"Socket agent {uuid.uuid4().hex[:6]}",
        "agent_type": "text",
        "provider": "others",
        "commit_message": "Connected from Agents",
        "description": "Banking assistant",
        "websocket_url": "wss://agent.example.com/chat",
        "chat_transport": {"transport": "websocket"},
        "languages": ["en"],
    }
    body.update(changes)
    return body


@pytest.mark.django_db
def test_connect_stores_a_websocket_agents_transport(auth_client, organization):
    response = auth_client.post(CREATE, _connect_body(), format="json")
    assert response.status_code == 201, response.content
    agent = AgentDefinition.no_workspace_objects.get(id=response.json()["agent"]["id"])
    version = AgentVersion.no_workspace_objects.filter(agent_definition=agent).first()
    config = chat_endpoint_config(version)
    assert config["url"] == "wss://agent.example.com/chat"
    assert config["transport"] == "websocket"
    assert harness_fit.is_chat_endpoint_agent(version)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"chat_transport": None}, "websocket_url"),
        ({"websocket_url": "https://agent.example.com/chat"}, "websocket_url"),
        (
            {"chat_transport": {"transport": "process", "command": "python a.py"}},
            "chat_transport",
        ),
    ],
)
def test_connect_refuses_a_url_that_does_not_fit_the_transport(
    auth_client, organization, changes, field
):
    response = auth_client.post(CREATE, _connect_body(**changes), format="json")
    assert response.status_code == 400, response.content
    assert field in response.content.decode()


HTTP_AGENT = {
    "websocket_url": "https://agent.example.com/chat",
    "chat_transport": None,
}
EDIT_ROUTES = [
    ("put", "/simulate/agent-definitions/{}/edit/"),
    ("patch", "/simulate/api/agent-definition-operations/{}/"),
]


def _edit_url(auth_client, connect, route, url):
    created = auth_client.post(CREATE, _connect_body(**connect), format="json")
    assert created.status_code == 201, created.content
    agent = AgentDefinition.no_workspace_objects.get(id=created.json()["agent"]["id"])
    method, path = route
    response = getattr(auth_client, method)(
        path.format(agent.id), {"websocket_url": url}, format="json"
    )
    agent.refresh_from_db()
    return response, agent.websocket_url


@pytest.mark.django_db
@pytest.mark.parametrize("route", EDIT_ROUTES)
@pytest.mark.parametrize(
    ("connect", "url"),
    [
        (HTTP_AGENT, "ws://agent.example.com/moved"),
        (HTTP_AGENT, "wss://agent.example.com/moved"),
        (HTTP_AGENT, "ftp://agent.example.com/moved"),
        ({}, "https://agent.example.com/moved"),
        ({}, "ftp://agent.example.com/moved"),
        ({}, ""),
    ],
)
def test_an_edit_refuses_a_url_that_does_not_fit_the_agent(
    auth_client, organization, route, connect, url
):
    response, saved = _edit_url(auth_client, connect, route, url)

    assert response.status_code == 400, response.content
    assert "websocket_url" in response.content.decode()
    assert saved == _connect_body(**connect)["websocket_url"]


@pytest.mark.django_db
@pytest.mark.parametrize("route", EDIT_ROUTES)
@pytest.mark.parametrize(
    ("connect", "url"),
    [
        (HTTP_AGENT, "http://agent.example.com/moved"),
        ({}, "ws://agent.example.com/moved"),
        ({}, "wss://agent.example.com/moved"),
    ],
)
def test_an_edit_saves_a_url_that_fits_the_agent(
    auth_client, organization, route, connect, url
):
    response, saved = _edit_url(auth_client, connect, route, url)

    assert response.status_code == 200, response.content
    assert saved == url


@pytest.mark.django_db
def test_check_connection_runs_the_check_and_saves_nothing(auth_client, organization):
    before = AgentDefinition.no_workspace_objects.count()
    result = {
        "passed": True,
        "method": "recalled_fact",
        "capabilities": {"start": "ok"},
    }
    with patch(
        "simulate.services.chat_endpoint_check.check_chat_endpoint", return_value=result
    ) as check:
        response = auth_client.post(
            CREATE, _connect_body(check_connection=True), format="json"
        )
    assert response.status_code == 200, response.content
    assert response.json()["connection_check"] == result
    config = check.call_args.args[0]
    assert config == {"url": "wss://agent.example.com/chat", "transport": "websocket"}
    # The prompt the hosted run sends as the target's system prompt.
    assert check.call_args.kwargs["system_prompt"] == "Banking assistant"
    assert AgentDefinition.no_workspace_objects.count() == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("setting", "who"),
    [
        ("CHAT_ENDPOINT_CHECK_USER_THROTTLE_RATE", "You have"),
        ("CHAT_ENDPOINT_CHECK_ORG_THROTTLE_RATE", "Your organization has"),
    ],
)
def test_check_connection_is_throttled(
    auth_client, organization, settings, setting, who
):
    from django.core.cache import cache

    cache.clear()
    setattr(settings, setting, "1/min")
    result = {"passed": True, "method": "recalled_fact", "capabilities": {}}
    with patch(
        "simulate.services.chat_endpoint_check.check_chat_endpoint", return_value=result
    ) as check:
        first = auth_client.post(
            CREATE, _connect_body(check_connection=True), format="json"
        )
        second = auth_client.post(
            CREATE, _connect_body(check_connection=True), format="json"
        )
    assert first.status_code == 200, first.content
    assert second.status_code == 429, second.content
    assert f"{who} checked many agent connections" in second.content.decode()
    assert second["Retry-After"]
    assert check.call_count == 1
    # Saving the agent draws on no check budget.
    saved = auth_client.post(CREATE, _connect_body(), format="json")
    assert saved.status_code == 201, saved.content


# --- the check's limits: a total deadline and a size cap on every transport ----------------


@pytest.fixture
def short_turns(monkeypatch):
    """Turns of one second, so a reply that never ends is cut off quickly."""
    from simulate.services import chat_endpoint_check

    monkeypatch.setattr(chat_endpoint_check, "TURN_TIMEOUT_SECONDS", 1.0)


def _drip_agent(content_type: str):
    """Answers at once, then sends one byte every 0.2 s for up to 10 s and never a newline,
    so neither a body length nor an SSE line is ever complete."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            for _ in range(50):
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.2)

        def log_message(self, *_args):
            pass

    return Handler


def _big_agent(body: bytes, encoding: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    return Handler


def _silent_agent():
    """Takes the request and never answers it."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(3)

        def log_message(self, *_args):
            pass

    return Handler


_SSE = {
    "transport": "sse",
    "request_template": {"text": "{{new_message_content}}"},
    "sse": FRAMES,
}


@pytest.mark.parametrize(
    ("extra", "content_type"),
    [({}, "application/json"), (_SSE, "text/event-stream")],
    ids=["http", "sse"],
)
def test_a_dripping_reply_is_cut_off_at_the_turn_deadline(
    loopback, short_turns, extra, content_type
):
    from simulate.services.chat_endpoint_check import TIMED_OUT

    with _http_server(_drip_agent(content_type)) as base:
        started = time.monotonic()
        result = check_chat_endpoint({"url": f"{base}/chat", **extra})
        elapsed = time.monotonic() - started
    # One turn of 1 s, plus at most one gap between the agent's bytes.
    assert elapsed < 2.0, elapsed
    turn = result["turns"][0]
    assert turn["error"] == TIMED_OUT
    assert turn["timeout"] is True
    # The agent answered, so the conversation started.
    assert turn["connection_error"] is False
    assert result["capabilities"]["start"] == "ok"
    assert result["capabilities"]["one_turn"] == "failed"


@pytest.mark.parametrize(
    ("body", "encoding"),
    [
        (b'{"content": "' + b"a" * (2 * 1024 * 1024) + b'"}', ""),
        # 64 MiB of zeros in about 64 KiB: the cap counts what it inflates to.
        (gzip.compress(b"0" * (64 * 1024 * 1024)), "gzip"),
    ],
    ids=["plain", "gzip"],
)
def test_an_oversized_reply_is_cut_off_at_the_cap(loopback, body, encoding):
    from simulate.services.chat_endpoint_check import TOO_LARGE

    with _http_server(_big_agent(body, encoding)) as base:
        result = check_chat_endpoint({"url": f"{base}/chat"})
    assert result["turns"][0]["error"] == TOO_LARGE
    assert result["capabilities"]["one_turn"] == "failed"


def test_an_sse_reply_with_no_newline_is_cut_off_at_the_cap(loopback):
    from simulate.services.chat_endpoint_check import TOO_LARGE

    body = b"data: " + b"a" * (2 * 1024 * 1024)
    with _http_server(_big_agent(body)) as base:
        result = check_chat_endpoint({"url": f"{base}/stream", **_SSE})
    assert result["turns"][0]["error"] == TOO_LARGE


@contextmanager
def _silent_websocket_agent(connections: list | None = None):
    """Takes every message and answers none of them."""
    from websockets.sync.server import serve

    def handler(connection):
        for raw in connection:
            if connections is not None:
                connections.append(raw)

    server = serve(
        handler, sock=socket.create_server(("127.0.0.1", 0)), compression=None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with server:
            yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/chat"
    finally:
        thread.join(timeout=5)


@pytest.mark.parametrize("transport", ["http", "sse", "websocket"])
def test_an_agent_that_never_answers_was_still_reached(
    loopback, short_turns, transport
):
    """A read timeout means the agent took the connection: `start` is ok on every
    transport, and only the turn fails."""
    from simulate.services.chat_endpoint_check import TIMED_OUT

    if transport == "websocket":
        with _silent_websocket_agent() as url:
            result = check_chat_endpoint({"url": url, "transport": "websocket"})
    else:
        extra = _SSE if transport == "sse" else {}
        with _http_server(_silent_agent()) as base:
            result = check_chat_endpoint({"url": f"{base}/chat", **extra})
    turn = result["turns"][0]
    assert turn["error"] == TIMED_OUT
    assert turn["timeout"] is True
    assert turn["connection_error"] is False
    assert result["capabilities"]["start"] == "ok"


@pytest.mark.parametrize("transport", ["http", "sse", "websocket"])
def test_an_agent_that_refuses_the_connection_never_started(loopback, transport):
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    scheme = "ws" if transport == "websocket" else "http"
    extra = _SSE if transport == "sse" else {"transport": transport}
    result = check_chat_endpoint({"url": f"{scheme}://127.0.0.1:{port}/chat", **extra})
    turn = result["turns"][0]
    assert turn["connection_error"] is True
    assert turn["timeout"] is False
    assert result["capabilities"]["start"] == "failed"


def test_the_websocket_check_says_when_this_build_cannot_run_it(loopback, monkeypatch):
    """The slim image installs no extras, so httpx-ws may be missing."""
    import sys

    from simulate.services.chat_endpoint_check import WEBSOCKET_UNAVAILABLE

    monkeypatch.setitem(sys.modules, "httpx_ws", None)
    result = check_chat_endpoint(
        {"url": "wss://agent.example.com/chat", "transport": "websocket"}
    )
    assert result["passed"] is False
    assert result["turns"] == [
        {
            "success": False,
            "latency_ms": result["turns"][0]["latency_ms"],
            "error": WEBSOCKET_UNAVAILABLE,
            "timeout": False,
            "connection_error": False,
            "unavailable": True,
        }
    ]
    assert set(result["capabilities"].values()) == {"not_checked"}


# agent-learning-kit's `WebSocketAgentWrapper._request_payload`
# (src/fi/simulate/agent/wrappers/websocket.py), the frame a hosted run sends a WebSocket agent
# with no request template: these keys, in this order. ALK isn't installed beside the backend,
# so the list is pinned here; change both together.
ALK_WEBSOCKET_FRAME_KEYS = [
    "thread_id",
    "execution_id",
    "turn_index",
    "scenario_name",
    "persona",
    "situation",
    "expected_outcome",
    "messages",
    "new_message",
    "tools",
    "metadata",
]


@contextmanager
def _platform_websocket_agent():
    """A WebSocket agent in the platform's format: records each frame and answers from the
    history it was sent, on whichever socket the turn opened."""
    from websockets.sync.server import serve

    state: dict[str, Any] = {"connections": 0, "frames": []}

    def handler(connection):
        state["connections"] += 1
        for raw in connection:
            frame = json.loads(raw)
            state["frames"].append(frame)
            memory: list[str] = []
            for message in frame["messages"][:-1]:
                found = _CODE.search(str(message.get("content")))
                if found and message["role"] == "user":
                    memory.append(found.group(0))
            reply = _reply(memory, frame["new_message"]["content"])
            connection.send(json.dumps({"content": reply}))

    server = serve(
        handler, sock=socket.create_server(("127.0.0.1", 0)), compression=None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with server:
            yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/chat", state
    finally:
        thread.join(timeout=5)


def test_the_default_websocket_frame_is_the_one_alk_sends(loopback):
    with _platform_websocket_agent() as (url, state):
        result = check_chat_endpoint(
            {"url": url, "transport": "websocket"},
            system_prompt="You answer billing questions.",
        )
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    # Like ALK's platform format, each turn opens its own socket.
    assert state["connections"] == 2
    first, second = state["frames"]
    assert list(first) == ALK_WEBSOCKET_FRAME_KEYS
    assert first["turn_index"] == 0 and second["turn_index"] == 1
    assert first["thread_id"] == second["thread_id"] == first["execution_id"]
    assert first["messages"][0] == {
        "role": "system",
        "content": "You answer billing questions.",
    }
    assert first["messages"][1:] == [first["new_message"]]
    assert [message["role"] for message in second["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert first["tools"] == [] and first["metadata"] == {}
    assert first["scenario_name"] is None and first["persona"] is None


def test_a_websocket_is_closed_only_after_its_reader_let_go():
    """A descriptor freed under a blocked reader goes to the next connection, and over TLS the
    old reader then takes that connection's bytes: every second turn on wss:// failed."""
    from simulate.services.chat_endpoint_check import _capped_session_class

    class Stream:
        def __init__(self):
            self.woken = threading.Event()
            self.reading = threading.Event()
            self.read_at_close = None

        def read(self, _max_bytes, _timeout=None):
            self.reading.set()
            self.woken.wait(5)
            time.sleep(0.05)
            self.reading.clear()
            return b""

        def write(self, _buffer, _timeout=None):
            pass

        def get_extra_info(self, _name):
            return SimpleNamespace(shutdown=lambda _how: self.woken.set())

        def close(self):
            if self.read_at_close is None:
                self.read_at_close = self.reading.is_set()
            self.woken.set()

    stream = Stream()
    with _capped_session_class()(stream):
        assert stream.reading.wait(5)
    assert stream.read_at_close is False


def test_a_stream_that_names_no_socket_still_closes():
    from simulate.services.chat_endpoint_check import _DrainedStream

    closed = []
    stream = SimpleNamespace(
        get_extra_info=lambda _name: None, close=lambda: closed.append(True)
    )

    _DrainedStream(stream).close()

    assert closed == [True]


def test_a_websocket_frame_over_the_cap_fails_the_turn(loopback):
    """httpx-ws is told the check's cap, not its own 64 KiB default: a 100 KiB frame is
    read, and one over 1 MiB is refused."""
    from websockets.sync.server import serve

    from simulate.services.chat_endpoint_check import TOO_LARGE

    sizes = iter([100 * 1024, 2 * 1024 * 1024])

    def handler(connection):
        for _raw in connection:
            connection.send(json.dumps({"content": "a" * next(sizes)}))

    server = serve(
        handler,
        sock=socket.create_server(("127.0.0.1", 0)),
        compression=None,
        max_size=None,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with server:
        url = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/chat"
        result = check_chat_endpoint({"url": url, "transport": "websocket"})
    thread.join(timeout=5)
    first, second = result["turns"]
    assert first["success"] is True
    assert second["success"] is False
    assert second["connection_error"] is False
    assert second["error"] == TOO_LARGE
