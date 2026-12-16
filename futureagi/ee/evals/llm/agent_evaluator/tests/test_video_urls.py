"""Keep recognized video URLs as text through the real agent request path."""

import base64
import copy
import gzip
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest
import requests
from PIL import Image
from requests.structures import CaseInsensitiveDict
from urllib3 import HTTPResponse

from ee.evals.llm.agent_evaluator import evaluator as evaluator_module
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    EvalLLMClient,
    _build_openai_media_blocks,
    _sniff_and_keep_url,
)


@pytest.fixture
def media_server(monkeypatch):
    """Serve synthetic media on loopback; no provider or external media calls."""
    video = (Path(__file__).parent / "fixtures" / "clip.mp4").read_bytes()
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(image, format="PNG")
    png = image.getvalue()
    resources = {
        "/clip.mp4": (video, "video/mp4"),
        "/clip.MP4": (video, "application/octet-stream"),
        "/video": (video, "application/octet-stream"),
        "/video-image-header": (video, "image/png"),
        "/video-header": (b"synthetic video body", "Video/MP4"),
        "/picture.png": (png, "image/png"),
        "/picture": (png, "application/octet-stream"),
        "/picture.mp4": (png, "image/png"),
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(
                {"path": self.path, "user_agent": self.headers.get("User-Agent")}
            )
            path = urlsplit(self.path).path
            if path not in resources:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body, content_type = resources[path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    from tfc.utils import ssrf_guard

    orig_reject = ssrf_guard._reject_unsafe_ip

    def _allow_test_loopback(ip_str, host, allow_private=False):
        if ip_str == "127.0.0.1" and host == "127.0.0.1":
            return
        return orig_reject(ip_str, host, allow_private)

    monkeypatch.setattr(ssrf_guard, "_reject_unsafe_ip", _allow_test_loopback)
    try:
        yield base_url, requests, png
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def judge_requests(monkeypatch):
    """Only replace the provider boundary, not AgentLoop or media processing."""
    captured = []

    async def stream(_self, messages, tools=None, max_retries=3):
        captured.append(copy.deepcopy(messages))
        yield {
            "choices": [
                {
                    "delta": {
                        "content": '{"result": "Pass", "explanation": "URL text only"}'
                    },
                    "finish_reason": "stop",
                }
            ]
        }

    monkeypatch.setattr(
        AgentEvaluator, "_managed_ai_available", staticmethod(lambda: True)
    )
    monkeypatch.setattr(EvalLLMClient, "stream_with_retry", stream)
    return captured


def run_eval(url, judge_requests, **kwargs):
    evaluator = AgentEvaluator(
        rule_prompt="Assess the supplied value: {{clip}}", model="gpt-4o"
    )
    evaluator._evaluate(clip=url, required_keys=["clip"], **kwargs)
    assert len(judge_requests) == 1
    return next(m for m in judge_requests[0] if m["role"] == "user")


@pytest.mark.parametrize(
    "path",
    [
        "/clip.mp4",
        "/clip.MP4?download=1",
        "/video",
        "/video-image-header",
        "/video-header",
    ],
)
def test_video_reaches_agent_judge_as_url_text(media_server, judge_requests, path):
    base_url, requests, _ = media_server
    url = base_url + path

    message = run_eval(url, judge_requests)
    print(json.dumps({"case": path, "message": message, "requests": requests}))

    assert isinstance(message["content"], str), "Video must not become image blocks"
    assert f"<clip>{url}</clip>" in message["content"]
    assert "image content provided" not in message["content"]
    assert len(requests) == 1
    assert requests[0]["user_agent"] != "FutureAGI-EvalAgent/1.0"


@pytest.mark.parametrize("path", ["/clip.mp4", "/clip.MP4?download=1", "/video"])
def test_rendered_video_prompt_keeps_url(media_server, path):
    base_url, requests, _ = media_server
    url = base_url + path

    rendered = AgentEvaluator.render_eval_prompt("Assess {{clip}}", {"clip": url})
    print(json.dumps({"case": path, "rendered": rendered}))

    assert rendered == f"Assess {url}"
    assert requests == []


@pytest.mark.parametrize("path", ["/picture.png", "/picture", "/picture.mp4"])
def test_real_images_still_reach_agent_judge(media_server, judge_requests, path):
    base_url, requests, png = media_server

    message = run_eval(base_url + path, judge_requests)
    blocks = message["content"]
    assert isinstance(blocks, list)
    image_blocks = [block for block in blocks if block["type"] == "image_url"]
    assert len(image_blocks) == 1
    data_url = image_blocks[0]["image_url"]["url"]
    assert base64.b64decode(data_url.split(",", 1)[1]) == png
    assert len(requests) == 1  # Each image is fetched once per evaluation.
    if path == "/picture.png":
        # Preserve the image-extension fast path.
        assert requests[0]["user_agent"] == "FutureAGI-EvalAgent/1.0"
        assert "image content provided" in blocks[0]["text"]
    else:
        # The sniff's own response supplies the image content.
        assert requests[0]["user_agent"] != "FutureAGI-EvalAgent/1.0"


def test_explicit_image_urls_remain_attached(media_server, judge_requests):
    base_url, requests, png = media_server
    url = base_url + "/picture.mp4"

    # image_urls is a supported explicit override, independent of mapped inputs.
    message = run_eval("plain text", judge_requests, image_urls=[url])
    image_block = next(b for b in message["content"] if b["type"] == "image_url")
    assert base64.b64decode(image_block["image_url"]["url"].split(",", 1)[1]) == png
    assert len(requests) == 1


def _grade(inputs, judge_requests):
    template = " ".join("{{" + key + "}}" for key in inputs)
    evaluator = AgentEvaluator(rule_prompt="Assess " + template, model="gpt-4o")
    result = evaluator._evaluate(required_keys=list(inputs), **inputs)
    user = [m for m in judge_requests[-1] if m["role"] == "user"]
    return result, user


@pytest.mark.parametrize(
    "paths, fetches_now, fetches_before",
    [
        (("/picture",), 1, 2),
        (("/picture.mp4", "/picture.png"), 2, 3),
        (("/video", "/picture"), 2, 3),
    ],
)
def test_media_is_fetched_once_and_the_judge_sees_the_same_input(
    media_server, judge_requests, monkeypatch, paths, fetches_now, fetches_before
):
    base_url, requests, _ = media_server
    inputs = {f"v{i}": base_url + path for i, path in enumerate(paths)}

    result, user = _grade(inputs, judge_requests)
    assert len(requests) == fetches_now

    # The previous path: sniff without keeping, then fetch the media again.
    original = AgentEvaluator.detect_eval_media

    def sniff_only(input_dict, *, raise_on_unfetchable=False, kept_media=None):
        return original(input_dict, raise_on_unfetchable=raise_on_unfetchable)

    with monkeypatch.context() as patched:
        patched.setattr(AgentEvaluator, "detect_eval_media", staticmethod(sniff_only))
        before, before_user = _grade(inputs, judge_requests)
    assert len(requests) - fetches_now == fetches_before

    assert user == before_user
    for field in ("data", "failure", "reason", "metrics"):
        assert result[field] == before[field]


def test_unreachable_media_still_fails_before_the_judge(media_server, judge_requests):
    base_url, requests, _ = media_server

    with pytest.raises(ValueError, match="not accessible"):
        _grade({"clip": base_url + "/missing"}, judge_requests)
    assert judge_requests == []
    assert len(requests) == 1


def test_kept_media_never_reads_a_video_body(monkeypatch):
    from agentic_eval.core.utils.functions import _URL_SNIFF_BYTES

    class EndlessVideo:
        status_code = 200
        headers = {"Content-Type": "video/mp4"}
        bytes_read = 0

        def iter_content(self, chunk_size=1):
            while True:
                self.bytes_read += 1024
                yield b"\x00" * 1024

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    response = EndlessVideo()
    monkeypatch.setattr("requests.get", lambda url, **kwargs: response)
    kept = {}

    urls, _, _ = AgentEvaluator.detect_eval_media(
        {"clip": "https://media.example.invalid/v"}, kept_media=kept
    )

    assert urls == [] and kept == {}
    assert response.bytes_read <= _URL_SNIFF_BYTES + 1024


def _png():
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(image, format="PNG")
    return image.getvalue()


class _CountingResponse(requests.Response):
    """A real requests response over an in-memory body (no network).

    requests decodes Content-Encoding exactly as it does for a live socket.
    ``decoded_bytes`` counts the decoded bytes handed to the caller.
    """

    def __init__(self, raw_body, headers):
        super().__init__()
        self.status_code = 200
        self.headers = CaseInsensitiveDict(headers)
        self.raw = HTTPResponse(
            body=io.BytesIO(raw_body),
            headers=headers,
            status=200,
            preload_content=False,
        )
        self.decoded_bytes = 0

    def iter_content(self, chunk_size=1, decode_unicode=False):
        for chunk in super().iter_content(chunk_size, decode_unicode):
            self.decoded_bytes += len(chunk)
            yield chunk


def test_kept_media_stops_at_the_cap_for_an_encoded_body(monkeypatch):
    from agentic_eval.core.utils.functions import _URL_SNIFF_BYTES

    cap = 64 * 1024
    monkeypatch.setattr(evaluator_module, "_KEPT_MEDIA_MAX_BYTES", cap)
    decoded = _png() + b"\x00" * (4 * 1024 * 1024)
    encoded = gzip.compress(decoded)
    assert len(encoded) < cap < len(decoded)
    response = _CountingResponse(
        encoded, {"Content-Type": "image/png", "Content-Encoding": "gzip"}
    )
    monkeypatch.setattr("requests.get", lambda url, **kwargs: response)
    kept = {}

    kind = _sniff_and_keep_url("https://media.example.invalid/p", kept)

    assert kind == "image"
    assert kept == {}
    # Reading stopped one chunk past the cap, not at the decoded end.
    assert response.decoded_bytes <= cap + _URL_SNIFF_BYTES
    assert response.decoded_bytes < len(decoded)


def _patterned_png(size):
    head = _png()
    return head + bytes(i % 251 for i in range(size - len(head)))


def test_kept_media_keeps_a_body_past_the_sniff_budget_intact(monkeypatch):
    from agentic_eval.core.utils.functions import _URL_SNIFF_BYTES

    data = _patterned_png(3 * _URL_SNIFF_BYTES + 1234)
    response = _CountingResponse(data, {"Content-Type": "application/octet-stream"})
    monkeypatch.setattr("requests.get", lambda url, **kwargs: response)
    kept = {}
    url = "https://media.example.invalid/p"

    assert _sniff_and_keep_url(url, kept) == "image"
    body, header = kept[url]
    assert bytes(body) == data
    assert header == "application/octet-stream"


@pytest.mark.parametrize("over", [0, 1])
def test_kept_media_cap_boundary(monkeypatch, over):
    data = _patterned_png(20_000)
    monkeypatch.setattr(evaluator_module, "_KEPT_MEDIA_MAX_BYTES", len(data) - over)
    response = _CountingResponse(data, {"Content-Type": "image/png"})
    monkeypatch.setattr("requests.get", lambda url, **kwargs: response)
    kept = {}
    url = "https://media.example.invalid/p"

    assert _sniff_and_keep_url(url, kept) == "image"
    if over:
        assert kept == {}
    else:
        assert bytes(kept[url][0]) == data


def test_kept_media_drops_a_body_truncated_mid_stream(monkeypatch):
    from agentic_eval.core.utils.functions import _URL_SNIFF_BYTES

    data = _patterned_png(2 * _URL_SNIFF_BYTES)

    class Truncated:
        status_code = 200
        headers = {"Content-Type": "image/png"}

        def iter_content(self, chunk_size=1):
            yield data[:_URL_SNIFF_BYTES]
            yield data[_URL_SNIFF_BYTES:]
            # What requests raises when the connection ends early.
            raise requests.exceptions.ChunkedEncodingError("connection broken")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("requests.get", lambda url, **kwargs: Truncated())
    kept = {}

    # Sniffed as an image from the first chunk; the broken read is not kept.
    assert _sniff_and_keep_url("https://media.example.invalid/p", kept) == "image"
    assert kept == {}


def test_media_blocks_release_the_kept_body():
    png = _png()
    url = "https://media.example.invalid/p"
    kept = {url: (bytearray(png), "image/png")}

    blocks = _build_openai_media_blocks([url], {url: "image"}, kept_media=kept)

    assert kept == {}
    data_url = blocks[0]["image_url"]["url"]
    assert data_url.startswith("data:image/png;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == png


def test_protect_keeps_the_sniff_only_read(monkeypatch):
    seen = []
    original = AgentEvaluator.detect_eval_media

    def spy(input_dict, **kwargs):
        seen.append(kwargs.get("kept_media"))
        return original(input_dict, **kwargs)

    monkeypatch.setattr(AgentEvaluator, "detect_eval_media", staticmethod(spy))
    monkeypatch.setattr(AgentEvaluator, "_run_protect", lambda _self, **_kw: "graded")
    evaluator = AgentEvaluator(rule_prompt="Assess {{clip}}", model="gpt-4o")

    graded = evaluator._evaluate(
        clip="plain text", required_keys=["clip"], call_type="protect"
    )

    assert graded == "graded"
    assert seen == [None]


def test_explicit_text_type_keeps_image_url_as_text(media_server):
    base_url, requests, _ = media_server
    url = base_url + "/picture.png"

    rendered, blocks = AgentEvaluator.build_eval_input_blocks(
        "Assess {{clip}}", {"clip": url}, input_types={"clip": "text"}
    )

    assert rendered == f"Assess {url}"
    assert not any(b.get("type") == "image_url" for b in blocks)
    assert requests == []
