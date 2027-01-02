"""Keep recognized video URLs as text through the real agent request path."""

import base64
import copy
import io
import socket
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from PIL import Image
from requests.structures import CaseInsensitiveDict

from agentic_eval.core.utils.functions import _MEDIA_DOWNLOAD_MAX_BYTES
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.evals.llm.agent_evaluator import evaluator as evaluator_module
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    EvalLLMClient,
    _build_openai_media_blocks,
    _sniff_and_keep_url,
)
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse

# What the judge is told of a link that nobody opened for it.
ONLY_THE_ADDRESS = 'for a link in "clip" you are given only the address'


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
        "/article": (
            b"<!doctype html><p>Opening hours</p>",
            "text/html; charset=utf-8",
        ),
        "/data": (b'{"open": "9-5"}', "application/json"),
        "/archive": (b"PK synthetic", "application/zip"),
        "/terms.txt": (b"Signed by A, not by B.", "text/plain"),
        "/orders.csv": (b"party,signed\nA,yes", "text/csv"),
    }
    base_url = "https://media.example.test"
    requests = []

    def guarded_fetch(url, *, method, max_bytes, headers=None, **kwargs):
        if not url.startswith(base_url + "/"):
            raise SsrfBlocked("Not a fixture URL")
        assert method == "GET"
        assert kwargs["refuse_address"] is not None
        path = urlsplit(url).path
        if "Range" in (headers or {}):
            # The type check reads only the first bytes.
            assert headers["Range"] == f"bytes=0-{max_bytes - 1}"
            requests.append(("sniff", url))
            if path not in resources:
                return SsrfResponse(404, {}, b"", url)
            body, content_type = resources[path]
            return SsrfResponse(
                206, {"Content-Type": content_type}, body[:max_bytes], url
            )
        if kwargs.get("truncate_at_max_bytes"):
            # Single-fetch sniff + keep bounded by _KEPT_MEDIA_MAX_BYTES + 1.
            assert max_bytes == evaluator_module._KEPT_MEDIA_MAX_BYTES + 1
            requests.append(("sniff", url))
            if path not in resources:
                return SsrfResponse(404, {}, b"", url)
            body, content_type = resources[path]
            return SsrfResponse(
                200, {"Content-Type": content_type}, body[:max_bytes], url
            )
        # The attachment download is bounded by the media cap.
        assert max_bytes == _MEDIA_DOWNLOAD_MAX_BYTES
        assert headers == {"User-Agent": "FutureAGI-EvalAgent/1.0"}
        requests.append(("download", url))
        if path not in resources:
            return SsrfResponse(404, {}, b"", url)
        body, content_type = resources[path]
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
    assert len(requests) == 1  # Each image is fetched once per evaluation.
    if path == "/picture.png":
        # Preserve the image-extension fast path.
        assert requests == [("download", url)]
        assert "image content provided" in blocks[0]["text"]
    else:
        # The sniff's own response supplies the image content.
        assert requests == [("sniff", url)]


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

    def sniff_only(input_dict, *, raise_on_unfetchable=False, unread_links=None, **_):
        return original(
            input_dict,
            raise_on_unfetchable=raise_on_unfetchable,
            unread_links=unread_links,
        )

    with monkeypatch.context() as patched:
        patched.setattr(AgentEvaluator, "detect_eval_media", staticmethod(sniff_only))
        before, before_user = _grade(inputs, judge_requests)
    assert len(requests) - fetches_now == fetches_before

    assert user == before_user
    for field in ("data", "failure", "reason", "metrics"):
        assert result[field] == before[field]


@pytest.mark.parametrize("path", ["/article", "/data"])
def test_a_link_to_a_page_is_judged_as_the_text_it_is(
    media_server, judge_requests, path
):
    """ "Is {{source}} an official page?" could never be judged: the page was taken for
    a file that no judge can read."""
    base_url, *_ = media_server

    message = run_eval(base_url + path, judge_requests)

    assert f"<clip>{base_url}{path}</clip>" in message["content"]
    assert ONLY_THE_ADDRESS in message["content"]


@pytest.mark.parametrize("path", ["/archive", "/missing", "/terms.txt", "/orders.csv"])
def test_a_link_to_what_no_judge_can_read_names_the_input(
    media_server, judge_requests, path
):
    base_url, *_ = media_server

    with pytest.raises(MediaNotAccessibleError, match="for 'clip'"):
        run_eval(base_url + path, judge_requests)

    assert judge_requests == []


def test_unreachable_media_still_fails_before_the_judge(media_server, judge_requests):
    base_url, requests, _ = media_server

    with pytest.raises(ValueError, match="not accessible"):
        _grade({"clip": base_url + "/missing"}, judge_requests)
    assert judge_requests == []
    assert len(requests) == 1


def _fake_safe_response(body: bytes, content_type: str, status_code: int = 200):
    from types import SimpleNamespace

    return SimpleNamespace(
        status_code=status_code,
        headers=CaseInsensitiveDict({"Content-Type": content_type}),
        content=body,
    )


def test_kept_media_never_keeps_a_video_body(monkeypatch):
    seen_kwargs = {}

    def fake_safe_fetch(url, **kwargs):
        seen_kwargs.update(kwargs)
        return _fake_safe_response(b"\x00" * 1024, "video/mp4")

    monkeypatch.setattr("agentic_eval.core.utils.functions.safe_fetch", fake_safe_fetch)
    kept = {}

    urls, _, _ = AgentEvaluator.detect_eval_media(
        {"clip": "https://media.example.invalid/v"}, kept_media=kept
    )

    assert urls == [] and kept == {}
    assert seen_kwargs.get("truncate_at_max_bytes") is True


def _png():
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(image, format="PNG")
    return image.getvalue()


def _patterned_png(size):
    head = _png()
    return head + bytes(i % 251 for i in range(size - len(head)))


def test_kept_media_keeps_a_body_past_the_sniff_budget_intact(monkeypatch):
    from agentic_eval.core.utils.functions import _URL_SNIFF_BYTES

    data = _patterned_png(3 * _URL_SNIFF_BYTES + 1234)
    monkeypatch.setattr(
        "agentic_eval.core.utils.functions.safe_fetch",
        lambda url, **kwargs: _fake_safe_response(data, "application/octet-stream"),
    )
    kept = {}
    url = "https://media.example.invalid/p"

    assert _sniff_and_keep_url(url, kept) == "image"
    body, header = kept[url]
    assert bytes(body) == data
    assert header == "application/octet-stream"


@pytest.mark.parametrize("over", [0, 1])
def test_kept_media_cap_boundary(monkeypatch, over):
    data = _patterned_png(20_000)
    cap = len(data) - over
    monkeypatch.setattr(evaluator_module, "_KEPT_MEDIA_MAX_BYTES", cap)
    monkeypatch.setattr(
        "agentic_eval.core.utils.functions.safe_fetch",
        lambda url, **kwargs: _fake_safe_response(
            data[: kwargs["max_bytes"]], "image/png"
        ),
    )
    kept = {}
    url = "https://media.example.invalid/p"

    assert _sniff_and_keep_url(url, kept) == "image"
    if over:
        assert kept == {}
    else:
        assert bytes(kept[url][0]) == data


def test_kept_media_blocks_private_and_imds_urls_via_safe_fetch(monkeypatch):
    from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError

    def forbid_raw_requests(*_args, **_kwargs):
        raise AssertionError("raw requests.get must not be called")

    monkeypatch.setattr("requests.get", forbid_raw_requests)
    url = "http://169.254.169.254/latest/meta-data/"
    kept = {}

    with pytest.raises(MediaNotAccessibleError, match="not accessible"):
        _sniff_and_keep_url(url, kept)
    assert kept == {}

    urls, media_types, url_to_key = AgentEvaluator.detect_eval_media(
        {"img": url},
        raise_on_unfetchable=True,
        kept_media=kept,
    )
    assert (urls, media_types, url_to_key) == ([], {}, {})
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


@pytest.mark.parametrize(
    "text",
    [
        "You can return it within 30 days. Full policy: {}/policy.pdf",
        "Listen to the call: {}/call.mp3?sig=1",
        "The jacket: {}/jacket.png",
        "{}/terms says so, see also {}/policy.pdf",
        "{}/ is our site.",
    ],
)
def test_a_text_that_ends_in_a_link_is_judged_by_the_chosen_model(
    media_server, judge_requests, monkeypatch, text
):
    """It counted as a PDF, though nothing was attached: the text left the model that
    the customer had chosen, and failed where no multimodal model is set up."""
    monkeypatch.setattr(
        AgentEvaluator,
        "_resolve_multimodal_override",
        lambda self, kind: pytest.fail(f"another model was taken for {kind}"),
    )
    text = text.replace("{}", media_server[0])

    message = run_eval(text, judge_requests)

    assert isinstance(message["content"], str)
    assert f"<clip>{text}</clip>" in message["content"]


@pytest.mark.parametrize("path", ["/policy.pdf", "/call.mp3?sig=1", "/policy.PDF "])
def test_a_link_to_a_document_still_needs_a_model_that_reads_it(path, monkeypatch):
    urls, kinds, _ = AgentEvaluator.detect_eval_media(
        {"clip": f"https://media.example.test{path}"}
    )

    assert len(urls) == 1 and set(kinds.values()) <= {"pdf", "audio"}
