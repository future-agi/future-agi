"""Tests that model-serving HTTP clients attach MODEL_SERVING_API_TOKEN."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_eval.core.embeddings import serving_client
from agentic_eval.core.embeddings.serving_client import ModelServingClient

REAL_SERVING_PROBE = serving_client._probe


@pytest.fixture
def auth_capturing_server():
    """Stand-in serving HTTP server that records paths and Authorization headers."""
    recorded: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            recorded.append((self.path, self.headers.get("Authorization")))
            if self.path == "/health":
                self.send_response(404)
                self.end_headers()
                return
            payload = json.dumps({"models": ["text_embedding"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            recorded.append((self.path, self.headers.get("Authorization")))
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            texts = body.get("text", [])
            count = len(texts) if isinstance(texts, list) else 1
            payload = json.dumps({"embeddings": [[0.5, 0.5]] * count}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", recorded
    server.shutdown()
    server.server_close()


def test_serving_client_sends_bearer_token_when_configured(
    monkeypatch, auth_capturing_server
):
    base_url, recorded = auth_capturing_server
    monkeypatch.setenv("MODEL_SERVING_API_TOKEN", "serving-token-xyz")
    monkeypatch.setattr(serving_client, "_probe", lambda url: True)
    serving_client._probe_cache.clear()

    client = ModelServingClient(base_url=base_url)
    try:
        vectors = client.embed_text_batch(["alpha", "beta"])
        status = client.get_model_status()
    finally:
        client.close()

    assert len(vectors) == 2
    assert status == {"models": ["text_embedding"]}
    assert ("/model/v1/embed", "Bearer serving-token-xyz") in recorded
    assert ("/model/v1/models", "Bearer serving-token-xyz") in recorded


def test_serving_client_omits_auth_header_when_token_unset(
    monkeypatch, auth_capturing_server
):
    base_url, recorded = auth_capturing_server
    monkeypatch.delenv("MODEL_SERVING_API_TOKEN", raising=False)
    monkeypatch.setattr(serving_client, "_probe", lambda url: True)
    serving_client._probe_cache.clear()

    client = ModelServingClient(base_url=base_url)
    try:
        client.embed_text_batch(["alpha"])
    finally:
        client.close()

    assert recorded == [("/model/v1/embed", None)]


def test_probe_fallback_sends_bearer_token_when_configured(
    monkeypatch, auth_capturing_server
):
    base_url, recorded = auth_capturing_server
    monkeypatch.setenv("MODEL_SERVING_API_TOKEN", "probe-token-456")

    assert REAL_SERVING_PROBE(base_url) is True
    assert recorded == [
        ("/health", None),
        ("/model/v1/models", "Bearer probe-token-456"),
    ]
