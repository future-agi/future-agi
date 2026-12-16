"""Keep recognized video URLs as text through the real agent request path."""

import base64
import copy
import io
import socket
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image

from agentic_eval.core.utils.functions import _MEDIA_DOWNLOAD_MAX_BYTES
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    EvalLLMClient,
    _build_openai_media_blocks,
)
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse


@pytest.fixture
def media_server(monkeypatch):
    """Supply the same synthetic media for type detection and attachment."""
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
    base_url = "https://media.example.test"
    requests = []

    def guarded_fetch(url, *, method, max_bytes, headers=None, **kwargs):
        if not url.startswith(base_url + "/"):
            raise SsrfBlocked("Not a fixture URL")
        assert method == "GET"
        assert kwargs["refuse_address"] is not None
        body, content_type = resources[urlsplit(url).path]
        if "Range" in (headers or {}):
            # The type check reads only the first bytes.
            assert headers["Range"] == f"bytes=0-{max_bytes - 1}"
            requests.append(("sniff", url))
            return SsrfResponse(
                206, {"Content-Type": content_type}, body[:max_bytes], url
            )
        # The attachment download is bounded by the media cap.
        assert max_bytes == _MEDIA_DOWNLOAD_MAX_BYTES
        assert headers == {"User-Agent": "FutureAGI-EvalAgent/1.0"}
        requests.append(("download", url))
        return SsrfResponse(200, {"Content-Type": content_type}, body, url)

    monkeypatch.setattr("agentic_eval.core.utils.functions.safe_fetch", guarded_fetch)
    monkeypatch.setattr("urllib.request.urlopen", _no_raw_download)
    return base_url, requests, png


def _no_raw_download(*args, **kwargs):
    raise AssertionError("Media must be fetched through the URL guard")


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

    assert isinstance(message["content"], str), "Video must not become image blocks"
    assert f"<clip>{url}</clip>" in message["content"]
    assert "image content provided" not in message["content"]
    assert requests == [("sniff", url)]


@pytest.mark.parametrize("path", ["/clip.mp4", "/clip.MP4?download=1", "/video"])
def test_rendered_video_prompt_keeps_url(media_server, path):
    base_url, requests, _ = media_server
    url = base_url + path

    rendered = AgentEvaluator.render_eval_prompt("Assess {{clip}}", {"clip": url})

    assert rendered == f"Assess {url}"
    assert requests == []


@pytest.mark.parametrize("path", ["/picture.png", "/picture", "/picture.mp4"])
def test_real_images_still_reach_agent_judge(media_server, judge_requests, path):
    base_url, requests, png = media_server

    url = base_url + path
    message = run_eval(url, judge_requests)
    blocks = message["content"]
    assert isinstance(blocks, list)
    image_blocks = [block for block in blocks if block["type"] == "image_url"]
    assert len(image_blocks) == 1
    data_url = image_blocks[0]["image_url"]["url"]
    assert base64.b64decode(data_url.split(",", 1)[1]) == png
    if path == "/picture.png":
        assert requests == [("download", url)]
        assert "image content provided" in blocks[0]["text"]
    else:
        assert requests == [("sniff", url), ("download", url)]


def test_explicit_image_urls_remain_attached(media_server, judge_requests):
    base_url, requests, png = media_server
    url = base_url + "/picture.mp4"

    # image_urls is a supported explicit override, independent of mapped inputs.
    message = run_eval("plain text", judge_requests, image_urls=[url])
    image_block = next(b for b in message["content"] if b["type"] == "image_url")
    assert base64.b64decode(image_block["image_url"]["url"].split(",", 1)[1]) == png
    assert requests == [("download", url)]


def test_a_refused_attachment_url_is_never_opened(monkeypatch):
    """An image URL on a loopback address is refused by the real URL guard
    before any connection, and the input is reported as not accessible."""
    connects = []

    def connect(self, address, *args):
        connects.append(address)
        raise OSError("No connection in this test")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect)
    monkeypatch.setattr("urllib.request.urlopen", _no_raw_download)
    url = "http://127.0.0.1:9/picture.png"

    with pytest.raises(MediaNotAccessibleError) as refused:
        _build_openai_media_blocks([url], {url: "image"}, {url: "clip"})
    # The URL guard refused it, not a failed connection.
    assert isinstance(refused.value.__cause__, SsrfBlocked)
    assert connects == []


def test_explicit_text_type_keeps_image_url_as_text(media_server):
    base_url, requests, _ = media_server
    url = base_url + "/picture.png"

    rendered, blocks = AgentEvaluator.build_eval_input_blocks(
        "Assess {{clip}}", {"clip": url}, input_types={"clip": "text"}
    )

    assert rendered == f"Assess {url}"
    assert not any(b.get("type") == "image_url" for b in blocks)
    assert requests == []
