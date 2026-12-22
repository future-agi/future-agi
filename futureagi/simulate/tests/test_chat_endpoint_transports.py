"""Chat endpoints connected over SSE, a WebSocket in the agent's own frames, or a process
(TH-8883): the stored config, the URL each transport takes, and the two-turn connection check."""

from __future__ import annotations

import json
import re
import socket
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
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
    assert AgentDefinition.no_workspace_objects.count() == before
